import { describe, expect, it } from 'vitest'
import {
  activeAudioTracksOf,
  editOfChange,
  groupStart,
  itemsOf,
  lanesOf,
  mainAudioEnabled,
  normGainDb,
  parseShotLane,
  postSubtractLufs,
  readDoc,
  seconds,
  shotDomain,
  shotLane,
  shotLaneId,
  shotNormalize,
  shotOfItem,
  stemEnabled,
  stemLabel,
  stemNormalize,
  text,
  timelineTimeOf,
  toggleStemOnShot,
  updateStemOnShot,
  validateShotChange,
  videoEnabled,
  visibleVideoAt,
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
    // Snapping to another shot's fractional start or end preserves exact mediatime text without rounding overlap
    const fracShot = { ...shot, id: 'sf', at: '1/3', start: '0', end: '911267/25000' }
    const decShot = { ...shot, id: 'sd', at: '1.25', start: '0', end: '2.75' }
    expect(editOfChange(v2, { start: 1 / 3, length: 4, lane: 'video:1' }, [v2, fracShot])).toEqual({
      op: 'move',
      shots: ['s2'],
      at: '1/3',
    })
    expect(editOfChange(v2, { start: 1 / 3 + 911267 / 25000, length: 4, lane: 'video:1' }, [v2, fracShot])).toEqual({
      op: 'move',
      shots: ['s2'],
      at: '2758801/75000',
    })
    expect(editOfChange(v2, { start: 4, length: 4, lane: 'video:1' }, [v2, decShot])).toEqual({
      op: 'move',
      shots: ['s2'],
      at: '4',
    })
  })

  it('tracks video/audio/stem enable flags, toggles stems, collects active audio tracks, and picks visible video', () => {
    const withStems = {
      ...shot,
      stems: [
        { stem: 'speech', gain_db: -3, mute: false },
        { stem: 'music', gain_db: 0, mute: true },
      ],
    }
    expect(mainAudioEnabled(shot)).toBe(true)
    expect(mainAudioEnabled(withStems)).toBe(false)
    expect(mainAudioEnabled({ ...withStems, mute: false })).toBe(true)
    expect(mainAudioEnabled({ ...shot, mute: true })).toBe(false)
    expect(videoEnabled(shot)).toBe(true)
    expect(videoEnabled({ ...shot, video_mute: true })).toBe(false)
    expect(stemEnabled(withStems, 'speech')).toBe(true)
    expect(stemEnabled(withStems, 'music')).toBe(false)
    expect(stemEnabled(withStems, 'sfx')).toBe(false)

    // Toggle adds an absent stem enabled, and flips an existing stem's mute flag without touching others
    expect(toggleStemOnShot(withStems, 'sfx')).toEqual([...withStems.stems, { stem: 'sfx', gain_db: 0, mute: false }])
    expect(toggleStemOnShot(withStems, 'speech')).toEqual([
      { stem: 'speech', gain_db: -3, mute: true },
      { stem: 'music', gain_db: 0, mute: true },
    ])

    const v0 = { ...shot, id: 'v0', source_id: 1, lane: 0, at: '0', start: '0', end: '10', mute: false, stems: withStems.stems }
    const v1 = { ...shot, id: 'v1', source_id: 2, lane: 1, at: '0', start: '0', end: '10', mute: true, stems: [] }
    const a0 = { ...shot, id: 'a0', source_id: 3, lane: 0, domain: 'audio' as const, at: '0', start: '0', end: '10', mute: false }
    const doc = readDoc({ shots: [v1, v0, a0], groups: [] })
    const names = (id: number) => `S${id}`

    expect(activeAudioTracksOf(doc, names).map(t => [t.id, t.kind, t.label])).toEqual(
      [
        ['v1:main', 'main', 'S2'],
        ['v0:main', 'main', 'S1'],
        ['v0:speech', 'stem', 'S1 · Speech'],
        ['a0:main', 'main', 'S3'],
      ].filter(([id]) => id !== 'v1:main'),
    )

    // Visible video picks lowest enabled lane by default, honours preferredLane when covering, and skips muted/audio shots
    expect(visibleVideoAt(doc, 2)?.id).toBe('v0')
    expect(visibleVideoAt(doc, 2, 1)?.id).toBe('v1')
    expect(visibleVideoAt(doc, 2, 99)?.id).toBe('v0')
    expect(visibleVideoAt(doc, 20)).toBeNull()
    const mutedDoc = readDoc({ shots: [{ ...v0, video_mute: true }, a0], groups: [] })
    expect(visibleVideoAt(mutedDoc, 2)).toBeNull()

    // Backing-track split marks overlapping non-reference main audio AND stems with splitSig (0-based srcStart)
    const lateShot = {
      ...shot,
      id: 'v_late',
      source_id: 4,
      lane: 0,
      at: '20',
      start: '5',
      end: '10',
      mute: false,
      speed: 0.998,
      stems: [{ stem: 'speech', gain_db: 0, mute: false }],
    }
    const subDoc = readDoc({
      shots: [{ ...v0, start: '3', end: '13', mute: false, stems: [{ stem: 'speech', gain_db: 0, mute: false }] }, a0, lateShot],
      groups: [],
      subtract_audio: { reference_shot_id: 'a0', amount: 0.75 },
    })
    expect(subDoc.subtract_audio).toEqual({ reference_shot_id: 'a0', amount: 0.75 })
    const subTracks = activeAudioTracksOf(subDoc, names)
    expect(subTracks.find(t => t.id === 'v0:main')).toMatchObject({ srcStart: 0, splitSig: expect.any(String) })
    expect(subTracks.find(t => t.id === 'v0:speech')).toMatchObject({ srcStart: 0, splitSig: expect.any(String) })
    expect(subTracks.find(t => t.shotId === 'a0')?.splitSig).toBeUndefined()
    expect(subTracks.find(t => t.id === 'v_late:main')).toMatchObject({ srcStart: 5, speed: 0.998 })
    expect(subTracks.find(t => t.id === 'v_late:speech')).toMatchObject({ srcStart: 5, speed: 0.998 })
    expect(subTracks.find(t => t.id === 'v_late:main')?.splitSig).toBeUndefined()

    // Normalization defaults (video=true, audio=false, stem=false), normGainDb clamping, and updateStemOnShot
    expect(shotNormalize(v0)).toBe(true)
    expect(shotNormalize({ ...v0, normalize: false })).toBe(false)
    expect(shotNormalize(a0)).toBe(false)
    expect(shotNormalize({ ...a0, normalize: true })).toBe(true)
    expect(stemNormalize(undefined)).toBe(false)
    expect(stemNormalize({ stem: 'speech', gain_db: 0, mute: false, normalize: true })).toBe(true)
    expect(normGainDb(undefined)).toBe(0)
    expect(normGainDb(Number.NaN)).toBe(0)
    expect(normGainDb(-22)).toBe(6)
    expect(normGainDb(-60)).toBe(24)
    expect(normGainDb(20)).toBe(-24)
    expect(postSubtractLufs(-20, -26, 0)).toBe(-20)
    expect(postSubtractLufs(-20, -26, 1)).toBe(-26)
    expect(postSubtractLufs(-20, -26, 0.5)).toBeGreaterThan(-26)
    expect(postSubtractLufs(-20, -26, 0.5)).toBeLessThan(-20)
    expect(postSubtractLufs(-20, undefined, 0.5)).toBe(-20)
    expect(postSubtractLufs(undefined, -26, 0.5)).toBe(-26)
    const added = updateStemOnShot({ ...v0, stems: [{ stem: 'music', gain_db: -2, mute: false }] }, 'speech', {
      gain_db: 3,
      normalize: true,
    })
    expect(added).toEqual([
      { stem: 'music', gain_db: -2, mute: false },
      { stem: 'speech', gain_db: 3, mute: true, normalize: true },
    ])
    const updated = updateStemOnShot({ ...v0, stems: added }, 'speech', { gain_db: -4 })
    expect(updated).toEqual([
      { stem: 'music', gain_db: -2, mute: false },
      { stem: 'speech', gain_db: -4, mute: true, normalize: true },
    ])
  })

  it('maps gap-skipped EditListPlayer time back to timeline time including gaps', () => {
    const shots = readDoc({
      shots: [
        { id: 's1', source_id: 1, at: '10', start: '0', end: '5' },
        { id: 's2', source_id: 1, at: '60', start: '0', end: '10' },
      ],
    }).shots
    expect(timelineTimeOf([], 3)).toBe(3)
    expect(timelineTimeOf(shots, 0)).toBe(10)
    expect(timelineTimeOf(shots, 2.5)).toBe(12.5)
    expect(timelineTimeOf(shots, 7)).toBe(62)
    expect(timelineTimeOf(shots, 99)).toBe(70)
  })
})
