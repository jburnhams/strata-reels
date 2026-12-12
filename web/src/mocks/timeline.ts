// A stand-in for src/app/timelines.py: one timeline per project as a list of saved states, each edit saving a new one. Written
// to answer like the server for what the screens do (add, move, trim, group, ungroup, delete, go back, and a refusal when the
// edit names an older state), with plain numbers where the server keeps exact fractions.
import type { Step, TimelineRender, TimelineRenderIn, TimelineState } from '../api'
import { type FilterBody, filterEdit } from './filters'
import { tapeScenes } from './tape'

type Stem = { stem: string; gain_db: number; mute: boolean }
type Shot = {
  id: string
  source_id: number
  start: string
  end: string
  at: string
  gain_db: number
  stems: Stem[]
  lane?: number
  domain?: 'video' | 'audio'
  mute?: boolean
  video_mute?: boolean
}
type Group = { id: string; name: string; how: string; members: string[] }
type Doc = {
  version: 1
  seq: number
  shots: Shot[]
  groups: Group[]
  filters?: Record<string, unknown>[]
  subtract_audio?: { reference_shot_id: string; amount: number }
}
type State = { id: number; label: string; created: string; doc: Doc }
export type TimelineSteps = State[]
type Refusal = { detail: string; status: number }

const empty = (): Doc => ({ version: 1, seq: 0, shots: [], groups: [] })
const num = (t: string) => Number(t)
const end = (d: Doc) => Math.max(0, ...d.shots.map(s => num(s.at) + num(s.end) - num(s.start)))
const head = (steps?: TimelineSteps) => steps?.at(-1)
const stale = (): Refusal => ({ detail: 'The timeline has changed since you loaded it: reload it and make the edit again.', status: 409 })

export function stateOf(project: number, steps?: TimelineSteps): TimelineState {
  const h = head(steps)
  const doc = h?.doc ?? empty()
  return {
    project_id: project,
    revision: h?.id ?? null,
    label: h?.label ?? null,
    duration_seconds: end(doc),
    doc: doc as unknown as Record<string, unknown>,
  }
}

export function stepsOf(steps: TimelineSteps = []): Step[] {
  return steps
    .map((s, i) => ({
      id: s.id,
      base_id: steps[i - 1]?.id ?? null,
      author: 'you',
      label: s.label,
      duration: String(end(s.doc)),
      duration_seconds: end(s.doc),
      created: s.created,
    }))
    .reverse()
}

const save = (steps: TimelineSteps = [], doc: Doc, label: string): TimelineSteps => [
  ...steps,
  { id: (head(steps)?.id ?? 0) + 1, label, created: new Date(Date.UTC(2026, 11, 8, 12, steps.length)).toISOString(), doc },
]

type AddBody = {
  base: number | null
  source_id: number
  kind: 'chapter' | 'scene' | 'shot' | 'source'
  index?: number
  at?: string | null
  lane?: number | null
}

type PlayableMember = { id: number; name: string; kind: string; duration: number | null }

