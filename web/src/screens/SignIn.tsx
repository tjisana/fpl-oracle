import { useState, type FormEvent } from 'react'
import { signIn } from '@/api/client'

export function SignIn({ onDone }: { onDone: () => void }) {
  const [problem, setProblem] = useState('')
  const [busy, setBusy] = useState(false)

  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    setBusy(true)
    const passcode = String(new FormData(e.currentTarget).get('passcode'))
    const result = await signIn(passcode)
    setBusy(false)
    if (result === 'ok') onDone()
    else setProblem(result === 'wrong' ? 'That passcode is not right.' : 'Could not sign in just now.')
  }

  return (
    <form onSubmit={submit} className="mx-auto max-w-sm px-4 pt-12">
      <label htmlFor="passcode" className="head block mb-2">
        Passcode
      </label>
      <input id="passcode" name="passcode" type="password" autoComplete="current-password" required className="field" />
      <p className="pinned m-0 my-2" role="status">
        {problem || 'Asked once on each phone or computer.'}
      </p>
      <button className="stub-action border-0" disabled={busy}>
        Open the coupon
      </button>
    </form>
  )
}
