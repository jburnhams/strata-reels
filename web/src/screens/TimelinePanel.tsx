// The one question: "What am I putting together from this project's footage, and how does it play?" A project has one
// timeline (src/app/timelines.py, docs/overview.md §6d): shots, each a stretch of one tape placed in time, some grouped
// because they were added together (a chapter, a scene) or by the person. This is its editor: the project's tapes' chapters,
// scenes and shots to add from, the preview of what is on the timeline, and the timeline itself to move, trim, group and delete on.
//
// - Every edit is its own saved revision (the server's history): the screen holds the revision it showed (`base`) and a
//   save made on an older one is refused (409), so two windows do not overwrite each other; the screen then reads again and
//   says so. There is no unsaved state to lose, so there is no Save button; History lists the saved states, and Go back saves
//   one of them again as the newest.
// - Adding copies the chapter's, scene's or shot's exact range, so later regrouping of the tape does not move what is cut.
// - The preview is strata-react's EditListPlayer over the shots in timeline order; a gap between shots is skipped, not played.
//   Below the timeline, Preview and render make the same edit as a file by the server's pipeline (`TimelineRenders`).
// - A group moves, selects and deletes as one (Timeline `groups`); Alt on a member acts on that shot alone. Grouping and
//   ungrouping act on the selection.
// - Layout is plain panes in a grid, not a Workspace: v1 has one editing view and no pane the person would resize or fold yet.
import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { Eye, EyeOff, Monitor, Volume2, VolumeX } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Alert,
  AsyncButton,
  Button,
  Checkbox,
  type Column,
  currentTimeOf,
  DataTable,
  DataView,
  EditListPlayer,
  type EditListState,
  EmptyState,
  Field,
  format,
  NativeSelect,
  noGroupOverlap,
  type Phase,
  RowAction,
  Skeleton,
  Slider,
  Switch,
  Timeline,
  type TimelineChange,
  type TimelineItem,
  type TimelineLane,
  TimelineZoomControls,
  ToggleGroup,
  useAsyncAction,
  useLoad,
  useTimelineZoom,
} from 'strata-react'
import { type AlignTimeline, api, keys, type ProjectDetail, type Scenes, type Step, type TimelineEdit, type TimelineState } from '../api'
import { ExportStillButton } from '../components/ExportStillButton'
import { parseAspectRatio } from '../components/ProjectAspectSelect'
import { FilterPanel } from './FilterPanel'
import {
  filterEditOfChange,
  filterItems,
  filterOfItem,
  isFilterItem,
  lanesWithFilters,
  readFilters,
  validateFilterChange,
} from './filterDoc'
import { aspectNumber } from './ReelScreen'
import { chapterName, frameRate } from './TapeScreen'
import { TimelinePreview } from './TimelinePreview'
import { TimelineRenders, windowOf } from './TimelineRenders'
import {
  type DocShot,
  type DocStem,
  editOfChange,
  groupStart,
  groupsOf,
  lanesOf,
  lengthOf,
  mainAudioEnabled,
  readDoc,
  seconds,
  shotDomain,
  shotLane,
  shotLaneId,
  shotNormalize,
  shotOfItem,
  stemEnabled,
  stemLabel,
  stemNormalize,
  text,
  timelineTimeOf,
  toggleStemOnShot,
  updateStemOnShot,
  validateShotChange,
  videoEnabled,
} from './timelineDoc'

const fetchStems = (sourceId: number) => api.get('/api/sources/{source_id}/stems', { path: { source_id: sourceId } })

export function TimelinePanel({ project }: { project: ProjectDetail }) {
  const load = useLoad({
    queryKey: keys.timeline(project.id),
    queryFn: () => api.get('/api/projects/{project_id}/timeline', { path: { project_id: project.id } }),
  })
  return (
    <DataView
      state={load}
      isEmpty={() => false}
      skeleton={<Skeleton className="h-64 w-full" />}
      empty={<EmptyState title="No timeline">The project has no timeline.</EmptyState>}
    >
      {tl => <Editor project={project} tl={tl} />}
    </DataView>
  )
}

