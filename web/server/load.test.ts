import { expect, it } from 'vitest'
import { isFollowed } from './load.js'

const league = (over: object) => ({ id: 1, name: 'Work', league_type: 'x', rank_count: 14, ...over })

it('follows small private leagues, except the ignored one', () => {
  expect(isFollowed(league({}))).toBe(true)
  expect(isFollowed(league({ name: 'Rainmakers' }))).toBe(false)
  expect(isFollowed(league({ rank_count: 5000 }))).toBe(false)
  expect(isFollowed(league({ league_type: 's' }))).toBe(false)
})
