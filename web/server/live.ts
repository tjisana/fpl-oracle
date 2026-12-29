/** Live scoring: what a set of picks is worth right now. No network here. */
import type { FplFixture, FplPick, LiveElement, Picks } from './fpl.js'

export type PlayStatus = 'done' | 'playing' | 'to play'

export interface Scoreboard {
  points(element: number): number
  minutes(element: number): number
  status(element: number): PlayStatus
}

/** Bonus as it stands from the bps, for matches where FPL has not awarded it yet. */
export function provisionalBonus(fixtures: FplFixture[]): Map<number, number> {
  const bonus = new Map<number, number>()
  for (const f of fixtures) {
    const lines = (name: string) => {
      const s = f.stats.find((x) => x.identifier === name)
      return s ? [...s.h, ...s.a] : []
    }
    if (!f.started || lines('bonus').length > 0) continue
    const bps = lines('bps').sort((a, b) => b.value - a.value)
    for (const line of bps) {
      // Ties share the higher award, and use up the places below it.
      const award = 3 - bps.filter((x) => x.value > line.value).length
      if (award > 0 && line.value > 0) {
        bonus.set(line.element, (bonus.get(line.element) ?? 0) + award)
      }
    }
  }
  return bonus
}

export function scoreboard(
  live: LiveElement[],
  fixtures: FplFixture[],
  teamOf: Map<number, number>,
): Scoreboard {
  const stats = new Map(live.map((e) => [e.id, e.stats]))
  const bonus = provisionalBonus(fixtures)
  const isOver = (f: FplFixture) => f.finished || f.finished_provisional

  const byTeam = new Map<number, PlayStatus>()
  for (const team of new Set(fixtures.flatMap((f) => [f.team_h, f.team_a]))) {
    const left = fixtures.filter((f) => (f.team_h === team || f.team_a === team) && !isOver(f))
    byTeam.set(team, !left.length ? 'done' : left.some((f) => f.started) ? 'playing' : 'to play')
  }
  return {
    points: (id) => (stats.get(id)?.total_points ?? 0) + (bonus.get(id) ?? 0),
    minutes: (id) => stats.get(id)?.minutes ?? 0,
    // No fixture this gameweek: nothing left to come.
    status: (id) => byTeam.get(teamOf.get(id) ?? -1) ?? 'done',
  }
}

/**
 * How many times each player counts, after the automatic subs and the
 * vice-captain's armband FPL will apply. A bench player still to play is
 * taken as coming on, so this is a prediction until the matches are over.
 */
export function counted(
  picks: Picks,
  board: Scoreboard,
  positionOf: Map<number, number>,
): Map<number, number> {
  const missed = (p: FplPick) => board.status(p.element) === 'done' && board.minutes(p.element) === 0
  const pos = (p: FplPick) => positionOf.get(p.element) ?? 0
  const ordered = [...picks.picks].sort((a, b) => a.position - b.position)
  const benchBoost = picks.active_chip === 'bboost'

  let xi = ordered.filter((p) => benchBoost || p.position <= 11)
  if (!benchBoost) {
    for (const sub of ordered.filter((p) => p.position > 11)) {
      if (missed(sub)) continue
      const off = xi.find((p) => missed(p) && isLegal([...xi.filter((q) => q !== p), sub].map(pos)))
      if (off) xi = [...xi.filter((p) => p !== off), sub]
    }
  }

  const times = new Map(xi.map((p) => [p.element, 1]))
  const armband = Math.max(...picks.picks.map((p) => p.multiplier), 2)
  const captain = picks.picks.find((p) => p.is_captain)
  const vice = picks.picks.find((p) => p.is_vice_captain)
  const wearer = captain && !missed(captain) ? captain : vice && !missed(vice) ? vice : undefined
  if (wearer && times.has(wearer.element)) times.set(wearer.element, armband)
  return times
}

function isLegal(positions: number[]): boolean {
  const n = (p: number) => positions.filter((x) => x === p).length
  return n(1) === 1 && n(2) >= 3 && n(3) >= 2 && n(4) >= 1
}

export function total(times: Map<number, number>, board: Scoreboard): number {
  return [...times].reduce((sum, [id, n]) => sum + n * board.points(id), 0)
}

export function leftToPlay(times: Map<number, number>, board: Scoreboard): number {
  return [...times.keys()].filter((id) => board.status(id) !== 'done').length
}