function Editor({ project, tl }: { project: ProjectDetail; tl: TimelineState }) {
  const queryClient = useQueryClient()
  const doc = useMemo(() => readDoc(tl.doc), [tl.doc])
  const nameOf = useMemo(() => {
    const names = new Map(project.members.map(m => [m.id, m.name]))
    return (id: number) => names.get(id) ?? `Tape ${id}`
  }, [project.members])
  const groups = useMemo(() => groupsOf(doc), [doc])
  const filters = useMemo(() => readFilters(tl.doc), [tl.doc])
  const filterById = useMemo(() => new Map(filters.map(f => [f.id, f])), [filters])
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set())
  const [position, setPosition] = useState(0)
  const [activeVideoLane, setActiveVideoLane] = useState<number | null>(null)
  const [unfoldedLanes, setUnfoldedLanes] = useState<ReadonlySet<string>>(() => new Set())
  const [alignReport, setAlignReport] = useState<AlignTimeline | null>(null)
  const [liveSubPct, setLiveSubPct] = useState<number | null>(null)
  const [liveGains, setLiveGains] = useState<Record<string, number>>({})
  const [liveNorms, setLiveNorms] = useState<Record<string, boolean>>({})
  const editQueueRef = useRef<Promise<void>>(Promise.resolve())
  const genRef = useRef(new Map<string, number>())
  const timelineWrapRef = useRef<HTMLDivElement | null>(null)
  const [trackWidth, setTrackWidth] = useState(0)
  const [autoFit, setAutoFit] = useState(true)
  // Room past the last shot, or nothing could be moved later: the axis is always a little longer than the edit.
  const end = Math.max(tl.duration_seconds + 30, 60)
  const fitWidth = trackWidth > 0 ? trackWidth : 900
  const zoom = useTimelineZoom({ initial: fitWidth / end, min: 0.02, max: 120 })
  const player = useRef<EditListState | null>(null)

  const levelsQuery = useQuery({
    queryKey: ['timeline-levels', project.id, tl.revision],
    queryFn: () => api.get('/api/projects/{project_id}/timeline/levels', { path: { project_id: project.id } }),
    enabled: doc.shots.length > 0,
  })
  const hasVisionMixer = filters.some(f => f.kind === 'visionmixer')
  const projectAspect = parseAspectRatio(project.aspect_ratio)
  const visionMixQuery = useQuery({
    queryKey: ['timeline-visionmixer', project.id, tl.revision, project.aspect_ratio ?? ''],
    queryFn: () => api.get('/api/projects/{project_id}/timeline/visionmixer', { path: { project_id: project.id } }),
    enabled: hasVisionMixer || projectAspect !== undefined,
  })

  const uniqueSources = useMemo(() => [...new Set(doc.shots.map(s => s.source_id))], [doc.shots])
  const stemsQueries = useQueries({
    queries: uniqueSources.map(sourceId => ({
      queryKey: keys.stems(sourceId),
      queryFn: fetchStems.bind(null, sourceId),
    })),
  })
  const availableStemsBySource = useMemo(() => {
    const map = new Map<number, string[]>()
    uniqueSources.forEach((sourceId, i) => {
      const d = stemsQueries[i]?.data
      if (d?.ready) {
        map.set(sourceId, [...d.stems.map(s => s.name), ...d.speaker_tracks.map(t => t.name)])
      }
    })
    return map
  }, [uniqueSources, stemsQueries])

  // A save's answer is the new timeline; read it in, and read the history again. A refused save (another window saved first,
  // 409) reads the timeline again, so the next edit names the revision that is there.
  // The revision the next edit names: the newest one saved here, which several edits in a row (deleting a group, then a shot)
  // need before the screen has drawn again.
  const revision = useRef(tl.revision)
  revision.current = tl.revision
  const saved = async (next: TimelineState) => {
    revision.current = next.revision
    queryClient.setQueryData(keys.timeline(project.id), next)
    await queryClient.invalidateQueries({ queryKey: keys.timelineSteps(project.id) })
  }
  const post = async (edit: TimelineEdit) =>
    saved(
      await api.post('/api/projects/{project_id}/timeline/edit', {
        path: { project_id: project.id },
        json: { name: 'Group', shots: [], ...edit, base: revision.current },
      }),
    )
  const onError = () => {
    setAlignReport(null)
    void queryClient.invalidateQueries({ queryKey: keys.timeline(project.id) })
  }
  const send = useAsyncAction(post, { onError })
  const commitLive = useCallback(
    (key: string, apply: () => void, clear: () => void, edit: TimelineEdit) => {
      const g = (genRef.current.get(key) ?? 0) + 1
      genRef.current.set(key, g)
      apply()
      const run = async () => {
        await send.run(edit)
        if (genRef.current.get(key) === g) clear()
      }
      editQueueRef.current = editQueueRef.current.then(run, run)
    },
    [send],
  )
  const setLiveGainKeys = useCallback((trackIds: string[], db: number | null) => {
    setLiveGains(prev => {
      const next = { ...prev }
      for (const id of trackIds) {
        if (db === null) delete next[id]
        else next[id] = db
      }
      return next
    })
  }, [])
  const setLiveNormKeys = useCallback((trackIds: string[], norm: boolean | null) => {
    setLiveNorms(prev => {
      const next = { ...prev }
      for (const id of trackIds) {
        if (norm === null) delete next[id]
        else next[id] = norm
      }
      return next
    })
  }, [])
  const commitGain = useCallback(
    (trackIds: string[], db: number, edit: TimelineEdit) =>
      commitLive(
        `g:${trackIds[0]}`,
        () => setLiveGainKeys(trackIds, db),
        () => setLiveGainKeys(trackIds, null),
        edit,
      ),
    [commitLive, setLiveGainKeys],
  )
  const commitNorm = useCallback(
    (trackIds: string[], checked: boolean, edit: TimelineEdit) =>
      commitLive(
        `n:${trackIds[0]}`,
        () => setLiveNormKeys(trackIds, checked),
        () => setLiveNormKeys(trackIds, null),
        edit,
      ),
    [commitLive, setLiveNormKeys],
  )
  const add = useAsyncAction(
    async (source_id: number, kind: 'chapter' | 'scene' | 'shot' | 'source', index: number) => {
      await saved(
        await api.post('/api/projects/{project_id}/timeline/add', {
          path: { project_id: project.id },
          json: { base: revision.current, source_id, kind, index },
        }),
      )
    },
    { onError },
  )
  const addAll = useAsyncAction(
    async () => {
      await saved(
        await api.post('/api/projects/{project_id}/timeline/add-all', {
          path: { project_id: project.id },
          json: { base: revision.current, stack: true },
        }),
      )
    },
    { onError },
  )
  const alignAudio = useAsyncAction(
    async (referenceShotId: string) => {
      const res = await api.post('/api/projects/{project_id}/timeline/align', {
        path: { project_id: project.id },
        json: { base: revision.current, reference_shot_id: referenceShotId },
      })
      await saved(res.timeline)
      setAlignReport(res)
    },
    { onError },
  )

  const byId = useMemo(() => new Map(doc.shots.map(s => [s.id, s])), [doc.shots])
  const onItemChange = (id: string, next: TimelineChange) => {
    const f = isFilterItem(id) ? filterById.get(filterOfItem(id)) : undefined
    if (f) return void send.run(filterEditOfChange(f, next))
    // Every item the Timeline reports is one of `doc.shots`, so the shot is there.
    void send.run(editOfChange(byId.get(id) as DocShot, next, doc.shots))
  }
  const onGroupMove = (groupId: string, by: number) => {
    void send.run({ op: 'move', group: groupId, at: text(groupStart(doc, groupId) + by) })
  }
  // A group goes with its own edit (the server's delete takes one), the lone shots with another. One action, so a refusal stops
  // the rest and shows its sentence instead of being cleared by the next request.
  const remove = useAsyncAction(async (all: string[]) => {
    const gone = all.filter(isFilterItem).map(filterOfItem)
    if (gone.length) await post({ op: 'filter_delete', filters: gone })
    const ids = all.filter(i => !isFilterItem(i))
    const whole = doc.groups.filter(g => g.members.every(m => ids.includes(m))).map(g => g.id)
    const inGroups = new Set(doc.groups.filter(g => whole.includes(g.id)).flatMap(g => g.members))
    const single = ids.filter(i => !inGroups.has(i))
    for (const g of whole) await post({ op: 'delete', group: g })
    if (single.length) await post({ op: 'delete', shots: single })
    setSelected(new Set())
  })
  // A filter already gone (deleted from the panel, which leaves its bar in the selection until the next choice) is not
  // deleted twice: the server refuses an id it no longer has.
  const onDelete = (ids: string[]) => void remove.run(ids.filter(i => !isFilterItem(i) || filterById.has(filterOfItem(i))))
  const error = send.error ?? add.error ?? addAll.error ?? alignAudio.error ?? remove.error
  const refAudio = useMemo(() => {
    const refId = doc.subtract_audio?.reference_shot_id
    return (refId ? doc.shots.find(s => s.id === refId) : undefined) ?? doc.shots.find(s => shotDomain(s) === 'audio')
  }, [doc.shots, doc.subtract_audio?.reference_shot_id])
  // A filter's bar is chosen on its own: the shots chosen, the filter chosen, and what the Timeline shows chosen are three views of one set.
  const shotsChosen = [...selected].filter(i => !isFilterItem(i))
  const filterChosen = [...selected].filter(isFilterItem).map(filterOfItem)
  const chosen = shotsChosen
  const one = chosen.length === 1 ? byId.get(chosen[0] as string) : undefined
  const chosenGroups = doc.groups.filter(g => g.members.some(m => selected.has(m)))
  const primaryShots = useMemo(() => doc.shots.filter(s => shotDomain(s) === 'video' && shotLane(s) === 0), [doc.shots])
  const videoNums = useMemo(
    () => [...new Set(doc.shots.filter(s => shotDomain(s) === 'video').map(shotLane))].sort((a, b) => a - b),
    [doc.shots],
  )
  const audioNums = useMemo(
    () => [...new Set(doc.shots.filter(s => shotDomain(s) === 'audio').map(shotLane))].sort((a, b) => a - b),
    [doc.shots],
  )
  const useMultiTrack =
    hasVisionMixer ||
    projectAspect !== undefined ||
    videoNums.length > 1 ||
    videoNums.some(n => n > 0) ||
    audioNums.length > 0 ||
    doc.shots.some(s => s.mute !== undefined || s.video_mute || s.stems.length > 0)

  const { groupedLanes, items } = useMemo(() => {
    if (doc.shots.length === 0) return { groupedLanes: lanesOf(doc), items: [] as TimelineItem[] }
    const groupOf = new Map<string, string>()
    for (const g of doc.groups) for (const m of g.members) groupOf.set(m, g.id)
    const builtLanes: TimelineLane[] = []
    const builtItems: TimelineItem[] = []
    const iconBtn = (label: string, active: boolean, icon: React.ReactNode, onClick: () => void) => (
      <button
        type="button"
        aria-label={label}
        aria-pressed={active}
        onClick={onClick}
        className={`inline-flex size-6 items-center justify-center rounded-control border transition-state ${
          active
            ? 'border-accent/50 bg-accent/15 text-foreground hover:bg-accent/25'
            : 'border-border bg-transparent text-muted-foreground hover:bg-muted hover:text-foreground'
        }`}
      >
        {icon}
      </button>
    )

    const mixControls = (
      volLabel: string,
      normLabel: string,
      gainDb: number,
      normalized: boolean,
      onGain: (db: number) => void,
      onNorm: (next: boolean) => void,
    ) => (
      <span className="ml-1 inline-flex items-center gap-1.5">
        <input
          type="range"
          aria-label={volLabel}
          min={-24}
          max={12}
          step={1}
          value={Math.round(gainDb)}
          onChange={e => onGain(Number(e.target.value))}
          className="w-16 accent-accent"
        />
        <span className="type-caption w-9 text-right tabular-nums text-muted-foreground">
          {Math.round(gainDb) > 0 ? `+${Math.round(gainDb)}` : Math.round(gainDb)} dB
        </span>
        <label className="type-caption inline-flex items-center gap-1 text-muted-foreground">
          <input
            type="checkbox"
            aria-label={normLabel}
            checked={normalized}
            onChange={e => onNorm(e.target.checked)}
            className="size-3.5 accent-accent"
          />
          Norm
        </label>
      </span>
    )

    const addStemLanes = (laneId: string, parentLabel: string, laneShots: DocShot[]) => {
      const stemNames = [
        ...new Set(laneShots.flatMap(s => [...(availableStemsBySource.get(s.source_id) ?? []), ...s.stems.map(t => t.stem)])),
      ]
      for (const st of stemNames) {
        const subId = `stem:${laneId}:${st}`
        const lead = laneShots[0] as DocShot
        const isOn = stemEnabled(lead, st)
        const trackIds = laneShots.map(s => `${s.id}:${st}`)
        const entry = lead.stems.find(t => t.stem === st)
        const curGain = liveGains[trackIds[0] as string] ?? entry?.gain_db ?? 0
        const curNorm = liveNorms[trackIds[0] as string] ?? stemNormalize(entry)
        builtLanes.push({
          id: subId,
          label: stemLabel(st),
          parent: laneId,
          header: (
            <span className="flex flex-wrap items-center gap-1">
              {iconBtn(
                isOn ? `Disable ${stemLabel(st)} on ${parentLabel}` : `Enable ${stemLabel(st)} on ${parentLabel}`,
                isOn,
                isOn ? <Volume2 className="size-3.5" aria-hidden="true" /> : <VolumeX className="size-3.5" aria-hidden="true" />,
                () =>
                  void send.run({
                    op: 'audio',
                    shots: laneShots.map(s => s.id),
                    mute: !mainAudioEnabled(lead),
                    stems: toggleStemOnShot(lead, st),
                  }),
              )}
              {mixControls(
                `${stemLabel(st)} volume on ${parentLabel}`,
                `Normalise ${stemLabel(st)} on ${parentLabel}`,
                curGain,
                curNorm,
                db =>
                  commitGain(trackIds, db, {
                    op: 'audio',
                    shots: laneShots.map(s => s.id),
                    mute: !mainAudioEnabled(lead),
                    stems: updateStemOnShot(lead, st, { gain_db: db }),
                  }),
                checked =>
                  commitNorm(trackIds, checked, {
                    op: 'audio',
                    shots: laneShots.map(s => s.id),
                    mute: !mainAudioEnabled(lead),
                    stems: updateStemOnShot(lead, st, { normalize: checked }),
                  }),
              )}
            </span>
          ),
        })
        for (const s of laneShots) {
          const entry = s.stems.find(t => t.stem === st)
          const suffix = entry ? (entry.mute ? ' (muted)' : `, ${entry.gain_db} dB`) : ' (off)'
          builtItems.push({
            id: `${s.id}:${st}`,
            lane: subId,
            start: seconds(s.at),
            length: lengthOf(s),
            label: `${stemLabel(st)}${suffix}`,
            kind: 'audio',
          })
        }
      }
    }

    for (const n of videoNums) {
      const laneShots = doc.shots.filter(s => shotDomain(s) === 'video' && shotLane(s) === n)
      const lead = laneShots[0] as DocShot
      const laneId = shotLaneId(lead)
      const baseLabel = videoNums.length === 1 && n === 0 ? 'Video' : `Video ${String(n + 1)} · ${nameOf(lead.source_id)}`
      const isVis = videoEnabled(lead)
      const isMainOn = mainAudioEnabled(lead)
      const isFocused = activeVideoLane === n
      builtLanes.push({
        id: laneId,
        label: baseLabel,
        header: (
          <span className="flex items-center gap-1">
            {iconBtn(
              isVis ? `Disable video on ${baseLabel}` : `Enable video on ${baseLabel}`,
              isVis,
              isVis ? <Eye className="size-3.5" aria-hidden="true" /> : <EyeOff className="size-3.5" aria-hidden="true" />,
              () => void send.run({ op: 'audio', shots: laneShots.map(s => s.id), video_mute: isVis }),
            )}
            {videoNums.length > 1 &&
              iconBtn(`Show ${nameOf(lead.source_id)}`, isFocused, <Monitor className="size-3.5" aria-hidden="true" />, () =>
                setActiveVideoLane(isFocused ? null : n),
              )}
          </span>
        ),
      })
      for (const s of laneShots) {
        builtItems.push({
          id: s.id,
          lane: laneId,
          start: seconds(s.at),
          length: lengthOf(s),
          label: `${nameOf(s.source_id)} from ${format.runningTime(seconds(s.start))}`,
          kind: 'video',
          group: groupOf.get(s.id),
        })
      }
      const mainLaneId = `main-audio:${laneId}`
      const mainTrackIds = laneShots.map(s => `${s.id}:main`)
      const mainGain = liveGains[mainTrackIds[0] as string] ?? lead.gain_db
      const mainNorm = liveNorms[mainTrackIds[0] as string] ?? shotNormalize(lead)
      builtLanes.push({
        id: mainLaneId,
        label: 'Main audio',
        parent: laneId,
        header: (
          <span className="flex flex-wrap items-center gap-1">
            {iconBtn(
              isMainOn ? `Mute main audio on ${baseLabel}` : `Enable main audio on ${baseLabel}`,
              isMainOn,
              isMainOn ? <Volume2 className="size-3.5" aria-hidden="true" /> : <VolumeX className="size-3.5" aria-hidden="true" />,
              () => void send.run({ op: 'audio', shots: laneShots.map(s => s.id), mute: isMainOn }),
            )}
            {mixControls(
              `Main audio volume on ${baseLabel}`,
              `Normalise main audio on ${baseLabel}`,
              mainGain,
              mainNorm,
              db => commitGain(mainTrackIds, db, { op: 'audio', shots: laneShots.map(s => s.id), gain_db: db }),
              checked => commitNorm(mainTrackIds, checked, { op: 'audio', shots: laneShots.map(s => s.id), normalize: checked }),
            )}
          </span>
        ),
      })
      for (const s of laneShots) {
        builtItems.push({
          id: `${s.id}:main`,
          lane: mainLaneId,
          start: seconds(s.at),
          length: lengthOf(s),
          label: `${nameOf(s.source_id)} audio${mainAudioEnabled(s) ? '' : ' (muted)'}`,
          kind: 'audio',
        })
      }
      addStemLanes(laneId, baseLabel, laneShots)
    }

    for (const n of audioNums) {
      const laneShots = doc.shots.filter(s => shotDomain(s) === 'audio' && shotLane(s) === n)
      const lead = laneShots[0] as DocShot
      const laneId = shotLaneId(lead)
      const baseLabel =
        audioNums.length === 1 && n === 0 ? `Audio · ${nameOf(lead.source_id)}` : `Audio ${String(n + 1)} · ${nameOf(lead.source_id)}`
      const isMainOn = mainAudioEnabled(lead)
      const audioTrackIds = laneShots.map(s => `${s.id}:main`)
      const audioGain = liveGains[audioTrackIds[0] as string] ?? lead.gain_db
      const audioNorm = liveNorms[audioTrackIds[0] as string] ?? shotNormalize(lead)
      builtLanes.push({
        id: laneId,
        label: baseLabel,
        header: (
          <span className="flex flex-wrap items-center gap-1">
            {iconBtn(
              isMainOn ? `Mute ${baseLabel}` : `Enable ${baseLabel}`,
              isMainOn,
              isMainOn ? <Volume2 className="size-3.5" aria-hidden="true" /> : <VolumeX className="size-3.5" aria-hidden="true" />,
              () => void send.run({ op: 'audio', shots: laneShots.map(s => s.id), mute: isMainOn }),
            )}
            {mixControls(
              `Volume on ${baseLabel}`,
              `Normalise ${baseLabel}`,
              audioGain,
              audioNorm,
              db => commitGain(audioTrackIds, db, { op: 'audio', shots: laneShots.map(s => s.id), gain_db: db }),
              checked => commitNorm(audioTrackIds, checked, { op: 'audio', shots: laneShots.map(s => s.id), normalize: checked }),
            )}
          </span>
        ),
      })
      for (const s of laneShots) {
        builtItems.push({
          id: s.id,
          lane: laneId,
          start: seconds(s.at),
          length: lengthOf(s),
          label: `${nameOf(s.source_id)} from ${format.runningTime(seconds(s.start))}${mainAudioEnabled(s) ? '' : ' (muted)'}`,
          kind: 'audio',
          group: groupOf.get(s.id),
        })
      }
      addStemLanes(laneId, baseLabel, laneShots)
    }

    return { groupedLanes: builtLanes, items: builtItems }
  }, [doc, videoNums, audioNums, nameOf, availableStemsBySource, activeVideoLane, send, liveGains, liveNorms, commitGain, commitNorm])

  const lanes = useMemo(() => lanesWithFilters(groupedLanes, filters), [groupedLanes, filters])
  const foldedLanes = useMemo(() => {
    const parents = new Set(lanes.flatMap(l => (l.parent === undefined ? [] : [l.parent])))
    const out = new Set<string>()
    for (const id of parents) if (!unfoldedLanes.has(id)) out.add(id)
    return out
  }, [lanes, unfoldedLanes])
  // Exclude sub-lane items of folded parents so dragging a video snaps to other videos' edges rather than its own hidden audio bar.
  const visibleItems = useMemo(() => {
    const parentByLane = new Map(lanes.map(l => [l.id, l.parent]))
    return items.filter(i => {
      const p = parentByLane.get(i.lane)
      return p === undefined || !foldedLanes.has(p)
    })
  }, [items, lanes, foldedLanes])
  const allItems = useMemo(() => [...visibleItems, ...filterItems(filters)], [visibleItems, filters])
  const snapPoints = useMemo(() => [0], [])
  const onFoldChange = useCallback((laneId: string, isFolded: boolean) => {
    setUnfoldedLanes(prev => {
      const next = new Set(prev)
      if (isFolded) next.delete(laneId)
      else next.add(laneId)
      return next
    })
  }, [])

  useEffect(() => {
    const wrap = timelineWrapRef.current as HTMLDivElement
    const ruler = wrap.querySelector('[data-ruler]') as HTMLElement
    const target = (ruler.parentElement as HTMLElement).parentElement as HTMLElement
    const measure = () => setTrackWidth(target.clientWidth)
    measure()
    const ro = new ResizeObserver(measure)
    ro.observe(target)
    return () => ro.disconnect()
  }, [])

  useEffect(() => {
    if (autoFit) zoom.setZoom(fitWidth / Math.max(end, 1e-6))
  }, [autoFit, fitWidth, end, zoom.setZoom])

  const clips = useMemo(
    () =>
      primaryShots.map(s => ({
        id: s.id,
        src: api.url(`/api/sources/${s.source_id}/proxy`),
        start: seconds(s.start),
        end: seconds(s.end),
        label: nameOf(s.source_id),
      })),
    [primaryShots, nameOf],
  )
  const first = project.members.find(m => m.id === primaryShots[0]?.source_id) ?? project.members[0]
  const effectiveAspect = projectAspect ?? aspectNumber(first)

  const savedSubPct = Math.round((refAudio && doc.subtract_audio?.reference_shot_id === refAudio.id ? doc.subtract_audio.amount : 0) * 100)
  const displaySubPct = liveSubPct ?? savedSubPct
  const refTrackId = refAudio ? `${refAudio.id}:main` : ''
  const displayRefGain = Math.round((refTrackId ? liveGains[refTrackId] : undefined) ?? refAudio?.gain_db ?? 0)

  return (
    <div className="grid gap-6">
      {error && (
        <Alert tone="warning" title="That edit was not saved">
          {error}
        </Alert>
      )}
      <div className="grid gap-6 xl:grid-cols-[minmax(0,22rem)_minmax(0,1fr)] xl:items-start">
        <Browser
          project={project}
          onAdd={(s, k, i) => void add.run(s, k, i)}
          addPhase={add.phase}
          addError={add.error}
          onAddAll={() => void addAll.run()}
          addAllPhase={addAll.phase}
          addAllError={addAll.error}
        />
        <section aria-label="Preview" className="grid min-w-0 gap-3">
          {useMultiTrack ? (
            <TimelinePreview
              doc={doc}
              duration={tl.duration_seconds}
              nameOf={nameOf}
              position={position}
              onPositionChange={setPosition}
              activeVideoLane={activeVideoLane}
              onActiveVideoLaneChange={setActiveVideoLane}
              aspect={effectiveAspect}
              projectId={project.id}
              subtractAmount={displaySubPct / 100}
              gainOverrides={liveGains}
              normalizeOverrides={liveNorms}
              trackLevels={levelsQuery.data?.levels}
              cleanLevels={levelsQuery.data?.clean_levels}
              targetLufs={levelsQuery.data?.target_lufs}
              visionMix={visionMixQuery.data ?? undefined}
            />
          ) : (
            <div className="grid w-full max-w-2xl gap-2">
              <EditListPlayer
                label="Preview of the timeline"
                clips={clips}
                aspect={effectiveAspect}
                fps={first ? frameRate(first) : undefined}
                playerRef={player}
                empty={<EmptyState title="Nothing on the timeline yet">Add a chapter, scene or shot from a tape on the left.</EmptyState>}
                className="w-full"
              />
              {clips.length > 0 && (
                <div className="flex justify-end">
                  <ExportStillButton
                    getUrl={() =>
                      `/api/projects/${project.id}/timeline/still?at=${timelineTimeOf(primaryShots, currentTimeOf(player)).toFixed(3)}`
                    }
                    fallbackName={`${project.name}-still.png`}
                  />
                </div>
              )}
            </div>
          )}
        </section>
      </div>
      <section aria-label="Timeline" className="grid min-w-0 gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="type-heading mr-auto">Timeline</h2>
          {refAudio && doc.shots.length > 1 && (
            <AsyncButton
              variant="outline"
              phase={alignAudio.phase}
              error={alignAudio.error}
              labels={{ idle: `Align to ${nameOf(refAudio.source_id)}`, pending: 'Aligning…', done: 'Aligned' }}
              onPress={() => void alignAudio.run(refAudio.id)}
            />
          )}
          <Button
            variant="outline"
            disabled={chosen.length < 2}
            onPress={() => void send.run({ op: 'group', shots: chosen, name: 'Group' })}
          >
            Group selection
          </Button>
          <Button
            variant="outline"
            disabled={chosenGroups.length !== 1}
            onPress={() => void send.run({ op: 'ungroup', group: chosenGroups[0]?.id })}
          >
            Ungroup
          </Button>
          <Button variant="outline" disabled={selected.size === 0} onPress={() => onDelete([...selected])}>
            Delete selection
          </Button>
          <TimelineZoomControls
            zoom={{
              zoomIn: () => {
                setAutoFit(false)
                zoom.zoomIn()
              },
              zoomOut: () => {
                setAutoFit(false)
                zoom.zoomOut()
              },
              fit: () => {
                setAutoFit(true)
                zoom.fit(fitWidth, end)
              },
            }}
          />
        </div>
        {refAudio && (
          <div className="flex flex-wrap items-center gap-6 rounded-panel border border-border bg-muted/30 px-3 py-2">
            {doc.shots.length > 1 && (
              <label className="flex items-center gap-2 text-sm">
                <span className="text-muted-foreground">Subtract {nameOf(refAudio.source_id)} from videos</span>
                <input
                  type="range"
                  aria-label={`Subtract ${nameOf(refAudio.source_id)} from videos`}
                  min={0}
                  max={100}
                  step={5}
                  value={displaySubPct}
                  onChange={e => {
                    const pct = Number(e.target.value)
                    commitLive(
                      'sub',
                      () => setLiveSubPct(pct),
                      () => setLiveSubPct(null),
                      { op: 'subtract', reference_shot_id: refAudio.id, amount: pct / 100 },
                    )
                  }}
                  className="w-32 accent-accent"
                />
                <span className="type-caption w-9 tabular-nums text-muted-foreground">{displaySubPct}%</span>
              </label>
            )}
            <label className="flex items-center gap-2 text-sm">
              <span className="text-muted-foreground">{nameOf(refAudio.source_id)} volume</span>
              <input
                type="range"
                aria-label={`${nameOf(refAudio.source_id)} volume`}
                min={-24}
                max={12}
                step={1}
                value={displayRefGain}
                onChange={e => {
                  const db = Number(e.target.value)
                  commitGain([`${refAudio.id}:main`], db, { op: 'audio', shots: [refAudio.id], gain_db: db })
                }}
                className="w-32 accent-accent"
              />
              <span className="type-caption w-12 tabular-nums text-muted-foreground">
                {displayRefGain > 0 ? `+${displayRefGain}` : displayRefGain} dB
              </span>
            </label>
          </div>
        )}
        {alignReport && alignReport.timeline.revision === tl.revision && (
          <Alert
            tone="info"
            title={
              alignReport.alignments.some(a => a.applied)
                ? `Aligned to ${alignReport.reference_source_name}`
                : `No confident match to ${alignReport.reference_source_name}`
            }
          >
            <ul className="grid gap-1 text-sm">
              {alignReport.alignments.map(a => (
                <li key={a.shot_id}>
                  <strong>{a.source_name}</strong>:{' '}
                  {a.applied
                    ? `${a.offset_s >= 0 ? '+' : ''}${a.offset_s.toFixed(2)}s (${a.method}, score ${a.confidence}${a.speed !== 1 ? `, speed ${a.speed.toFixed(4)}x` : ''}${a.sync_points_count > 0 ? `, ${a.sync_points_count} sync pts` : ''})`
                    : (a.detail ?? 'unchanged')}
                </li>
              ))}
            </ul>
          </Alert>
        )}
        <div ref={timelineWrapRef} className="min-w-0">
          <Timeline
            label="Project timeline"
            lanes={lanes}
            items={allItems}
            groups={groups}
            folded={foldedLanes}
            onFoldChange={onFoldChange}
            to={end}
            zoom={zoom.zoom}
            onZoomChange={z => {
              setAutoFit(false)
              zoom.setZoom(z)
            }}
            position={position}
            onPositionChange={setPosition}
            selectedIds={selected}
            // A press on a stem's bar chooses its shot: the sound is edited with the shot, below.
            onSelect={ids => setSelected(new Set(ids.map(i => (isFilterItem(i) ? i : shotOfItem(i)))))}
            validate={(id, next) => {
              const f = isFilterItem(id) ? filterById.get(filterOfItem(id)) : undefined
              if (f) return validateFilterChange(f, next)
              if (id.includes(':')) return 'Move the shot, not its sound.'
              return validateShotChange(byId.get(id) as DocShot, next)
            }}
            onItemChange={onItemChange}
            onGroupMove={onGroupMove}
            validateGroupMove={noGroupOverlap(items)}
            onDelete={onDelete}
            snap
            snapPoints={snapPoints}
            minLength={0.1}
            step={0.5}
            formatTime={format.runningTime}
            empty={<EmptyState title="Nothing on the timeline yet">Add a chapter, scene or shot from a tape.</EmptyState>}
          />
        </div>
      </section>
      <FilterPanel
        filters={filters}
        shots={doc.shots}
        chosen={filterChosen.length === 1 ? filterChosen[0] : undefined}
        shot={one?.id}
        position={position}
        phase={send.phase}
        onEdit={e => void send.run(e)}
        onChoose={id => setSelected(new Set([`fx:${id}`]))}
        projectId={project.id}
        outputAspect={effectiveAspect}
      />
      <TimelineRenders tl={tl} span={windowOf(doc.shots, selected)} empty={doc.shots.length === 0} />
      {one && (
        <Sound
          key={`${one.id}@${String(tl.revision)}`}
          shot={one}
          phase={send.phase}
          error={send.error}
          onApply={(gain_db, stems) => void send.run({ op: 'audio', shots: [one.id], gain_db, stems })}
        />
      )}
      <History
        project={project}
        tl={tl}
        onRestore={r => {
          // Shot ids come back as they were, so a chosen shot could be another shot after a later add.
          setSelected(new Set())
          void send.run({ op: 'restore', revision: r })
        }}
      />
    </div>
  )
}

