import { Figures } from '@/components/coupon/Figures'
import { Unprinted } from '@/components/coupon/Sheet'
import { deadlineLabel, percent, roughTime, stampTime } from '@/lib/format'
import type { CreatorState, CreatorStatus, Week } from '@/api/types'

const LABEL: Record<CreatorState, string> = {
  in: 'In',
  updating: 'In, newer coming',
  waiting: 'Posted, not read',
  skipped: 'Podcast or stream only',
  none: 'Not posted',
  inactive: 'Inactive',
}
/** What is still missing comes first: it is what the reader is waiting on. */
const ORDER: CreatorState[] = ['waiting', 'none', 'skipped', 'updating', 'in', 'inactive']

export function Readiness({ week }: { week: Week }) {
  const { next, readiness } = week
  if (!next) return <Unprinted head="Season over">There is no deadline left to get ready for.</Unprinted>
  if (!readiness) {
    return <Unprinted head="Nothing harvested">The engine has not reported on any videos yet.</Unprinted>
  }

  const active = readiness.creators.filter((c) => c.state !== 'inactive')
  const read = active.filter((c) => c.state === 'in' || c.state === 'updating')
  const creators = [...readiness.creators].sort(
    (a, b) => ORDER.indexOf(a.state) - ORDER.indexOf(b.state) || b.share - a.share,
  )
  return (
    <div className="pt-6">
      <Figures
        items={[
          { head: 'Ready', value: <span className="text-[length:var(--t-2xl)] leading-none">{percent(readiness.ready)}</span> },
          { head: 'Posted', value: percent(readiness.posted) },
          { head: 'Creators read', value: `${read.length} of ${active.length}` },
        ]}
      >
        Gameweek {next.gameweek} closes {deadlineLabel(next.deadline)}. Percentages count the better
        creators for more.{' '}
        {readiness.asOf
          ? `Videos last checked ${stampTime(readiness.asOf)}.`
          : `The engine has not started on gameweek ${next.gameweek} yet.`}{' '}
        Tap a creator for detail.
      </Figures>

      <h2 className="head mt-6 mb-0 rule-strong-b pb-2">The creators</h2>
      {creators.map((c) => (
        <CreatorRow key={c.id} c={c} />
      ))}
    </div>
  )
}

function CreatorRow({ c }: { c: CreatorStatus }) {
  const missing = c.state !== 'in' && c.state !== 'updating'
  return (
    <details className="row">
      <summary>
        <span className={missing ? 'text-ink-soft' : 'font-semibold'}>{c.name}</span>
        <span className="ms-auto text-right num">{LABEL[c.state]}</span>
        <span className="w-10 text-right">{c.state === 'inactive' ? '—' : percent(c.share)}</span>
      </summary>
      <div className="more">
        {c.title && <p className="m-0">{c.title}</p>}
        {c.postedAt && <p className="pinned m-0">Posted {stampTime(c.postedAt)}</p>}
        <p className="pinned m-0">{habit(c)}</p>
      </div>
    </details>
  )
}

function habit(c: CreatorStatus): string {
  if (c.state === 'inactive') return 'No video for a month, so left out of the percentage.'
  const usual =
    c.usualHoursBefore === null
      ? 'Not enough past videos to know when they usually post.'
      : `Last video usually lands ${roughTime(c.usualHoursBefore)} before the deadline.`
  return c.state === 'skipped' ? `The engine does not read podcasts or streams. ${usual}` : usual
}
