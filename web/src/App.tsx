import { useState } from 'react'
import { useData } from '@/api/client'
import type { Move, Rivals as RivalsData, Week } from '@/api/types'
import { Countdown } from '@/components/coupon/Countdown'
import { Sheet } from '@/components/coupon/Sheet'
import { MyMove } from '@/screens/MyMove'
import { Readiness } from '@/screens/Readiness'
import { Rivals } from '@/screens/Rivals'
import { SignIn } from '@/screens/SignIn'

const TABS = { readiness: 'Readiness', rivals: 'Rivals', move: 'My move' } as const
type Tab = keyof typeof TABS

function App() {
  const [session, setSession] = useState(0)
  // A new key starts every request again after signing in.
  return <Coupon key={session} onSignedIn={() => setSession((n) => n + 1)} />
}

function Coupon({ onSignedIn }: { onSignedIn: () => void }) {
  const week = useData<Week>('week', 300)
  const [chosen, setChosen] = useState<Tab | null>(null)

  if (week.status === 'signed out') {
    return (
      <>
        <Strip />
        <SignIn onDone={onSignedIn} />
      </>
    )
  }
  // Until the reader picks a tab, the calendar does.
  const tab = chosen ?? (week.status === 'ready' ? week.data.home : null)
  return (
    <div className="min-h-dvh flex flex-col">
      <Strip next={week.status === 'ready' ? week.data.next : null} />
      <nav aria-label="Sections" className="mx-auto w-full max-w-2xl px-4">
        <div className="tabbar">
          {(Object.keys(TABS) as Tab[]).map((t) => (
            <button
              key={t}
              aria-current={tab === t ? 'page' : undefined}
              className="tab flex-1"
              onClick={() => setChosen(t)}
            >
              {TABS[t]}
            </button>
          ))}
        </div>
      </nav>
      <main className="mx-auto w-full max-w-2xl px-4 pb-16 flex-1">
        {(tab === 'readiness' || tab === null) && <Sheet from={week}>{(w) => <Readiness week={w} />}</Sheet>}
        {tab === 'rivals' && <RivalsTab />}
        {tab === 'move' && <MoveTab />}
      </main>
    </div>
  )
}

function RivalsTab() {
  const rivals = useData<RivalsData | null>('rivals', 60)
  return (
    <Sheet from={rivals}>
      {(r) => (r ? <Rivals data={r} /> : <p className="pt-6 m-0">FPL has not opened this gameweek’s teams yet.</p>)}
    </Sheet>
  )
}

function MoveTab() {
  const move = useData<Move | null>('move', 300)
  return <Sheet from={move}>{(m) => <MyMove move={m} />}</Sheet>
}

function Strip({ next }: { next?: Week['next'] }) {
  return (
    <header className="strip">
      <div className="mx-auto max-w-2xl px-4 py-3 flex items-center gap-4">
        <div>
          <h1 className="print text-[length:var(--t-lg)] leading-tight font-bold tracking-wide uppercase m-0">
            fpl-oracle
          </h1>
          {next && (
            <p className="print m-0 text-[length:var(--t-sm)] uppercase tracking-wider opacity-90">
              Gameweek {next.gameweek}
            </p>
          )}
        </div>
        {next && (
          <div className="ms-auto">
            <Countdown to={next.deadline} />
          </div>
        )}
      </div>
    </header>
  )
}

export default App
