import { describe, expect, it } from 'vitest'
import {
  editOfChange,
  groupStart,
  itemsOf,
  lanesOf,
  parseShotLane,
  readDoc,
  seconds,
  shotDomain,
  shotLane,
  shotLaneId,
  shotOfItem,
  stemLabel,
  text,
  validateShotChange,
} from '../../src/screens/timelineDoc'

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

  it('supports multi-lane video and audio shots, lane parsing, and domain validation', () => {
    const audioShot = { ...shot, id: 'a1', lane: 0, domain: 'audio' as const }
    const v2 = { ...shot, id: 's2', lane: 1 }
    const a2 = { ...shot, id: 'a2', lane: 1, domain: 'audio' as const }
    expect([shotLane(shot), shotDomain(shot), shotLaneId(shot)]).toEqual([0, 'video', 'video'])
    expect([shotLane(v2), shotDomain(v2), shotLaneId(v2)]).toEqual([1, 'video', 'video:1'])
    expect([shotLane(audioShot), shotDomain(audioShot), shotLaneId(audioShot)]).toEqual([0, 'audio', 'audio:0'])
    expect(parseShotLane('video')).toEqual({ domain: 'video', lane: 0 })
    expect(parseShotLane('video:2')).toEqual({ domain: 'video', lane: 2 })
    expect(parseShotLane('video:-1')).toBeNull()
    expect(parseShotLane('audio:1')).toEqual({ domain: 'audio', lane: 1 })
    expect(parseShotLane('audio:bad')).toBeNull()
    expect(parseShotLane('fx-p:0')).toBeNull()

    const singleAudioDoc = readDoc({ shots: [shot, audioShot], groups: [] })
    expect(lanesOf(singleAudioDoc)).toEqual([
      { id: 'video', label: 'Video' },
      { id: 'audio:0', label: 'Audio' },
    ])
    const multiDoc = readDoc({ shots: [shot, v2, audioShot, a2], groups: [] })
    expect(lanesOf(multiDoc)).toEqual([
      { id: 'video', label: 'Video 1' },
      { id: 'video:1', label: 'Video 2' },
      { id: 'audio:0', label: 'Audio 1' },
      { id: 'audio:1', label: 'Audio 2' },
    ])

    expect(validateShotChange(shot, { start: 2, length: 4, lane: 'video:1' })).toBeNull()
    expect(validateShotChange(shot, { start: 2, length: 4, lane: 'audio:0' })).toMatch(/video lane/)
    expect(validateShotChange(audioShot, { start: 2, length: 4, lane: 'audio:1' })).toBeNull()
    expect(validateShotChange(audioShot, { start: 2, length: 4, lane: 'video' })).toMatch(/audio lane/)
    expect(editOfChange(shot, { start: 3, length: 4, lane: 'video:1' })).toEqual({ op: 'move', shots: ['s1'], at: '3', lane: 1 })
  })
})
