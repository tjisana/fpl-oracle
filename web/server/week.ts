/** Where the season stands, and how ready the picks are. No network here. */
import type { CreatorState, CreatorStatus, GameweekState, Readiness, Week } from '../src/api/types.js'
import type { FplEvent, FplFixture } from './fpl.js'

const HOUR = 3_600_000
const INACTIVE_AFTER_DAYS = 30
/** Shorter uploads are clips, not something we chose not to read. */
const REAL_VIDEO_SECONDS = 180

export interface ReadinessFile {
  gameweek: number
  generated_at: string
  creators: {
    creator_id: string
    name: string
    weight: number
    state: 'FRESH' | 'STALE' | 'MISSING'
    newest_title: string | null
    newest_hours_old: number | null
  }[]
}

export interface LedgerFile {
  rows: Record<
    string,
    {
      creator_id: string
      title: string
      published_at: string
      duration_s: number | null
      gameweek: number | null
      status: string
    }
  >
}

export function gameweekState(event: FplEvent, fixtures: FplFixture[]): GameweekState {
  const over = fixtures.every((f) => f.finished || f.finished_provisional)
  return event.finished || (fixtures.length > 0 && over) ? 'final' : 'live'
}

/**
 * Rivals from the deadline until FPL closes the gameweek, readiness otherwise.
 * With a day or less to the next deadline, readiness wins.
 */
export function homeScreen(
  current: FplEvent | undefined,
  next: FplEvent | undefined,
  now: Date,
): Week['home'] {
  // FPL takes a while after a deadline to move on to the new gameweek.
  if (next && Date.parse(next.deadline_time) <= now.getTime()) return 'rivals'
  if (!current || current.finished) return next ? 'readiness' : 'rivals'
  if (next && Date.parse(next.deadline_time) - now.getTime() <= 24 * HOUR) return 'readiness'
  return 'rivals'
}

export function buildReadiness(
  gameweek: number,
  file: ReadinessFile,
  ledger: LedgerFile,
  events: FplEvent[],
  now: Date,
): Readiness {
  const rows = Object.values(ledger.rows)
  const started = file.gameweek === gameweek
  const deadlines = new Map(events.map((e) => [e.id, Date.parse(e.deadline_time)]))

  const creators = file.creators.map((c) => {
    const own = rows.filter((r) => r.creator_id === c.creator_id)
    const last = Math.max(0, ...own.map((r) => Date.parse(r.published_at)))
    const inactive = now.getTime() - last > INACTIVE_AFTER_DAYS * 24 * HOUR
    const unread = own
      .filter(
        (r) =>
          r.gameweek === gameweek &&
          r.status === 'skipped' &&
          (r.duration_s ?? 0) > REAL_VIDEO_SECONDS,
      )
      .sort((a, b) => b.published_at.localeCompare(a.published_at))[0]

    let state: CreatorState = 'none'
    if (inactive) state = 'inactive'
    else if (started && c.state === 'FRESH') state = 'in'
    else if (started && c.state === 'STALE') state = 'updating'
    else if (started && c.newest_title) state = 'waiting'
    else if (unread) state = 'skipped'

    const hasVideo = state === 'in' || state === 'updating' || state === 'waiting'
    const skipped = state === 'skipped'
    return {
      weight: inactive ? 0 : c.weight,
      status: {
        id: c.creator_id,
        name: c.name,
        share: 0,
        state,
        title: hasVideo ? c.newest_title : skipped ? unread.title : null,
        postedAt: hasVideo
          ? new Date(Date.parse(file.generated_at) - (c.newest_hours_old ?? 0) * HOUR).toISOString()
          : skipped
            ? unread.published_at
            : null,
        usualHoursBefore: usualHoursBefore(own, gameweek, deadlines),
      } satisfies CreatorStatus,
    }
  })

  const all = creators.reduce((s, c) => s + c.weight, 0)
  const statuses = creators.map((c) => ({ ...c.status, share: all ? c.weight / all : 0 }))
  const share = (...states: CreatorState[]) =>
    statuses.filter((c) => states.includes(c.state)).reduce((s, c) => s + c.share, 0)
  return {
    ready: share('in', 'updating'),
    posted: share('in', 'updating', 'waiting'),
    creators: statuses,
    asOf: started ? file.generated_at : null,
  }
}

/** Median over past gameweeks of how long before the deadline the last video came. */
function usualHoursBefore(
  rows: LedgerFile['rows'][string][],
  gameweek: number,
  deadlines: Map<number, number>,
): number | null {
  const last = new Map<number, number>()
  for (const r of rows) {
    const deadline = r.gameweek === null ? undefined : deadlines.get(r.gameweek)
    if (r.gameweek === null || r.gameweek >= gameweek || r.status === 'skipped' || !deadline) continue
    const hours = (deadline - Date.parse(r.published_at)) / HOUR
    if (hours >= 0) last.set(r.gameweek, Math.min(hours, last.get(r.gameweek) ?? Infinity))
  }
  if (last.size < 2) return null
  const sorted = [...last.values()].sort((a, b) => a - b)
  const mid = sorted.length >> 1
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2
}