/** Adds a chapter or scene of the fixture tape as a group of its shots (as the server expands it), a shot or whole source alone. */
export function addTo(steps: TimelineSteps | undefined, b: AddBody, member?: PlayableMember): TimelineSteps | Refusal {
  if ((head(steps)?.id ?? null) !== b.base) return stale()
  const doc = structuredClone(head(steps)?.doc ?? empty())
  const idx = b.index ?? 0
  const scenes = tapeScenes.scenes
  const domain: 'video' | 'audio' = member?.kind === 'audio' ? 'audio' : 'video'
  const lane = b.lane ?? 0
  const found =
    b.kind === 'source'
      ? member?.duration
        ? [{ start: 0, end: member.duration }]
        : []
      : b.kind === 'shot'
        ? scenes.flatMap(s => s.cuts).filter(c => c.shot === idx)
        : b.kind === 'scene'
          ? scenes.filter(s => s.index === idx).flatMap(s => s.cuts)
          : (tapeScenes.chapters?.find(c => c.index === idx)?.scenes ?? []).flatMap(i =>
              scenes.filter(s => s.index === i).flatMap(s => s.cuts),
            )
  if (b.kind === 'source' && !(member?.duration && member.duration > 0)) {
    return { detail: `${member?.name ?? 'source'} has no playable duration`, status: 400 }
  }
  if (!found.length) return { detail: `This tape has no ${b.kind} ${idx}.`, status: 404 }
  const sameLane = doc.shots.filter(s => (s.domain ?? 'video') === domain && (s.lane ?? 0) === lane)
  let at = b.at ? num(b.at) : domain === 'video' ? end(doc) : Math.max(0, ...sameLane.map(s => num(s.at) + num(s.end) - num(s.start)))
  const ids: string[] = []
  for (const r of found) {
    doc.seq += 1
    const id = `s${doc.seq}`
    ids.push(id)
    const entry: Shot = { id, source_id: b.source_id, start: String(r.start), end: String(r.end), at: String(at), gain_db: 0, stems: [] }
    if (lane !== 0) entry.lane = lane
    if (domain !== 'video') entry.domain = domain
    doc.shots.push(entry)
    at += r.end - r.start
  }
  if (b.kind !== 'shot' && b.kind !== 'source') {
    doc.seq += 1
    doc.groups.push({ id: `g${doc.seq}`, name: `${b.kind === 'scene' ? 'Scene' : 'Chapter'} ${idx + 1}`, how: b.kind, members: ids })
  }
  return save(steps, doc, b.kind === 'source' ? `Added ${member?.name ?? 'source'}` : `Added ${b.kind} ${idx + 1}`)
}

export function addAllTo(
  steps: TimelineSteps | undefined,
  b: { base: number | null; stack?: boolean },
  members: PlayableMember[],
): TimelineSteps | Refusal {
  if ((head(steps)?.id ?? null) !== b.base) return stale()
  const playable = members.filter(m => (m.kind === 'video' || m.kind === 'audio') && (m.duration ?? 0) > 0)
  if (!playable.length) return { detail: 'there are no video or audio sources in this project to add', status: 400 }
  const doc = structuredClone(head(steps)?.doc ?? empty())
  const stack = b.stack ?? true
  const nextLane = (dom: 'video' | 'audio') => {
    const used = doc.shots.filter(s => (s.domain ?? 'video') === dom).map(s => s.lane ?? 0)
    return used.length ? Math.max(...used) + 1 : 0
  }
  const cursors = { video: nextLane('video'), audio: nextLane('audio') }
  for (const m of playable) {
    const dom: 'video' | 'audio' = m.kind === 'audio' ? 'audio' : 'video'
    const lane = stack ? cursors[dom]++ : 0
    const sameLane = doc.shots.filter(s => (s.domain ?? 'video') === dom && (s.lane ?? 0) === lane)
    const at = stack ? 0 : Math.max(0, ...sameLane.map(s => num(s.at) + num(s.end) - num(s.start)))
    doc.seq += 1
    const entry: Shot = {
      id: `s${doc.seq}`,
      source_id: m.id,
      start: '0',
      end: String(m.duration),
      at: String(at),
      gain_db: 0,
      stems: [],
    }
    if (lane !== 0) entry.lane = lane
    if (dom !== 'video') entry.domain = dom
    doc.shots.push(entry)
  }
  return save(steps, doc, `Added all ${playable.length} sources`)
}

type EditBody = FilterBody & {
  base: number | null
  op: string
  shots?: string[]
  group?: string | null
  name?: string
  at?: string | null
  lane?: number | null
  start?: string | null
  end?: string | null
  revision?: number | null
  gain_db?: number | null
  stems?: Stem[] | null
  mute?: boolean | null
  video_mute?: boolean | null
  normalize?: boolean | null
  reference_shot_id?: string | null
  amount?: number | null
}

