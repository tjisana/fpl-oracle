/**
 * One passcode, typed once per phone. The site shows next week's plan before
 * the deadline, which rivals must not see, and Vercel's free plan leaves the
 * production address open to anyone who finds it.
 */
import { createHash, createHmac, timingSafeEqual } from 'node:crypto'

const COOKIE = 'fpl_oracle'
const YEAR = 60 * 60 * 24 * 365
const MIN_LENGTH = 12

/** Unset or short means nobody gets in, never everybody. */
function passcode(): string {
  const p = process.env.SITE_PASSCODE ?? ''
  if (p.length < MIN_LENGTH) throw new Error(`SITE_PASSCODE needs ${MIN_LENGTH} or more characters`)
  return p
}

const token = () => createHmac('sha256', passcode()).update('fpl-oracle session v1').digest('hex')

function same(a: string, b: string): boolean {
  const digest = (s: string) => createHash('sha256').update(s).digest()
  return timingSafeEqual(digest(a), digest(b))
}

export function isSignedIn(request: Request): boolean {
  const cookies = (request.headers.get('cookie') ?? '').split(/;\s*/)
  const mine = cookies.find((c) => c.startsWith(`${COOKIE}=`))
  return mine !== undefined && same(mine.slice(COOKIE.length + 1), token())
}

/** The Set-Cookie header for a right passcode, or null for a wrong one. */
export function signIn(attempt: string): string | null {
  if (!same(attempt, passcode())) return null
  return `${COOKIE}=${token()}; Path=/; Max-Age=${YEAR}; HttpOnly; Secure; SameSite=Lax`
}
