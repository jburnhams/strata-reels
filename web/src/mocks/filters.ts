// A stand-in for GET /api/filter-kinds (src/app/filter_kinds.py): a few kinds with the settings the real effects declare (names,
// bounds and defaults as strata-python's), the presets, and the filter edits of src/app/timeline_doc.py written for the mock
// timeline (`timeline.ts`): add, preset, move (carrying linked items), trim, set, attach, link, unlink, delete.
import type { FilterKinds } from '../api'

const s = (name: string, label: string, kind: string, def: unknown, extra: Record<string, unknown> = {}) => ({
  name,
  label,
  kind,
  default: def,
  min: null,
  max: null,
  step: null,
  unit: '',
  choices: [],
  help: '',
  group: '',
  ...extra,
})

export const filterKinds: FilterKinds = {
  kinds: [
    {
      kind: 'vhs',
      domain: 'picture',
      settings: [
        s('intensity', 'Wear', 'float', 0.5, { min: 0, max: 1, step: 0.05, group: 'Tape' }),
        s('ghosting', 'Ghosting', 'bool', true, { group: 'Tape' }),
        s('scratches', 'Scratches', 'int', 2, { min: 0, max: 10, step: 1, group: 'Tape' }),
        s('ease_out', 'Ease back out', 'float', 2.4, { min: 0, max: 10, step: 0.1, unit: 's', group: 'Timing' }),
      ],
    },
    {
      kind: 'blur',
      domain: 'picture',
      settings: [s('sigma', 'Blur', 'float', 2, { step: 0.5, unit: 'px' }), s('passes', 'Passes', 'int', 1)],
    },
    {
      kind: 'pause',
      domain: 'picture',
      settings: [
        s('sign_style', 'Sign', 'choice', 'bars', { choices: ['bars', 'text'] }),
        s('judder', 'Judder', 'float', 0.5, { min: 0, max: 1, step: 0.05 }),
        s('hold_offset', 'Hold the frame at', 'float', 0, { min: 0, max: 10, step: 0.1, unit: 's' }),
      ],
    },
    { kind: 'focus', domain: 'picture', settings: [s('side', 'Side', 'choice', 'out', { choices: ['out', 'in'] })] },
    { kind: 'camera', domain: 'picture', settings: [s('waypoints', 'Waypoints', 'waypoints', [])] },
    {
      kind: 'gain',
      domain: 'audio',
      settings: [
        s('mute', 'Mute', 'bool', false, { group: 'Level' }),
        s('gain_db', 'Level change', 'float', -24, { min: -60, max: 12, step: 1, unit: 'dB', group: 'Level' }),
        s('fade', 'Fade', 'float', 0.05, { min: 0, max: 5, step: 0.05, unit: 's', group: 'Level' }),
      ],
    },
    {
      kind: 'hiss',
      domain: 'audio',
      settings: [
        s('level_db', 'Level', 'float', -18, { min: -60, max: 6, step: 1, unit: 'dB', group: 'Hiss' }),
        s('amount', 'Amount', 'float', 0.5, { min: 0, max: 1, step: 0.05, group: 'Hiss' }),
        s('bright', 'Brightness', 'float', 0.6, { min: 0, max: 1, step: 0.05, group: 'Hiss' }),
        s('fade', 'Fade', 'float', 0.05, { min: 0, max: 5, step: 0.05, unit: 's', group: 'Hiss' }),
      ],
    },
  ],
  presets: [{ name: 'pause', label: 'Paused VHS', kind: 'pause', companions: ['gain', 'hiss'] }],
}

type Filter = {
  id: string
  kind: string
  domain: 'picture' | 'audio'
  lane: number
  at: string
  length: string
  params: Record<string, unknown>
  seed: number
  label: string
  attach: { shot: string; offset: string } | null
  link: string[]
}
type FDoc = { seq: number; filters?: Filter[]; shots: { id: string; at: string }[] }
export type FilterBody = {
  op: string
  filter?: string | null
  filters?: string[] | null
  other?: string | null
  kind?: string | null
  preset?: string | null
  at?: string | null
  length?: string | null
  lane?: number | null
  audio_lane?: number | null
  params?: Record<string, unknown> | null
  seed?: number | null
  label?: string | null
  shots?: string[]
  link?: string[] | null
}
type Refusal = { detail: string; status: number }

const num = (t: string) => Number(t)
const domainOf = (kind: string): 'picture' | 'audio' => (kinds().find(k => k.kind === kind)?.domain === 'audio' ? 'audio' : 'picture')
const kinds = () => filterKinds.kinds
const bad = (detail: string, status = 400): Refusal => ({ detail, status })