function overlaps(d: Doc): boolean {
  const byLane = new Map<string, number[][]>()
  for (const s of d.shots) {
    const key = `${s.domain ?? 'video'}:${String(s.lane ?? 0)}`
    const list = byLane.get(key) ?? []
    list.push([num(s.at), num(s.at) + num(s.end) - num(s.start)])
    byLane.set(key, list)
  }
  for (const list of byLane.values()) {
    list.sort((a, b) => (a[0] ?? 0) - (b[0] ?? 0))
    if (list.some((p, i) => i > 0 && (p[0] ?? 0) < (list[i - 1]?.[1] ?? 0) - 1e-9)) return true
  }
  return false
}

/** One edit, as `timeline_doc` does it; an edit that would overlap shots is the server's 400. */
export function editTo(steps: TimelineSteps | undefined, b: EditBody): TimelineSteps | Refusal {
  if ((head(steps)?.id ?? null) !== b.base) return stale()
  const prior = head(steps)?.doc ?? empty()
  if (b.op === 'restore') {
    const old = steps?.find(s => s.id === b.revision)
    return old
      ? save(steps, structuredClone(old.doc), `Went back to: ${old.label}`)
      : { detail: `The timeline has no saved state ${String(b.revision)}.`, status: 404 }
  }
  const doc = structuredClone(prior)
  const shot = (id?: string) => doc.shots.find(s => s.id === id)
  let label = ''
  if (b.op === 'move') {
    const group = doc.groups.find(g => g.id === b.group)
    const moving = group ? doc.shots.filter(s => group.members.includes(s.id)) : [shot(b.shots?.[0])].flatMap(s => s ?? [])
    const by = num(b.at ?? '0') - Math.min(...moving.map(s => num(s.at)))
    for (const s of moving) {
      s.at = String(num(s.at) + by)
      if (b.lane !== undefined && b.lane !== null) {
        if (b.lane === 0) delete s.lane
        else s.lane = b.lane
      }
    }
    label = group ? 'Moved a group' : 'Moved a shot'
  } else if (b.op === 'trim') {
    const s = shot(b.shots?.[0])
    if (!s) return { detail: 'there is no such shot on the timeline', status: 404 }
    if (b.start != null) {
      s.at = String(num(s.at) + num(b.start) - num(s.start))
      s.start = b.start
    }
    if (b.end != null) s.end = b.end
    label = 'Trimmed a shot'
  } else if (b.op === 'delete') {
    const gone = new Set([...(b.shots ?? []), ...(doc.groups.find(g => g.id === b.group)?.members ?? [])])
    doc.shots = doc.shots.filter(s => !gone.has(s.id))
    doc.groups = doc.groups.map(g => ({ ...g, members: g.members.filter(m => !gone.has(m)) })).filter(g => g.members.length)
    // as the server does: a filter attached to a deleted shot goes with it, and no link is left pointing at it
    const attached = (f: Record<string, unknown>) => gone.has((f.attach as { shot: string } | null)?.shot ?? '')
    const dead = new Set((doc.filters ?? []).filter(attached).map(f => f.id))
    doc.filters = (doc.filters ?? [])
      .filter(f => !dead.has(f.id))
      .map(f => ({ ...f, link: ((f.link ?? []) as string[]).filter(l => !dead.has(l)) }))
    if (doc.subtract_audio && gone.has(doc.subtract_audio.reference_shot_id)) delete doc.subtract_audio
    label = 'Deleted from the timeline'
  } else if (b.op === 'subtract') {
    const amt = Math.round(Number(b.amount ?? 0) * 100) / 100
    if (!b.reference_shot_id) {
      delete doc.subtract_audio
      label = 'Cleared backing track subtraction'
    } else {
      if (!shot(b.reference_shot_id)) return { detail: 'there is no such shot on the timeline', status: 404 }
      doc.subtract_audio = { reference_shot_id: b.reference_shot_id, amount: amt }
      label = `Subtracted backing track (${Math.round(amt * 100)}%)`
    }
  } else if (b.op === 'group') {
    doc.seq += 1
    const members = b.shots ?? []
    doc.groups = doc.groups.map(g => ({ ...g, members: g.members.filter(m => !members.includes(m)) })).filter(g => g.members.length)
    doc.groups.push({ id: `g${doc.seq}`, name: b.name ?? 'Group', how: 'manual', members })
    label = `Grouped ${members.length} shots as ${b.name ?? 'Group'}`
  } else if (b.op === 'audio') {
    const ids = b.shots ?? []
    if (!ids.length) return { detail: "change at least one shot's sound: name it in `shots`", status: 400 }
    for (const sid of ids) {
      const s = shot(sid)
      if (!s) return { detail: 'there is no such shot on the timeline', status: 404 }
      if (b.gain_db != null) s.gain_db = b.gain_db
      if (b.stems != null) s.stems = b.stems
      if (b.mute != null) s.mute = b.mute
      if (b.normalize != null) (s as Record<string, unknown>).normalize = b.normalize
      if (b.video_mute != null) {
        if (b.video_mute) s.video_mute = true
        else delete s.video_mute
      }
    }
    label = b.video_mute != null ? "Changed a shot's track settings" : "Changed a shot's sound"
  } else if (b.op === 'ungroup') {
    doc.groups = doc.groups.filter(g => g.id !== b.group)
    label = 'Ungrouped'
  } else {
    const done = filterEdit(doc as never, b)
    if (!done) return { detail: `The mock does not do ${b.op}.`, status: 400 }
    if ('detail' in done) return done
    label = done.label
  }
  doc.shots.sort((a, c) => num(a.at) - num(c.at))
  if (overlaps(doc)) return { detail: 'shots would play at the same moment', status: 400 }
  return save(steps, doc, label)
}

