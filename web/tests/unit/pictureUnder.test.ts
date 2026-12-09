import { describe, expect, it } from 'vitest'
import type { DocFilter } from '../../src/screens/filterDoc'
import { nearestFrame, shotUnder } from '../../src/screens/pictureUnder'
import type { DocShot } from '../../src/screens/timelineDoc'

const shot = (id: string, at: string, start = '10', end = '14'): DocShot => ({ id, source_id: 1, start, end, at, gain_db: 0, stems: [] })
const filter = (over: Partial<DocFilter>): DocFilter => ({
  id: 'f1',
  kind: 'camera',
  domain: 'picture',
  lane: 0,
  at: '0',
  length: '2',
  params: {},
  seed: 0,
  label: '',
  attach: null,
  link: [],
  ...over,
})

describe('the shot under a filter', () => {
  const shots = [shot('a', '0'), shot('b', '4')]
  it('is the one it is attached to', () => {
    expect(shotUnder(filter({ at: '1', attach: { shot: 'b', offset: '0' } }), shots)?.id).toBe('b')
  })
  it('else the one playing where it starts', () => {
    expect(shotUnder(filter({ at: '5' }), shots)?.id).toBe('b')
    expect(shotUnder(filter({ at: '3.9' }), shots)?.id).toBe('a')
  })
  it('is none over a gap or an attachment that is gone', () => {
    expect(shotUnder(filter({ at: '9' }), shots)).toBeNull()
    expect(shotUnder(filter({ attach: { shot: 'zz', offset: '0' } }), shots)).toBeNull()
  })
})

describe('the keyframe nearest a time', () => {
  const cuts = [
    { start: 0, end: 5, frame: { time: 2, url: '/a' } },
    { start: 5, end: 9, frame: null },
    { start: 9, end: 12, frame: { time: 10, url: '/c' } },
  ]
  it('is the one in the cut that holds the time', () => {
    expect(nearestFrame(cuts, 1)).toBe('/a')
    expect(nearestFrame(cuts, 10.5)).toBe('/c')
  })
  it('is the closest cut with a keyframe when that cut has none', () => {
    expect(nearestFrame(cuts, 6)).toBe('/a')
    expect(nearestFrame(cuts, 8)).toBe('/c')
  })
  it('is none when no cut has one', () => {
    expect(nearestFrame([{ start: 0, end: 1, frame: null }], 0.5)).toBeNull()
  })
})
