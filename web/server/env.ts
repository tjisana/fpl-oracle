export function required(name: string): string {
  const value = process.env[name]
  if (!value) throw new Error(`${name} is not set`)
  return value
}

export function entryId(): number {
  const id = Number(required('FPL_ENTRY_ID'))
  if (!Number.isInteger(id) || id <= 0) throw new Error('FPL_ENTRY_ID is not a number')
  return id
}
