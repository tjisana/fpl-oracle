import { useCallback, useEffect, useState } from 'react'

export class SignedOutError extends Error {}

async function read<T>(name: string): Promise<T> {
  const res = await fetch(`/api/${name}`)
  if (res.status === 401) throw new SignedOutError()
  if (!res.ok) throw new Error(`/api/${name} answered ${res.status}`)
  return (await res.json()) as T
}

export type Loaded<T> =
  | { status: 'loading' }
  | { status: 'signed out' }
  | { status: 'failed'; retry: () => void }
  /** `stale` means the last refresh failed and this is the one before it. */
  | { status: 'ready'; data: T; stale: boolean }

/** Reads one endpoint, again every `seconds`, and whenever the app is reopened. */
export function useData<T>(name: string, seconds: number): Loaded<T> {
  const [data, setData] = useState<{ value: T } | null>(null)
  const [problem, setProblem] = useState<'signed out' | 'failed' | null>(null)

  const load = useCallback(async () => {
    try {
      const value = await read<T>(name)
      setData({ value })
      setProblem(null)
    } catch (e) {
      setProblem(e instanceof SignedOutError ? 'signed out' : 'failed')
    }
  }, [name])

  useEffect(() => {
    const refresh = () => {
      if (document.visibilityState === 'visible') void load()
    }
    refresh()
    const timer = window.setInterval(refresh, seconds * 1000)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [load, seconds])

  if (problem === 'signed out') return { status: 'signed out' }
  if (data) return { status: 'ready', data: data.value, stale: problem === 'failed' }
  if (problem) return { status: 'failed', retry: () => void load() }
  return { status: 'loading' }
}

export async function signIn(passcode: string): Promise<'ok' | 'wrong' | 'failed'> {
  try {
    const res = await fetch('/api/login', { method: 'POST', body: JSON.stringify({ passcode }) })
    return res.ok ? 'ok' : res.status === 401 ? 'wrong' : 'failed'
  } catch {
    return 'failed'
  }
}
