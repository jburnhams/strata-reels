import { describe, expect, it } from 'vitest'
import type { Chapter, Stems } from '../../src/api'
import { tapeScenes } from '../../src/mocks/tape'
import { loudTurns, trackLevels, tracksInSpan, turnSeconds } from '../../src/screens/TapeTracks'

const chapter = (index: number, title: string | null, named: string | null): Chapter => ({
  index,
  start: index * 10,
  end: index * 10 + 10,
  scenes: [index],
  confidence: null,
  reasons: [],
  name: named === null ? null : { title: named, summary: '', inferred: [], tags: [], mixed: false, model: null },
  title,
  capture_date: null,
  effective_capture_date: null,
})

const stem = (name: string, label: string) => ({ name, label, url: `/api/${name}`, level_db: null })

const stems = (over: Partial<Stems> = {}): Stems => ({
  has_audio: true,
  ready: true,
  model: 'bandit-v2-multi',
  duration: 100,
  sample_rate: 48000,
  stems: [],
  speakers_ready: true,
  speaker_stems_key: 'spk1',
  speakers_degraded: false,
  speaker_tracks: [stem('speaker:S1', 'S1'), stem('speaker:S2', 'S2')],
  identities: [],
  turns: [
    { start: 10, end: 20, speaker: 'S1' },
    { start: 50, end: 70, speaker: 'S2' },
  ],
  turns_stale: false,
  has_turns: true,
  separating: false,
  extracting_speakers: false,
  ...over,
})

describe('track levels', () => {
  it('names chapters by the person’s title, the namer’s, or neither, and takes no chapters as one level', () => {
    const levels = trackLevels(
      tapeScenes.scenes,
      [chapter(0, null, 'Christmas morning'), chapter(1, 'My title', 'Namer'), chapter(2, null, null)],
      100,
    )
    expect(levels.find(l => l.key === 'chapter:0')?.label).toBe('Chapter 1: Christmas morning')
    expect(levels.find(l => l.key === 'chapter:1')?.label).toBe('Chapter 2: My title')
    expect(levels.find(l => l.key === 'chapter:2')?.label).toBe('Chapter 3')
    expect(trackLevels(tapeScenes.scenes, null, 100).some(l => l.group === 'Chapters')).toBe(false)
    expect(trackLevels(tapeScenes.scenes, null, 100)[0]).toEqual({
      key: 'video',
      group: 'Video',
      label: 'Whole video',
      start: 0,
      end: 100,
    })
    expect(trackLevels(tapeScenes.scenes, null, 100).some(l => l.group === 'Cuts')).toBe(true)
  })
})

describe('the voices in a span', () => {
  it('adds the overlap of each turn with the span, ignoring other voices', () => {
    expect(turnSeconds(stems().turns, 'S1', 0, 15)).toBe(5)
    expect(turnSeconds(stems().turns, 'S1', 0, 5)).toBe(0)
    expect(turnSeconds([], 'S1', 0, 5)).toBe(0)
  })

  it('takes every voice for the whole video when there are no turns, and none for a part', () => {
    const whole = tracksInSpan(stems({ turns: [] }), 0, 100)
    expect(whole.whole).toBe(true)
    expect(whole.voices.map(v => v.seconds)).toEqual([100, 100])
    const part = tracksInSpan(stems({ turns: [] }), 0, 10)
    expect(part.whole).toBe(false)
    expect(part.voices).toEqual([])
    // A result with no duration cannot be "whole" unless the span runs to infinity.
    const noDuration = tracksInSpan(stems({ turns: [], duration: null }), 0, 10)
    expect(noDuration.voices).toEqual([])
    const endless = tracksInSpan(stems({ turns: [], duration: null }), 0, Number.POSITIVE_INFINITY)
    expect(endless.whole).toBe(true)
    expect(endless.voices).toEqual([]) // no duration and no turns: no seconds to show
  })

  it('keeps the confirmed person with the voice and sorts by the time spoken', () => {
    const d = stems({ identities: [{ speaker: 'S2', identity_id: 7, name: 'Mum' }] })
    const first = tracksInSpan(d, 0, 100)
    expect(first.voices.map(v => v.speaker)).toEqual(['S2', 'S1']) // 20 s against 10 s
    expect(first.voices[0].person?.name).toBe('Mum')
    expect(first.voices[1].person).toBeNull()
    expect(first.stems).toEqual(d.stems)
  })
})

// A track of 100 one-second slices: loud (amplitude 1) except for a quiet stretch at 50 to 60 seconds (amplitude 0.05).
const quietAndLoud = () => {
  const amp = Array.from({ length: 100 }, (_, i) => (i >= 50 && i < 60 ? 0.05 : 1))
  return { seconds: 100, min: amp.map(a => -a), max: amp }
}

describe('loud turns', () => {
  it('keeps the turns that reach a fifth of the loudest moment, and drops the quiet bleed', () => {
    const turns = [
      { start: 10, end: 20, speaker: 'S1' }, // loud
      { start: 52, end: 58, speaker: 'S1' }, // quiet all through
      { start: 45, end: 55, speaker: 'S1' }, // quiet, but reaches the loud slices at 45 to 49
    ]
    expect(loudTurns(turns, quietAndLoud())).toEqual([turns[0], turns[2]])
  })

  it('takes the amplitude from the lowest sample as well as the highest', () => {
    const peaks = { seconds: 4, min: [-1, 0, 0, 0], max: [0, 0, 0, 0] }
    expect(
      loudTurns(
        [
          { start: 0, end: 1 },
          { start: 2, end: 3 },
        ],
        peaks,
      ),
    ).toEqual([{ start: 0, end: 1 }])
  })

  it('has no loud turns in a silent track, and a turn past the end still counts its last slice', () => {
    expect(loudTurns([{ start: 1, end: 2 }], { seconds: 4, min: [0, 0, 0, 0], max: [0, 0, 0, 0] })).toEqual([])
    expect(loudTurns([{ start: 99, end: 140 }], quietAndLoud())).toHaveLength(1)
  })

  it('takes the slice at the middle of a turn shorter than a slice', () => {
    const peaks = { seconds: 4, min: [-1, 0, 0, 0], max: [1, 0, 0, 0] }
    expect(loudTurns([{ start: 0.2, end: 0.4 }], peaks)).toHaveLength(1)
    expect(loudTurns([{ start: 2.2, end: 2.4 }], peaks)).toHaveLength(0)
  })

  it('has no loud turns without peaks to read', () => {
    expect(loudTurns([{ start: 1, end: 2 }], { seconds: 4, min: [], max: [] })).toEqual([])
    expect(loudTurns([{ start: 1, end: 2 }], { seconds: 0, min: [1], max: [1] })).toEqual([])
  })

  it('takes a share of its own', () => {
    expect(loudTurns([{ start: 52, end: 58 }], quietAndLoud(), 0.01)).toHaveLength(1)
  })
})
