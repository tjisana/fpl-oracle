import { describe, expect, it } from 'vitest'
import type { FplFixture, Picks } from './fpl.js'
import { counted, leftToPlay, provisionalBonus, scoreboard, total } from './live.js'

/** Fifteen players in fifteen clubs, so each one's match can be set alone. */
const POSITION = new Map(
  [1, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 1, 2, 3, 2].map((p, i) => [i + 1, p] as const),
)
const TEAM = new Map([...POSITION.keys()].map((id) => [id, id]))

function picks(over: Partial<Picks> = {}): Picks {
  return {
    active_chip: null,
    entry_history: { points: 0, total_points: 0, event_transfers_cost: 0 },
    picks: [...POSITION.keys()].map((id) => ({
      element: id,
      position: id,
      multiplier: id === 9 ? 2 : id <= 11 ? 1 : 0,
      is_captain: id === 9,
      is_vice_captain: id === 5,
    })),
    ...over,
  }
}

function fixture(team: number, state: 'done' | 'playing' | 'to play'): FplFixture {
  return {
    id: team,
    team_h: team,
    team_a: 100 + team,
    started: state !== 'to play',
    finished: false,
    finished_provisional: state === 'done',
    kickoff_time: null,
    stats: [],
  }
}

/** Everyone has played 90 minutes for 2 points, except where told otherwise. */
function board(missed: number[], states: Record<number, 'playing' | 'to play'> = {}) {
  const ids = [...POSITION.keys()]
  return scoreboard(
    ids.map((id) => {
      const played = !missed.includes(id) && states[id] !== 'to play'
      return { id, stats: { minutes: played ? 90 : 0, total_points: played ? 2 : 0 } }
    }),
    ids.map((id) => fixture(id, states[id] ?? 'done')),
    TEAM,
  )
}
const run = (missed: number[], states = {}, p = picks()) => {
  const b = board(missed, states)
  const times = counted(p, b, POSITION)
  return { times, points: total(times, b), left: leftToPlay(times, b) }
}

describe('counted', () => {
  it('counts eleven players and doubles the captain', () => {
    const r = run([])
    expect(r.times.size).toBe(11)
    expect(r.points).toBe(24)
  })

  it('brings on the first bench player who keeps the formation legal', () => {
    // A midfielder misses out: the first outfield sub, a defender, comes on.
    const r = run([6])
    expect(r.times.has(6)).toBe(false)
    expect(r.times.has(13)).toBe(true)
  })

  it('skips bench players who would leave fewer than three defenders', () => {
    const swapped = picks()
    // Bench order: midfielder first, then defenders.
    swapped.picks[12].position = 14
    swapped.picks[13].position = 13
    const r = run([2], {}, swapped)
    expect(r.times.has(14)).toBe(false)
    expect(r.times.has(13)).toBe(true)
  })

  it('only replaces the goalkeeper with the goalkeeper', () => {
    expect(run([1]).times.has(12)).toBe(true)
    const nobody = run([1, 12])
    expect(nobody.times.has(12)).toBe(false)
    expect(nobody.times.has(13)).toBe(false)
  })

  it('waits for a match in play before subbing anyone off', () => {
    const r = run([6], { 6: 'playing' })
    expect(r.times.has(6)).toBe(true)
  })

  it('counts a sub who is still to play as left to play', () => {
    const r = run([6], { 13: 'to play' })
    expect(r.times.has(13)).toBe(true)
    expect(r.left).toBe(1)
  })

  it('gives the armband to the vice-captain once the captain misses out', () => {
    const r = run([9])
    expect(r.times.get(5)).toBe(2)
    expect(r.times.has(9)).toBe(false)
  })

  it('gives nobody the armband when both miss out', () => {
    expect(Math.max(...run([9, 5]).times.values())).toBe(1)
  })

  it('carries a triple captain over to the vice-captain', () => {
    const p = picks({ active_chip: '3xc' })
    p.picks[8].multiplier = 3
    expect(run([9], {}, p).times.get(5)).toBe(3)
  })

  it('counts all fifteen on a bench boost and subs nobody', () => {
    const r = run([6], {}, picks({ active_chip: 'bboost' }))
    expect(r.times.size).toBe(15)
    expect(r.points).toBe(30)
  })

  it('treats a player whose club has no match as having missed out', () => {
    const b = scoreboard([], [], TEAM)
    expect(b.status(1)).toBe('done')
  })
})

describe('provisionalBonus', () => {
  const withStats = (bps: [number, number][], bonus: [number, number][] = [], started = true) => {
    const lines = (l: [number, number][]) => l.map(([element, value]) => ({ element, value }))
    return provisionalBonus([
      {
        ...fixture(1, started ? 'playing' : 'to play'),
        stats: [
          { identifier: 'bps', h: lines(bps), a: [] },
          { identifier: 'bonus', h: lines(bonus), a: [] },
        ],
      },
    ])
  }
  it('gives 3, 2 and 1', () => {
    expect([...withStats([[1, 30], [2, 25], [3, 20], [4, 10]])]).toEqual([[1, 3], [2, 2], [3, 1]])
  })
  it('shares a tie for first and leaves one point for third', () => {
    expect([...withStats([[1, 30], [2, 30], [3, 20], [4, 10]])]).toEqual([[1, 3], [2, 3], [3, 1]])
  })
  it('shares a tie for third', () => {
    expect([...withStats([[1, 30], [2, 25], [3, 20], [4, 20]])]).toEqual([[1, 3], [2, 2], [3, 1], [4, 1]])
  })
  it('stops once FPL has awarded the real bonus', () => {
    expect(withStats([[1, 30]], [[1, 3]]).size).toBe(0)
  })
  it('gives nothing before kick-off', () => {
    expect(withStats([[1, 30]], [], false).size).toBe(0)
  })
})