/** A timeline with something on it, for stories: a lone shot, then scene 2 as a group, then scene 4. */
export function exampleTimeline(source: number): TimelineSteps {
  let steps: TimelineSteps | undefined
  for (const [kind, index] of [
    ['shot', 40],
    ['scene', 1],
    ['scene', 3],
  ] as const) {
    const made = addTo(steps, { base: head(steps)?.id ?? null, source_id: source, kind, index })
    if ('detail' in made) throw new Error(made.detail)
    steps = made
  }
  // The lone shot plays its speech and music instead of its mix, the music a little low.
  const made = editTo(steps, {
    base: head(steps)?.id ?? null,
    op: 'audio',
    shots: ['s1'],
    stems: [
      { stem: 'speech', gain_db: 0, mute: false },
      { stem: 'music', gain_db: -6, mute: false },
    ],
  })
  if ('detail' in made) throw new Error(made.detail)
  return made
}

/** A render of the timeline as the routes answer it (src/app/timeline_render.py): queued, running, done or failed. */
export function timelineRenderOf(
  id: number,
  project: number,
  revision: number,
  body: TimelineRenderIn,
  state: TimelineRender['state'],
): TimelineRender {
  const done = state === 'done'
  const skip = body.skip ?? (body.profile === 'preview' ? ['colour', 'look'] : [])
  return {
    id,
    project_id: project,
    revision_id: revision,
    profile: body.profile ?? 'preview',
    skip,
    start: body.start ?? null,
    end: body.end ?? null,
    job_id: 60 + id,
    state,
    error: state === 'failed' ? 'christmas-1996.mkv has changed since it was added: add it again' : null,
    created: '2026-12-09T09:00:00Z',
    finished: done ? '2026-12-09T09:00:20Z' : null,
    url: done ? `api/projects/${project}/timeline/renders/${id}/file` : null,
    sha256: done ? 'c3a1'.repeat(16) : null,
    bytes: done ? (body.profile === 'full' ? 182_400_000 : 4_100_000) : null,
    duration_seconds: done ? 12 : null,
    origin_seconds: done ? 0 : null,
    manifest: done ? { app: { skip }, file: { duration: '12' } } : null,
  }
}
