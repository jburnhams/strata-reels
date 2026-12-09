// The Colour tab's question: "Do these sources look like they came from one camera?" The studio (src/app/colourstudio.py,
// docs/overview.md §6e) lays one look over several of the project's clips and stills at once and says how far apart they are.
//
// - each source is shown three ways in a row, through the render's own graph: as shot, with its colour fix, and with the fix and
//   the chosen look; the readout under it is the source's distance from the set's median colour in each (CIE Lab, one frame per
//   source), and the header gives the set's mean, so "closer" is a number that fell rather than an impression;
// - the look and its strength are a draft that rides on the requests; nothing is kept until "Tag", which writes the look onto the
//   ticked sources in this project (their links, so another project keeps its own: §6d), and every render of the project then
//   lays it on those sources' cuts automatically, before any filter and under the project's own look;
// - tagging with no look chosen takes the look off the ticked sources; one filled button, named with its count;
// - a source with no picture yet is listed and can be ticked, but has no readout until its thumbnails or its colour step exist.
import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { AsyncButton, Checkbox, ChoiceGroup, DataView, EmptyState, Field, format, Slider, useAsyncAction, useLoad } from 'strata-react'
import { api, keys, type ProjectDetail } from '../api'

const NONE = ''
const WAYS = [
  ['shot', 'As shot'],
  ['fixed', 'Colour fixed'],
  ['look', 'With the look'],
] as const

export function ColourStudio({ project }: { project: ProjectDetail }) {
  const queryClient = useQueryClient()
  const looks = useLoad({ queryKey: keys.looks, queryFn: () => api.get('/api/looks') })
  const [chosen, setChosen] = useState(NONE)
  const [strength, setStrength] = useState(1)
  const [ticked, setTicked] = useState<ReadonlySet<number> | null>(null) // null: every source, until the person ticks one
  const query = { ...(chosen === NONE ? {} : { look: chosen }), strength }
  const studio = useLoad({
    queryKey: keys.colourStudio(project.id, chosen, strength),
    queryFn: () => api.get('/api/projects/{project_id}/colour-studio', { path: { project_id: project.id }, query }),
  })
  const names = new Map((looks.status === 'ready' ? looks.data : []).map(l => [l.id, l.name]))

  const apply = useAsyncAction(async (ids: number[]) => {
    await api.put('/api/projects/{project_id}/colour-studio/apply', {
      path: { project_id: project.id },
      json: { source_ids: ids, look: chosen === NONE ? null : chosen, strength },
    })
    await queryClient.invalidateQueries({ queryKey: keys.project(project.id) })
    await queryClient.invalidateQueries({ queryKey: ['projects', project.id, 'colour-studio'] })
  })

  return (
    <div className="grid gap-6 md:grid-cols-[minmax(0,18rem)_minmax(0,1fr)]">
      <div className="grid content-start gap-4">
        <DataView
          state={looks}
          isEmpty={() => false}
          skeleton={<div aria-busy="true" className="h-64" />}
          empty={<EmptyState title="No looks">The server offers no looks.</EmptyState>}
        >
          {list => (
            <ChoiceGroup
              legend="Look to try"
              name="studio-look"
              value={chosen}
              onChange={setChosen}
              choices={[
                {
                  value: NONE,
                  label: 'No look',
                  detail: `${project.neutralise ? 'Only the colour fixed' : 'The footage as shot, the project does not fix colour'}. Tagging with this takes a look off.`,
                },
                ...list.map(l => ({ value: l.id, label: l.name, detail: l.about })),
              ]}
            />
          )}
        </DataView>
        <Field label="Strength">
          <Slider value={strength} onChange={setStrength} min={0} max={1} step={0.05} places={2} disabled={chosen === NONE} />
        </Field>
      </div>
      <DataView
        state={studio}
        isEmpty={s => s.members.length === 0}
        skeleton={<div aria-busy="true" className="h-64" />}
        empty={<EmptyState title="Nothing to match">Add clips or stills on the Sources tab and they will show here.</EmptyState>}
      >
        {({ members, spread }) => {
          const all = members.map(m => m.source_id)
          const picked = all.filter(id => (ticked ?? new Set(all)).has(id))
          const toggle = (id: number, on: boolean) => setTicked(new Set(on ? [...picked, id] : picked.filter(i => i !== id)))
          const noun = format.count(picked.length, 'source')
          return (
            <div className="grid gap-4">
              <p className="type-body-sm text-muted-foreground">
                How far the sources are from the set's middle colour (lower is closer):{' '}
                {WAYS.map(([way, label], i) => (
                  <span key={way}>
                    {i > 0 ? ', ' : ''}
                    {label.toLowerCase()} {spread[way] == null ? format.missing : format.decimal(spread[way])}
                  </span>
                ))}
              </p>
              <ul className="grid gap-6" aria-label="Sources">
                {members.map(m => (
                  <li key={m.source_id} className="grid gap-2">
                    <Checkbox label={m.name} checked={picked.includes(m.source_id)} onCheckedChange={on => toggle(m.source_id, on)} />
                    {m.has_picture ? (
                      <div className="grid grid-cols-3 gap-2">
                        {WAYS.map(([way, label]) => (
                          <figure key={way} className="grid gap-1">
                            <img
                              src={api.url(
                                `/api/projects/${project.id}/colour-studio/${m.source_id}/${way}?${new URLSearchParams({ ...(chosen === NONE ? {} : { look: chosen }), strength: String(strength) })}`,
                              )}
                              alt={`${m.name}, ${label.toLowerCase()}`}
                              className="w-full rounded-surface bg-muted"
                            />
                            <figcaption className="type-caption text-muted-foreground">
                              {label}: {m.distance[way] == null ? format.missing : format.decimal(m.distance[way])}
                            </figcaption>
                          </figure>
                        ))}
                      </div>
                    ) : (
                      <p className="type-body-sm text-muted-foreground">
                        No picture of it yet: its thumbnails or colour step have not run.
                      </p>
                    )}
                    <p className="type-caption text-muted-foreground">
                      {m.light
                        ? `${m.light.warmth === 'unknown' ? 'Light unclear' : `${m.light.warmth} light`}${m.light.cct == null ? '' : `, about ${format.decimal(m.light.cct)} K`}, ${m.light.exposure}${m.light.confidence < 0.3 ? ' (low confidence)' : ''}. `
                        : ''}
                      {m.look ? `Tagged: ${names.get(m.look) ?? m.look} at ${format.percent(m.look_strength)}.` : 'No look tagged.'}
                    </p>
                  </li>
                ))}
              </ul>
              <div>
                <AsyncButton
                  variant="default"
                  phase={apply.phase}
                  error={apply.error}
                  disabled={picked.length === 0}
                  labels={{
                    idle: chosen === NONE ? `Take the look off ${noun}` : `Tag ${noun}`,
                    pending: 'Tagging…',
                    done: 'Tagged',
                  }}
                  onPress={() => void apply.run(picked)}
                />
              </div>
            </div>
          )
        }}
      </DataView>
    </div>
  )
}
