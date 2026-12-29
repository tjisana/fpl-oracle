import type { ReactNode } from 'react'
import type { Loaded } from '@/api/client'

/** Prints a screen once its data is here, and says so plainly when it is not. */
export function Sheet<T>({ from, children }: { from: Loaded<T>; children: (data: T) => ReactNode }) {
  if (from.status === 'ready') {
    return (
      <>
        {from.stale && (
          <p className="pinned m-0 pt-3" role="status">
            Could not refresh just now. These are the last figures that arrived.
          </p>
        )}
        {children(from.data)}
      </>
    )
  }
  if (from.status === 'failed') {
    return (
      <Unprinted head="Could not load this">
        FPL or the engine did not answer.{' '}
        <button className="textbtn" onClick={from.retry}>
          Try again
        </button>
      </Unprinted>
    )
  }
  if (from.status === 'signed out') {
    return (
      <Unprinted head="Signed out">
        The passcode has changed.{' '}
        <button className="textbtn" onClick={() => window.location.reload()}>
          Sign in again
        </button>
      </Unprinted>
    )
  }
  return (
    <p className="pinned pt-6 m-0" role="status">
      Printing…
    </p>
  )
}

export function Unprinted({ head, children }: { head: string; children: ReactNode }) {
  return (
    <div className="unprinted mt-6">
      <p className="head m-0 mb-2">{head}</p>
      <p className="m-0">{children}</p>
    </div>
  )
}
