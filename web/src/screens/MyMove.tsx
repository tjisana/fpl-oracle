import { ExternalLink } from 'lucide-react'
import { Unprinted } from '@/components/coupon/Sheet'
import { count, percent, stampTime } from '@/lib/format'
import type { Move, MovePlayer } from '@/api/types'

const FPL_TRANSFERS = 'https://fantasy.premierleague.com/transfers'

export function MyMove({ move }: { move: Move | null }) {
  if (!move) {
    return (
      <Unprinted head="No squad worked out yet">
        The engine solves once enough creators have posted, and again in the last hours before the
        deadline.
      </Unprinted>
    )
  }
  const starters = move.squad.filter((p) => p.starting)
  const bench = move.squad.filter((p) => !p.starting)
  return (
    <div className="pt-6">
      <p className="pinned m-0">
        Gameweek {move.gameweek}, worked out {stampTime(move.runAt)} from{' '}
        {count(move.creatorsCounted, 'creator')}. It does not know about a chip you have already
        played. Tap a line for the reasons.
      </p>
      {move.warnings.map((w) => (
        <p key={w} className="m-0 mt-3 font-semibold" role="note">
          {w}
        </p>
      ))}

      <div className="mt-4 rule-t">
        {move.transfer && <Line head="Transfer" label={transferLabel(move.transfer)} more={move.transfer.reasoning} />}
        {move.captain && (
          <Line
            head="Captain"
            label={move.captain.name + (move.captain.owned ? '' : ' (not in your squad)')}
            more={move.captain.note}
          />
        )}
        <Line head="Chip" label={chipLabel(move)} more={null} />
      </div>

      <h2 className="head mt-8 mb-0 rule-strong-b pb-2">The creators' best fifteen</h2>
      <p className="pinned m-0 my-2">
        For a Free Hit or Wildcard. {count(move.changesNeeded, 'change')} from your squad, on a £100.0m
        budget rather than your own.
      </p>
      <table className="coupon">
        <caption className="sr-only">The best squad for gameweek {move.gameweek}</caption>
        <thead>
          <tr>
            <th scope="col" className="w-12">Pos</th>
            <th scope="col">Player</th>
            <th scope="col" className="right">£m</th>
            <th scope="col" className="right">Yours</th>
          </tr>
        </thead>
        <tbody>
          {starters.map((p) => (
            <PlayerRow key={p.id} p={p} />
          ))}
          <tr className="bench-band">
            <td colSpan={4}>Bench</td>
          </tr>
          {bench.map((p) => (
            <PlayerRow key={p.id} p={p} />
          ))}
        </tbody>
      </table>

      {move.notes.length > 0 && (
        <details className="row mt-6">
          <summary>
            <span className="font-semibold">What the creators flagged</span>
          </summary>
          <ul className="more list-disc ps-5 m-0">
            {move.notes.map((n) => (
              <li key={n} className="mb-2">
                {n}
              </li>
            ))}
          </ul>
        </details>
      )}

      <div className="stub mt-8">
        <a className="stub-action" href={FPL_TRANSFERS} target="_blank" rel="noreferrer">
          Hand in at FPL <ExternalLink size={16} strokeWidth={2.25} aria-hidden="true" />
        </a>
        <p className="pinned mt-3 m-0">Opens the official transfers page. This site never writes to FPL.</p>
      </div>
    </div>
  )
}

function transferLabel(t: NonNullable<Move['transfer']>): string {
  if (t.verdict === 'ROLL' || !t.out || !t.in) return t.freeTransfers === 0 ? 'No transfer worth a hit' : 'Keep the free transfer'
  return `${t.out} out, ${t.in} in. ${count(t.backers, 'creator')} on ${t.in}`
}

function chipLabel(move: Move): string {
  const left = move.chipsLeft.length ? `You have ${move.chipsLeft.join(' and ')}` : 'You have none left'
  const played = move.chips.map((c) => `${c.name} (${count(c.backers, 'creator')}, ${percent(c.share)})`)
  return `${left}. ${played.length ? `Creators playing: ${played.join(', ')}` : 'No creator is playing one'}`
}

function Line({ head, label, more }: { head: string; label: string; more: string | null }) {
  const body = (
    <>
      <span className="head w-20 self-start pt-1">{head}</span>
      <span className="min-w-0 flex-1 font-semibold">{label}</span>
    </>
  )
  if (!more) return <div className="row-plain">{body}</div>
  return (
    <details className="row">
      <summary>{body}</summary>
      <p className="more m-0">{more}</p>
    </details>
  )
}

function PlayerRow({ p }: { p: MovePlayer }) {
  return (
    <tr>
      <td>{p.position}</td>
      <td>
        <span className="font-semibold">{p.name}</span> <span className="num">{p.club}</span>
        {p.captain && <span className="mark c" title="Captain">C</span>}
        {p.doubt && <span className="block pinned">{p.doubt}</span>}
      </td>
      <td className="right">{p.price.toFixed(1)}</td>
      <td className="right">{p.owned ? 'Yes' : '—'}</td>
    </tr>
  )
}
