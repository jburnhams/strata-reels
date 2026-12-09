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
import {
  AsyncButton,
  ButtonLink,
  Checkbox,
  ChoiceGroup,
  DataView,
  EmptyState,
  Field,
  format,
  NativeSelect,
  Slider,
  useAsyncAction,
  useLoad,
} from 'strata-react'
import { api, keys, type ProjectDetail } from '../api'

const NONE = ''
const WAYS = [
  ['shot', 'As shot'],
  ['fixed', 'Colour fixed'],
  ['look', 'With the look'],
] as const

type FittedLook = { id: string; label: string; detail: string }
type MatchedSet = {
  bySource: Map<number, { look_id: string; stops: number; distance: number | null }>
  spread: number | null
}

function lookLabel(id: string, names: Map<string, string>): string {
  return names.get(id) ?? (id.startsWith('ref:') ? `Reference look (${id.slice(4, 10)})` : id)
}

export function ColourStudio({ project }: { project: ProjectDetail }) {
  const queryClient = useQueryClient()
  const looks = useLoad({ queryKey: keys.looks, queryFn: () => api.get('/api/looks') })
  const [chosen, setChosen] = useState(NONE)
  const [strength, setStrength] = useState(1)
  const [ticked, setTicked] = useState<ReadonlySet<number> | null>(null) // null: every source, until the person ticks one
  const [refId, setRefId] = useState('')
  const [fitted, setFitted] = useState<FittedLook | null>(null)
  const [exposure, setExposure] = useState(0.7)
  const [matchStrength, setMatchStrength] = useState(0)
  const [matched, setMatched] = useState<MatchedSet | null>(null)
  const query = { ...(chosen === NONE ? {} : { look: chosen }), strength }
  const studio = useLoad({
    queryKey: keys.colourStudio(project.id, chosen, strength),
    queryFn: () => api.get('/api/projects/{project_id}/colour-studio', { path: { project_id: project.id }, query }),
  })
  const names = new Map((looks.status === 'ready' ? looks.data : []).map(l => [l.id, l.name]))
  if (fitted) names.set(fitted.id, fitted.label)

  const pickLook = (next: string) => {
    setChosen(next)
    setMatched(null)
  }
  const pickStrength = (next: number) => {
    setStrength(next)
    setMatched(null)
  }
  const pickExposure = (next: number) => {
    setExposure(next)
    setMatched(null)
  }
  const pickMatch = (next: number) => {
    setMatchStrength(next)
    setMatched(null)
  }

  const apply = useAsyncAction(async (ids: number[]) => {
    if (matched) {
      await api.put('/api/projects/{project_id}/colour-studio/apply-set', {
        path: { project_id: project.id },
        json: {
          items: ids.map(id => {
            const own = matched.bySource.get(id)
            return {
              source_id: id,
              look: own ? own.look_id : chosen === NONE ? null : chosen,
              strength: own ? 1 : strength,
            }
          }),
        },
      })
    } else {
      await api.put('/api/projects/{project_id}/colour-studio/apply', {
        path: { project_id: project.id },
        json: { source_ids: ids, look: chosen === NONE ? null : chosen, strength },
      })
    }
    await queryClient.invalidateQueries({ queryKey: keys.project(project.id) })
    await queryClient.invalidateQueries({ queryKey: ['projects', project.id, 'colour-studio'] })
  })

  const fit = useAsyncAction(async (referenceId: number, referenceName: string, ids: number[]) => {
    const targetIds = ids.filter(i => i !== referenceId)
    const res = await api.post('/api/projects/{project_id}/colour-studio/fit-reference', {
      path: { project_id: project.id },
      json: {
        reference_source_id: referenceId,
        source_ids: targetIds.length > 0 ? targetIds : [referenceId],
        method: 'mkl',
        luma: 'keep',
        max_shift: 12,
      },
    })
    const shiftText = Object.entries(res.shift)
      .map(([k, v]) => `${k} ${format.decimal(v)}`)
      .join(', ')
    setFitted({
      id: res.look_id,
      label: `Reference: ${referenceName}`,
      detail: `Fitted (${res.method}, ${res.luma}), shift ${shiftText}`,
    })
    pickLook(res.look_id)
  })

  const runMatch = useAsyncAction(async (ids: number[]) => {
    const res = await api.post('/api/projects/{project_id}/colour-studio/match-set', {
      path: { project_id: project.id },
      json: {
        source_ids: ids,
        exposure,
        match: matchStrength,
        look: chosen === NONE ? null : chosen,
        strength,
        max_shift: 12,
      },
    })
    setMatched({
      bySource: new Map(res.members.map(m => [m.source_id, { look_id: m.look_id, stops: m.stops, distance: m.distance }])),
      spread: res.spread,
    })
  })

  const withPic = studio.status === 'ready' ? studio.data.members.filter(m => m.has_picture) : []
  const activeRef = withPic.find(m => String(m.source_id) === refId) ?? withPic[0] ?? null
  const allMembers = studio.status === 'ready' ? studio.data.members.map(m => m.source_id) : []
  const pickedSet = ticked ?? new Set(allMembers)
  const pickedWithPic = withPic.map(m => m.source_id).filter(id => pickedSet.has(id))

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
              onChange={pickLook}
              choices={[
                {
                  value: NONE,
                  label: 'No look',
                  detail: `${project.neutralise ? 'Only the colour fixed' : 'The footage as shot, the project does not fix colour'}. Tagging with this takes a look off.`,
                },
                ...(fitted ? [{ value: fitted.id, label: fitted.label, detail: fitted.detail }] : []),
                ...list.map(l => ({ value: l.id, label: l.name, detail: l.about })),
              ]}
            />
          )}
        </DataView>
        <Field label="Strength">
          <Slider value={strength} onChange={pickStrength} min={0} max={1} step={0.05} places={2} disabled={chosen === NONE} />
        </Field>
        {chosen !== NONE && (
          <div>
            <ButtonLink
              href={api.url(`/api/looks/export?${new URLSearchParams({ look: chosen, strength: String(strength) })}`)}
              download
              variant="outline"
            >
              Export .cube
            </ButtonLink>
          </div>
        )}
        {activeRef && (
          <div className="grid gap-2">
            <Field label="Reference source">
              <NativeSelect value={String(activeRef.source_id)} onChange={e => setRefId(e.target.value)}>
                {withPic.map(m => (
                  <option key={m.source_id} value={String(m.source_id)}>
                    {m.name}
                  </option>
                ))}
              </NativeSelect>
            </Field>
            <div>
              <AsyncButton
                variant="outline"
                phase={fit.phase}
                error={fit.error}
                labels={{ idle: 'Fit from reference', pending: 'Fitting…', done: 'Fitted' }}
                onPress={() => void fit.run(activeRef.source_id, activeRef.name, pickedWithPic)}
              />
            </div>
          </div>
        )}
        {withPic.length >= 2 && (
          <div className="grid gap-2">
            <Field label="Exposure match">
              <Slider value={exposure} onChange={pickExposure} min={0} max={1} step={0.1} places={1} />
            </Field>
            <Field label="Colour match (optional)">
              <Slider value={matchStrength} onChange={pickMatch} min={0} max={1} step={0.1} places={1} />
            </Field>
            <div>
              <AsyncButton
                variant="outline"
                phase={runMatch.phase}
                error={runMatch.error}
                disabled={pickedWithPic.length === 0}
                labels={{ idle: 'Match set', pending: 'Matching…', done: 'Matched' }}
                onPress={() => void runMatch.run(pickedWithPic)}
              />
            </div>
          </div>
        )}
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
                {WAYS.map(([way, label], i) => {
                  const fullMatch = matched !== null && withPic.every(m => matched.bySource.has(m.source_id))
                  const shownSpread = way === 'look' && fullMatch && matched.spread != null ? matched.spread : spread[way]
                  return (
                    <span key={way}>
                      {i > 0 ? ', ' : ''}
                      {label.toLowerCase()} {shownSpread == null ? format.missing : format.decimal(shownSpread)}
                    </span>
                  )
                })}
              </p>
              <ul className="grid gap-6" aria-label="Sources">
                {members.map(m => {
                  const ownMatch = matched?.bySource.get(m.source_id)
                  const picLook = ownMatch ? ownMatch.look_id : chosen
                  const picStrength = ownMatch ? 1 : strength
                  return (
                    <li key={m.source_id} className="grid gap-2">
                      <Checkbox label={m.name} checked={picked.includes(m.source_id)} onCheckedChange={on => toggle(m.source_id, on)} />
                      {m.has_picture ? (
                        <div className="grid grid-cols-3 gap-2">
                          {WAYS.map(([way, label]) => {
                            const shownDistance = way === 'look' && ownMatch ? ownMatch.distance : m.distance[way]
                            return (
                              <figure key={way} className="grid gap-1">
                                <img
                                  src={api.url(
                                    `/api/projects/${project.id}/colour-studio/${m.source_id}/${way}?${new URLSearchParams({ ...(picLook === NONE ? {} : { look: picLook }), strength: String(picStrength) })}`,
                                  )}
                                  alt={`${m.name}, ${label.toLowerCase()}`}
                                  className="w-full rounded-surface bg-muted"
                                />
                                <figcaption className="type-caption text-muted-foreground">
                                  {label}: {shownDistance == null ? format.missing : format.decimal(shownDistance)}
                                </figcaption>
                              </figure>
                            )
                          })}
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
                        {ownMatch ? `Matched (${format.decimal(ownMatch.stops)} stops). ` : ''}
                        {m.look ? `Tagged: ${lookLabel(m.look, names)} at ${format.percent(m.look_strength)}.` : 'No look tagged.'}
                      </p>
                    </li>
                  )
                })}
              </ul>
              <div>
                <AsyncButton
                  variant="default"
                  phase={apply.phase}
                  error={apply.error}
                  disabled={picked.length === 0}
                  labels={{
                    idle: chosen === NONE && !matched ? `Take the look off ${noun}` : `Tag ${noun}`,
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
