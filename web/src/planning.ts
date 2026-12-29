/** The September reference tab's data shape (src/tabs/MySquad.tsx). Not on the
 *  site yet: it is the pattern for the squad screens still to be built. */

export type Position = 'GK' | 'DEF' | 'MID' | 'FWD'

export interface SquadPlayer {
  id: number
  name: string
  team: string
  position: Position
  price: number
  priceChange: number
  /** FPL's letter: a available, d doubt, i injured, s suspended, u/n out. */
  status: string
  news: string | null
  chance: number | null
  isStarting: boolean
  isCaptain: boolean
  isVice: boolean
  backers: number
  captainVotes: number
  detractors: number
}

export interface PlanningState {
  runId: string
  runAt: string
  pricesAsOf: string
  gameweek: number
  deadline: string
  bank: number
  teamValue: number
  freeTransfers: number
  chipsRemaining: string[]
  chipsUsed: { chip: string; gameweek: number }[]
  overallRank: number
  overallPoints: number
  players: SquadPlayer[]
  transfer: {
    verdict: string
    best: { out: string; in: string; delta: number; inBackers: number; priceDelta: number } | null
    unavailableOwned: string[]
  }
  wildcardGap: {
    gain: number
    transfersEquivalent: number
    keptCount: number
    changesNeeded: number
    solverSquadCost: number
    mySquadValue: number
  }
  contributingCreators: number
}
