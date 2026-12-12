// The timeline document as the editor reads it (src/app/timeline_doc.py): the API sends it as plain JSON (`doc`), times as
// exact `mediatime` text ("12", "1001/30"), so these helpers read it into the shapes the screen uses and turn a drag on the
// Timeline into the edit the server takes. Times are rounded to the millisecond going out: a drag is not frame-exact, and
// the server keeps whatever it is given exactly.
import { format, type TimelineChange, type TimelineGroup, type TimelineItem, type TimelineLane } from 'strata-react'

/** One stem a shot plays in place of its mix. */
export type DocStem = { stem: string; gain_db: number; mute: boolean; normalize?: boolean }
export type ShotDomain = 'video' | 'audio'
export type DocShot = {
  id: string
  source_id: number
  start: string
  end: string
  at: string
  gain_db: number
  stems: DocStem[]
  lane?: number
  domain?: ShotDomain
  mute?: boolean
  video_mute?: boolean
  normalize?: boolean
  speed?: number
}
export type DocGroup = { id: string; name: string; how: string; members: string[] }
export type DocSubtract = { reference_shot_id: string; amount: number }
export type Doc = { shots: DocShot[]; groups: DocGroup[]; subtract_audio?: DocSubtract }

export const TARGET_LUFS = -16
export const MAX_NORM_GAIN_DB = 24
export const shotLane = (s: DocShot): number => s.lane ?? 0
export const shotDomain = (s: DocShot): ShotDomain => (s.domain === 'audio' ? 'audio' : 'video')
export const mainAudioEnabled = (s: DocShot): boolean => (s.mute !== undefined ? !s.mute : s.stems.length === 0)
export const videoEnabled = (s: DocShot): boolean => !s.video_mute
export const stemEnabled = (s: DocShot, stem: string): boolean => s.stems.some(t => t.stem === stem && !t.mute)
export const shotNormalize = (s: DocShot): boolean => (s.normalize !== undefined ? s.normalize : shotDomain(s) === 'video')
export const stemNormalize = (st: DocStem | undefined): boolean => Boolean(st?.normalize)

/** Estimate post-subtraction perceived loudness (LUFS) of `clean + (1 - amount) * bleed`. */
export function postSubtractLufs(origLufs: number | undefined, cleanLufs: number | undefined, amount: number): number | undefined {
  const a = Math.max(0, Math.min(1, amount))
  if (a <= 0 || cleanLufs === undefined || !Number.isFinite(cleanLufs)) return origLufs
  if (origLufs === undefined || !Number.isFinite(origLufs) || a >= 1) return cleanLufs
  const pOrig = 10 ** (origLufs / 10)
  const pClean = 10 ** (cleanLufs / 10)
  const pPost = pClean + (1 - a) ** 2 * Math.max(0, pOrig - pClean)
  return Math.round(10 * Math.log10(Math.max(1e-10, pPost)) * 100) / 100
}

/** Gain offset in dB that brings `measuredLufs` to `targetLufs`, clamped to `±MAX_NORM_GAIN_DB`. */
export const normGainDb = (measuredLufs: number | undefined, targetLufs = TARGET_LUFS): number => {
  if (measuredLufs === undefined || !Number.isFinite(measuredLufs)) return 0
  return Math.max(-MAX_NORM_GAIN_DB, Math.min(MAX_NORM_GAIN_DB, targetLufs - measuredLufs))
}

/** Toggle one stem on `shot` without changing other stems' gains/states. */
export function toggleStemOnShot(shot: DocShot, stem: string): DocStem[] {
  const existing = shot.stems.find(t => t.stem === stem)
  if (!existing) return [...shot.stems, { stem, gain_db: 0, mute: false }]
  return shot.stems.map(t => (t.stem === stem ? { ...t, mute: !t.mute } : t))
}

/** Update gain/mute/normalize of one stem on `shot` (keeping it muted if it was not yet enabled). */
export function updateStemOnShot(shot: DocShot, stem: string, patch: Partial<Omit<DocStem, 'stem'>>): DocStem[] {
  const existing = shot.stems.find(t => t.stem === stem)
  if (!existing) return [...shot.stems, { stem, gain_db: 0, mute: true, ...patch }]
  return shot.stems.map(t => (t.stem === stem ? { ...t, ...patch } : t))
}

