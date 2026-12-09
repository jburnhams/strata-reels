import { describe, expect, it } from 'vitest'
import { describeTimelineRender, windowOf } from '../../src/screens/TimelineRenders'

const shot = (id: string, at: string, start: string, end: string) => ({ id, source_id: 5, start, end, at, gain_db: 0, stems: [] })

describe('the window of a preview', () => {
  const shots = [shot('s1', '0', '10', '14'), shot('s2', '6', '20', '22'), shot('s3', '9', '1', '2')]

  it('is all of the timeline when no shot is chosen', () => {
    expect(windowOf(shots, new Set())).toBeNull()
  })

  it('covers the chosen shots from the first start to the last end', () => {
    expect(windowOf(shots, new Set(['s1', 's2']))).toEqual({ start: '0', end: '8' })
    expect(windowOf(shots, new Set(['s3']))).toEqual({ start: '9', end: '10' })
  })
})

describe('what a render is doing, in words', () => {
  const r: Parameters<typeof describeTimelineRender>[0] = { state: 'done', error: null, bytes: null, profile: 'full', skip: [] }

  it('names the file only when its size is known, and what was left out only when something was', () => {
    expect(describeTimelineRender(r)).toBe('Rendered.')
    expect(describeTimelineRender({ ...r, profile: 'preview', bytes: 2048, skip: ['look', 'colour'] })).toMatch(
      /^Previewed, a file of .*; left out: colour fix, look\.$/,
    )
  })

  it('gives a failed job its own reason, or says it stopped', () => {
    expect(describeTimelineRender({ ...r, state: 'failed', error: 'the tape changed' })).toBe('the tape changed')
    expect(describeTimelineRender({ ...r, state: 'failed', profile: 'preview' })).toBe('The preview stopped.')
  })
})
