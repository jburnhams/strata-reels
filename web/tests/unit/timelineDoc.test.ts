import { describe, expect, it } from 'vitest'
import { editOfChange, groupStart, itemsOf, lanesOf, readDoc, seconds, shotOfItem, stemLabel, text } from '../../src/screens/timelineDoc'

const shot = { id: 's1', source_id: 5, start: '10', end: '14', at: '2', gain_db: 0, stems: [] }

describe('timeline document', () => {
  it('reads exact fractions and decimals as seconds, and writes them to the millisecond', () => {
    expect(seconds('1001/30')).toBeCloseTo(33.3667, 3)
    expect(seconds('12.5')).toBe(12.5)
    expect(text(1.23456)).toBe('1.235')
  })

  it('reads an empty document as no shots and no groups', () => {
    expect(readDoc({})).toEqual({ shots: [], groups: [] })
  })

  it('puts shots in timeline order, in their group, named by their tape', () => {
    const doc = readDoc({
      shots: [{ ...shot, id: 's2', at: '9' }, shot],
      groups: [{ id: 'g1', name: 'Scene 1', how: 'scene', members: ['s1'] }],
    })
    const items = itemsOf(doc, () => 'Tape')
    expect(items.map(i => i.id)).toEqual(['s1', 's2'])
    expect(items[0]).toMatchObject({ start: 2, length: 4, group: 'g1', lane: 'video' })
    expect(items[1]?.group).toBeUndefined()
    expect(groupStart(doc, 'g1')).toBe(2)
    expect(groupStart(doc, 'nope')).toBe(0)
  })

  it('turns a drag into a move, an end trim or a head trim, ', () => {
    expect(editOfChange(shot, { start: 5, length: 4, lane: 'video' })).toEqual({ op: 'move', shots: ['s1'], at: '5' })
    expect(editOfChange(shot, { start: 2, length: 3, lane: 'video' })).toEqual({ op: 'trim', shots: ['s1'], end: '13' })
    expect(editOfChange(shot, { start: 3, length: 3, lane: 'video' })).toEqual({ op: 'trim', shots: ['s1'], start: '11' })
  })

  it("lays a shot's stems in sub-lanes under it, in words, and finds the shot of a stem's bar", () => {
    const doc = readDoc({
      shots: [
        {
          ...shot,
          stems: [
            { stem: 'speech', gain_db: -3, mute: false },
            { stem: 'speaker:S1', gain_db: 0, mute: true },
          ],
        },
      ],
      groups: [],
    })
    expect(lanesOf(doc).map(l => l.label)).toEqual(['Video', 'Speech', 'Voice S1'])
    const items = itemsOf(doc, () => 'Tape')
    expect(items.map(i => [i.id, i.lane, i.label])).toEqual([
      ['s1', 'video', 'Tape from 0:10'],
      ['s1:speech', 'stem:speech', 'Speech, -3 dB'],
      ['s1:speaker:S1', 'stem:speaker:S1', 'Voice S1 (muted)'],
    ])
    expect(stemLabel('music')).toBe('Music')
    expect(shotOfItem('s1:speaker:S1')).toBe('s1')
    expect(shotOfItem('s1')).toBe('s1')
  })
})