/** One active audio source (main track or stem) to play in sync at timeline time. */
export type ActiveAudioTrack = {
  id: string
  shotId: string
  sourceId: number
  label: string
  kind: 'main' | 'stem'
  stem?: string
  at: number
  srcStart: number
  length: number
  gainDb: number
  normalize: boolean
  speed?: number
  splitSig?: string
}

/** Every enabled audio track and stem across all video & audio shots on the timeline. */
export function activeAudioTracksOf(doc: Doc, nameOf: (sourceId: number) => string): ActiveAudioTrack[] {
  const out: ActiveAudioTrack[] = []
  const sub = doc.subtract_audio ?? null
  const refShot = sub ? doc.shots.find(x => x.id === sub.reference_shot_id) : undefined
  const refAt = refShot ? seconds(refShot.at) : 0
  const refEnd = refShot ? refAt + lengthOf(refShot) : 0
  for (const s of doc.shots) {
    const at = seconds(s.at)
    const srcStart = seconds(s.start)
    const length = lengthOf(s)
    const overlapsRef = Boolean(refShot && s.id !== refShot.id && Math.min(at + length, refEnd) - Math.max(at, refAt) >= 0.1)
    const splitSig = overlapsRef && refShot ? `${refShot.id}:${at}:${srcStart}:${length}:${s.speed ?? 1}:${refAt}:${refEnd}` : undefined
    if (mainAudioEnabled(s)) {
      out.push({
        id: `${s.id}:main`,
        shotId: s.id,
        sourceId: s.source_id,
        label: nameOf(s.source_id),
        kind: 'main',
        at,
        srcStart: splitSig ? 0 : srcStart,
        length,
        gainDb: s.gain_db,
        normalize: shotNormalize(s),
        ...(splitSig ? { splitSig } : s.speed && s.speed !== 1 ? { speed: s.speed } : {}),
      })
    }
    for (const st of s.stems) {
      if (!st.mute) {
        out.push({
          id: `${s.id}:${st.stem}`,
          shotId: s.id,
          sourceId: s.source_id,
          label: `${nameOf(s.source_id)} · ${stemLabel(st.stem)}`,
          kind: 'stem',
          stem: st.stem,
          at,
          srcStart: splitSig ? 0 : srcStart,
          length,
          gainDb: st.gain_db,
          normalize: stemNormalize(st),
          ...(splitSig ? { splitSig } : s.speed && s.speed !== 1 ? { speed: s.speed } : {}),
        })
      }
    }
  }
  return out
}

/** Pick the active video shot at timeline time `t` (honouring `preferredLane` if set and covering `t`, else lowest enabled lane). */
export function visibleVideoAt(doc: Doc, t: number, preferredLane: number | null = null): DocShot | null {
  const covering = doc.shots.filter(s => {
    if (shotDomain(s) !== 'video' || !videoEnabled(s)) return false
    const a = seconds(s.at)
    return t >= a && t < a + lengthOf(s)
  })
  if (covering.length === 0) return null
  if (preferredLane !== null) {
    const picked = covering.find(s => shotLane(s) === preferredLane)
    if (picked) return picked
  }
  return covering.sort((a, b) => shotLane(a) - shotLane(b))[0] as DocShot
}
export const shotLaneId = (s: DocShot): string => {
  const lane = shotLane(s)
  if (shotDomain(s) === 'audio') return `audio:${String(lane)}`
  return lane === 0 ? 'video' : `video:${String(lane)}`
}

export function parseShotLane(id: string): { domain: ShotDomain; lane: number } | null {
  if (id === 'video') return { domain: 'video', lane: 0 }
  if (id.startsWith('video:')) {
    const n = Number(id.slice(6))
    return Number.isInteger(n) && n >= 0 ? { domain: 'video', lane: n } : null
  }
  if (id.startsWith('audio:')) {
    const n = Number(id.slice(6))
    return Number.isInteger(n) && n >= 0 ? { domain: 'audio', lane: n } : null
  }
  return null
}