/** Whether the mock does this op, and how: the edited document and its label, or the server's refusal. */
export function filterEdit(doc: FDoc, b: FilterBody): { doc: FDoc; label: string } | Refusal | undefined {
  if (!b.op.startsWith('filter_')) return undefined
  doc.filters ??= []
  const list = doc.filters
  const find = (id?: string | null) => list.find(f => f.id === id)
  const add = (
    kind: string,
    at: string,
    length: string,
    lane: number,
    params: Record<string, unknown>,
    label: string,
    shot?: string,
    link: string[] = [],
  ) => {
    doc.seq += 1
    const f: Filter = {
      id: `f${doc.seq}`,
      kind,
      domain: domainOf(kind),
      lane,
      at,
      length,
      params,
      seed: b.seed ?? 0,
      label,
      attach: shot ? { shot, offset: String(num(at) - num(doc.shots.find(s => s.id === shot)?.at ?? '0')) } : null,
      link: [],
    }
    list.push(f)
    for (const o of link) linkTwo(f.id, o)
    return f
  }
  const linkTwo = (a: string, c: string) => {
    for (const [x, y] of [
      [a, c],
      [c, a],
    ] as const) {
      const f = find(x)
      if (f && !f.link.includes(y)) f.link.push(y)
    }
  }
  const carried = (f: Filter): Filter[] => {
    const seen = new Set<string>()
    const walk = (x: Filter) => {
      if (seen.has(x.id)) return
      seen.add(x.id)
      for (const l of x.link) {
        const o = find(l)
        if (o) walk(o)
      }
    }
    walk(f)
    return list.filter(x => seen.has(x.id))
  }
  const shotId = b.shots?.[0]
  if (shotId && !doc.shots.some(s => s.id === shotId)) return bad(`there is no shot ${shotId} on the timeline`, 404)
  const reoffset = (x: Filter) => {
    if (x.attach) x.attach.offset = String(num(x.at) - num(doc.shots.find(s => s.id === x.attach?.shot)?.at ?? '0'))
  }
  if (b.op === 'filter_add') {
    if (!b.kind || !kinds().some(k => k.kind === b.kind)) return bad(`There is no filter kind ${String(b.kind)}.`)
    add(b.kind, b.at ?? '0', b.length ?? '1', b.lane ?? 0, b.params ?? {}, b.label ?? '', b.shots?.[0], b.link ?? [])
    return { doc, label: `Added a ${b.kind} filter` }
  }
  if (b.op === 'filter_preset') {
    const preset = filterKinds.presets.find(p => p.name === b.preset)
    if (!preset) return bad(`There is no preset ${String(b.preset)}: pause.`)
    const head = add(
      preset.kind,
      b.at ?? '0',
      b.length ?? '1',
      b.lane ?? 0,
      { audio_mode: 'keep', hiss: 0, thump: false, ...(b.params ?? {}) },
      preset.label,
      b.shots?.[0],
    )
    preset.companions.forEach((c, n) => {
      add(
        c,
        b.at ?? '0',
        b.length ?? '1',
        (b.audio_lane ?? 0) + n,
        c === 'gain' ? { mute: true, fade: 0.02 } : { level_db: -18, amount: 0.5 },
        c === 'gain' ? 'Mute under the pause' : 'Tape hiss',
        b.shots?.[0],
        [head.id],
      )
    })
    return { doc, label: `Added a ${preset.label} filter with its sound` }
  }
  if (b.op === 'filter_delete') {
    const gone = new Set(b.filters ?? (b.filter ? [b.filter] : []))
    doc.filters = list.filter(f => !gone.has(f.id)).map(f => ({ ...f, link: f.link.filter(l => !gone.has(l)) }))
    return { doc, label: 'Deleted filters' }
  }
  const f = find(b.filter)
  if (!f) return bad(`There is no filter ${String(b.filter)} on the timeline.`, 404)
  if (b.op === 'filter_link') {
    if (!find(b.other)) return bad(`There is no filter ${String(b.other)} on the timeline.`, 404)
    linkTwo(f.id, String(b.other))
    return { doc, label: 'Linked two filters' }
  }
  if (b.op === 'filter_unlink') {
    for (const o of f.link) {
      const x = find(o)
      if (x) x.link = x.link.filter(l => l !== f.id)
    }
    f.link = []
    return { doc, label: 'Unlinked a filter' }
  }
  if (b.op === 'filter_move') {
    if (b.at != null) {
      const group = carried(f)
      // One clamp for the group, as the server does, so none passes 0 and the spacing holds.
      const by = Math.max(num(b.at) - num(f.at), -Math.min(...group.map(x => num(x.at))))
      for (const x of group) {
        x.at = String(num(x.at) + by)
        reoffset(x)
      }
    }
    if (b.lane != null) f.lane = b.lane
    return { doc, label: 'Moved a filter' }
  }
  if (b.op === 'filter_trim') {
    const end = num(f.at) + num(f.length)
    if (b.at != null) {
      f.at = b.at
      if (b.length == null) f.length = String(end - num(b.at))
    }
    if (b.length != null) f.length = b.length
    reoffset(f)
    return { doc, label: 'Trimmed a filter' }
  }
  if (b.op === 'filter_attach') {
    const shot = doc.shots.find(s => s.id === b.shots?.[0])
    f.attach = shot ? { shot: shot.id, offset: String(num(f.at) - num(shot.at)) } : null
    return { doc, label: shot ? 'Attached a filter' : 'Detached a filter' }
  }
  if (b.op === 'filter_set') {
    if (b.params != null) f.params = b.params
    if (b.seed != null) f.seed = b.seed
    if (b.label != null) f.label = b.label
    return { doc, label: 'Changed a filter' }
  }
  return bad(`The mock does not do ${b.op}.`)
}
