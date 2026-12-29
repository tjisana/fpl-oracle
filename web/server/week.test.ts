import { describe, expect, it } from 'vitest'
import type { FplEvent } from './fpl.js'
import { buildReadiness, homeScreen, type LedgerFile, type ReadinessFile } from './week.js'

const event = (id: number, deadline: string, finished = false): FplEvent => ({
  id, deadline_time: deadline, finished, is_current: false, is_next: false,
})
const EVENTS = [
  event(15, '2026-12-12T12:00:00Z', true),
  event(16, '2026-12-19T12:00:00Z', true),
  event(17, '2026-12-26T12:00:00Z', true),
  event(18, '2026-12-29T18:00:00Z'),
]
const NOW = new Date('2026-12-29T03:00:00Z')

type State = 'FRESH' | 'STALE' | 'MISSING'
const creator = (creator_id: string, weight: number, state: State, title: string | null = 't') => ({
  creator_id, name: creator_id, weight, state,
  newest_title: state === 'MISSING' ? (title === 't' ? null : title) : title,
  newest_hours_old: 2,
})
const video = (creator_id: string, gameweek: number, published_at: string, status = 'ok', duration_s = 900) => ({
  creator_id, title: `${creator_id} video`, published_at, duration_s, gameweek, status,
})
const ledger = (...rows: ReturnType<typeof video>[]): LedgerFile => ({
  rows: Object.fromEntries(rows.map((r, i) => [String(i), r])),
})
const file = (...creators: ReadinessFile['creators']): ReadinessFile => ({
  gameweek: 18, generated_at: '2026-12-29T02:00:00Z', creators,
})
const recent = (id: string) => video(id, 17, '2026-12-25T12:00:00Z')

describe('buildReadiness', () => {
  it('lowers the percentage for creators who have not posted, by weight', () => {
    const r = buildReadiness(18, file(creator('a', 3, 'FRESH'), creator('b', 1, 'MISSING')), ledger(recent('a'), recent('b')), EVENTS, NOW)
    expect(r.ready).toBeCloseTo(0.75)
    expect(r.creators.map((c) => c.state)).toEqual(['in', 'none'])
  })

  it('separates posted from read', () => {
    const r = buildReadiness(18, file(creator('a', 1, 'STALE'), creator('b', 1, 'MISSING', 'new one')), ledger(recent('a'), recent('b')), EVENTS, NOW)
    expect(r).toMatchObject({ ready: 0.5, posted: 1 })
    expect(r.creators.map((c) => c.state)).toEqual(['updating', 'waiting'])
    expect(r.creators[1].postedAt).toBe('2026-12-29T00:00:00.000Z')
  })

  it('leaves out a creator with no video for a month', () => {
    const r = buildReadiness(18, file(creator('a', 1, 'FRESH'), creator('gone', 5, 'MISSING')), ledger(recent('a'), video('gone', 9, '2026-10-25T12:00:00Z')), EVENTS, NOW)
    expect(r.ready).toBe(1)
    expect(r.creators[1]).toMatchObject({ state: 'inactive', share: 0 })
  })

  it('says when a creator only posted something we do not read, but ignores clips', () => {
    const rows = ledger(
      video('pod', 18, '2026-12-28T07:00:00Z', 'skipped', 5600),
      video('clip', 18, '2026-12-28T07:00:00Z', 'skipped', 60),
    )
    const r = buildReadiness(18, file(creator('pod', 1, 'MISSING'), creator('clip', 1, 'MISSING')), rows, EVENTS, NOW)
    expect(r.creators.map((c) => c.state)).toEqual(['skipped', 'none'])
  })

  it('counts nothing from last gameweek’s file', () => {
    const r = buildReadiness(18, { ...file(creator('a', 1, 'FRESH')), gameweek: 17 }, ledger(recent('a')), EVENTS, NOW)
    expect(r).toMatchObject({ ready: 0, asOf: null })
  })

  it('takes the median of each past gameweek’s last video', () => {
    const rows = ledger(
      video('a', 15, '2026-12-10T12:00:00Z'), // not that week's last
      video('a', 15, '2026-12-12T02:00:00Z'), // 10h
      video('a', 16, '2026-12-18T16:00:00Z'), // 20h
      video('a', 17, '2026-12-25T06:00:00Z'), // 30h
    )
    const r = buildReadiness(18, file(creator('a', 1, 'MISSING')), rows, EVENTS, NOW)
    expect(r.creators[0].usualHoursBefore).toBe(20)
  })
})

describe('homeScreen', () => {
  const next = event(19, '2027-01-01T18:30:00Z')
  it('opens on rivals from the deadline until FPL closes the gameweek', () => {
    expect(homeScreen(event(18, '2026-12-29T18:00:00Z'), next, new Date('2026-12-29T18:01:00Z'))).toBe('rivals')
    expect(homeScreen(event(18, '2026-12-29T18:00:00Z', true), next, new Date('2026-12-31T12:00:00Z'))).toBe('readiness')
  })
  it('opens on readiness in the last day, even if matches are left', () => {
    expect(homeScreen(event(18, '2026-12-29T18:00:00Z'), next, new Date('2027-01-01T10:00:00Z'))).toBe('readiness')
  })
  it('switches at the deadline even before FPL moves to the new gameweek', () => {
    expect(homeScreen(event(18, '2026-12-29T18:00:00Z', true), next, new Date('2027-01-01T18:31:00Z'))).toBe('rivals')
  })
  it('stays on rivals once the season is over', () => {
    expect(homeScreen(event(38, '2027-05-23T14:00:00Z', true), undefined, new Date('2027-06-01T00:00:00Z'))).toBe('rivals')
  })
})