/** Seconds from `mediatime` text: a whole or decimal number, or a fraction ("1001/30"). */
export function seconds(text: string): number {
  const [n, d] = text.split('/')
  return d === undefined ? Number(n) : Number(n) / Number(d)
}

/** Text the server reads back as the same time, to the millisecond. */
export const text = (s: number): string => String(Math.round(s * 1000) / 1000)

/** The document out of the API's untyped `doc`, shots in timeline order. */
export function readDoc(doc: Record<string, unknown>): Doc {
  const shots = ((doc.shots as DocShot[] | undefined) ?? []).slice().sort((a, b) => seconds(a.at) - seconds(b.at))
  const subtract_audio = doc.subtract_audio as DocSubtract | undefined
  return { shots, groups: (doc.groups as DocGroup[] | undefined) ?? [], ...(subtract_audio ? { subtract_audio } : {}) }
}

export const lengthOf = (s: DocShot): number => seconds(s.end) - seconds(s.start)

/** A stem's name in words ("speech" is Speech, "speaker:S1" is Voice S1). */
export const stemLabel = (stem: string): string =>
  stem.startsWith('speaker:') ? `Voice ${stem.slice(8)}` : stem.charAt(0).toUpperCase() + stem.slice(1)

/** An item of a stem's sub-lane is named `<shot>:<stem>`; this is the shot it belongs to (a shot's own id has no colon). */
export const shotOfItem = (id: string): string => (id.includes(':') ? id.slice(0, id.indexOf(':')) : id)

/** The lanes: video lanes (just `Video` when only lane 0 is used, else `Video 1`, `Video 2`, ...), then audio-source lanes
 *  (`Audio` / `Audio 1`, ...), then one sub-lane for each stem any shot plays instead of its mix, in order of first use. */
export function lanesOf(doc: Doc): TimelineLane[] {
  const videoNums = [...new Set(doc.shots.filter(s => shotDomain(s) === 'video').map(shotLane))].sort((a, b) => a - b)
  const videoLanes: TimelineLane[] =
    videoNums.length <= 1 && (videoNums[0] ?? 0) === 0
      ? [{ id: 'video', label: 'Video' }]
      : videoNums.map(n => ({ id: n === 0 ? 'video' : `video:${String(n)}`, label: `Video ${String(n + 1)}` }))
  const audioNums = [...new Set(doc.shots.filter(s => shotDomain(s) === 'audio').map(shotLane))].sort((a, b) => a - b)
  const audioLanes: TimelineLane[] = audioNums.map(n => ({
    id: `audio:${String(n)}`,
    label: audioNums.length === 1 && n === 0 ? 'Audio' : `Audio ${String(n + 1)}`,
  }))
  const stems = [...new Set(doc.shots.flatMap(s => s.stems.map(t => t.stem)))]
  return [...videoLanes, ...audioLanes, ...stems.map(t => ({ id: `stem:${t}`, label: stemLabel(t) }))]
}

/** The shots as the Timeline's items: each on its domain's lane named by its source and where on it, then under it the
 *  stems it plays (same time and length, a muted one says so). */
export function itemsOf(doc: Doc, nameOf: (sourceId: number) => string): TimelineItem[] {
  const groupOf = new Map<string, string>()
  for (const g of doc.groups) for (const m of g.members) groupOf.set(m, g.id)
  return doc.shots.flatMap(s => [
    {
      id: s.id,
      lane: shotLaneId(s),
      start: seconds(s.at),
      length: lengthOf(s),
      label: `${nameOf(s.source_id)} from ${format.runningTime(seconds(s.start))}`,
      kind: shotDomain(s),
      group: groupOf.get(s.id),
    },
    ...s.stems.map(t => ({
      id: `${s.id}:${t.stem}`,
      lane: `stem:${t.stem}`,
      start: seconds(s.at),
      length: lengthOf(s),
      label: `${stemLabel(t.stem)}${t.mute ? ' (muted)' : `, ${t.gain_db} dB`}`,
      kind: 'audio',
    })),
  ])
}

export const groupsOf = (doc: Doc): TimelineGroup[] => doc.groups.map(g => ({ id: g.id, label: g.name }))