type Kind = 'chapter' | 'scene' | 'shot'

/** The sound of the one chosen shot: its own mix, or instead the stems the tape was split into, each with a level and a mute. */
function Sound({
  shot,
  phase,
  error,
  onApply,
}: {
  shot: DocShot
  phase: Phase
  error: string | undefined
  onApply: (gain: number, stems: DocStem[]) => void
}) {
  const load = useLoad({
    queryKey: keys.stems(shot.source_id),
    queryFn: fetchStems.bind(null, shot.source_id),
  })
  const [gain, setGain] = useState(shot.gain_db)
  const [chosen, setChosen] = useState<Record<string, DocStem>>(Object.fromEntries(shot.stems.map(t => [t.stem, t])))
  const change = (stem: string, to: Partial<DocStem> | null) =>
    setChosen(c => {
      const { [stem]: had, ...rest } = c
      const base: DocStem = had ?? { stem, gain_db: 0, mute: false }
      return to === null ? rest : { ...rest, [stem]: { ...base, ...to } }
    })
  return (
    <section aria-label="Sound of the chosen shot" className="grid max-w-2xl gap-3">
      <h2 className="type-heading">Sound</h2>
      <Field label="Level of the shot">
        <Slider value={gain} onChange={setGain} min={-24} max={12} step={1} unit="decibel" aria-label="Level of the shot" />
      </Field>
      <DataView
        state={load}
        // A stem the shot plays that the tape no longer has is still listed (below), so it can be taken off.
        isEmpty={d => d.stems.length + d.speaker_tracks.length === 0 && Object.keys(chosen).length === 0}
        skeleton={<Skeleton className="h-24 w-full" />}
        empty={
          <EmptyState title="No stems yet">
            This shot plays the tape's own sound. Split it into speech, music and effects on the tape's Tracks tab to play those instead.
          </EmptyState>
        }
      >
        {d => (
          <fieldset className="grid gap-2">
            <legend className="type-label">Play these instead of the mix</legend>
            {stemChoices(d.stems, d.speaker_tracks, chosen).map(st => {
              const picked = chosen[st.name]
              return (
                <div key={st.name} className="flex flex-wrap items-center gap-3">
                  <Checkbox label={st.label} checked={picked !== undefined} onCheckedChange={on => change(st.name, on ? {} : null)} />
                  {picked && (
                    <>
                      <Slider
                        value={picked.gain_db}
                        onChange={v => change(st.name, { gain_db: v })}
                        min={-24}
                        max={12}
                        step={1}
                        unit="decibel"
                        aria-label={`Level of ${stemLabel(st.name)}`}
                        className="w-56"
                      />
                      <Switch label={`Mute ${stemLabel(st.name)}`} on={picked.mute} onChange={m => change(st.name, { mute: m })} />
                    </>
                  )}
                </div>
              )
            })}
          </fieldset>
        )}
      </DataView>
      <div>
        <AsyncButton
          variant="outline"
          phase={phase}
          error={error}
          labels={{ idle: 'Apply sound', pending: 'Applying…', done: 'Applied' }}
          onPress={() => onApply(gain, Object.values(chosen))}
        />
      </div>
    </section>
  )
}

