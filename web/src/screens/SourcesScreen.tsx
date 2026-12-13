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
  AlertDialog,
  AsyncButton,
  BulkBar,
  Button,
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
  useExpanded,
  useLoad,
  WorkflowSummary,
} from 'strata-react'
import { allRuns, api, FINISHED, keys, type ProjectDetail, type Source, type SourceGroup, type Video, type WorkflowRun } from '../api'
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

/** A row in the Sources table: either a single source, or a logical group of split video parts collapsed into one row. */
export type SourceRow =
  | { kind: 'single'; key: string; source: Source }
  | { kind: 'group'; key: string; group: SourceGroup; members: Source[] }

/** Collapse project members that share a `SourceGroup` (with 2+ parts in this project) into one row at the first part's position. */
export function buildSourceRows(members: Source[], groups: SourceGroup[]): SourceRow[] {
  const byId = new Map(members.map(m => [m.id, m]))
  const groupById = new Map(groups.map(g => [g.id, g]))
  const emitted = new Set<number>()
  const rows: SourceRow[] = []
  for (const m of members) {
    const g = m.group_id != null ? groupById.get(m.group_id) : undefined
    const parts = g ? g.source_ids.flatMap(id => byId.get(id) ?? []) : []
    if (g && parts.length >= 2) {
      if (emitted.has(g.id)) continue
      emitted.add(g.id)
      rows.push({ kind: 'group', key: `group:${g.id}`, group: g, members: parts })
    } else {
      rows.push({ kind: 'single', key: `source:${m.id}`, source: m })
    }
  }
  return rows
}

function rowName(row: SourceRow): string {
  return row.kind === 'group' ? row.group.name : row.source.name
}

export function rowDuration(row: SourceRow): number | null {
  if (row.kind === 'single') return row.source.duration
  let total = 0
  for (const m of row.members) {
    if (m.duration === null) return null
    total += m.duration
  }
  return total
}

export function rowSize(row: SourceRow): number {
  if (row.kind === 'single') return row.source.size
  // Deduplicate by file path so split parts of one file count its size once, while distinct grouped files sum.
  const seen = new Set<string>()
  let total = 0
  for (const m of row.members) {
    if (seen.has(m.path)) continue
    seen.add(m.path)
    total += m.size
  }
  return total
}

export function rowWorstRun(row: SourceRow, runs: Map<number, WorkflowRun> | null): WorkflowRun | null {
  if (row.kind === 'single') return runs?.get(row.source.id) ?? null
  let worst: WorkflowRun | null = null
  let worstRank = Number.POSITIVE_INFINITY
  for (const m of row.members) {
    const r = runs?.get(m.id)
    if (!r) continue
    const rank = NEEDS.indexOf(summariseWorkflow(r.stages, { running: isWorkflowRunning(r, FINISHED) }).state)
    if (rank < worstRank) {
      worstRank = rank
      worst = r
    }
  }
  return worst
}

function columnsFor(runs: Map<number, WorkflowRun> | null, projectId: number): Column<SourceRow>[] {
  return [
    {
      key: 'name',
      header: 'Name',
      value: rowName,
      cell: row =>
        row.kind === 'group' ? (
          <span>
            <TextLink to={`/projects/${projectId}/sources/${row.members[0].id}`}>{row.group.name}</TextLink>{' '}
            <span className="type-body-sm text-muted-foreground">({format.count(row.members.length, 'part')})</span>
          </span>
        ) : (
          <span title={row.source.path}>
            <TextLink to={`/projects/${projectId}/sources/${row.source.id}`}>{row.source.name}</TextLink>
          </span>
        ),
      truncate: true,
    },
    { key: 'length', header: 'Length', numeric: true, value: rowDuration, cell: row => format.runningTime(rowDuration(row)) },
    {
      key: 'kind',
      header: 'Type',
      value: row => (row.kind === 'group' ? KIND_WORDS.video : KIND_WORDS[row.source.kind]),
    },
    {
      key: 'picture',
      header: 'Picture',
      value: row => {
        const s = row.kind === 'group' ? row.members[0] : row.source
        return describePicture(s.video, s.kind)
      },
      missing: 'None',
    },
    {
      key: 'size',
      header: 'Size',
      numeric: true,
      value: rowSize,
      cell: row => format.bytes(rowSize(row)),
    },
    {
      key: 'analysis',
      header: 'Analysis',
      value: row => {
        const run = rowWorstRun(row, runs)
        return run ? NEEDS.indexOf(summariseWorkflow(run.stages, { running: isWorkflowRunning(run, FINISHED) }).state) : null
      },
      // Called only for a row whose `value` is not null (DataTable shows the dash for the rest), so the run is there.
      cell: row => {
        const run = rowWorstRun(row, runs) as WorkflowRun
        return <WorkflowSummary stages={run.stages} running={isWorkflowRunning(run, FINISHED)} words={{ running: 'Analysing' }} />
      },
    },
    {
      key: 'added',
      header: 'Added',
      value: row => new Date(row.kind === 'group' ? row.members[0].added : row.source.added),
      cell: row => format.date(row.kind === 'group' ? row.members[0].added : row.source.added),
      className: 'whitespace-nowrap',
    },
  ]
}

