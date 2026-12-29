import { useState } from 'react'
import { Figures } from '@/components/coupon/Figures'
import { count, ordinal, signed, stampTime } from '@/lib/format'
import type { Difference, League, Rival, Rivals as RivalsData } from '@/api/types'

export function Rivals({ data }: { data: RivalsData }) {
  const live = data.state === 'live'
  return (
    <div className="pt-6">
      <Figures
        items={[
          {
            head: `Gameweek ${data.gameweek}`,
            value: `${data.me.week} pts`,
            note: [data.me.chip, data.me.hit ? `after a −${data.me.hit} hit` : null].filter(Boolean).join(', ') || undefined,
          },
          { head: 'Left to play', value: live ? data.me.left : 'None' },
          { head: 'Season', value: data.me.total },
        ]}
      >
        {live
          ? `Live at ${stampTime(data.asOf)}. Includes bonus as it stands and the subs FPL is due to make, so finished matches can still move a point or two. "Out of reach" and "cannot pass you" assume nobody still to play is left out.`
          : `Gameweek ${data.gameweek} is over.`}{' '}
        Tap a rival to see where you differ.
      </Figures>
      {data.leagues.map((l) => (
        <LeagueSection key={l.id} league={l} live={live} />
      ))}
    </div>
  )
}

function LeagueSection({ league, live }: { league: League; live: boolean }) {
  const [full, setFull] = useState(false)
  const above = league.rivals.filter((r) => r.gap > 0 || (r.gap === 0 && r.rank < league.rank))
  const below = league.rivals.filter((r) => !above.includes(r))
  const me = league.table.find((r) => r.isMe)!
  return (
    <section className="mt-8">
      <div className="flex items-baseline justify-between gap-3 rule-strong-b pb-2">
        <h2 className="print m-0 text-[length:var(--t-md)] font-bold leading-tight">{league.name}</h2>
        <span className="print whitespace-nowrap">
          {ordinal(league.rank)} of {league.size}
        </span>
      </div>
      {full ? (
        <FullTable league={league} live={live} />
      ) : (
        <>
          {above.map((r) => (
            <RivalRow key={r.entry} r={r} live={live} />
          ))}
          <div className="row-me">
            <span className="num w-6">{league.rank}</span>
            <span className="font-semibold">You</span>
            <span className="ms-auto num">
              {me.week} pts{live && me.left !== null ? ` · ${me.left} left` : ''}
            </span>
            <span className="w-12" />
          </div>
          {below.map((r) => (
            <RivalRow key={r.entry} r={r} live={live} />
          ))}
        </>
      )}
      <button className="textbtn min-h-11" aria-expanded={full} onClick={() => setFull(!full)}>
        {full ? 'Nearby rivals' : 'Full table'}
      </button>
    </section>
  )
}

function RivalRow({ r, live }: { r: Rival; live: boolean }) {
  return (
    <details className="row">
      <summary>
        <span className="num w-6 self-start">{r.rank}</span>
        <span className="min-w-0 flex-1">
          {/* the person leads; a long team name is what gives way */}
          <span className="flex items-baseline gap-2">
            <span className="font-semibold truncate shrink-0 max-w-full">{r.manager}</span>
            <span className="num truncate">{r.team}</span>
          </span>
          <span className="block num">{story(r)}</span>
        </span>
        <span className="num text-right self-start whitespace-nowrap">
          {r.week} pts
          {live && <span className="block">{r.left} left</span>}
        </span>
        <span className="figure w-12 text-right self-start">
          <span className="sr-only">Season gap </span>
          {signed(r.gap)}
        </span>
      </summary>
      <div className="more">
        <p className="pinned m-0">
          <span className="block">
            {r.manager}, {r.team}
          </span>
          Captain {r.captain ?? 'not playing'}
          {r.chip ? `, playing ${r.chip}` : ''}
          {r.hit ? `, after a −${r.hit} hit` : ''}. This week {signed(r.weekGap)} on you.
        </p>
        <div className="grid grid-cols-2 gap-4 mt-3">
          <Differences head="Only they have" list={r.theirs} />
          <Differences head="Only you have" list={r.yours} />
        </div>
      </div>
    </details>
  )
}

/** The one line that says whether this rival can still be caught this week. */
function story(r: Rival): string {
  const open = (d: Difference[]) => d.filter((x) => x.status !== 'done').length
  switch (r.verdict) {
    case 'final':
      if (r.weekGap === 0) return 'No change between you this week'
      return r.weekGap > 0 ? `Gained ${r.weekGap} on you this week` : `You gained ${-r.weekGap} this week`
    case 'out of reach':
      return 'Out of reach this week: you have nobody left they do not'
    case 'safe':
      return 'Cannot pass you this week: nobody left you do not have'
    case 'chasing':
      return `You need ${r.gap} from ${count(open(r.yours), 'different player')}`
    case 'leading':
      return `They need ${-r.gap} from ${count(open(r.theirs), 'different player')}`
    case 'level':
      return `Level. Different players left: ${open(r.yours)} yours, ${open(r.theirs)} theirs`
  }
}

function Differences({ head, list }: { head: string; list: Difference[] }) {
  return (
    <div className="min-w-0">
      <h3 className="head m-0 rule-b pb-1">{head}</h3>
      {list.length === 0 && <p className="pinned m-0 mt-1">Nobody</p>}
      <ul className="list-none m-0 p-0 print">
        {list.map((d) => (
          <li key={d.id} className="flex gap-2 py-1">
            <span className="min-w-0 truncate">
              {d.name}
              {d.times > 1 && <span className="num"> ×{d.times}</span>}
            </span>
            <span className={`ms-auto whitespace-nowrap ${d.status === 'done' ? '' : 'font-semibold'}`}>
              {d.status === 'to play' ? 'to play' : d.points}
              {d.status === 'playing' && <span className="num"> now</span>}
            </span>
          </li>
        ))}
      </ul>
    </div>
  )
}

function FullTable({ league, live }: { league: League; live: boolean }) {
  return (
    <table className="coupon">
      <caption className="sr-only">{league.name}, full table</caption>
      <thead>
        <tr>
          <th scope="col" className="w-8">No.</th>
          <th scope="col">Rival</th>
          <th scope="col" className="right">Week</th>
          {live && <th scope="col" className="right">Left</th>}
          <th scope="col" className="right">Total</th>
        </tr>
      </thead>
      <tbody>
        {league.table.map((t) => (
          <tr key={t.entry} className={t.isMe ? 'font-bold' : undefined}>
            <td className="num">{t.rank}</td>
            <td className="break-words">
              {t.isMe ? 'You' : t.manager}
              {!t.isMe && <span className="block num">{t.team}</span>}
            </td>
            <td className="right">{t.week}</td>
            {live && <td className="right">{t.left ?? '—'}</td>}
            <td className="right">{t.total}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}
