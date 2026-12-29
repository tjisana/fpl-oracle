/** Read-only client for the public FPL API, with a short in-memory cache. */

const BASE = 'https://fantasy.premierleague.com/api/'
const MAX_IN_FLIGHT = 12

export interface FplEvent {
  id: number
  deadline_time: string
  finished: boolean
  is_current: boolean
  is_next: boolean
}

export interface FplElement {
  id: number
  web_name: string
  team: number
  element_type: 1 | 2 | 3 | 4
  now_cost: number
  status: string
  news: string
  chance_of_playing_next_round: number | null
}

export interface Bootstrap {
  events: FplEvent[]
  teams: { id: number; short_name: string }[]
  elements: FplElement[]
  /** One row per use: each chip comes back for the second half of the season. */
  chips: { name: string; start_event: number; stop_event: number }[]
}

export interface FplFixture {
  id: number
  team_h: number
  team_a: number
  started: boolean | null
  finished: boolean
  finished_provisional: boolean
  kickoff_time: string | null
  stats: { identifier: string; h: StatLine[]; a: StatLine[] }[]
}

interface StatLine {
  element: number
  value: number
}

export interface LiveElement {
  id: number
  stats: { minutes: number; total_points: number }
}

export interface FplPick {
  element: number
  position: number
  multiplier: number
  is_captain: boolean
  is_vice_captain: boolean
}

export interface Picks {
  active_chip: string | null
  entry_history: { points: number; total_points: number; event_transfers_cost: number }
  picks: FplPick[]
}

export interface Entry {
  leagues: {
    classic: {
      id: number
      name: string
      league_type: string
      rank_count: number | null
    }[]
  }
}

export interface History {
  current: { event: number; total_points: number }[]
  chips: { name: string; event: number }[]
}

export interface StandingsRow {
  entry: number
  entry_name: string
  player_name: string
  total: number
  event_total: number
}

export interface Standings {
  league: { start_event: number }
  standings: { has_next: boolean; results: StandingsRow[] }
}

export class NotFoundError extends Error {}

const cache = new Map<string, { until: number; value: Promise<unknown> }>()
let inFlight = 0
const queue: (() => void)[] = []

async function limited<T>(work: () => Promise<T>): Promise<T> {
  if (inFlight >= MAX_IN_FLIGHT) await new Promise<void>((go) => queue.push(go))
  else inFlight++
  try {
    return await work()
  } finally {
    // Hand the slot straight to the next in line, or give it back.
    const next = queue.shift()
    if (next) next()
    else inFlight--
  }
}

async function request(path: string): Promise<unknown> {
  const url = BASE + path
  for (let attempt = 0; ; attempt++) {
    const res = await fetch(url, { signal: AbortSignal.timeout(8000) })
    if (res.ok) return res.json()
    if (res.status === 404) throw new NotFoundError(path)
    if (attempt === 1 || (res.status < 500 && res.status !== 429)) {
      throw new Error(`FPL answered ${res.status} for ${path}`)
    }
    await new Promise((r) => setTimeout(r, 500))
  }
}

function get<T>(path: string, seconds: number): Promise<T> {
  const hit = cache.get(path)
  if (hit && hit.until > Date.now()) return hit.value as Promise<T>
  if (cache.size > 500) cache.clear()
  const value = limited(() => request(path))
  cache.set(path, { until: Date.now() + seconds * 1000, value })
  // A failure must not be remembered.
  value.catch(() => cache.delete(path))
  return value as Promise<T>
}

export const fpl = {
  bootstrap: () => get<Bootstrap>('bootstrap-static/', 300),
  fixtures: (gw: number) => get<FplFixture[]>(`fixtures/?event=${gw}`, 45),
  live: (gw: number) => get<{ elements: LiveElement[] }>(`event/${gw}/live/`, 45),
  entry: (id: number) => get<Entry>(`entry/${id}/`, 600),
  history: (id: number) => get<History>(`entry/${id}/history/`, 600),
  /** Fixed once the deadline passes, apart from FPL's own end-of-week subs. */
  picks: (id: number, gw: number) => get<Picks>(`entry/${id}/event/${gw}/picks/`, 1800),
  standings: (league: number, page: number) =>
    get<Standings>(`leagues-classic/${league}/standings/?page_standings=${page}`, 300),
}
