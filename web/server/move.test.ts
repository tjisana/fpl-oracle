import { describe, expect, it } from 'vitest'
import type { Bootstrap } from './fpl.js'
import { buildMove, chipsLeft, latestRun, type Owned, type Run, type RunFile } from './move.js'
import type { Store } from './store.js'

const boot: Bootstrap = {
  events: [],
  teams: [{ id: 1, short_name: 'AAA' }],
  elements: [1, 2].map((id) => ({
    id, web_name: `P${id}`, team: 1, element_type: 3, now_cost: 55,
    status: id === 2 ? 'd' : 'a', news: id === 2 ? 'Knock - 75% chance of playing' : '',
    chance_of_playing_next_round: null,
  })),
  chips: [
    { name: 'wildcard', start_event: 2, stop_event: 19 },
    { name: 'wildcard', start_event: 20, stop_event: 38 },
    { name: 'freehit', start_event: 2, stop_event: 19 },
  ],
}
const runFile = (squadFrom: number | null): RunFile => ({
  run_id: 'r', finished_at: '2026-12-28T20:45:29Z', gameweek: 18,
  solver: { captain: 1 },
  my_squad: squadFrom === null ? null : { gameweek: squadFrom, free_transfers: 1 },
  transfer_recommendation: {
    verdict: 'USE_FREE_TRANSFER', free_transfers: 1, reasoning: 'why',
    recommended: { out_name: 'X', in_name: 'P1', in_backers: 4 },
  },
  chip_consensus: null,
  inputs: [{ creator_id: 'a' }, { creator_id: 'a' }, { creator_id: 'b' }],
})
const run = (squadFrom: number | null): Run => ({
  run: runFile(squadFrom),
  squad: { players: [1, 2].map((player_id) => ({ player_id, starting: true, price_m: 5, position: 'MID' })) },
  nuance: null,
})
const owned = (over: Partial<Owned> = {}): Owned => ({ ids: new Set([1]), gameweek: 17, wasFreeHit: false, ...over })
const none = { current: [], chips: [] }

describe('buildMove', () => {
  it('marks who is owned, who is doubtful and how many changes it takes', () => {
    const m = buildMove(run(17), boot, none, owned())
    expect(m.squad.map((p) => [p.owned, p.captain, p.doubt])).toEqual([
      [true, true, null],
      [false, false, 'Knock - 75% chance of playing'],
    ])
    expect(m).toMatchObject({ changesNeeded: 1, creatorsCounted: 2, warnings: [] })
    expect(m.transfer).toMatchObject({ out: 'X', in: 'P1', backers: 4 })
  })

  it.each([
    ['an older squad', run(16), owned(), 'gameweek 16'],
    ['a Free Hit squad', run(17), owned({ wasFreeHit: true }), 'Free Hit'],
    ['no squad', run(null), owned(), 'could not read'],
    ['a squad FPL has not published', run(17), null, 'not published'],
  ])('hides transfer advice worked out from %s', (_, r, o, words) => {
    const m = buildMove(r, boot, none, o)
    expect(m.transfer).toBeNull()
    expect(m.warnings).toHaveLength(1)
    expect(m.warnings[0]).toContain(words)
  })
})

describe('chipsLeft', () => {
  const used = { current: [], chips: [{ name: 'wildcard', event: 4 }] }
  it('drops a chip used in this half', () => expect(chipsLeft(boot, used, 18)).toEqual(['Free Hit']))
  it('gives it back in the second half', () => expect(chipsLeft(boot, used, 20)).toEqual(['Wildcard']))
})

describe('latestRun', () => {
  const store = (files: Record<string, unknown>, ids: string[]): Store => ({
    json: async <T,>(key: string) => (files[key] ?? null) as T | null,
    runIds: async () => ids,
  })
  const at = (gameweek: number) => ({ ...runFile(17), gameweek })
  it('takes the newest complete run for the gameweek', async () => {
    const files = {
      'runs/a/run.json': { ...at(18), run_id: 'a' }, 'runs/a/squad.json': { players: [] },
      'runs/b/run.json': { ...at(18), run_id: 'b' }, 'runs/b/squad.json': { players: [] },
      'runs/c/run.json': { ...at(18), run_id: 'c' }, // no squad: still uploading
      'runs/d/run.json': { ...at(17), run_id: 'd' }, 'runs/d/squad.json': { players: [] },
    }
    const r = await latestRun(store(files, ['a', 'b', 'c', 'd']), 18, new Date())
    expect(r?.run.run_id).toBe('b')
    expect(r?.nuance).toBeNull()
  })
  it('is null when nothing has run yet', async () => {
    expect(await latestRun(store({}, []), 18, new Date())).toBeNull()
  })
})
