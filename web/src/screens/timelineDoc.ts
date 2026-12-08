// The timeline document as the editor reads it (src/app/timeline_doc.py): the API sends it as plain JSON (`doc`), times as
// exact `mediatime` text ("12", "1001/30"), so these helpers read it into the shapes the screen uses and turn a drag on the
// Timeline into the edit the server takes. Times are rounded to the millisecond going out: a drag is not frame-exact, and
// the server keeps whatever it is given exactly.
import { format, type TimelineChange, type TimelineGroup, type TimelineItem } from 'strata-react'

export type DocShot = { id: string; source_id: number; start: string; end: string; at: string; gain_db: number }
export type DocGroup = { id: string; name: string; how: string; members: string[] }
export type Doc = { shots: DocShot[]; groups: DocGroup[] }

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
  return { shots, groups: (doc.groups as DocGroup[] | undefined) ?? [] }
}

export const lengthOf = (s: DocShot): number => seconds(s.end) - seconds(s.start)

/** The shots as the Timeline's items (one video lane), each named by its tape and where on it. */
export function itemsOf(doc: Doc, nameOf: (sourceId: number) => string): TimelineItem[] {
  const groupOf = new Map<string, string>()
  for (const g of doc.groups) for (const m of g.members) groupOf.set(m, g.id)
  return doc.shots.map(s => ({
    id: s.id,
    lane: 'video',
    start: seconds(s.at),
    length: lengthOf(s),
    label: `${nameOf(s.source_id)} from ${format.runningTime(seconds(s.start))}`,
    kind: 'video',
    group: groupOf.get(s.id),
  }))
}

export const groupsOf = (doc: Doc): TimelineGroup[] => doc.groups.map(g => ({ id: g.id, label: g.name }))

/** What a move or trim of one shot on the Timeline asks of the server (src/app/server/app.py TimelineEditIn). */
export type ShotEdit = { op: 'move'; shots: string[]; at: string } | { op: 'trim'; shots: string[]; start?: string; end?: string }

/** A move keeps the length; a trim of the right edge keeps the start; a trim of the left edge keeps the end on the timeline
 *  (the server moves `at` with it). The Timeline reports only changes, so there is no "nothing changed" answer. */
export function editOfChange(shot: DocShot, next: TimelineChange): ShotEdit {
  const at = seconds(shot.at)
  const length = lengthOf(shot)
  const EPS = 0.0005
  if (Math.abs(next.length - length) < EPS) return { op: 'move', shots: [shot.id], at: text(next.start) }
  if (Math.abs(next.start - at) < EPS) return { op: 'trim', shots: [shot.id], end: text(seconds(shot.start) + next.length) }
  return { op: 'trim', shots: [shot.id], start: text(seconds(shot.start) + (next.start - at)) }
}

/** Where a group's first shot is, which is what moving a group names (0 for a group that has none). */
export function groupStart(doc: Doc, groupId: string): number {
  const members = new Set(doc.groups.find(g => g.id === groupId)?.members)
  const starts = doc.shots.filter(s => members.has(s.id)).map(s => seconds(s.at))
  return starts.length ? Math.min(...starts) : 0
}
