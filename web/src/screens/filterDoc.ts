// The timeline's filters as the editor reads them (src/app/timeline_doc.py `filters`): items with a kind, a lane, a start and a
// length, picture or sound (`domain`), some linked so a move carries them together. Lanes are one set of whole numbers shared by
// both domains and lane order is stack order (a higher lane is applied after a lower one); the screen draws the picture ones
// above the video and the sound ones below it, each in its own band, so a person reads "top of the picture" as "last applied".
// Times are `mediatime` text, rounded to the millisecond going out as for shots (`timelineDoc.ts`).
import type { TimelineChange, TimelineItem, TimelineLane } from 'strata-react'
import { seconds, text } from './timelineDoc'

export type FilterDomain = 'picture' | 'audio'
export type DocFilter = {
  id: string
  kind: string
  domain: FilterDomain
  lane: number
  at: string
  length: string
  params: Record<string, unknown>
  seed: number
  label: string
  attach: { shot: string; offset: string } | null
  link: string[]
}

/** One setting of a filter kind as the server describes it (`effects.schema`): enough to draw its control. */
export type Setting = {
  name: string
  label: string
  kind: string // float, int, bool or choice (drawn by ParamForm); any other is for the kind's own editor
  default: unknown
  min: number | null
  max: number | null
  step: number | null
  unit: string
  choices: string[]
  help: string
  group: string
}

/** Item ids on the Timeline: a filter's is `fx:<id>`, which no shot's or stem's is (a stem's is `<shot>:<stem>`, so `shotOfItem`
 *  must be told not to read `fx:f3` as a stem of shot `fx`). */
export const FILTER_PREFIX = 'fx:'
export const isFilterItem = (id: string): boolean => id.startsWith(FILTER_PREFIX)
export const filterOfItem = (id: string): string => id.slice(FILTER_PREFIX.length)
const laneId = (f: DocFilter): string => `fx-${f.domain === 'audio' ? 'a' : 'p'}:${String(f.lane)}`
const laneOfId = (id: string): number => Number(id.slice(id.indexOf(':') + 1))

/** The kinds that are sound only, as the server decides a legacy filter's domain (`timeline_doc.domain_of`). */
const AUDIO_KINDS = new Set(['gain', 'hiss'])

/** The filters of a document, each filled out: one saved before `link`, `domain`, `params`, `label` or `seed` existed is still valid
 *  to the server (`check` and `_links` supply them), so the editor supplies them the same way instead of failing on it. */
export function readFilters(doc: Record<string, unknown>): DocFilter[] {
  const stored = (doc.filters as Partial<DocFilter>[] | undefined) ?? []
  return stored
    .map(f => ({
      ...f,
      domain: f.domain ?? (AUDIO_KINDS.has(f.kind as string) ? 'audio' : 'picture'),
      lane: f.lane ?? 0,
      params: f.params ?? {},
      seed: f.seed ?? 0,
      label: f.label ?? '',
      attach: f.attach ?? null,
      link: f.link ?? [],
    }))
    .map(f => f as DocFilter)
    .sort((a, b) => seconds(a.at) - seconds(b.at) || a.lane - b.lane)
}

/** The Timeline's lanes with the filters' lanes in: picture filter lanes (highest, the last applied, at the top), then the video
 *  and its stem lanes as `base` has them, then the sound filter lanes (lowest first). Only lanes that hold a filter are drawn,
 *  so a timeline with no filters looks as it did. */
export function lanesWithFilters(base: TimelineLane[], filters: readonly DocFilter[]): TimelineLane[] {
  const lanes = (d: FilterDomain) => [...new Set(filters.filter(f => f.domain === d).map(f => f.lane))].sort((a, b) => a - b)
  const picture = lanes('picture')
    .reverse()
    .map(n => ({ id: `fx-p:${String(n)}`, label: `Picture filters ${String(n + 1)}` }))
  const audio = lanes('audio').map(n => ({ id: `fx-a:${String(n)}`, label: `Sound filters ${String(n + 1)}` }))
  return [...picture, ...base, ...audio]
}

/** What a filter's bar says: the person's label, else its kind, and the linked count so a pair reads as a pair. */
export function filterLabel(f: DocFilter, kinds: ReadonlyMap<string, string> = new Map()): string {
  const name = f.label || kinds.get(f.kind) || f.kind
  return f.link.length ? `${name} (+${String(f.link.length)} linked)` : name
}

export function filterItems(filters: readonly DocFilter[], kindLabel?: ReadonlyMap<string, string>): TimelineItem[] {
  return filters.map(f => ({
    id: `${FILTER_PREFIX}${f.id}`,
    lane: laneId(f),
    start: seconds(f.at),
    length: seconds(f.length),
    label: filterLabel(f, kindLabel),
    kind: f.domain === 'audio' ? 'audio' : 'filter',
  }))
}

/** What a drag of a filter's bar asks of the server: a move (to another start and/or lane) when the length is unchanged, else a
 *  trim (head or tail). A move of a bar to a lane of the other domain is refused with the reason, since a lane is the item's own
 *  stack place and the sound and picture stacks are drawn apart. */
export type FilterEdit =
  | { op: 'filter_move'; filter: string; at?: string; lane?: number }
  | { op: 'filter_trim'; filter: string; at?: string; length?: string }

export function filterEditOfChange(f: DocFilter, next: TimelineChange): FilterEdit {
  const EPS = 0.0005
  const at = seconds(f.at)
  const length = seconds(f.length)
  const lane = laneOfId(next.lane)
  if (Math.abs(next.length - length) < EPS) {
    return { op: 'filter_move', filter: f.id, at: text(next.start), ...(lane === f.lane ? {} : { lane }) }
  }
  if (Math.abs(next.start - at) < EPS) return { op: 'filter_trim', filter: f.id, length: text(next.length) }
  return { op: 'filter_trim', filter: f.id, at: text(next.start) }
}

/** Why a bar may not go where it was dragged, or null. */
export function validateFilterChange(f: DocFilter, next: TimelineChange): string | null {
  const domain = next.lane.startsWith('fx-a:') ? 'audio' : next.lane.startsWith('fx-p:') ? 'picture' : null
  return domain === f.domain
    ? null
    : f.domain === 'audio'
      ? 'A sound filter stays among the sound filters.'
      : 'A picture filter stays among the picture filters.'
}

/** The settings with their defaults, over what the person has set: what a form shows for a filter. */
export function valuesOf(settings: readonly Setting[], params: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(settings.map(s => [s.name, s.name in params ? params[s.name] : s.default]))
}

/** Only what differs from a default is kept in a filter's params (so a new default reaches filters never changed). */
export function changedParams(settings: readonly Setting[], values: Record<string, unknown>): Record<string, unknown> {
  return Object.fromEntries(settings.filter(s => values[s.name] !== s.default).map(s => [s.name, values[s.name]]))
}
