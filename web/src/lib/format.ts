/** Times print the way the reader's own phone does, always with the zone named. */
export function stampTime(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    day: 'numeric',
    month: 'short',
    hour: 'numeric',
    minute: '2-digit',
    timeZoneName: 'short',
  })
}

/** The same, with the day of the week, for a deadline. */
export function deadlineLabel(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    hour: 'numeric',
    minute: '2-digit',
    timeZoneName: 'short',
  })
}

/** A signed £m change in print terms: "+0.1", "−0.1". */
export function signedTenths(n: number): string {
  const v = Math.abs(n).toFixed(1)
  return n > 0 ? `+${v}` : `−${v}`
}

/** A signed whole number: "+12", "−3", "0". */
export function signed(n: number): string {
  return n === 0 ? '0' : n > 0 ? `+${n}` : `−${Math.abs(n)}`
}

export function percent(share: number): string {
  return `${Math.round(share * 100)}%`
}

export function count(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`
}

/** "about 18 hours", or days once past two. */
export function roughTime(hours: number): string {
  return hours < 48 ? `about ${count(Math.round(hours), 'hour')}` : `about ${Math.round(hours / 24)} days`
}

export function ordinal(n: number): string {
  const teen = n % 100 >= 11 && n % 100 <= 13
  return n + (teen ? 'th' : (['th', 'st', 'nd', 'rd'][n % 10] ?? 'th'))
}
