/** The latest run, turned into what to do before the deadline. No network here. */
import type { Move, MovePlayer } from '../src/api/types.js'
import type { Bootstrap, History } from './fpl.js'
import type { Store } from './store.js'

export interface RunFile {
  run_id: string
  finished_at: string
  gameweek: number
  solver: { captain: number | null }
  my_squad: { gameweek: number; free_transfers: number | null } | null
  transfer_recommendation: {
    verdict: string
    free_transfers: number | null
    recommended: { out_name: string; in_name: string; in_backers: number } | null
    reasoning: string
  } | null
  chip_consensus: {
    contributing_creators: number
    tallies: { chip: string; this_gameweek: { creator_id: string }[]; this_gameweek_share: number }[]
  } | null
  inputs: { creator_id: string }[]
}

export interface SquadFile {
  players: { player_id: number; starting: boolean; price_m: number; position: MovePlayer['position'] }[]
}

export interface NuanceFile {
  failed: boolean
  nuance: { captaincy_note: string | null; squad_notes: string[] } | null
}

export interface Run {
  run: RunFile
  squad: SquadFile
  nuance: NuanceFile | null
}

const CHIPS: Record<string, string> = {
  wildcard: 'Wildcard',
  free_hit: 'Free Hit',
  freehit: 'Free Hit',
  bench_boost: 'Bench Boost',
  bboost: 'Bench Boost',
  triple_captain: 'Triple Captain',
  '3xc': 'Triple Captain',
}
const POSITIONS: MovePlayer['position'][] = ['GK', 'DEF', 'MID', 'FWD']

export const chipName = (id: string) => CHIPS[id] ?? id

/** The newest complete run for this gameweek. Looks back ten days, five runs. */
export async function latestRun(store: Store, gameweek: number, now: Date): Promise<Run | null> {
  const ids = await store.runIds(new Date(now.getTime() - 10 * 86_400_000))
  for (const id of ids.reverse().slice(0, 5)) {
    const run = await store.json<RunFile>(`runs/${id}/run.json`)
    if (run?.gameweek !== gameweek) continue
    const [squad, nuance] = await Promise.all([
      store.json<SquadFile>(`runs/${id}/squad.json`),
      store.json<NuanceFile>(`runs/${id}/nuance.json`),
    ])
    if (squad) return { run, squad, nuance }
  }
  return null
}

export function chipsLeft(boot: Bootstrap, history: History, gameweek: number): string[] {
  return boot.chips
    .filter((c) => c.start_event <= gameweek && gameweek <= c.stop_event)
    .filter(
      (c) =>
        !history.chips.some(
          (u) => u.name === c.name && c.start_event <= u.event && u.event <= c.stop_event,
        ),
    )
    .map((c) => chipName(c.name))
}

export interface Owned {
  /** The squad the owner really has going into this gameweek. */
  ids: Set<number>
  /** The last gameweek played, and whether it was a Free Hit. */
  gameweek: number
  wasFreeHit: boolean
}

export function buildMove(
  { run, squad, nuance }: Run,
  boot: Bootstrap,
  history: History,
  owned: Owned | null,
): Move {
  const elements = new Map(boot.elements.map((e) => [e.id, e]))
  const clubs = new Map(boot.teams.map((t) => [t.id, t.short_name]))

  const ranked = [...squad.players].sort(
    (a, b) => POSITIONS.indexOf(a.position) - POSITIONS.indexOf(b.position) || b.price_m - a.price_m,
  )
  const players = ranked.map((p): MovePlayer => {
    const e = elements.get(p.player_id)
    return {
      id: p.player_id,
      name: e?.web_name ?? `Player ${p.player_id}`,
      club: e ? (clubs.get(e.team) ?? '') : '',
      position: p.position,
      price: e ? e.now_cost / 10 : p.price_m,
      starting: p.starting,
      captain: p.player_id === run.solver.captain,
      owned: owned?.ids.has(p.player_id) ?? false,
      doubt: e && e.status !== 'a' ? e.news || 'May not play' : null,
    }
  })

  // Advice worked out from a squad the owner no longer has is worse than none.
  const warnings: string[] = []
  const from = run.my_squad?.gameweek
  if (from === undefined) {
    warnings.push('This run could not read your squad, so it has no transfer advice.')
  } else if (!owned) {
    warnings.push('Transfer advice hidden: FPL has not published your squad yet, so it cannot be checked.')
  } else if (from !== owned.gameweek) {
    warnings.push(`Transfer advice hidden: this run used your gameweek ${from} squad, not your latest.`)
  } else if (owned.wasFreeHit) {
    warnings.push('Transfer advice hidden: this run used your Free Hit team, which FPL has taken back.')
  }

  const t = run.transfer_recommendation
  const captain = players.find((p) => p.captain)
  const notes = nuance && !nuance.failed ? nuance.nuance : null
  return {
    gameweek: run.gameweek,
    runAt: run.finished_at,
    creatorsCounted: new Set(run.inputs.map((i) => i.creator_id)).size,
    transfer:
      t && warnings.length === 0
        ? {
            verdict: t.verdict,
            out: t.recommended?.out_name ?? null,
            in: t.recommended?.in_name ?? null,
            backers: t.recommended?.in_backers ?? 0,
            freeTransfers: t.free_transfers,
            reasoning: t.reasoning,
          }
        : null,
    captain: captain
      ? { name: captain.name, owned: captain.owned, note: notes?.captaincy_note ?? null }
      : null,
    chips: (run.chip_consensus?.tallies ?? [])
      .filter((c) => c.this_gameweek.length > 0)
      .map((c) => ({
        name: chipName(c.chip),
        share: c.this_gameweek_share,
        backers: new Set(c.this_gameweek.map((x) => x.creator_id)).size,
      }))
      .sort((a, b) => b.share - a.share),
    chipsLeft: chipsLeft(boot, history, run.gameweek),
    squad: players,
    changesNeeded: players.filter((p) => !p.owned).length,
    notes: notes?.squad_notes ?? [],
    warnings,
  }
}