/** The tape's stems, then any the shot plays that the tape does not have now (its files are gone), so those can be taken off. */
export function stemChoices(
  stems: readonly { name: string; label: string }[],
  voices: readonly { name: string; label: string }[],
  chosen: Readonly<Record<string, DocStem>>,
): { name: string; label: string }[] {
  const have = [...stems, ...voices]
  const names = new Set(have.map(h => h.name))
  return [
    ...have,
    ...Object.keys(chosen)
      .filter(n => !names.has(n))
      .map(n => ({ name: n, label: `${stemLabel(n)} (not on the tape now)` })),
  ]
}

/** What to add from: one of the project's sources, and whether to list its chapters, scenes or shots (or add all sources stacked). */
function Browser({
  project,
  onAdd,
  addPhase,
  addError,
  onAddAll,
  addAllPhase,
  addAllError,
}: {
  project: ProjectDetail
  onAdd: (source: number, kind: Kind | 'source', index: number) => void
  addPhase: Phase
  addError?: string
  onAddAll: () => void
  addAllPhase: Phase
  addAllError?: string
}) {
  const [tape, setTape] = useState(String(project.members[0]?.id ?? ''))
  const [kind, setKind] = useState<Kind>('scene')
  const id = Number(tape)
  const selectedSource = project.members.find(m => m.id === id)
  const playableCount = project.members.filter(m => m.kind === 'video' || m.kind === 'audio').length
  return (
    <section aria-label="Add from a tape" className="grid min-w-0 content-start gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="type-heading">Add from a tape</h2>
        {playableCount > 0 && (
          <AsyncButton
            variant="outline"
            size="sm"
            phase={addAllPhase}
            error={addAllError}
            labels={{ idle: 'Add all sources', pending: 'Adding…', done: 'Added' }}
            onPress={onAddAll}
          />
        )}
      </div>
      {project.members.length === 0 ? (
        <EmptyState title="No tapes yet">Add footage on the Sources tab first.</EmptyState>
      ) : (
        <>
          <NativeSelect aria-label="Tape" value={tape} onChange={e => setTape(e.target.value)}>
            {project.members.map(m => (
              <option key={m.id} value={m.id}>
                {m.name}
              </option>
            ))}
          </NativeSelect>
          {selectedSource?.kind === 'audio' ? (
            <div className="flex items-center justify-between gap-2 rounded-surface border p-3">
              <span className="type-body-sm">
                {selectedSource.duration === null ? 'Audio track' : format.runningTime(selectedSource.duration)}
              </span>
              <AsyncButton
                variant="outline"
                size="sm"
                disabled={selectedSource.duration === null}
                phase={addPhase}
                error={addError}
                labels={{ idle: 'Add audio track', pending: 'Adding…', done: 'Added' }}
                onPress={() => onAdd(id, 'source', 0)}
              />
            </div>
          ) : (
            <>
              <ToggleGroup
                label="What to add"
                value={kind}
                onChange={v => setKind(v as Kind)}
                options={[
                  { value: 'chapter', label: 'Chapters' },
                  { value: 'scene', label: 'Scenes' },
                  { value: 'shot', label: 'Shots' },
                ]}
              />
              <Pieces id={id} kind={kind} onAdd={onAdd} />
            </>
          )}
        </>
      )}
    </section>
  )
}

