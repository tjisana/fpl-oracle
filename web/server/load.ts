/** Fetches what each screen needs and hands it to the pure builders. */
import type { Move, Rivals, Week } from '../src/api/types.js'
import { entryId } from './env.js'
import { fpl, NotFoundError, type Bootstrap, type Entry, type Picks } from './fpl.js'
import { buildMove, latestRun, type Owned } from './move.js'
import { buildRivals, type LeagueInput } from './rivals.js'
import { getStore } from './store.js'
import { buildReadiness, gameweekState, homeScreen, type LedgerFile, type ReadinessFile } from './week.js'

/** Bigger ones are the creators' public leagues, not friends. */
const MAX_LEAGUE_SIZE = 100

/** Leagues the owner does not compete in seriously (2027-01-01). */
const IGNORED_LEAGUES = ['Rainmakers']

type ClassicLeague = Entry['leagues']['classic'][number]

export const isFollowed = (l: ClassicLeague) =>
  l.league_type === 'x' && (l.rank_count ?? Infinity) <= MAX_LEAGUE_SIZE && !IGNORED_LEAGUES.includes(l.name.trim())

const currentAndNext = (boot: Bootstrap) => ({
  current: boot.events.find((e) => e.is_current),
  next: boot.events.find((e) => e.is_next),
})

export async function loadWeek(now = new Date()): Promise<Week> {
  const store = getStore()
  const [boot, file, ledger] = await Promise.all([
    fpl.bootstrap(),
    store.json<ReadinessFile>('ingest_state/readiness.json'),
    store.json<LedgerFile>('ingest_state/ledger.json'),
  ])
  const { current, next } = currentAndNext(boot)
  const fixtures = current ? await fpl.fixtures(current.id) : []
  return {
    home: homeScreen(current, next, now),
    next: next ? { gameweek: next.id, deadline: next.deadline_time } : null,
    current: current ? { gameweek: current.id, state: gameweekState(current, fixtures) } : null,
    readiness:
      next && file && ledger ? buildReadiness(next.id, file, ledger, boot.events, now) : null,
  }
}

export async function loadMove(now = new Date()): Promise<Move | null> {
  const boot = await fpl.bootstrap()
  const { current, next } = currentAndNext(boot)
  if (!next) return null
  const [run, history, owned] = await Promise.all([
    latestRun(getStore(), next.id, now),
    fpl.history(entryId()),
    current ? ownedAfter(current.id) : null,
  ])
  return run ? buildMove(run, boot, history, owned) : null
}

/** A Free Hit squad lasts one gameweek, then the one before it comes back. */
async function ownedAfter(gameweek: number): Promise<Owned | null> {
  const kept = await fpl.picks(entryId(), gameweek).catch(ifMissing)
  if (!kept) return null
  // The two halves' Free Hits can fall in consecutive gameweeks.
  if (kept.active_chip === 'freehit' && gameweek > 1) return ownedAfter(gameweek - 1)
  return { ids: new Set(kept.picks.map((p) => p.element)), gameweek }
}

/** FPL answers 404 for a team's picks until it opens the gameweek. */
function ifMissing(e: unknown): null {
  if (e instanceof NotFoundError) return null
  throw e
}

export async function loadRivals(now = new Date()): Promise<Rivals | null> {
  const me = entryId()
  const [boot, entry] = await Promise.all([fpl.bootstrap(), fpl.entry(me)])
  const { current } = currentAndNext(boot)
  if (!current) return null
  const friends = entry.leagues.classic.filter(isFollowed)
  const [fixtures, live, leagues] = await Promise.all([
    fpl.fixtures(current.id),
    fpl.live(current.id),
    Promise.all(friends.map((l) => loadLeague(l.id, l.name))),
  ])

  const entries = new Set([me, ...leagues.flatMap((l) => l.rows.map((r) => r.entry))])
  const picks = new Map<number, Picks>()
  await Promise.all(
    [...entries].map(async (id) => {
      // A team with no picks this gameweek keeps its last printed total.
      const found = await fpl.picks(id, current.id).catch(ifMissing)
      if (found) picks.set(id, found)
    }),
  )
  if (!picks.has(me)) return null
  return buildRivals({
    me,
    gameweek: current.id,
    state: gameweekState(current, fixtures),
    boot,
    live: live.elements,
    fixtures,
    picks,
    leagues: leagues.filter((l) => l.rows.some((r) => r.entry === me)),
    now,
  })
}

async function loadLeague(id: number, name: string): Promise<LeagueInput> {
  const first = await fpl.standings(id, 1)
  const rows = [...first.standings.results]
  for (let page = 2, more = first.standings.has_next; more && page <= 2; page++) {
    const next = await fpl.standings(id, page)
    rows.push(...next.standings.results)
    more = next.standings.has_next
  }
  // Fixed once the league has begun, unlike the totals that move during matches.
  const start = first.league.start_event
  const earlier = new Map<number, number>()
  if (start > 1) {
    await Promise.all(
      rows.map(async (r) => {
        const { current } = await fpl.history(r.entry)
        const before = current.filter((g) => g.event < start).at(-1)
        earlier.set(r.entry, before?.total_points ?? 0)
      }),
    )
  }
  return { id, name, earlier, rows }
}
