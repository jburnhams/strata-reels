// The one question: "What does this timeline look like as a file?" It is answered two ways by the same pipeline
// (src/app/timeline_render.py, docs/overview.md §6d): a *preview*, small and quick, of the chosen shots (or all of it) that
// leaves out the steps that cost most, and the full *render*, at the output's size with every step.
//
// - The preview's steps are choices: the colour fix and the look are off by default (they are judged in the full render), the
//   filters and the stems are on, because previewing a filter is the reason to preview. A step left out is named in the file's
//   words below it, so nobody takes a preview for the render.
// - The window is the chosen shots' stretch of the timeline, or all of it when none is chosen: a filter's look is checked in
//   seconds of render, not the project's length.
// - A render is a job on the queue (read while it waits or runs); the latest of each kind is shown, and says so when the
//   timeline has been edited since it was made, since a file of an older state is not what is on the timeline now.
// - One filled button: Render. The preview is outlined.
import { useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import {
  Alert,
  AsyncButton,
  ButtonLink,
  Checkbox,
  DataView,
  format,
  JobStatus,
  MediaPlayer,
  Skeleton,
  Status,
  useAsyncAction,
  useLoad,
} from 'strata-react'
import { api, keys, type TimelineRender, type TimelineState } from '../api'
import { type DocShot, lengthOf, seconds } from './timelineDoc'

const EVERY = 3000
const STEPS = [
  ['colour', 'Colour fix'],
  ['look', 'Look'],
  ['effects', 'Filters'],
  ['stems', 'Stems'],
] as const
type Step = (typeof STEPS)[number][0]
const PREVIEW_OFF: readonly Step[] = ['colour', 'look']

const going = (rows: readonly TimelineRender[] | undefined) => !!rows?.some(r => r.state === 'queued' || r.state === 'running')

/** What a render's job is doing, in words. */
export function describeTimelineRender(r: Pick<TimelineRender, 'state' | 'error' | 'bytes' | 'profile' | 'skip'>): string {
  const kind = r.profile === 'full' ? 'render' : 'preview'
  switch (r.state) {
    case 'queued':
      return `Waiting its turn on the queue: the ${kind} reads the tapes stretch by stretch.`
    case 'running':
      return `Cutting the shots from the tapes${r.profile === 'full' ? '' : ' at a smaller size'} and joining them into one file.`
    case 'done':
      return `${kind === 'render' ? 'Rendered' : 'Previewed'}${r.bytes === null ? '' : `, a file of ${format.bytes(r.bytes)}`}${left(r.skip)}.`
    case 'cancelled':
      return `The ${kind} was cancelled.`
    case 'failed':
      return r.error ?? `The ${kind} stopped.`
  }
}

const left = (skip: readonly string[]) =>
  skip.length === 0
    ? ''
    : `; left out: ${STEPS.filter(([k]) => skip.includes(k))
        .map(([, label]) => label.toLowerCase())
        .join(', ')}`

/** The stretch of the timeline the chosen shots cover, or null for all of it (a window of nothing chosen is the whole). */
export function windowOf(shots: readonly DocShot[], chosen: ReadonlySet<string>): { start: string; end: string } | null {
  const picked = shots.filter(s => chosen.has(s.id))
  if (picked.length === 0) return null
  const start = Math.min(...picked.map(s => seconds(s.at)))
  const end = Math.max(...picked.map(s => seconds(s.at) + lengthOf(s)))
  return { start: String(start), end: String(end) }
}

export function TimelineRenders({ tl, span, empty }: { tl: TimelineState; span: { start: string; end: string } | null; empty: boolean }) {
  const queryClient = useQueryClient()
  const [steps, setSteps] = useState<ReadonlySet<Step>>(new Set(STEPS.map(([k]) => k).filter(k => !PREVIEW_OFF.includes(k))))
  const renders = useLoad({
    queryKey: keys.timelineRenders(tl.project_id),
    queryFn: () => api.get('/api/projects/{project_id}/timeline/renders', { path: { project_id: tl.project_id } }),
    refetchInterval: q => (going(q.state.data) ? EVERY : false),
  })
  const [picked, setPicked] = useState<Readonly<Record<string, number>>>({})
  // One action per button, so asking for one does not put the other in "Queuing…".
  const send = async (body: { profile: 'full' | 'preview'; skip?: Step[]; start?: string; end?: string }) => {
    const made = await api.post('/api/projects/{project_id}/timeline/render', { path: { project_id: tl.project_id }, json: body })
    setPicked(p => ({ ...p, [body.profile]: made.id })) // the render asked for, which may be an older one the server found again
    await queryClient.invalidateQueries({ queryKey: keys.timelineRenders(tl.project_id) })
  }
  const preview = useAsyncAction(send)
  const full = useAsyncAction(send)
  const latest = (rows: readonly TimelineRender[], profile: string) =>
    rows.find(r => r.id === picked[profile] && r.profile === profile) ?? rows.find(r => r.profile === profile)
  const skip = STEPS.map(([k]) => k).filter(k => !steps.has(k))
  const shown = span ? `${format.runningTime(Number(span.start))} to ${format.runningTime(Number(span.end))}` : 'all of it'

  return (
    <section aria-labelledby="timeline-file" className="grid max-w-2xl gap-4">
      <h2 id="timeline-file" className="type-heading">
        Preview and render
      </h2>
      <p className="type-body-sm text-muted-foreground">
        Both cut the shots from the tapes by the same pipeline: the preview is small and quick, the render is the file at full size with
        every step.
      </p>
      <fieldset className="grid gap-2">
        <legend className="type-label">Steps in the preview</legend>
        <div className="flex flex-wrap gap-4">
          {STEPS.map(([key, label]) => (
            <Checkbox
              key={key}
              label={label}
              checked={steps.has(key)}
              onCheckedChange={on => setSteps(s => new Set(on ? [...s, key] : [...s].filter(k => k !== key)))}
            />
          ))}
        </div>
      </fieldset>
      <div className="flex flex-wrap items-center gap-3">
        <AsyncButton
          variant="outline"
          disabled={empty}
          phase={preview.phase}
          error={preview.error}
          labels={{ idle: `Preview ${shown}`, pending: 'Queuing…', done: 'Queued' }}
          onClick={() => void preview.run({ profile: 'preview', skip, ...(span ?? {}) })}
        />
        <AsyncButton
          variant="default"
          disabled={empty}
          phase={full.phase}
          error={full.error}
          labels={{ idle: 'Render the timeline', pending: 'Queuing…', done: 'Queued' }}
          onClick={() => void full.run({ profile: 'full' })}
        />
      </div>
      {(preview.error ?? full.error) && (
        <Alert tone="danger" announce>
          {preview.error ?? full.error}
        </Alert>
      )}
      <DataView state={renders} isEmpty={() => false} skeleton={<Skeleton className="h-24 w-full" />} empty={null}>
        {rows =>
          (['preview', 'full'] as const).map(profile => {
            const r = latest(rows, profile)
            return r ? <Result key={profile} render={r} current={r.revision_id === tl.revision} /> : null
          })
        }
      </DataView>
    </section>
  )
}

function Result({ render, current }: { render: TimelineRender; current: boolean }) {
  const name = render.profile === 'full' ? 'Render' : 'Preview'
  return (
    <div className="grid gap-2">
      {render.state === 'done' && render.url ? (
        <>
          <div className="flex flex-wrap items-center gap-3">
            <Status tone={current ? 'success' : 'warning'}>{current ? name : `${name} of an earlier state`}</Status>
            <p className="type-body-sm text-muted-foreground">{describeTimelineRender(render)}</p>
          </div>
          <MediaPlayer label={`Play the ${name.toLowerCase()}`} kind="video" src={api.url(render.url)} className="w-full max-w-2xl" />
          <div>
            <ButtonLink href={api.url(render.url)} download variant="outline">
              {`Download the ${name.toLowerCase()}`}
            </ButtonLink>
          </div>
        </>
      ) : (
        <JobStatus
          label={`${name} of the timeline`}
          running={render.state === 'queued' || render.state === 'running'}
          words={{ running: render.state === 'queued' ? 'Waiting' : 'Rendering', finished: 'Done', failed: 'Failed' }}
          summary={describeTimelineRender(render)}
          failed={render.state === 'failed'}
          cancelled={render.state === 'cancelled'}
        />
      )}
    </div>
  )
}
