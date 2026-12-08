// The Sources tab of a project (ProjectScreen), which asks "What footage does this project have to work from?" A
// source is a file the app knows by its content (src/app/sources.py): a tape transfer, a phone clip. The project's
// finding (`describeSources`) answers in a sentence (how many, how long in all); this tab is adding one: sending files (the drop zone, UploadFootage.tsx, which saves them
// in the project's folder on the server) or naming a path on the server's own disk (the one filled button, a one-field form) and the list itself.
//
// - the read is useLoad -> DataView, with a skeleton shaped like the table and an empty state that
//   teaches both ways in (the form here, `./app add` on the command line);
// - the add is useAsyncAction -> AsyncButton in `Field action=`; the server's refusal ("there is no
//   file ...") reaches the field as the error's reason, and a file already known answers 200 with
//   the same record, which the list already shows;
// - the sort is in the URL (?sort=added.desc), so a sorted table can be linked and reloaded;
// - each tape's analysis is a column in a few words (strata-react's `WorkflowSummary` over the shared
//   workflow route's list, `GET /api/workflows/tape/subjects`): analysing and on which step, failed and
//   where, the chapters waiting for the person's check, or done. It is the column that says which tape
//   needs the person, so the finding counts those too. It is a read of its own: a slow one never holds
//   the list (the column shows a dash until it answers), and it is read again while any tape's job runs.
//   When it fails, the failure says so above the table with Try again, so a dash is never read as "no
//   analysis".
import { useQueryClient } from '@tanstack/react-query'
import { type FormEvent, useMemo, useState } from 'react'
import {
  AsyncButton,
  type Column,
  DataTable,
  EmptyState,
  Field,
  format,
  Input,
  isWorkflowRunning,
  LoadError,
  summariseWorkflow,
  TextLink,
  useAsyncAction,
  useLoad,
  WorkflowSummary,
} from 'strata-react'
import { allRuns, api, FINISHED, keys, type ProjectDetail, type Source, type Video, type WorkflowRun } from '../api'
import { UploadFootage } from './UploadFootage'

/** Frames a second from ffprobe's "25/1" or "30000/1001", or null when it gave none (or 0/0). */
export function framesPerSecond(rate: string | null): number | null {
  const [num, den] = (rate ?? '').split('/').map(Number)
  return num > 0 && den > 0 ? num / den : null
}

/** "720 × 576, 25 fps, interlaced": what a person checks of a tape's picture, or null when there is no video stream. */
export function describePicture(v: Video | null, kind?: string): string | null {
  if (!v) return null
  const fps = kind === 'image' ? null : framesPerSecond(v.rate) // a still has the one frame, whatever rate ffprobe names
  const parts = [
    v.width && v.height ? `${v.width} × ${v.height}` : null,
    fps === null ? null : format.withUnit(Math.round(fps * 100) / 100, 'fps'),
    // ffprobe's field_order: progressive, or tt/bb/tb/bt for the two interlaced orders.
    kind !== 'image' && v.field_order && v.field_order !== 'progressive' && v.field_order !== 'unknown' ? 'interlaced' : null,
  ].filter(Boolean)
  return parts.length ? parts.join(', ') : null
}

/** The page's finding: how many sources and how long they run in all, then which need the person; or what to do when there are none. */
export function describeSources(sources: Source[], runs?: Map<number, WorkflowRun>): string {
  if (sources.length === 0) return 'No footage yet. Add a tape transfer or a clip below.'
  const times = sources.flatMap(s => (s.duration === null ? [] : [s.duration]))
  const length = times.length ? ` running ${format.runningTime(times.reduce((a, b) => a + b, 0))} in all` : ''
  const untimed = sources.length - times.length
  const unknown = untimed ? ` (${format.count(untimed, 'source')} of unknown length)` : ''
  const first = `${format.count(sources.length, 'source')}${length}${unknown}`
  const states = sources.flatMap(s => {
    const run = runs?.get(s.id)
    return run ? [summariseWorkflow(run.stages, { running: isWorkflowRunning(run, FINISHED) }).state] : []
  })
  const count = (state: string) => states.filter(x => x === state).length
  const need = [
    count('waiting') && `${format.count(count('waiting'), 'tape')} to check`,
    count('failed') && `${count('failed')} stopped at a failed step`,
    count('running') && `${count('running')} analysing`,
  ].filter(Boolean)
  return need.length ? `${first}; ${need.join(', ')}.` : `${first}.`
}

const KIND_WORDS: Record<string, string> = { video: 'Video', audio: 'Sound', image: 'Picture' }

/** How often the list reads the runs again while a tape's job runs. */
const FOLLOW = 5000

/** How often to read the runs again: while any tape's job is queued or running, else not at all. */
export function followRuns(runs: Map<number, WorkflowRun> | undefined): number | false {
  return [...(runs?.values() ?? [])].some(r => isWorkflowRunning(r, FINISHED)) ? FOLLOW : false
}

