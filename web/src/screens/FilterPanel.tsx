// The one question: "What do I put over this stretch, and how is it set?" The timeline's filter items (src/app/timeline_doc.py
// `filters`) are drawn as lanes on the Timeline (`TimelinePanel`); this is what goes with them: a menu to add one (a kind, or a
// preset such as Paused VHS that adds the picture and its sound together, linked), and for the chosen one its settings, its links
// and its removal. Nothing here knows an effect by name: the kinds, their domains, their settings and the presets all come from
// GET /api/filter-kinds, so an effect added to strata-python is in the menu and has a form with no change in this screen. A kind
// whose settings no generic form can draw gets its own editor through `filterEditors.ts`.
//
// - Every change is one saved edit through `onEdit` (the timeline panel's, which names the revision): a slider reports on
//   release, a switch or a choice at once, so a drag is one saved state in History.
// - Linked items move together (the server carries them); here they are listed with a way to unlink or to link another.
import { useMemo, useRef, useState } from 'react'
import {
  AsyncButton,
  Button,
  DataView,
  EmptyState,
  Field,
  Input,
  NativeSelect,
  NumberField,
  type Phase,
  Skeleton,
  Switch,
  useLoad,
} from 'strata-react'
import { api, type FilterKinds, keys, type TimelineEdit } from '../api'
import { changedParams, type DocFilter, type FilterDomain, filterLabel, type Setting, valuesOf } from './filterDoc'
import './CameraEditor'
import './GreenScreenEditor'
import { filterEditorFor } from './filterEditors'
import { ParamForm } from './ParamForm'
import { usePictureUnder } from './pictureUnder'
import { type DocShot, seconds, text } from './timelineDoc'

type Edit = (edit: TimelineEdit) => void

export function FilterPanel({
  filters,
  shots,
  chosen,
  shot,
  position,
  phase,
  onEdit,
  onChoose,
  projectId,
  outputAspect,
}: {
  filters: readonly DocFilter[]
  /** The timeline's shots, for the picture an editor draws on. */
  shots: readonly DocShot[]
  /** The chosen filter's id, if one is. */
  chosen: string | undefined
  /** The one chosen shot, to attach a new filter to. */
  shot: string | undefined
  /** Where the playhead is: where a new filter starts. */
  position: number
  phase: Phase
  onEdit: Edit
  /** Choose a filter (after adding one, or from the list of linked items). */
  onChoose: (id: string) => void
  projectId?: number
  outputAspect?: number
}) {
  // An edit for a filter the document no longer holds is dropped: a slider value still waiting when its form goes away
  // (the filter was deleted from here, or with Delete selection) would otherwise save to an id the server refuses.
  // Read from the latest render, so a refused delete that leaves the filter in place blocks nothing.
  const live = useRef(filters)
  live.current = filters
  const editChosen: Edit = e => {
    // every edit the chosen filter's form makes names it
    if (live.current.some(x => x.id === (e as { filter?: string }).filter)) onEdit(e)
  }
  const load = useLoad({ queryKey: keys.filterKinds, queryFn: () => api.get('/api/filter-kinds') })
  return (
    <section aria-label="Filters" className="grid max-w-2xl gap-4">
      <h2 className="type-heading">Filters</h2>
      <DataView
        state={load}
        isEmpty={d => d.kinds.length === 0}
        skeleton={<Skeleton className="h-32 w-full" />}
        empty={<EmptyState title="No filters">The server offers no filter kinds.</EmptyState>}
      >
        {kinds => {
          const found = filters.find(f => f.id === chosen)
          return (
            <>
              <AddFilter kinds={kinds} filters={filters} shot={shot} position={position} phase={phase} onEdit={onEdit} />
              {found && (
                <Chosen
                  key={`${found.id}:${found.label}`}
                  kinds={kinds}
                  filter={found}
                  filters={filters}
                  shots={shots}
                  onEdit={editChosen}
                  onChoose={onChoose}
                  projectId={projectId}
                  outputAspect={outputAspect}
                />
              )}
            </>
          )
        }}
      </DataView>
    </section>
  )
}

/** The lowest lane of a domain with nothing in it over `[at, at + length)`: a new filter lands beside nothing, so it is seen; a run of `count` lanes for items that go on consecutive ones. */
export function freeLane(filters: readonly DocFilter[], domain: FilterDomain, at: number, length: number, count = 1): number {
  const busy = new Set(
    filters.filter(f => f.domain === domain && seconds(f.at) < at + length && at < seconds(f.at) + seconds(f.length)).map(f => f.lane),
  )
  let lane = 0
  while (Array.from({ length: count }, (_, i) => lane + i).some(l => busy.has(l))) lane += 1
  return lane
}

