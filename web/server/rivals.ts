/** Every private league, scored live, relative to one team. No network here. */
import type { Difference, GameweekState, League, Rival, Rivals, TableRow, Verdict } from '../src/api/types.js'
import type { Bootstrap, FplFixture, LiveElement, Picks, StandingsRow } from './fpl.js'
import { counted, leftToPlay, scoreboard, total } from './live.js'
import { chipName } from './move.js'

const ABOVE = 3
const BELOW = 2

export interface LeagueInput {
  id: number
  name: string
  /** Season points each team had before the league began. Empty when it began in gameweek 1. */
  earlier: Map<number, number>
  rows: StandingsRow[]
}

export interface RivalsInput {
  me: number
  gameweek: number
  state: GameweekState
  boot: Bootstrap
  live: LiveElement[]
  fixtures: FplFixture[]
  /** Teams whose picks could not be read are missing. */
  picks: Map<number, Picks>
  leagues: LeagueInput[]
  now: Date
}

interface Score {
  times: Map<number, number>
  week: number
  hit: number
  left: number
  /** Season points before this gameweek. */
  before: number
  chip: string | null
}

export function buildRivals(input: RivalsInput): Rivals {
  const { boot, state } = input
  const board = scoreboard(
    input.live,
    input.fixtures,
    new Map(boot.elements.map((e) => [e.id, e.team])),
  )
  const positions = new Map(boot.elements.map((e) => [e.id, e.element_type as number]))
  const elements = new Map(boot.elements.map((e) => [e.id, e]))
  const clubs = new Map(boot.teams.map((t) => [t.id, t.short_name]))

  const scores = new Map<number, Score>()
  for (const [entry, picks] of input.picks) {
    const times = counted(picks, board, positions)
    const h = picks.entry_history
    const hit = h.event_transfers_cost
    scores.set(entry, {
      times,
      week: total(times, board) - hit,
      hit,
      left: leftToPlay(times, board),
      before: h.total_points - h.points + hit,
      chip: picks.active_chip ? chipName(picks.active_chip) : null,
    })
  }
  const mine = scores.get(input.me)
  if (!mine) throw new Error('Your own picks could not be read')

  /** Players `a` counts more often than `b` does, biggest points first. */
  const edge = (a: Score, b: Score): Difference[] =>
    [...a.times]
      .map(([id, n]) => ({ id, times: n - (b.times.get(id) ?? 0) }))
      .filter((d) => d.times > 0)
      .map(({ id, times }) => {
        const e = elements.get(id)
        return {
          id,
          name: e?.web_name ?? `Player ${id}`,
          club: e ? (clubs.get(e.team) ?? '') : '',
          times,
          points: times * board.points(id),
          status: board.status(id),
        }
      })
      .sort((x, y) => y.points - x.points || x.name.localeCompare(y.name))

  const leagues = input.leagues.map((league): League => {
    const rows = league.rows.map((r) => {
      const s = scores.get(r.entry)
      const season = s ? s.before + s.week - (league.earlier.get(r.entry) ?? 0) : r.total
      return { row: r, score: s, season }
    })
    const rankOf = (season: number) => 1 + rows.filter((r) => r.season > season).length
    rows.sort((a, b) => b.season - a.season || a.row.entry_name.localeCompare(b.row.entry_name))

    const table = rows.map(
      ({ row, score, season }): TableRow => ({
        entry: row.entry,
        rank: rankOf(season),
        team: row.entry_name,
        manager: row.player_name,
        total: season,
        week: score?.week ?? row.event_total,
        left: score?.left ?? null,
        isMe: row.entry === input.me,
      }),
    )
    const at = table.findIndex((r) => r.isMe)
    const myTotal = table[at].total

    const rivals = rows.flatMap(({ row, score }, i): Rival[] => {
      const near = i === 0 || (i >= at - ABOVE && i <= at + BELOW)
      if (!score || i === at || !near) return []
      const theirs = edge(score, mine)
      const yours = edge(mine, score)
      const gap = table[i].total - myTotal
      return [
        {
          entry: row.entry,
          rank: table[i].rank,
          team: row.entry_name,
          manager: row.player_name,
          total: table[i].total,
          week: score.week,
          hit: score.hit,
          chip: score.chip,
          captain: captainOf(input.picks.get(row.entry)!, score, elements),
          left: score.left,
          gap,
          weekGap: score.week - mine.week,
          verdict: verdictFor(state, gap, theirs, yours),
          theirs,
          yours,
          isLeader: table[i].rank === 1,
        },
      ]
    })
    return { id: league.id, name: league.name, size: table.length, rank: table[at].rank, rivals, table }
  })

  return {
    gameweek: input.gameweek,
    state,
    asOf: input.now.toISOString(),
    me: {
      week: mine.week,
      total: mine.before + mine.week,
      left: mine.left,
      hit: mine.hit,
      chip: mine.chip,
    },
    leagues: leagues.sort((a, b) => a.size - b.size),
  }
}

/** Whoever wears the armband now: the vice-captain once the captain has missed out. */
function captainOf(
  picks: Picks,
  score: Score,
  elements: Map<number, { web_name: string }>,
): string | null {
  const wearer = picks.picks.find((p) => (score.times.get(p.element) ?? 0) > 1)
  return wearer ? (elements.get(wearer.element)?.web_name ?? null) : null
}

/** Takes it that everyone still to play does play: a no-show brings on a sub or the vice-captain. */
export function verdictFor(
  state: GameweekState,
  gap: number,
  theirs: Difference[],
  yours: Difference[],
): Verdict {
  if (state === 'final') return 'final'
  const open = (d: Difference[]) => d.some((x) => x.status !== 'done')
  if (gap > 0) return open(yours) ? 'chasing' : 'out of reach'
  if (gap < 0) return open(theirs) ? 'leading' : 'safe'
  return 'level'
}
