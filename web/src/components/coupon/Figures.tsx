import type { ReactNode } from 'react'

export interface Figure {
  head: string
  value: ReactNode
  note?: string
}

/** The perm line: a few printed figures under their heads. */
export function Figures({ items, children }: { items: Figure[]; children?: ReactNode }) {
  return (
    <dl className="grid grid-cols-3 gap-x-4 gap-y-3 m-0 rule-strong-b pb-4">
      {items.map((f) => (
        <div key={f.head}>
          <dt className="head">{f.head}</dt>
          <dd className="figure m-0 mt-1">{f.value}</dd>
          {f.note && <dd className="pinned m-0 mt-0.5">{f.note}</dd>}
        </div>
      ))}
      {children && <div className="pinned col-span-full">{children}</div>}
    </dl>
  )
}