const CAPTION: Record<Kind, string> = { chapter: 'Chapters of the tape', scene: 'Scenes of the tape', shot: 'Shots of the tape' }

type Piece = { index: number; name: string; start: number; end: number }

/** The tape's chapters, scenes or shots as a list to add from. */
function Pieces({ id, kind, onAdd }: { id: number; kind: Kind; onAdd: (source: number, kind: Kind, index: number) => void }) {
  const load = useLoad({
    queryKey: keys.scenes(id),
    queryFn: () => api.get('/api/sources/{source_id}/scenes', { path: { source_id: id } }),
  })
  const columns = useMemo<Column<Piece>[]>(
    () => [
      { key: 'name', header: 'Name', value: p => p.index, cell: p => p.name },
      { key: 'start', header: 'At', numeric: true, value: p => p.start, cell: p => format.runningTime(p.start) },
      { key: 'length', header: 'Length', numeric: true, value: p => p.end - p.start, cell: p => format.runningTime(p.end - p.start) },
      {
        key: 'add',
        header: 'Add',
        hideHeader: true,
        cell: p => <RowAction label="Add" subject={`${kind} ${p.name}`} onClick={() => onAdd(id, kind, p.index)} />,
      },
    ],
    [id, kind, onAdd],
  )
  return (
    <DataView
      state={load}
      isEmpty={d => piecesOf(d, kind).length === 0}
      skeleton={<Skeleton className="h-40 w-full" />}
      empty={<EmptyState title={`No ${kind}s yet`}>This tape has none: its analysis has not got that far.</EmptyState>}
    >
      {d => <DataTable caption={CAPTION[kind]} columns={columns} rows={piecesOf(d, kind)} rowKey={p => String(p.index)} />}
    </DataView>
  )
}

