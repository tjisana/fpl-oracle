import { describe, expect, it } from 'vitest'
import type { Difference } from '../src/api/types.js'
import type { Bootstrap, Picks } from './fpl.js'
import { buildRivals, verdictFor } from './rivals.js'

const boot: Bootstrap = {
  events: [],
  chips: [],
  teams: [{ id: 1, short_name: 'AAA' }, { id: 2, short_name: 'BBB' }],
  // Ids 1-15 play for club 1, 16-30 for club 2, in the same positions.
  elements: Array.from({ length: 30 }, (_, i) => ({
    id: i + 1,
    web_name: `P${i + 1}`,
    team: i < 15 ? 1 : 2,
    element_type: ([1, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 1, 2, 3, 2] as const)[i % 15],
    now_cost: 50,
    status: 'a',
    news: '',
    chance_of_playing_next_round: null,
  })),
}

/** `before` is the season total going into the week. */
function team(ids: number[], captain: number, before: number, hit = 0): Picks {
  return {
    active_chip: null,
    entry_history: { points: 10, total_points: before + 10 - hit, event_transfers_cost: hit },
    picks: ids.map((element, i) => ({
      element,
      position: i + 1,
      multiplier: element === captain ? 2 : i < 11 ? 1 : 0,
      is_captain: element === captain,
      is_vice_captain: false,
    })),
  }
}
const FIRST = Array.from({ length: 15 }, (_, i) => i + 1)
const withPlayer = (out: number, into: number) => FIRST.map((id) => (id === out ? into : id))

function build(teams: Record<number, Picks>, earlier: Record<number, number> = {}) {
  const fixture = (id: number, done: boolean) => ({
    id, team_h: id, team_a: id + 50, started: done, finished: false,
    finished_provisional: done, kickoff_time: null, stats: [],
  })
  return buildRivals({
    me: 1,
    gameweek: 5,
    state: 'live',
    boot,
    live: boot.elements.map((e) => ({
      id: e.id,
      stats: { minutes: e.team === 1 ? 90 : 0, total_points: e.team === 1 ? 2 : 0 },
    })),
    fixtures: [fixture(1, true), fixture(2, false)],
    picks: new Map(Object.entries(teams).map(([k, v]) => [Number(k), v])),
    leagues: [{
      id: 9, name: 'L',
      earlier: new Map(Object.entries(earlier).map(([k, v]) => [Number(k), v])),
      rows: Object.entries(teams).map(([k, v]) => ({
        entry: Number(k), entry_name: `T${k}`, player_name: `M${k}`, event_total: 0,
        total: v.entry_history.total_points,
      })),
    }],
    now: new Date('2026-12-29T20:00:00Z'),
  })
}

describe('buildRivals', () => {
  it('ranks on live points, not the totals FPL last printed', () => {
    const r = build({ 1: team(FIRST, 9, 100), 2: team(FIRST, 9, 105) })
    expect(r.me).toMatchObject({ week: 24, total: 124, left: 0 })
    expect(r.leagues[0].rank).toBe(2)
    expect(r.leagues[0].rivals[0]).toMatchObject({ gap: 5, verdict: 'out of reach' })
  })

  it('takes a transfer hit off the week once', () => {
    const r = build({ 1: team(FIRST, 9, 100, 4), 2: team(FIRST, 9, 100) })
    expect(r.me).toMatchObject({ week: 20, total: 120, hit: 4 })
    expect(r.leagues[0].rivals[0].gap).toBe(4)
  })

  it('names the players on whom two squads differ, and who is left', () => {
    const r = build({ 1: team(withPlayer(11, 26), 9, 100), 2: team(FIRST, 9, 103) })
    const rival = r.leagues[0].rivals[0]
    expect(rival.theirs.map((d) => [d.name, d.points, d.status])).toEqual([['P11', 2, 'done']])
    expect(rival.yours.map((d) => [d.name, d.points, d.status])).toEqual([['P26', 0, 'to play']])
    expect(rival).toMatchObject({ gap: 5, verdict: 'chasing', left: 0 })
    expect(r.me.left).toBe(1)
  })

  it('counts a different captain as a difference of one', () => {
    const r = build({ 1: team(FIRST, 9, 100), 2: team(FIRST, 10, 100) })
    const rival = r.leagues[0].rivals[0]
    expect(rival.theirs.map((d) => [d.name, d.times])).toEqual([['P10', 1]])
    expect(rival.yours.map((d) => [d.name, d.times])).toEqual([['P9', 1]])
    expect(rival.verdict).toBe('level')
    expect(rival.captain).toBe('P10')
  })

  it('shows three above, two below and the leader', () => {
    const teams = Object.fromEntries(
      [80, 100, 95, 90, 85, 75, 70, 65].map((before, i) => [i + 1, team(FIRST, 9, before)]),
    )
    const l = build(teams).leagues[0]
    expect(l.rivals.map((r) => r.total - 24)).toEqual([100, 95, 90, 85, 75, 70])
    expect(l.rivals[0].isLeader).toBe(true)
    expect(l.table).toHaveLength(8)
  })

  it('leaves out points from before a league began', () => {
    const r = build({ 1: team(FIRST, 9, 100), 2: team(FIRST, 9, 200) }, { 1: 60, 2: 170 })
    expect(r.leagues[0].table.map((t) => [t.entry, t.total])).toEqual([[1, 64], [2, 54]])
  })
})

describe('verdictFor', () => {
  const d = (status: Difference['status']): Difference[] => [
    { id: 1, name: 'x', club: 'X', times: 1, points: 0, status },
  ]
  it.each([
    ['live', 5, 'done', 'to play', 'chasing'],
    ['live', 5, 'to play', 'done', 'out of reach'],
    ['live', -5, 'playing', 'done', 'leading'],
    ['live', -5, 'done', 'to play', 'safe'],
    ['live', 0, 'done', 'done', 'level'],
    ['final', 5, 'done', 'done', 'final'],
  ] as const)('%s, gap %i, theirs %s, yours %s: %s', (state, gap, theirs, yours, want) => {
    expect(verdictFor(state, gap, d(theirs), d(yours))).toBe(want)
  })
})