function RemovePartButton({ groupId, sourceId, onRemoved }: { groupId: number; sourceId: number; onRemoved: () => Promise<void> }) {
  const removePart = useAsyncAction(async () => {
    await api.delete('/api/source-groups/{group_id}/members/{source_id}', {
      path: { group_id: groupId, source_id: sourceId },
    })
    await onRemoved()
  })
  return (
    <AsyncButton
      size="sm"
      variant="ghost"
      phase={removePart.phase}
      error={removePart.error}
      labels={{ idle: 'Remove from group', pending: 'Removing…', done: 'Removed', error: 'Try again' }}
      onClick={() => void removePart.run()}
    />
  )
}

function GroupPartsDetail({
  group,
  members,
  runs,
  projectId,
}: {
  group: SourceGroup
  members: Source[]
  runs: Map<number, WorkflowRun> | null
  projectId: number
}) {
  const queryClient = useQueryClient()
  const invalidate = async () => {
    await queryClient.invalidateQueries({ queryKey: keys.sources })
    await queryClient.invalidateQueries({ queryKey: keys.projects })
    await queryClient.invalidateQueries({ queryKey: keys.sourceGroup(group.id) })
  }
  const ungroup = useAsyncAction(async () => {
    await api.delete('/api/source-groups/{group_id}', { path: { group_id: group.id } })
    await invalidate()
  })
  return (
    <div className="grid gap-3 py-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="type-body-sm text-muted-foreground">
          {format.count(members.length, 'part')} grouped under {group.name}
        </span>
        <AsyncButton
          size="sm"
          variant="outline"
          phase={ungroup.phase}
          error={ungroup.error}
          labels={{ idle: 'Ungroup', pending: 'Ungrouping…', done: 'Ungrouped', error: 'Try again' }}
          onClick={() => void ungroup.run()}
        />
      </div>
      <ol aria-label={`Parts of ${group.name}`} className="grid gap-2">
        {members.map((m, i) => {
          const run = runs?.get(m.id)
          const clipLabel =
            m.clip_start != null || m.clip_end != null
              ? `${format.runningTime(m.clip_start ?? 0)}–${m.clip_end != null ? format.runningTime(m.clip_end) : 'end'}`
              : null
          return (
            <li key={m.id} className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 type-body-sm">
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                <TextLink to={`/projects/${projectId}/sources/${m.id}`}>
                  Part {i + 1}: {m.name}
                </TextLink>
                {m.duration != null && <span className="tabular-nums text-muted-foreground">{format.runningTime(m.duration)}</span>}
                {clipLabel && <span className="tabular-nums text-muted-foreground">({clipLabel})</span>}
                {run && <WorkflowSummary stages={run.stages} running={isWorkflowRunning(run, FINISHED)} words={{ running: 'Analysing' }} />}
              </div>
              {members.length > 2 && <RemovePartButton groupId={group.id} sourceId={m.id} onRemoved={invalidate} />}
            </li>
          )
        })}
      </ol>
    </div>
  )
}

/** Each tape's run through its pipeline, read again while any runs. A read of its own: a slow one never holds the list. */
export function useRuns() {
  return useLoad({ queryKey: keys.runs, queryFn: allRuns, refetchInterval: q => followRuns(q.state.data) })
}

function GroupSelectionButton({ sourceIds, canGroup, onGrouped }: { sourceIds: number[]; canGroup: boolean; onGrouped: () => void }) {
  const queryClient = useQueryClient()
  const groupAction = useAsyncAction(async () => {
    await api.post('/api/source-groups', { json: { source_ids: sourceIds } })
    onGrouped()
    await queryClient.invalidateQueries({ queryKey: keys.sources })
    await queryClient.invalidateQueries({ queryKey: keys.projects })
  })
  return (
    <AsyncButton
      size="sm"
      variant="default"
      disabled={!canGroup}
      phase={groupAction.phase}
      error={groupAction.error}
      labels={{
        idle: `Group ${format.count(sourceIds.length, 'source')}`,
        pending: 'Grouping…',
        done: 'Grouped',
        error: 'Try again',
      }}
      onClick={() => void groupAction.run()}
    />
  )
}

