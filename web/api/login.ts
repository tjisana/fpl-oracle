/** Exchanges the passcode for a year-long cookie. */
import { signIn } from '../server/auth.js'
import { reply } from '../server/handler.js'

export default {
  async fetch(request: Request): Promise<Response> {
    if (request.method !== 'POST') return reply({ error: 'Send the passcode with POST' }, 405)
    try {
      const body = (await request.json().catch(() => null)) as { passcode?: unknown } | null
      const cookie = signIn(typeof body?.passcode === 'string' ? body.passcode : '')
      if (cookie) return reply({ ok: true }, 200, { 'Set-Cookie': cookie })
      // Slow down guessing.
      await new Promise((r) => setTimeout(r, 1000))
      return reply({ error: 'That passcode is not right' }, 401)
    } catch (e) {
      console.error(e)
      return reply({ error: 'Sign-in is not set up' }, 500)
    }
  },
}