/** The tape's chapters, scenes or shots as rows: a chapter is named by its title or name, the others by their number. */
export function piecesOf(d: Scenes, kind: Kind): Piece[] {
  if (kind === 'chapter') return (d.chapters ?? []).map(c => ({ index: c.index, name: chapterName(c), start: c.start, end: c.end }))
  if (kind === 'scene') return d.scenes.map(s => ({ index: s.index, name: `Scene ${s.index + 1}`, start: s.start, end: s.end }))
  return d.scenes.flatMap(s => s.cuts.map(c => ({ index: c.shot, name: `Shot ${c.shot + 1}`, start: c.start, end: c.end })))
}

/** The saved states, newest first; going back saves one again as the newest, so the history only grows. */
function History({ project, tl, onRestore }: { project: ProjectDetail; tl: TimelineState; onRestore: (revision: number) => void }) {
  const load = useLoad({
    queryKey: keys.timelineSteps(project.id),
    queryFn: () => api.get('/api/projects/{project_id}/timeline/revisions', { path: { project_id: project.id } }),
  })
  const columns = useMemo<Column<Step>[]>(
    () => [
      { key: 'label', header: 'What happened', value: s => s.label },
      { key: 'length', header: 'Length', numeric: true, value: s => s.duration_seconds, cell: s => format.runningTime(s.duration_seconds) },
      {
        key: 'made',
        header: 'Saved',
        value: s => new Date(s.created),
        cell: s => format.dateTime(s.created),
        className: 'whitespace-nowrap',
      },
      {
        key: 'restore',
        header: 'Go back',
        hideHeader: true,
        cell: s =>
          s.id === tl.revision ? 'Now' : <RowAction label="Go back" subject={`to: ${s.label}`} onClick={() => onRestore(s.id)} />,
      },
    ],
    [tl.revision, onRestore],
  )
  return (
    <section aria-labelledby="history" className="grid gap-3">
      <h2 id="history" className="type-heading">
        History
      </h2>
      <DataView
        state={load}
        isEmpty={d => d.length === 0}
        skeleton={<Skeleton className="h-24 w-full" />}
        empty={<EmptyState title="Nothing saved yet">Every edit is saved as it is made, and listed here.</EmptyState>}
      >
        {steps => (
          <DataTable caption="The timeline's saved states, newest first" columns={columns} rows={steps} rowKey={s => String(s.id)} />
        )}
      </DataView>
    </section>
  )
}