function RemoveSelectionButton({
  projectId,
  projectName,
  sourceIds,
  onRemoved,
}: {
  projectId: number
  projectName: string
  sourceIds: number[]
  onRemoved: () => void
}) {
  const queryClient = useQueryClient()
  const countLabel = format.count(sourceIds.length, 'source')
  const removeSelected = async () => {
    let removed = 0
    try {
      for (const sourceId of sourceIds) {
        await api.delete('/api/projects/{project_id}/sources/{source_id}', {
          path: { project_id: projectId, source_id: sourceId },
        })
        removed += 1
      }
      onRemoved()
    } finally {
      if (removed > 0) {
        await queryClient.invalidateQueries({ queryKey: keys.project(projectId) })
        await queryClient.invalidateQueries({ queryKey: keys.projects })
        await queryClient.invalidateQueries({ queryKey: keys.sources })
        await queryClient.invalidateQueries({ queryKey: keys.runs })
      }
    }
  }
  return (
    <AlertDialog
      title={`Remove ${countLabel} from ${projectName}?`}
      description="This removes the selected footage from this project. Your media files on disk are not deleted."
      confirm={`Remove ${countLabel}`}
      onConfirm={removeSelected}
      trigger={
        <Button size="sm" variant="outline">
          Remove from project
        </Button>
      }
    />
  )
}

export function SourcesPanel({ project }: { project: ProjectDetail }) {
  const runs = useRuns()
  const known = runs.status === 'ready' ? runs.data : null
  const rows = useMemo(() => buildSourceRows(project.members, project.source_groups), [project.members, project.source_groups])
  const columns = useMemo(() => columnsFor(known, project.id), [known, project.id])
  const expanded = useExpanded()
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const { activeSelected, selectedIds, allSelectedVideo } = useMemo(() => {
    const active = new Set<string>()
    const ids: number[] = []
    let allVideo = true
    for (const row of rows) {
      if (!selected.has(row.key)) continue
      active.add(row.key)
      if (row.kind === 'group') {
        ids.push(...row.members.map(m => m.id))
      } else {
        ids.push(row.source.id)
        if (row.source.kind !== 'video') allVideo = false
      }
    }
    return { activeSelected: active, selectedIds: ids, allSelectedVideo: allVideo }
  }, [rows, selected])
  const videoRowCount = rows.filter(r => r.kind === 'group' || r.source.kind === 'video').length
  const hasSelection = activeSelected.size > 0
  return (
    <div className="grid gap-8">
      <UploadFootage projectId={project.id} />
      <AddSource projectId={project.id} primary={!hasSelection} />
      <section aria-labelledby="footage" className="grid gap-3">
        <h2 id="footage" className="type-heading">
          Footage
        </h2>
        {runs.status === 'error' && (
          <div role="alert">
            <LoadError message={`Each tape’s analysis could not be read: ${runs.message}`} retry={runs.retry} />
          </div>
        )}
        {hasSelection && (
          <BulkBar count={selectedIds.length} noun="source" onClear={() => setSelected(new Set())}>
            {videoRowCount >= 2 && (
              <GroupSelectionButton
                sourceIds={selectedIds}
                canGroup={activeSelected.size >= 2 && allSelectedVideo}
                onGrouped={() => setSelected(new Set())}
              />
            )}
            <RemoveSelectionButton
              projectId={project.id}
              projectName={project.name}
              sourceIds={selectedIds}
              onRemoved={() => setSelected(new Set())}
            />
          </BulkBar>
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
            rows={rows}
            rowKey={r => r.key}
            sortParam="sort"
            selection={{
              selected: activeSelected,
              onChange: setSelected,
              rowLabel: rowName,
            }}
            expansion={{
              ...expanded,
              rowLabel: r => `Parts of ${rowName(r)}`,
              isExpandable: r => r.kind === 'group',
              detail: r => {
                const g = r as Extract<SourceRow, { kind: 'group' }>
                return <GroupPartsDetail group={g.group} members={g.members} runs={known} projectId={project.id} />
              },
            }}
          />
        )}
      </section>
    </div>
  )
}

/** Add a file by its path on the server's disk. Its own component so typing does not re-render the table. */
export function AddSource({ projectId, primary = true }: { projectId: number; primary?: boolean }) {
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
            variant={primary ? 'default' : 'outline'}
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
