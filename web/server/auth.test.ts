import { afterEach, describe, expect, it, vi } from 'vitest'
import { isSignedIn, signIn } from './auth.js'
import { endpoint } from './handler.js'

const CODE = 'a long enough passcode'
const ask = (cookie = '', method = 'GET') =>
  new Request('https://x.test/api/week', { method, headers: { cookie } })
afterEach(() => {
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
})

describe('sign-in', () => {
  it('lets in the right passcode and remembers it', () => {
    vi.stubEnv('SITE_PASSCODE', CODE)
    const header = signIn(CODE)!
    expect(header).toContain('HttpOnly; Secure; SameSite=Lax')
    expect(header).not.toContain(CODE)
    expect(isSignedIn(ask(`other=1; ${header.split(';')[0]}`))).toBe(true)
  })

  it('refuses a wrong passcode, a made-up cookie and an old one', () => {
    vi.stubEnv('SITE_PASSCODE', CODE)
    const old = signIn(CODE)!.split(';')[0]
    expect(signIn('nope')).toBeNull()
    expect(isSignedIn(ask())).toBe(false)
    expect(isSignedIn(ask('fpl_oracle='))).toBe(false)
    vi.stubEnv('SITE_PASSCODE', 'another long passcode')
    expect(isSignedIn(ask(old))).toBe(false)
  })

  it.each(['', 'short'])('lets nobody in while the passcode is %j', (code) => {
    vi.stubEnv('SITE_PASSCODE', code)
    expect(() => signIn(code)).toThrow()
    expect(() => isSignedIn(ask('fpl_oracle=x'))).toThrow()
  })
})

describe('endpoint', () => {
  it('never loads anything for a stranger, and never lets a reply be cached', async () => {
    vi.stubEnv('SITE_PASSCODE', CODE)
    const load = vi.fn(async () => ({ secret: 1 }))
    const e = endpoint(load)
    expect((await e.fetch(ask())).status).toBe(401)
    expect((await e.fetch(ask('', 'POST'))).status).toBe(405)
    expect(load).not.toHaveBeenCalled()
    const ok = await e.fetch(ask(signIn(CODE)!.split(';')[0]))
    expect(await ok.json()).toEqual({ secret: 1 })
    expect(ok.headers.get('cache-control')).toBe('private, no-store')
  })

  it('hides what went wrong', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.stubEnv('SITE_PASSCODE', '')
    const res = await endpoint(async () => null).fetch(ask('fpl_oracle=x'))
    expect(res.status).toBe(502)
    expect(await res.text()).not.toContain('SITE_PASSCODE')
  })
})