/** The order the analysis column sorts in: what needs the person first. */
const NEEDS = ['waiting', 'failed', 'running', 'stale', 'partial', 'ready', 'done']

function columnsFor(runs: Map<number, WorkflowRun> | null, projectId: number): Column<Source>[] {
  const runOf = (s: Source) => runs?.get(s.id) ?? null
  return [
    {
      key: 'name',
      header: 'Name',
      value: s => s.name,
      // the tape's scenes: its own page
      cell: s => (
        <span title={s.path}>
          <TextLink to={`/projects/${projectId}/sources/${s.id}`}>{s.name}</TextLink>
        </span>
      ),
      truncate: true,
    },
    { key: 'length', header: 'Length', numeric: true, value: s => s.duration, cell: s => format.runningTime(s.duration) },
    { key: 'kind', header: 'Type', value: s => KIND_WORDS[s.kind] },
    { key: 'picture', header: 'Picture', value: s => describePicture(s.video, s.kind), missing: 'None' },
    { key: 'size', header: 'Size', numeric: true, value: s => s.size, cell: s => format.bytes(s.size) },
    {
      key: 'analysis',
      header: 'Analysis',
      value: s => {
        const run = runOf(s)
        return run ? NEEDS.indexOf(summariseWorkflow(run.stages, { running: isWorkflowRunning(run, FINISHED) }).state) : null
      },
      // Called only for a row whose `value` is not null (DataTable shows the dash for the rest), so the run is there.
      cell: s => {
        const run = runOf(s) as WorkflowRun
        return <WorkflowSummary stages={run.stages} running={isWorkflowRunning(run, FINISHED)} words={{ running: 'Analysing' }} />
      },
    },
    { key: 'added', header: 'Added', value: s => new Date(s.added), cell: s => format.date(s.added), className: 'whitespace-nowrap' },
  ]
}

/** Each tape's run through its pipeline, read again while any runs. A read of its own: a slow one never holds the list. */
export function useRuns() {
  return useLoad({ queryKey: keys.runs, queryFn: allRuns, refetchInterval: q => followRuns(q.state.data) })
}

export function SourcesPanel({ project }: { project: ProjectDetail }) {
  const runs = useRuns()
  const known = runs.status === 'ready' ? runs.data : null
  const columns = useMemo(() => columnsFor(known, project.id), [known, project.id])
  return (
    <div className="grid gap-8">
      <UploadFootage projectId={project.id} />
      <AddSource projectId={project.id} />
      <section aria-labelledby="footage" className="grid gap-3">
        <h2 id="footage" className="type-heading">
          Footage
        </h2>
        {runs.status === 'error' && (
          <div role="alert">
            <LoadError message={`Each tape’s analysis could not be read: ${runs.message}`} retry={runs.retry} />
          </div>
        )}
        {project.members.length === 0 ? (
          <EmptyState title="No footage yet">
            Drop files above, name one with the form, or from the command line with{' '}
            <code className="font-mono">./app add --project {project.id} /path/to/tape.mkv</code>. A file named by its path stays where it
            is; the app reads it there.
          </EmptyState>
        ) : (
          <DataTable
            caption="Sources, in the project's order"
            columns={columns}
            rows={project.members}
            rowKey={s => String(s.id)}
            sortParam="sort"
          />
        )}
      </section>
    </div>
  )
}

/** Add a file by its path on the server's disk. Its own component so typing does not re-render the table. */
export function AddSource({ projectId }: { projectId: number }) {
  const queryClient = useQueryClient()
  const [path, setPath] = useState('')
  const add = useAsyncAction(
    async () => {
      await api.post('/api/sources', { json: { path: path.trim(), project_id: projectId } })
      setPath('')
      await queryClient.invalidateQueries({ queryKey: keys.sources })
      await queryClient.invalidateQueries({ queryKey: keys.projects })
      await queryClient.invalidateQueries({ queryKey: keys.system })
    },
    { validate: () => ({ path: path.trim() ? undefined : 'Enter the path of a media file, such as /home/ada/tapes/1994.mkv.' }) },
  )
  const onSubmit = (e: FormEvent) => {
    e.preventDefault()
    void add.run()
  }
  return (
    <form onSubmit={onSubmit} noValidate className="grid max-w-2xl gap-2">
      <Field
        label="Add footage"
        hint="The path of a video, sound or picture file on this computer. Each file is read once, to learn its length and picture."
        error={add.fieldErrors.path ?? (add.phase === 'error' ? add.error : undefined)}
        action={
          <AsyncButton
            type="submit"
            variant="default"
            phase={add.phase}
            error={add.error}
            labels={{ idle: 'Add', pending: 'Reading…', done: 'Added' }}
          />
        }
      >
        <Input
          value={path}
          onChange={e => {
            setPath(e.target.value)
            add.clearFieldError('path')
          }}
          autoComplete="off"
          spellCheck={false}
          className="font-mono"
        />
      </Field>
    </form>
  )
}
