// The Colour tab's question: "How should this project's footage look, and do its sources match?" It merges the project-wide
// look settings (src/app/looks.py) with the colour studio (src/app/colourstudio.py, docs/overview.md §6e):
//
// - project-wide controls set the project's default look, strength, and whether each shot's colour fix runs first ("Apply to
//   project"), while the studio previews every source three ways (as shot, colour fixed, with the look) through the render's
//   own graph and reports each source's Lab distance from the set's median;
// - clicking any picture opens a full-size strata-react `Compare` dialog (side-by-side, swipe, fade, blink, difference) to
//   inspect any pair of the three stages up close;
// - video clips offer a "Preview video" button that renders and plays a short MP4 slice with the active fix and look;
// - per-source tagging ("Tag N sources") writes the chosen (or set-matched) look onto the ticked sources in this project.
import { useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import {
  AsyncButton,
  Button,
  ButtonLink,
  Checkbox,
  ChoiceGroup,
  Compare,
  type CompareMode,
  DataView,
  Dialog,
  EmptyState,
  Field,
  format,
  NativeSelect,
  Slider,
  Switch,
  useAsyncAction,
  useLoad,
} from 'strata-react'
import { api, keys, type ProjectDetail } from '../api'

const NONE = ''
type Way = 'shot' | 'fixed' | 'look'
const WAYS: readonly (readonly [Way, string])[] = [
  ['shot', 'As shot'],
  ['fixed', 'Colour fixed'],
  ['look', 'With the look'],
]
const WAY_LABEL: Record<Way, string> = { shot: 'As shot', fixed: 'Colour fixed', look: 'With the look' }
const COMPARE_PAIRS: readonly (readonly [Way, Way, string])[] = [
  ['shot', 'look', 'As shot vs With the look'],
  ['fixed', 'look', 'Colour fixed vs With the look'],
  ['shot', 'fixed', 'As shot vs Colour fixed'],
]

type FittedLook = { id: string; label: string; detail: string }
type MatchedSet = {
  bySource: Map<number, { look_id: string; stops: number; distance: number | null }>
  spread: number | null
}
type CompareTarget = { sourceId: number; name: string; picLook: string; picStrength: number; a: Way; b: Way }
type PreviewClip = { url: string; start: number; duration: number }

function lookLabel(id: string, names: Map<string, string>): string {
  return names.get(id) ?? (id.startsWith('ref:') ? `Reference look (${id.slice(4, 10)})` : id)
}

function picUrl(projectId: number, sourceId: number, way: Way, look: string, strength: number, fix: boolean): string {
  return api.url(
    `/api/projects/${projectId}/colour-studio/${sourceId}/${way}?${new URLSearchParams({
      ...(look === NONE ? {} : { look }),
      strength: String(strength),
      fix: String(fix),
    })}`,
  )
}

function ClipPreviewButton({
  projectId,
  sourceId,
  name,
  look,
  strength,
  fix,
}: {
  projectId: number
  sourceId: number
  name: string
  look: string
  strength: number
  fix: boolean
}) {
  const [clip, setClip] = useState<PreviewClip | null>(null)
  const make = useAsyncAction(async () => {
    const res = await api.post('/api/projects/{project_id}/colour-studio/{source_id}/preview-video', {
      path: { project_id: projectId, source_id: sourceId },
      json: { look: look === NONE ? null : look, strength, fix, seconds: 5 },
    })
    setClip({ url: res.url, start: res.start, duration: res.duration })
  })
  return (
    <>
      <AsyncButton
        variant="outline"
        size="sm"
        phase={make.phase}
        error={make.error}
        labels={{ idle: 'Preview video', pending: 'Rendering…', done: 'Ready' }}
        onPress={() => void make.run()}
      />
      <Dialog title={`Preview: ${name}`} size="lg" open={clip !== null} onOpenChange={() => setClip(null)}>
        {clip && (
          <div className="grid gap-2">
            {/* biome-ignore lint/a11y/useMediaCaption: preview clip of the user's own source footage */}
            <video controls autoPlay playsInline src={api.url(clip.url)} className="w-full rounded-surface bg-black" />
            <p className="type-caption text-muted-foreground">
              {format.decimal(clip.start)} s – {format.decimal(clip.start + clip.duration)} s ({format.decimal(clip.duration)} s clip)
            </p>
          </div>
        )}
      </Dialog>
    </>
  )
}

export function ColourStudio({ project }: { project: ProjectDetail }) {
  const queryClient = useQueryClient()
  const looks = useLoad({ queryKey: keys.looks, queryFn: () => api.get('/api/looks') })
  const [chosen, setChosen] = useState<string>(project.look ?? NONE)
  const [strength, setStrength] = useState(project.look_strength)
  const [fix, setFix] = useState(project.neutralise)
  const [grainMethod, setGrainMethod] = useState<string>(project.grain_method ?? NONE)
  const [grainStrength, setGrainStrength] = useState(project.grain_strength)
  const [grainSize, setGrainSize] = useState(project.grain_size)
  const [ticked, setTicked] = useState<ReadonlySet<number> | null>(null) // null: every source, until the person ticks one
  const [refId, setRefId] = useState('')
  const [fitted, setFitted] = useState<FittedLook | null>(null)
  const [exposure, setExposure] = useState(0.7)
  const [matchStrength, setMatchStrength] = useState(0)
  const [matched, setMatched] = useState<MatchedSet | null>(null)
  const [comparing, setComparing] = useState<CompareTarget | null>(null)
  const [compareMode, setCompareMode] = useState<CompareMode>('swipe')
  const draftGen = useRef(0)

  const query = { ...(chosen === NONE ? {} : { look: chosen }), strength, fix }
  const studio = useLoad({
    queryKey: keys.colourStudio(project.id, chosen, strength, fix),
    queryFn: () => api.get('/api/projects/{project_id}/colour-studio', { path: { project_id: project.id }, query }),
  })
  const names = new Map((looks.status === 'ready' ? looks.data : []).map(l => [l.id, l.name]))
  if (fitted) names.set(fitted.id, fitted.label)

  const invalidateMatch = () => {
    draftGen.current += 1
    setMatched(null)
  }
  const pickLook = (next: string) => {
    setChosen(next)
    invalidateMatch()
  }
  const pickStrength = (next: number) => {
    setStrength(next)
    invalidateMatch()
  }
  const pickFix = (next: boolean) => {
    setFix(next)
    invalidateMatch()
  }
  const pickExposure = (next: number) => {
    setExposure(next)
    invalidateMatch()
  }
  const pickMatch = (next: number) => {
    setMatchStrength(next)
    invalidateMatch()
  }

  const projectChanged =
    chosen !== (project.look ?? NONE) || (chosen !== NONE && strength !== project.look_strength) || fix !== project.neutralise

  const grainChanged =
    grainMethod !== (project.grain_method ?? NONE) ||
    (grainMethod !== NONE && (grainStrength !== project.grain_strength || grainSize !== project.grain_size))

  const saveProjectGrain = useAsyncAction(async () => {
    await api.put('/api/projects/{project_id}/grain', {
      path: { project_id: project.id },
      json: {
        grain_method: grainMethod === NONE ? null : grainMethod,
        grain_strength: grainStrength,
        grain_size: grainSize,
      },
    })
    await queryClient.invalidateQueries({ queryKey: keys.project(project.id) })
    await queryClient.invalidateQueries({ queryKey: keys.projects })
    await queryClient.invalidateQueries({ queryKey: ['sources'] })
  })

  const saveProjectLook = useAsyncAction(async () => {
    await api.put('/api/projects/{project_id}/look', {
      path: { project_id: project.id },
      json: { look: chosen === NONE ? null : chosen, strength, neutralise: fix },
    })
    await queryClient.invalidateQueries({ queryKey: keys.project(project.id) })
    await queryClient.invalidateQueries({ queryKey: keys.projects })
    await queryClient.invalidateQueries({ queryKey: ['projects', project.id, 'colour-studio'] })
    await queryClient.invalidateQueries({ queryKey: ['sources'] })
  })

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
        fix,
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
    const gen = draftGen.current
    const res = await api.post('/api/projects/{project_id}/colour-studio/match-set', {
      path: { project_id: project.id },
      json: {
        source_ids: ids,
        exposure,
        match: matchStrength,
        look: chosen === NONE ? null : chosen,
        strength,
        max_shift: 12,
        fix,
      },
    })
    if (draftGen.current !== gen) return
    setMatched({
      bySource: new Map(res.members.map(m => [m.source_id, { look_id: m.look_id, stops: m.stops, distance: m.distance }])),
      spread: res.spread,
    })
  })

  const openCompare = (sourceId: number, name: string, picLook: string, picStrength: number, clicked: Way) => {
    const a: Way = clicked === 'fixed' ? 'fixed' : clicked === 'look' && fix ? 'fixed' : 'shot'
    setComparing({ sourceId, name, picLook, picStrength, a, b: 'look' })
  }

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
              legend="Look"
              name="studio-look"
              value={chosen}
              onChange={pickLook}
              choices={[
                {
                  value: NONE,
                  label: 'No look',
                  detail: `${fix ? 'Only the colour fixed' : 'The footage as shot, colour fix off'}. Tagging with this takes a look off.`,
                },
                ...(fitted ? [{ value: fitted.id, label: fitted.label, detail: fitted.detail }] : []),
                ...list.map(l => ({ value: l.id, label: l.name, detail: l.licence ? `${l.about} ${l.licence}.` : l.about })),
              ]}
            />
          )}
        </DataView>
        <Switch
          label="Fix each shot's colour first"
          detail="Brings back faded blacks and whites, a colour cast and lost colour for each shot before the look."
          on={fix}
          onChange={pickFix}
        />
        <Field label="Strength">
          <Slider value={strength} onChange={pickStrength} min={0} max={1} step={0.05} places={2} disabled={chosen === NONE} />
        </Field>
        <div className="flex flex-wrap gap-2">
          <AsyncButton
            variant="outline"
            phase={saveProjectLook.phase}
            error={saveProjectLook.error}
            disabled={!projectChanged}
            labels={{ idle: 'Apply to project', pending: 'Applying…', done: 'Applied' }}
            onPress={() => void saveProjectLook.run()}
          />
          {chosen !== NONE && (
            <ButtonLink
              href={api.url(`/api/looks/export?${new URLSearchParams({ look: chosen, strength: String(strength) })}`)}
              download
              variant="outline"
            >
              Export .cube
            </ButtonLink>
          )}
        </div>
        <div className="grid gap-3 border-t border-border pt-4">
          <Field label="Film grain">
            <NativeSelect aria-label="Project film grain" value={grainMethod} onChange={e => setGrainMethod(e.target.value)}>
              <option value={NONE}>Off</option>
              <option value="shaped">Shaped film grain</option>
              <option value="gauss">Gaussian noise</option>
              <option value="boolean">Physical Boolean grain</option>
            </NativeSelect>
          </Field>
          {grainMethod !== NONE && (
            <>
              <Field label="Grain strength">
                <Slider value={grainStrength} onChange={setGrainStrength} min={0} max={25} step={0.5} places={1} />
              </Field>
              <Field label="Grain size">
                <Slider value={grainSize} onChange={setGrainSize} min={0.25} max={4} step={0.25} places={2} />
              </Field>
            </>
          )}
          <div>
            <AsyncButton
              variant="outline"
              phase={saveProjectGrain.phase}
              error={saveProjectGrain.error}
              disabled={!grainChanged}
              labels={{ idle: 'Apply grain to project', pending: 'Applying…', done: 'Applied' }}
              onPress={() => void saveProjectGrain.run()}
            />
          </div>
        </div>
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
                How far the sources are from the set's middle colour (lower is closer). Click any picture to compare up close:{' '}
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
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <Checkbox label={m.name} checked={picked.includes(m.source_id)} onCheckedChange={on => toggle(m.source_id, on)} />
                        {m.kind === 'video' && (
                          <ClipPreviewButton
                            projectId={project.id}
                            sourceId={m.source_id}
                            name={m.name}
                            look={picLook}
                            strength={picStrength}
                            fix={fix}
                          />
                        )}
                      </div>
                      {m.has_picture ? (
                        <div className="grid grid-cols-3 gap-2">
                          {WAYS.map(([way, label]) => {
                            const shownDistance = way === 'look' && ownMatch ? ownMatch.distance : m.distance[way]
                            return (
                              <figure key={way} className="grid gap-1">
                                <button
                                  type="button"
                                  onClick={() => openCompare(m.source_id, m.name, picLook, picStrength, way)}
                                  className="block w-full cursor-zoom-in overflow-hidden rounded-surface bg-muted text-left focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
                                >
                                  <img
                                    src={picUrl(project.id, m.source_id, way, picLook, picStrength, fix)}
                                    alt={`${m.name}, ${label.toLowerCase()}`}
                                    className="w-full rounded-surface bg-muted"
                                  />
                                </button>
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
      <Dialog
        title={comparing ? `Compare: ${comparing.name}` : 'Compare'}
        size="full"
        open={comparing !== null}
        onOpenChange={() => setComparing(null)}
      >
        {comparing && (
          <div className="grid gap-3">
            <div className="flex flex-wrap gap-2">
              {COMPARE_PAIRS.map(([a, b, label]) => (
                <Button
                  key={label}
                  size="sm"
                  variant={comparing.a === a && comparing.b === b ? 'default' : 'outline'}
                  onPress={() => setComparing({ ...comparing, a, b })}
                >
                  {label}
                </Button>
              ))}
            </div>
            <Compare
              label={`Compare ${comparing.name}`}
              blind={false}
              missing="Picture could not be loaded."
              mode={compareMode}
              onModeChange={setCompareMode}
              a={{
                id: comparing.a,
                label: WAY_LABEL[comparing.a],
                media: {
                  kind: 'image',
                  src: picUrl(project.id, comparing.sourceId, comparing.a, comparing.picLook, comparing.picStrength, fix),
                  alt: `${comparing.name}, ${WAY_LABEL[comparing.a].toLowerCase()}`,
                },
              }}
              b={{
                id: comparing.b,
                label: WAY_LABEL[comparing.b],
                media: {
                  kind: 'image',
                  src: picUrl(project.id, comparing.sourceId, comparing.b, comparing.picLook, comparing.picStrength, fix),
                  alt: `${comparing.name}, ${WAY_LABEL[comparing.b].toLowerCase()}`,
                },
              }}
            />
          </div>
        )}
      </Dialog>
    </div>
  )
}
