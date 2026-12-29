/** The contract between the site's functions (web/api) and its screens. */

export type GameweekState = 'live' | 'final'

export type CreatorState =
  | 'in' // this week's newest video is read
  | 'updating' // a video is read, a newer one is not yet
  | 'waiting' // posted, not read yet
  | 'skipped' // only posted something we do not read (a podcast or a stream)
  | 'none' // nothing for this gameweek yet
  | 'inactive' // no video of any kind for a month; does not count

export interface CreatorStatus {
  id: string
  name: string
  /** Share of the active creators' weight, 0 to 1. Zero when inactive. */
  share: number
  state: CreatorState
  title: string | null
  postedAt: string | null
  /** Hours before the deadline this creator's last video usually lands. */
  usualHoursBefore: number | null
}

export interface Readiness {
  /** 0 to 1: weight of active creators with at least one video read. */
  ready: number
  /** 0 to 1: weight of active creators who have posted, read or not. */
  posted: number
  creators: CreatorStatus[]
  /** When the harvester last wrote this, or null if it has not started the gameweek. */
  asOf: string | null
}

export interface Week {
  /** Which screen the calendar says to open on. */
  home: 'readiness' | 'rivals'
  next: { gameweek: number; deadline: string } | null
  current: { gameweek: number; state: GameweekState } | null
  readiness: Readiness | null
}

export interface MovePlayer {
  id: number
  name: string
  club: string
  position: 'GK' | 'DEF' | 'MID' | 'FWD'
  price: number
  starting: boolean
  captain: boolean
  owned: boolean
  /** Only set when the player may miss the match. */
  doubt: string | null
}

export interface Move {
  gameweek: number
  runAt: string
  /** Creators whose picks the run counted. */
  creatorsCounted: number
  transfer: {
    verdict: string
    out: string | null
    in: string | null
    backers: number
    freeTransfers: number | null
    reasoning: string
  } | null
  captain: { name: string; owned: boolean; note: string | null } | null
  /** Share of the counted creators' weight playing each chip this gameweek. */
  chips: { name: string; share: number; backers: number }[]
  chipsLeft: string[]
  squad: MovePlayer[]
  changesNeeded: number
  notes: string[]
  /** Reasons to distrust the advice, in plain words. */
  warnings: string[]
}

/** One player on whom two squads differ. */
export interface Difference {
  id: number
  name: string
  club: string
  /** Extra times this side counts the player: 1, or more with an armband. */
  times: number
  /** Points gained over the other side so far. */
  points: number
  status: 'done' | 'playing' | 'to play'
}

export type Verdict =
  | 'final'
  | 'out of reach' // they lead and you have nobody different left
  | 'safe' // you lead and they have nobody different left
  | 'chasing'
  | 'leading'
  | 'level'

export interface Rival {
  entry: number
  rank: number
  team: string
  manager: string
  total: number
  week: number
  hit: number
  chip: string | null
  captain: string | null
  left: number
  /** Their total minus yours. Positive: they are ahead. */
  gap: number
  /** Their points this gameweek minus yours. */
  weekGap: number
  verdict: Verdict
  theirs: Difference[]
  yours: Difference[]
  isLeader: boolean
}

export interface TableRow {
  entry: number
  rank: number
  team: string
  manager: string
  total: number
  week: number
  /** Null when this team's picks could not be read. */
  left: number | null
  isMe: boolean
}

export interface League {
  id: number
  name: string
  size: number
  rank: number
  rivals: Rival[]
  table: TableRow[]
}

export interface Rivals {
  gameweek: number
  state: GameweekState
  asOf: string
  me: { week: number; total: number; left: number; hit: number; chip: string | null }
  leagues: League[]
}
