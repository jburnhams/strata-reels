// Who speaks when on christmas-1996.mkv (the mock tape, 5), as `GET /api/sources/5/speakers` answers it: three
// models' answers about the first half minute (Grandma Rose, Tom and Dad at the tree), named blind A, B and C, which
// disagree the way they do on a real tape: B hears two voices as one, C splits Tom's turn and adds a voice in the hiss.
import type { Answer, Speakers } from '../api'
import { tapeId } from './tape'

type Raw = [start: number, end: number, speaker: string][]

const turnsOf = (prefix: string, raw: Raw) => raw.map(([start, end, speaker], i) => ({ id: `${prefix}${i}`, start, end, speaker }))

const A: Raw = [
  [0.4, 6.2, 'S1'],
  [5.8, 12.0, 'S2'],
  [12.6, 19.8, 'S1'],
  [21.0, 29.4, 'S3'],
]
const B: Raw = [
  [0.4, 12.0, 'SPEAKER_00'],
  [12.6, 19.8, 'SPEAKER_00'],
  [21.0, 29.4, 'SPEAKER_01'],
]
const C: Raw = [
  [0.4, 6.2, 'speaker_0'],
  [5.8, 9.0, 'speaker_1'],
  [9.0, 12.0, 'speaker_2'],
  [12.6, 19.8, 'speaker_0'],
  [21.0, 29.4, 'speaker_3'],
  [30.2, 31.0, 'speaker_4'],
]
/** The person's marks once saved: A's turns named, and the last second marked as nobody could make it out. */
const MARKED: Raw = [
  [0.4, 6.2, 'Grandma Rose'],
  [5.8, 12.0, 'Tom'],
  [12.6, 19.8, 'Grandma Rose'],
  [21.0, 29.4, 'Dad'],
  [30.2, 31.0, '?'],
]

const answer = (id: string, model: string, result: number, raw: Raw, score: [number, number, number] | null): Answer => {
  const voices = [...new Set(raw.map(t => t[2]))]
  return {
    id,
    model,
    voices: voices.length,
    turns: turnsOf(`${id}-`, raw),
    tracks: voices.map(v => ({ speaker: v, url: `/api/sources/${tapeId}/speakers/${result}/tracks/${v}` })),
    der: score && score[0] + score[1] + score[2],
    miss: score?.[0] ?? null,
    false_alarm: score?.[1] ?? null,
    confusion: score?.[2] ?? null,
  }
}

const answers = (scored: boolean): Answer[] => [
  answer('A', 'pyannote-community-1', 11, A, scored ? [0, 0, 0] : null),
  answer('B', 'diarizen-large-v2', 12, B, scored ? [0, 0, 0.262] : null),
  answer('C', 'nemotron-3-diarization', 13, C, scored ? [0, 0, 0.124] : null),
]

/** Before the person has saved anything: a draft from the pipeline's answer, nothing scored, the other two asked. */
export const tapeSpeakersDraft: Speakers = {
  marks: turnsOf('m', A),
  saved: false,
  drafted_from: 'A',
  checked: null,
  answers: answers(false),
  comparing: 0,
  missing: 0,
  duration: 10_812.4,
  waiting: null,
}

/** Only the pipeline's own answer: the other models not asked yet. */
export const tapeSpeakersOne: Speakers = { ...tapeSpeakersDraft, answers: answers(false).slice(0, 1), missing: 2 }

/** The person's marks saved and checked over the first 32 seconds, each answer scored against them. */
export const tapeSpeakersMarked: Speakers = {
  ...tapeSpeakersDraft,
  marks: turnsOf('m', MARKED),
  saved: true,
  checked: [0, 32],
  answers: answers(true),
}

/** Nothing yet: the tape's step has not run. */
export const speakersWaiting = (): Speakers => ({
  ...tapeSpeakersDraft,
  marks: [],
  drafted_from: null,
  answers: [],
  missing: 3,
  waiting: 'strata-models has not answered yet',
})

/** As the server shows it: the models' names only when asked. */
export const shown = (s: Speakers, reveal: boolean): Speakers =>
  reveal ? s : { ...s, answers: s.answers.map(a => ({ ...a, model: null })) }

/** The label track the server writes for `MARKED` over the checked stretch. */
export const markedLabels = MARKED.map(([a, b, who]) => `${a.toFixed(3)}\t${b.toFixed(3)}\t${who}\n`).join('')