const PRESET = 'preset:'

function AddFilter({
  kinds,
  filters,
  shot,
  position,
  phase,
  onEdit,
}: {
  kinds: FilterKinds
  filters: readonly DocFilter[]
  shot: string | undefined
  position: number
  phase: Phase
  onEdit: Edit
}) {
  const picture = kinds.kinds.filter(k => k.domain === 'picture')
  const audio = kinds.kinds.filter(k => k.domain === 'audio')
  const [pick, setPick] = useState(kinds.presets[0] ? `${PRESET}${kinds.presets[0].name}` : (kinds.kinds[0] as { kind: string }).kind)
  const [at, setAt] = useState<number | null>(null)
  const [length, setLength] = useState<number | null>(3)
  const [attach, setAttach] = useState(true)
  const start = at ?? position
  const span = length ?? 3
  const preset = pick.startsWith(PRESET) ? kinds.presets.find(p => p.name === pick.slice(PRESET.length)) : undefined
  const kind = preset ? undefined : kinds.kinds.find(k => k.kind === pick)
  const domain: FilterDomain = (kind?.domain ?? 'picture') as FilterDomain
  const attached = shot !== undefined && attach ? [shot] : []
  const add = () => {
    const common = { at: text(start), length: text(span), shots: attached }
    if (preset) {
      onEdit({
        op: 'filter_preset',
        preset: preset.name,
        ...common,
        lane: freeLane(filters, 'picture', start, span),
        audio_lane: freeLane(filters, 'audio', start, span, preset.companions.length),
      })
    } else {
      onEdit({ op: 'filter_add', kind: pick, ...common, lane: freeLane(filters, domain, start, span) })
    }
  }
  return (
    <div className="grid gap-3">
      <Field label="Filter to add" hint={preset ? `Adds the picture and its sound together: ${preset.companions.join(', ')}.` : undefined}>
        <NativeSelect value={pick} onChange={e => setPick(e.target.value)}>
          {kinds.presets.length > 0 && (
            <optgroup label="With their sound">
              {kinds.presets.map(p => (
                <option key={p.name} value={`${PRESET}${p.name}`}>
                  {p.label}
                </option>
              ))}
            </optgroup>
          )}
          <optgroup label="Picture">
            {picture.map(k => (
              <option key={k.kind} value={k.kind}>
                {k.kind}
              </option>
            ))}
          </optgroup>
          <optgroup label="Sound">
            {audio.map(k => (
              <option key={k.kind} value={k.kind}>
                {k.kind}
              </option>
            ))}
          </optgroup>
        </NativeSelect>
      </Field>
      <div className="flex flex-wrap gap-3">
        <Field label="Starts at (seconds)" hint="Defaults to the playhead.">
          <NumberField value={at ?? Math.round(position * 100) / 100} onChange={setAt} min={0} step={0.5} aria-label="Starts at" />
        </Field>
        <Field label="Lasts (seconds)">
          <NumberField value={length} onChange={setLength} min={0.1} step={0.5} aria-label="Lasts" />
        </Field>
      </div>
      {shot !== undefined && (
        <Switch
          label="Attach to the chosen shot"
          detail="It then moves with the shot and goes when the shot does."
          on={attach}
          onChange={setAttach}
        />
      )}
      <div>
        <AsyncButton variant="outline" phase={phase} labels={{ idle: 'Add filter', pending: 'Adding…', done: 'Added' }} onPress={add} />
      </div>
    </div>
  )
}