/** What a move or trim of one shot on the Timeline asks of the server (src/app/server/app.py TimelineEditIn). */
export type ShotEdit =
  | { op: 'move'; shots: string[]; at: string; lane?: number }
  | { op: 'trim'; shots: string[]; start?: string; end?: string }

/** Refuse dragging a shot onto a lane of the other domain (or a filter/stem lane). */
export function validateShotChange(shot: DocShot, next: TimelineChange): string | null {
  const parsed = parseShotLane(next.lane)
  const dom = shotDomain(shot)
  if (!parsed || parsed.domain !== dom) {
    return dom === 'audio' ? 'An audio track stays on an audio lane.' : 'A shot stays on the video lane.'
  }
  return null
}

const gcd = (a: number, b: number): number => (b === 0 ? Math.abs(a) : gcd(b, a % b))
const parseFrac = (t: string): [number, number] => {
  const parts = t.split('/')
  if (parts.length === 2) return [Number(parts[0]), Number(parts[1])]
  const raw = parts[0] as string
  const dot = raw.indexOf('.')
  if (dot < 0) return [Number(raw), 1]
  const scale = 10 ** (raw.length - dot - 1)
  return [Math.round(Number(raw) * scale), scale]
}
const addFrac = (a: [number, number], b: [number, number]): [number, number] => {
  const n = a[0] * b[1] + b[0] * a[1]
  const d = a[1] * b[1]
  const g = gcd(n, d)
  return [n / g, d / g]
}
const shotEndText = (s: DocShot): string => {
  const [en, ed] = parseFrac(s.end)
  const [sn, sd] = parseFrac(s.start)
  const [rn, rd] = addFrac(parseFrac(s.at), addFrac([en, ed], [-sn, sd]))
  return rd === 1 ? String(rn) : `${rn}/${rd}`
}

/** A move keeps the length; a trim of the right edge keeps the start; a trim of the left edge keeps the end on the timeline
 *  (the server moves `at` with it). The Timeline reports only changes, so there is no "nothing changed" answer. */
export function editOfChange(shot: DocShot, next: TimelineChange, otherShots?: readonly DocShot[]): ShotEdit {
  const at = seconds(shot.at)
  const length = lengthOf(shot)
  const EPS = 0.0005
  if (Math.abs(next.length - length) < EPS) {
    const parsed = parseShotLane(next.lane)
    const lane = parsed && parsed.lane !== shotLane(shot) ? parsed.lane : undefined
    let atText = text(next.start)
    if (otherShots) {
      const snappedStart = otherShots.find(s => s.id !== shot.id && Math.abs(next.start - seconds(s.at)) < 1e-4)
      if (snappedStart) {
        atText = snappedStart.at
      } else {
        const snappedEnd = otherShots.find(s => s.id !== shot.id && Math.abs(next.start - (seconds(s.at) + lengthOf(s))) < 1e-4)
        if (snappedEnd) atText = shotEndText(snappedEnd)
      }
    }
    return lane === undefined ? { op: 'move', shots: [shot.id], at: atText } : { op: 'move', shots: [shot.id], at: atText, lane }
  }
  if (Math.abs(next.start - at) < EPS) return { op: 'trim', shots: [shot.id], end: text(seconds(shot.start) + next.length) }
  return { op: 'trim', shots: [shot.id], start: text(seconds(shot.start) + (next.start - at)) }
}

/** Where a group's first shot is, which is what moving a group names (0 for a group that has none). */
export function groupStart(doc: Doc, groupId: string): number {
  const members = new Set(doc.groups.find(g => g.id === groupId)?.members)
  const starts = doc.shots.filter(s => members.has(s.id)).map(s => seconds(s.at))
  return starts.length ? Math.min(...starts) : 0
}

/** Map a gap-skipped concatenated EditListPlayer time back to timeline position (including gaps). */
export function timelineTimeOf(shots: readonly DocShot[], concatenatedTime: number): number {
  let acc = 0
  const t = Math.max(0, concatenatedTime)
  for (let i = 0; i < shots.length; i++) {
    const s = shots[i]!
    const len = Math.max(0, lengthOf(s))
    if (t < acc + len || i === shots.length - 1) {
      return seconds(s.at) + Math.min(t - acc, len)
    }
    acc += len
  }
  return t
}
