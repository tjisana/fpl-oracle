import { isSignedIn } from './auth.js'

export function reply(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return Response.json(body, { status, headers: { 'Cache-Control': 'private, no-store', ...headers } })
}

/** A signed-in, read-only JSON endpoint. */
export function endpoint(load: () => Promise<unknown>) {
  return {
    async fetch(request: Request): Promise<Response> {
      try {
        if (request.method !== 'GET') return reply({ error: 'Read only' }, 405)
        if (!isSignedIn(request)) return reply({ error: 'Sign in first' }, 401)
        return reply(await load())
      } catch (e) {
        console.error(e)
        return reply({ error: 'Could not load this right now' }, 502)
      }
    },
  }
}