function Chosen({
  kinds,
  filter: f,
  filters,
  shots,
  onEdit,
  onChoose,
  projectId,
  outputAspect,
}: {
  kinds: FilterKinds
  filter: DocFilter
  filters: readonly DocFilter[]
  shots: readonly DocShot[]
  onEdit: Edit
  onChoose: (id: string) => void
  projectId?: number
  outputAspect?: number
}) {
  const kind = kinds.kinds.find(k => k.kind === f.kind)
  const settings = useMemo(() => (kind?.settings ?? []) as unknown as Setting[], [kind])
  const values = useMemo(() => valuesOf(settings, f.params), [settings, f.params])
  const custom = filterEditorFor(f.kind)
  const names = useMemo(() => new Map(kinds.kinds.map(k => [k.kind, k.kind])), [kinds.kinds])
  const [name, setName] = useState(f.label)
  const [other, setOther] = useState('')
  // Params the settings do not describe (a kind's own editor writes them) stay as they are when a setting changes.
  const known = new Set(settings.map(s => s.name))
  const kept = Object.fromEntries(Object.entries(f.params).filter(([k]) => !known.has(k)))
  const save = (next: Record<string, unknown>) =>
    onEdit({ op: 'filter_set', filter: f.id, params: { ...kept, ...changedParams(settings, next) } })
  const patch = (p: Record<string, unknown>) => {
    const own = Object.fromEntries(Object.entries(p).filter(([k]) => known.has(k)))
    const foreign = Object.fromEntries(Object.entries(p).filter(([k]) => !known.has(k)))
    onEdit({ op: 'filter_set', filter: f.id, params: { ...kept, ...foreign, ...changedParams(settings, { ...values, ...own }) } })
  }
  const linked = f.link.map(id => filters.find(x => x.id === id)).filter((x): x is DocFilter => x !== undefined)
  const free = filters.filter(x => x.id !== f.id && !f.link.includes(x.id))
  const generic = settings.length > 0 && custom?.replaces !== true
  return (
    <section aria-label={`Settings of ${filterLabel(f, names)}`} className="grid gap-4 rounded-surface border p-4">
      <h3 className="type-heading">{filterLabel({ ...f, link: [] }, names)}</h3>
      <Field label="Name">
        <Input
          value={name}
          placeholder={f.kind}
          onChange={e => setName(e.target.value)}
          onBlur={() => name !== f.label && onEdit({ op: 'filter_set', filter: f.id, label: name })}
          aria-label="Name"
        />
      </Field>
      {custom && (
        <Editing
          editor={custom}
          filter={f}
          settings={settings}
          values={values}
          shots={shots}
          onChange={patch}
          projectId={projectId}
          outputAspect={outputAspect}
        />
      )}
      {generic && <ParamForm settings={settings} values={values} onChange={(n, v) => save({ ...values, [n]: v })} />}
      {f.domain === 'picture' && (
        <div>
          <Button variant="outline" onPress={() => onEdit({ op: 'filter_set', filter: f.id, seed: f.seed + 1 })}>
            Another random draw
          </Button>
        </div>
      )}
      <fieldset className="grid gap-2">
        <legend className="type-label">Linked items</legend>
        {linked.length === 0 ? (
          <p className="type-body-sm text-muted-foreground">Nothing is linked: it moves alone.</p>
        ) : (
          <>
            <ul className="grid gap-1">
              {linked.map(l => (
                <li key={l.id}>
                  <Button variant="ghost" onPress={() => onChoose(l.id)}>
                    {filterLabel({ ...l, link: [] }, names)}
                  </Button>
                </li>
              ))}
            </ul>
            <div>
              <Button variant="outline" onPress={() => onEdit({ op: 'filter_unlink', filter: f.id })}>
                Unlink from these
              </Button>
            </div>
          </>
        )}
        {free.length > 0 && (
          <div className="flex flex-wrap items-end gap-2">
            <Field label="Link to">
              <NativeSelect value={other} onChange={e => setOther(e.target.value)} aria-label="Link to">
                <option value="">Choose a filter</option>
                {free.map(x => (
                  <option key={x.id} value={x.id}>
                    {filterLabel({ ...x, link: [] }, names)}
                  </option>
                ))}
              </NativeSelect>
            </Field>
            <Button
              variant="outline"
              disabled={!other}
              onPress={() => {
                onEdit({ op: 'filter_link', filter: f.id, other })
                setOther('')
              }}
            >
              Link
            </Button>
          </div>
        )}
      </fieldset>
      <div className="flex flex-wrap gap-2">
        {f.attach && (
          <Button variant="outline" onPress={() => onEdit({ op: 'filter_attach', filter: f.id, shots: [] })}>
            Detach from its shot
          </Button>
        )}
        <Button variant="outline" onPress={() => onEdit({ op: 'filter_delete', filter: f.id })}>
          Delete filter
        </Button>
      </div>
    </section>
  )
}

/** A kind's own editor, given the picture of the shot under the filter when it asks for one (the read is made only then). */
function Editing({
  editor,
  filter,
  settings,
  values,
  shots,
  onChange,
  projectId,
  outputAspect,
}: {
  editor: NonNullable<ReturnType<typeof filterEditorFor>>
  filter: DocFilter
  settings: readonly Setting[]
  values: Record<string, unknown>
  shots: readonly DocShot[]
  onChange: (patch: Record<string, unknown>) => void
  projectId?: number
  outputAspect?: number
}) {
  const picture = usePictureUnder(filter, shots, editor.picture === true)
  return (
    <editor.Editor
      filter={filter}
      settings={settings}
      values={values}
      onChange={onChange}
      picture={editor.picture ? picture : undefined}
      projectId={projectId}
      outputAspect={outputAspect}
    />
  )
}
