// The mock server: MSW handlers for every endpoint the app calls, answering like a healthy server.
// One set serves the jsdom tests (Node, tests/utils/server.ts), Storybook (a service worker,
// .storybook/preview.tsx) and the visual suite (Node, strata-visual.config.ts), so the app's real
// fetch, query and DataView code runs in all three and nothing is a module mock.
//
// The named handlers below each replace one route to put a test, story or screenshot into another
// state: `server.use(projectError)` in a test, `msw.use(projectError)` in a story's beforeEach,
// `states: { error: [projectError] }` in the visual config.
import { delay, HttpResponse, http } from 'msw'
import type {
  Chapter,
  People,
  ProjectPeople,
  ProjectSongs,
  ReelDetail,
  Render,
  Revision,
  Scenes,
  Songs,
  Source,
  Speakers,
  Stems,
  TimelineRender,
  TimelineRenderIn,
  WorkflowRun,
} from '../api'
import { seconds } from '../screens/timelineDoc'
import { ACCEPT } from '../upload'
import { filterKinds } from './filters'
import { initialSources, systemModelsDown as modelsDown, systemNearlyFull as nearlyFull, pal, readSource, systemStatus } from './fixtures'
import { clipsOf, initialReels, initialRenders, listed, renderOf, revisionOf } from './reels'
import { shown, speakersWaiting, tapeSpeakersDraft, tapeSpeakersMarked, tapeSpeakersOne } from './speakers'
import {
  faceSvg,
  fresh,
  groupOf,
  jobsPage,
  knownPeople,
  otherRuns,
  peopleWaiting,
  proxyWebm,
  tapeId,
  tapePeaks,
  tapePeople,
  tapePeopleNaming,
  tapeRun,
  tapeRunChecked,
  tapeRunDone,
  tapeRunFailed,
  tapeRunNaming,
  tapeRunPartWay,
  tapeScenes,
  tapeScenesPartWay,
  tapeTranscript,
  thumbnailSvg,
  waitingScenes,
} from './tape'
import { addAllTo, addTo, editTo, stateOf, stepsOf, type TimelineSteps, timelineRenderOf } from './timeline'

/** What the mock server holds. Writes change it, so a test can add a source and see it listed. */
export const mock = {
  sources: structuredClone(initialSources) as Source[],
  /** The projects, each with the ids of its sources in order; the Library holds what the fixtures hold. */
  projects: initialProjects(),
  jobs: structuredClone(jobsPage.items),
  /** Each tape's run, where a test has put one; otherwise the tape (5) is done and the others wait for their scenes. */
  runs: {} as Record<number, WorkflowRun>,
  /** The person's chapter marks on the tape, by scene index, and titles, by the index of the chapter's first scene. */
  marks: {} as Record<number, boolean>,
  titles: {} as Record<number, string>,
  cutMarks: {} as Record<number, boolean>,
  reels: structuredClone(initialReels) as ReelDetail[],
  renders: structuredClone(initialRenders) as Render[],
  /** Each tape's faces, where a test has put them (or answered a group); otherwise the tape (5) is all named. */
  people: {} as Record<number, People>,
  known: structuredClone(knownPeople),
  /** Each tape's speakers, where a test has put them (or saved marks); otherwise the tape (5) has a draft from A. */
  speakers: {} as Record<number, Speakers>,
  /** Tapes whose models were asked: they have answered by the next read, as the `speakers` job does a while later. */
  asked: new Set<number>(),
  /** Each tape's audio/speaker stems state, updated by POST /stems/separate, /stems/speakers, and /stems/confirm. */
  stems: {} as Record<number, Stems>,
  stemsSeparating: new Set<number>(),
  /** Each tape's songs, once asked for (POST /songs/identify). */
  songs: {} as Record<number, Songs>,
  stemsExtracting: new Set<number>(),
  /** Each project's timeline, once it has an edit: its saved states, oldest first (src/mocks/timeline.ts). */
  timelines: {} as Record<number, TimelineSteps>,
  /** Each project's renders of its timeline, newest first (src/mocks/timeline.ts `timelineRenderOf`). */
  timelineRenders: {} as Record<number, TimelineRender[]>,
  /** Each tape's 1-5 moment ratings (`GET/POST/PATCH/DELETE /api/sources/:id/ratings`). */
  ratings: {} as Record<number, Array<{ id: number; at: number; rating: number }>>,
  /** Logical groups of split sources (`POST/GET/PATCH/DELETE /api/source-groups`). */
  sourceGroups: [] as Array<{ id: number; name: string }>,
}

type MockProject = {
  id: number
  name: string
  created: string
  sourceIds: number[]
  look?: string | null
  lookStrength?: number
  neutralise?: boolean
  aspect_ratio?: string | null
  output_height?: number | null
  grain_method?: string | null
  grain_strength?: number
  grain_size?: number
  sourceLooks?: Record<number, { look: string; strength: number }>
}
function initialProjects(): MockProject[] {
  return [{ id: 1, name: 'Library', created: '2026-11-23T09:00:00Z', sourceIds: initialSources.map(s => s.id) }]
}

/** Puts the tape where its people wait to be named: three groups to answer, the describe step waiting for them. */
export function startNaming() {
  mock.people[tapeId] = structuredClone(tapePeopleNaming)
  mock.runs[tapeId] = tapeRunNaming
}

const mockMotion = new Map<number, Record<string, unknown>>()
const mockExports = new Map<string, Record<string, unknown>>()
const mockRawDuration = new Map<string, number>()
let nextRatingId = 1
let nextExportId = 1

/** Back to the healthy state: call between tests and stories. */
export function resetMock() {
  mockMotion.clear()
  mockExports.clear()
  mockRawDuration.clear()
  nextExportId = 1
  mock.sources = structuredClone(initialSources)
  mock.projects = initialProjects()
  mock.jobs = structuredClone(jobsPage.items)
  mock.runs = {}
  mock.marks = {}
  mock.cutMarks = {}
  mock.titles = {}
  mock.reels = structuredClone(initialReels)
  mock.renders = structuredClone(initialRenders)
  mock.people = {}
  mock.known = structuredClone(knownPeople)
  mock.speakers = {}
  mock.asked = new Set()
  mock.stems = {}
  mock.stemsSeparating = new Set()
  mock.songs = {}
  mock.stemsExtracting = new Set()
  mock.timelines = {}
  mock.timelineRenders = {}
  mock.ratings = {}
  mock.sourceGroups = []
  nextRatingId = 1
}

/** A reel's numbers again after a change, as `reels.detail` counts them. */
function recount(r: ReelDetail): ReelDetail {
  r.current_id = r.current?.id ?? null
  r.clips = r.current?.clips.length ?? null
  r.duration_seconds = r.current?.duration_seconds ?? null
  r.proposals = r.open.filter(v => v.state === 'proposal').length
  return r
}
const nextRevision = () => Math.max(0, ...mock.reels.flatMap(r => [r.current?.id ?? 0, ...r.open.map(v => v.id)])) + 1

/** The tape's scenes with the person's marks and titles, grouped again at once (the server's job does it a moment
 *  later): a chapter starts where the grouping or a mark says so; one with the scenes of a named chapter keeps its name. */
export function correctedScenes(marks = mock.marks, titles = mock.titles): Scenes {
  const starts = new Set((tapeScenes.chapters ?? []).map(c => c.scenes[0]))
  for (const [scene, start] of Object.entries(marks)) {
    if (start) starts.add(Number(scene))
    else starts.delete(Number(scene))
  }
  starts.add(0)
  const runs: number[][] = []
  for (const s of tapeScenes.scenes) {
    if (starts.has(s.index)) runs.push([s.index])
    else runs[runs.length - 1].push(s.index)
  }
  const chapters = runs.map((scenes, index): Chapter => {
    const was = tapeScenes.chapters?.find(c => c.scenes.join() === scenes.join())
    const mark = marks[scenes[0]]
    const first = tapeScenes.scenes[scenes[0]]
    const last = tapeScenes.scenes[scenes[scenes.length - 1]]
    return {
      index,
      start: first.start,
      end: last.end,
      scenes,
      confidence: index === 0 ? null : mark === undefined ? (was?.confidence ?? 0.5) : 1,
      reasons: mark === undefined ? (was?.reasons ?? []) : [...(was?.reasons ?? []), 'you started a chapter here'],
      name: was?.name ?? null,
      title: titles[scenes[0]] ?? null,
      capture_date: null,
      effective_capture_date: null,
    }
  })
  return {
    ...tapeScenes,
    source: mock.sources.find(s => s.id === tapeId) ?? tapeScenes.source,
    analysis: { ...tapeScenes.analysis, named: chapters.filter(c => c.name).length },
    // the person's word on the cuts: shown on each shot; the mock does not regroup, so it says the scenes are being grouped
    scenes: tapeScenes.scenes.map(s => ({
      ...s,
      mark: marks[s.index] ?? null,
      cuts: s.cuts.map(c => ({ ...c, mark: mock.cutMarks[c.shot] ?? null })),
    })),
    resplitting: Object.keys(mock.cutMarks).length > 0,
    chapters,
  }
}

/** A source's run as the server would answer it now. */
const runOf = (id: number): WorkflowRun =>
  mock.runs[id] ??
  otherRuns[id] ??
  (id === tapeId
    ? tapeRunDone
    : tapeRun(id, {
        scenes: 'ready',
        faces: 'ready',
        face_tracks: 'ready',
        store_faces: 'blocked',
        name_people: 'blocked',
        cast: 'blocked',
        transcript: 'ready',
        describe: 'blocked',
        chapters: 'blocked',
        name_chapters: 'blocked',
      }))

// Matched as paths, so they answer whatever origin and base the app runs under.
const at = (path: string) => `*${path}`

/** The endpoints, as the server's paths (src/app/server/app.py; the same keys as api.generated.ts). */
export const paths = {
  health: '/api/health',
  system: '/api/system',
  sources: '/api/sources',
  projects: '/api/projects',
  project: '/api/projects/:id',
  projectSources: '/api/projects/:id/sources',
  projectUploads: '/api/projects/:id/uploads',
  projectPeople: '/api/projects/:id/people',
  projectSongs: '/api/projects/:id/songs',
  projectMotion: '/api/projects/:id/motion',
  sourceMotion: '/api/sources/:id/motion',
  filterKinds: '/api/filter-kinds',
  timeline: '/api/projects/:id/timeline',
  timelineAdd: '/api/projects/:id/timeline/add',
  timelineAddAll: '/api/projects/:id/timeline/add-all',
  timelineAlign: '/api/projects/:id/timeline/align',
  timelineEdit: '/api/projects/:id/timeline/edit',
  timelineSubtracted: '/api/projects/:id/timeline/subtracted/:shotId',
  timelineLevels: '/api/projects/:id/timeline/levels',
  timelineVisionMixer: '/api/projects/:id/timeline/visionmixer',
  timelineGreenScreenDetect: '/api/projects/:id/timeline/greenscreen/detect',
  timelineGreenScreenPreview: '/api/projects/:id/timeline/greenscreen/preview',
  timelineGreenScreenExport: '/api/projects/:id/timeline/greenscreen/export',
  timelineStill: '/api/projects/:id/timeline/still',
  sourceStill: '/api/sources/:id/still',
  sourceStills: '/api/sources/:id/stills',
  sourceStillFile: '/api/sources/:id/stills/:name',
  sourceRatings: '/api/sources/:id/ratings',
  sourceRating: '/api/sources/:id/ratings/:ratingId',
  reelStill: '/api/reels/:id/still',
  timelineSteps: '/api/projects/:id/timeline/revisions',
  timelineRender: '/api/projects/:id/timeline/render',
  timelineRenders: '/api/projects/:id/timeline/renders',
  timelineRenderFile: '/api/projects/:id/timeline/renders/:render/file',
  looks: '/api/looks',
  lookExport: '/api/looks/export',
  lookVideoPreview: '/api/looks/video-previews/:key.mp4',
  projectLook: '/api/projects/:id/look',
  projectAspect: '/api/projects/:id/aspect',
  projectResolution: '/api/projects/:id/resolution',
  projectGrain: '/api/projects/:id/grain',
  sourceExports: '/api/sources/:id/exports',
  exportFile: '/api/exports/:id/file',
  lookSamples: '/api/projects/:id/look/samples',
  lookSample: '/api/projects/:id/look/samples/:n',
  colourStudio: '/api/projects/:id/colour-studio',
  colourStudioApply: '/api/projects/:id/colour-studio/apply',
  colourStudioApplySet: '/api/projects/:id/colour-studio/apply-set',
  colourStudioFitReference: '/api/projects/:id/colour-studio/fit-reference',
  colourStudioMatchSet: '/api/projects/:id/colour-studio/match-set',
  colourStudioPreviewVideo: '/api/projects/:id/colour-studio/:source/preview-video',
  colourStudioPicture: '/api/projects/:id/colour-studio/:source/:way',
  projectSource: '/api/projects/:id/sources/:source',
  source: '/api/sources/:id',
  sourceSplit: '/api/sources/:id/split',
  sourceResetClip: '/api/sources/:id/reset-clip',
  deleteChapter: '/api/sources/:id/chapters/:chapter',
  deleteScene: '/api/sources/:id/scenes/:scene',
  deleteShot: '/api/sources/:id/shots/:shot',
  sourceGroups: '/api/source-groups',
  sourceGroup: '/api/source-groups/:id',
  sourceGroupMember: '/api/source-groups/:id/members/:source',
  scenes: '/api/sources/:id/scenes',
  transcript: '/api/sources/:id/transcript',
  peaks: '/api/sources/:id/peaks',
  stemsPeaks: '/api/sources/:id/stems/peaks/*',
  proxy: '/api/sources/:id/proxy',
  thumbnail: '/api/sources/:id/thumbnails/:name',
  chapterClip: '/api/sources/:id/chapters/:chapter/clip',
  sceneClip: '/api/sources/:id/scenes/:scene/clip',
  shotClip: '/api/sources/:id/shots/:shot/clip',
  jobs: '/api/jobs',
  jobCounts: '/api/jobs/counts',
  cancel: '/api/jobs/:id/cancel',
  retry: '/api/jobs/:id/retry',
  chapterMark: '/api/sources/:id/scenes/:scene/chapter-mark',
  sceneMark: '/api/sources/:id/shots/:shot/scene-mark',
  chapterTitle: '/api/sources/:id/scenes/:scene/chapter-title',
  chapterCaptureDate: '/api/sources/:id/scenes/:scene/chapter-capture-date',
  sceneCaptureDate: '/api/sources/:id/scenes/:scene/capture-date',
  cutCaptureDate: '/api/sources/:id/shots/:shot/capture-date',
  people: '/api/sources/:id/people',
  captureDate: '/api/sources/:id/capture-date',
  castReferences: '/api/sources/:id/cast-references',
  castAges: '/api/sources/:id/cast-ages',
  castReferencePacks: '/api/sources/:id/cast-reference-packs',
  regeneratePackSlot: '/api/people/:identityId/reference-packs/:packId/regenerate',
  faceCrop: '/api/files/:signature/face-crops/:id/:face',
  known: '/api/people',
  speakers: '/api/sources/:id/speakers',
  speakerMarks: '/api/sources/:id/speakers/marks',
  speakerCompare: '/api/sources/:id/speakers/compare',
  speakerLabels: '/api/sources/:id/speakers/labels',
  speakerTrack: '/api/sources/:id/speakers/:answer/tracks/:speaker',
  stems: '/api/sources/:id/stems',
  songs: '/api/sources/:id/songs',
  songsIdentify: '/api/sources/:id/songs/identify',
  stemsSeparate: '/api/sources/:id/stems/separate',
  stemsSpeakers: '/api/sources/:id/stems/speakers',
  stemsFile: '/api/sources/:id/stems/file/*',
  stemsIdentify: '/api/sources/:id/stems/identify',
  stemsConfirm: '/api/sources/:id/stems/confirm',
  runs: '/api/workflows/tape/subjects',
  run: '/api/workflows/tape/subjects/:subject',
  runAgain: '/api/workflows/tape/subjects/:subject/run',
  approve: '/api/workflows/tape/subjects/:subject/stages/:stage/approve',
  reels: '/api/reels',
  reel: '/api/reels/:id',
  plan: '/api/reels/:id/plan',
  accept: '/api/reels/:id/revisions/:rev/accept',
  reject: '/api/reels/:id/revisions/:rev/reject',
  render: '/api/reels/:id/revisions/:rev/render',
  renders: '/api/reels/:id/renders',
  renderFile: '/api/reels/:id/renders/:render/file',
} as const

// What the server tells apart by extension in this mock (the real one asks ffprobe): the rest of what ACCEPT lists is video.
const EXTENSIONS_OF_SOUND = ['.wav', '.flac', '.mp3', '.m4a', '.aac', '.ogg', '.oga', '.opus', '.aif', '.aiff', '.wma']
const EXTENSIONS_OF_STILLS = ['.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff']

const refused = (detail: string, status = 400) => HttpResponse.json({ detail }, { status })
const notFound = (detail: string) => HttpResponse.json({ detail }, { status: 404 })
const sourceOf = (id: unknown) => mock.sources.find(s => s.id === Number(id))
const down = () => new HttpResponse(null, { status: 503, statusText: 'Service Unavailable' })
/** A subject's source id, as `jobs.source_id_of` reads it (`source:5`, escaped or not). */
const projectOf = (id: unknown) => mock.projects.find(p => p.id === Number(id))
const noProject = (id: unknown) => notFound(`there is no project ${String(id)}`)
/** A project as `projects.detail` answers it: its sources in order, and the counts. */
const mockGroupMembers = (gid: number): Source[] =>
  mock.sources.filter(s => s.group_id === gid).sort((a, b) => (a.clip_start ?? -1) - (b.clip_start ?? -1) || a.id - b.id)

const mockGroupDetail = (g: { id: number; name: string }) => ({
  id: g.id,
  name: g.name,
  members: mockGroupMembers(g.id),
})

const cleanupMockGroup = (gid: number): boolean => {
  const remaining = mock.sources.filter(s => s.group_id === gid)
  if (remaining.length >= 2) return false
  for (const s of remaining) s.group_id = null
  const idx = mock.sourceGroups.findIndex(g => g.id === gid)
  if (idx >= 0) mock.sourceGroups.splice(idx, 1)
  return true
}

function nextMockPartName(s: Source): string {
  const dot = s.name.lastIndexOf('.')
  const stem = dot > 0 ? s.name.slice(0, dot) : s.name
  const ext = dot > 0 ? s.name.slice(dot) : ''
  const m = /^(?<base>.+?) \(Part (?<num>\d+)\)$/.exec(stem)
  const base = m?.groups?.base ?? stem
  const used = new Set(mock.sources.filter(x => x.path === s.path).map(x => x.name))
  let n = m?.groups?.num ? Number(m.groups.num) + 1 : 2
  while (used.has(`${base} (Part ${n})${ext}`)) n += 1
  return `${base} (Part ${n})${ext}`
}

function mockDeleteSegment(rawId: unknown, level: 'chapter' | 'scene' | 'shot', index: number) {
  const s = sourceOf(rawId)
  if (!s) return notFound(`there is no source ${String(rawId)}`)
  if (s.kind !== 'video' || s.duration == null) return refused(`${s.name} is not a video`)
  const sc = s.id === tapeId ? correctedScenes() : waitingScenes(s.id)
  let seg: { start: number; end: number } | undefined
  if (level === 'chapter') seg = sc.chapters?.[index]
  else if (level === 'scene') seg = sc.scenes[index]
  else seg = sc.scenes.flatMap(x => x.cuts).find(c => c.shot === index)
  if (!seg) return notFound(`${s.name} has no ${level} ${index + 1}`)

  if (!mockRawDuration.has(s.path)) mockRawDuration.set(s.path, s.duration)
  const dur = s.duration
  const baseStart = s.clip_start ?? 0
  const oldEnd = s.clip_end ?? baseStart + dur
  const clampedEnd = Math.min(seg.end, dur)
  const atStart = seg.start <= 0.1
  const atEnd = dur - clampedEnd <= 0.1
  if (atStart && atEnd) return refused(`cannot delete ${level} ${index + 1} from ${s.name}: it covers the entire video`)

  const existingGroup = s.group_id != null ? mock.sourceGroups.find(g => g.id === s.group_id) : undefined
  if (atStart) {
    const nextStart = Math.round((baseStart + clampedEnd) * 1e6) / 1e6
    s.clip_start = nextStart
    s.duration = Math.round((oldEnd - nextStart) * 1e6) / 1e6
    return HttpResponse.json({
      action: 'trim_start',
      source: s,
      second: null,
      group: existingGroup
        ? { id: existingGroup.id, name: existingGroup.name, source_ids: mockGroupMembers(existingGroup.id).map(m => m.id) }
        : null,
    })
  }
  if (atEnd) {
    const nextEnd = Math.round((baseStart + seg.start) * 1e6) / 1e6
    s.clip_end = nextEnd
    s.duration = Math.round((nextEnd - baseStart) * 1e6) / 1e6
    return HttpResponse.json({
      action: 'trim_end',
      source: s,
      second: null,
      group: existingGroup
        ? { id: existingGroup.id, name: existingGroup.name, source_ids: mockGroupMembers(existingGroup.id).map(m => m.id) }
        : null,
    })
  }
  let group = existingGroup
  if (!group) {
    const gid = Math.max(0, ...mock.sourceGroups.map(g => g.id)) + 1
    group = { id: gid, name: s.name.replace(/ \(Part \d+\)(\.[^.]+)?$/, '$1') }
    mock.sourceGroups.push(group)
    s.group_id = group.id
  }
  const firstEnd = Math.round((baseStart + seg.start) * 1e6) / 1e6
  const secondStart = Math.round((baseStart + clampedEnd) * 1e6) / 1e6
  const defaultName = nextMockPartName(s)
  const nextId = Math.max(...mock.sources.map(x => x.id)) + 1
  const second: Source = {
    ...s,
    id: nextId,
    name: defaultName,
    duration: Math.round((oldEnd - secondStart) * 1e6) / 1e6,
    clip_start: secondStart,
    clip_end: s.clip_end ?? null,
    group_id: group.id,
  }
  s.clip_end = firstEnd
  s.duration = Math.round((firstEnd - baseStart) * 1e6) / 1e6
  mock.sources.push(second)
  for (const p of mock.projects) {
    const idx = p.sourceIds.indexOf(s.id)
    if (idx >= 0) p.sourceIds.splice(idx + 1, 0, second.id)
  }
  return HttpResponse.json({
    action: 'split',
    source: s,
    second,
    group: { id: group.id, name: group.name, source_ids: mockGroupMembers(group.id).map(m => m.id) },
  })
}

const projectOut = (p: MockProject) => {
  const members = p.sourceIds.flatMap(id => sourceOf(id) ?? [])
  const byGroup = new Map<number, number[]>()
  for (const m of members) {
    if (m.group_id != null) {
      const list = byGroup.get(m.group_id) ?? []
      list.push(m.id)
      byGroup.set(m.group_id, list)
    }
  }
  const source_groups = [...byGroup.entries()].flatMap(([gid, source_ids]) => {
    const g = mock.sourceGroups.find(x => x.id === gid)
    return g ? [{ id: g.id, name: g.name, source_ids }] : []
  })
  return {
    id: p.id,
    name: p.name,
    created: p.created,
    sources: p.sourceIds.length,
    reels: mock.reels.filter(r => r.project_id === p.id).length,
    look: p.look ?? null,
    look_strength: p.lookStrength ?? 1,
    neutralise: p.neutralise ?? true,
    aspect_ratio: p.aspect_ratio ?? null,
    output_height: p.output_height ?? null,
    grain_method: p.grain_method ?? null,
    grain_strength: p.grain_strength ?? 4,
    grain_size: p.grain_size ?? 1,
    members,
    source_looks: Object.entries(p.sourceLooks ?? {}).map(([id, v]) => ({
      source_id: Number(id),
      look: v.look,
      look_strength: v.strength,
    })),
    source_groups,
  }
}
const reelOf = (id: unknown) => mock.reels.find(r => r.id === Number(id))
const noReel = (id: unknown) => notFound(`there is no reel ${String(id)}`)
/** A version among the reel's current and open ones. */
const versionOf = (r: ReelDetail, rev: unknown): Revision | undefined =>
  [r.current, ...r.open].find(v => v?.id === Number(rev)) ?? undefined
/** A source's faces as the server would answer them now. */
const peopleOf = (id: number): People => mock.people[id] ?? (id === tapeId ? structuredClone(tapePeople) : peopleWaiting())
/** A source's speakers as the server would answer them now. */
const speakersOf = (id: number): Speakers => mock.speakers[id] ?? (id === tapeId ? structuredClone(tapeSpeakersDraft) : speakersWaiting())
const noSongs = (id: number): Songs => ({
  has_music: Boolean(mock.stems[id]?.ready),
  ready: false,
  identifying: false,
  model: null,
  queried: null,
  music_s: null,
  named_music_s: null,
  songs: [],
})

/** The turns the current speaker stems were built from (the draft's marks, unclear turns left out). */
const stemTurns = (id: number) =>
  speakersOf(id)
    .marks.filter(t => t.speaker !== '?')
    .map(t => ({ start: t.start, end: t.end, speaker: t.speaker, level: 1 }))
const revealed = (request: Request) => new URL(request.url).searchParams.get('reveal') === 'true'
const subjectId = (subject: unknown) => Number(/^source:(\d+)$/.exec(decodeURIComponent(String(subject)))?.[1] ?? Number.NaN)

/** The looks the server offers (src/app/looks.py `catalogue`), and the tint each one gives the mock's sample pictures. */
export const mockLooks = [
  {
    id: 'builtin:warm-slide',
    name: 'Warm slide',
    group: 'Film',
    about: 'Golden, a little faded, like a slide left in a drawer.',
    source: 'Made by this app',
    licence: null,
    tint: '#c98a3c',
  },
  {
    id: 'builtin:cool-day',
    name: 'Cool day',
    group: 'Film',
    about: 'Clean and blue-leaning, for bright days outside.',
    source: 'The Natron clut set',
    licence: 'CC BY-SA 4.0',
    tint: '#4c7fb0',
  },
  {
    id: 'builtin:black-white',
    name: 'Black and white',
    group: 'Mono',
    about: 'Neutral black and white with a gentle curve.',
    source: 'Made by this app',
    licence: null,
    tint: '#808080',
  },
]
const lookTint = (id: unknown) => mockLooks.find(l => l.id === id)?.tint ?? '#7a7a7a'
/** A sample picture: the footage drawn flat, and the look as a wash over it. */
const sampleSvg = (look: unknown, strength: number, fix: boolean) =>
  `<svg xmlns="http://www.w3.org/2000/svg" width="480" height="360" viewBox="0 0 480 360"><rect width="480" height="360" fill="${fix ? '#a3a9a0' : '#9aa59a'}"/><rect y="220" width="480" height="140" fill="#6f7a5e"/><circle cx="330" cy="110" r="44" fill="#e8dcb4"/>${look ? `<rect width="480" height="360" fill="${lookTint(look)}" opacity="${(0.45 * strength).toFixed(2)}"/>` : ''}</svg>`

const isValidLook = (id: string) => mockLooks.some(l => l.id === id) || /^ref:[0-9a-f]{16}$/.test(id)

export const handlers = [
  http.post('/_events', () => new HttpResponse(null, { status: 204 })), // the client log's collector, at the site's root
  http.get(at(paths.health), () => HttpResponse.json({ ok: true, version: systemStatus.version, commit: systemStatus.commit })),
  http.get(at(paths.system), () => HttpResponse.json({ ...systemStatus, sources: mock.sources.length })),
  http.get(at(paths.sources), () => HttpResponse.json(mock.sources)),
  // src/app/projects.py as the routes answer them; the list leaves out each project's sources.
  http.get(at(paths.looks), () => HttpResponse.json(mockLooks.map(({ tint: _tint, ...l }) => l))),
  http.get(at(paths.lookExport), ({ request }) => {
    const q = new URL(request.url).searchParams
    const look = q.get('look') ?? ''
    if (!look || !isValidLook(look)) return notFound(`there is no look ${look}`)
    return new HttpResponse('TITLE "Mock"\nLUT_3D_SIZE 2\n0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n', {
      headers: { 'Content-Type': 'text/plain; charset=utf-8', 'Content-Disposition': 'attachment; filename="mock.cube"' },
    })
  }),
  http.put(at(paths.projectLook), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as { look?: string | null; strength?: number; neutralise?: boolean | null }
    if (body.look && !isValidLook(body.look))
      return new HttpResponse(JSON.stringify({ detail: `there is no look ${body.look}` }), {
        status: 400,
        headers: { 'Content-Type': 'application/json' },
      })
    p.look = body.look ?? null
    p.lookStrength = body.strength ?? 1
    if (body.neutralise != null) p.neutralise = body.neutralise
    return HttpResponse.json(projectOut(p))
  }),
  // src/app/colourstudio.py: each picture-bearing source three ways. The distances are made up but ordered as the real ones are
  // (the fix brings sources closer, a look chosen brings them closer still), so the page's readout can be judged.
  http.get(at(paths.colourStudio), ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const q = new URL(request.url).searchParams
    const look = q.get('look') || null
    const shown = p.sourceIds.flatMap(id => sourceOf(id) ?? []).filter(s => s.kind !== 'audio')
    const far = (i: number, scale: number) => Math.round((i + 1) * scale * 100) / 100
    const mean = (xs: number[]) => (xs.length > 1 ? Math.round((xs.reduce((a, b) => a + b, 0) / xs.length) * 100) / 100 : null)
    const members = shown.map((s, i) => {
      const own = p.sourceLooks?.[s.id]
      return {
        source_id: s.id,
        name: s.name,
        kind: s.kind,
        has_picture: i !== 2, // the third has no thumbnails yet
        look: own?.look ?? null,
        look_strength: own?.strength ?? 1,
        light:
          i === 2
            ? null
            : {
                cct: i === 1 ? null : 3200,
                tint: 0.004,
                mean_luma: 0.42,
                spread: 0.6,
                clipped: 0,
                crushed: 0,
                warmth: i === 1 ? 'unknown' : 'warm',
                exposure: 'normal',
                confidence: i === 1 ? 0.2 : 0.8,
              },
        distance:
          shown.length > 1 && i !== 2
            ? {
                shot: far(i, 9),
                fixed: far(i, 6),
                look: far(i, look ? 3 : (q.get('fix') !== null ? q.get('fix') === 'true' : p.neutralise) ? 6 : 9),
              }
            : { shot: null, fixed: null, look: null },
      }
    })
    const of = (way: 'shot' | 'fixed' | 'look') => mean(members.flatMap(m => m.distance[way] ?? []))
    return HttpResponse.json({ members, spread: { shot: of('shot'), fixed: of('fixed'), look: of('look') } })
  }),
  http.get(at(paths.colourStudioPicture), ({ params, request }) => {
    const q = new URL(request.url).searchParams
    const useFix = q.get('fix') !== null ? q.get('fix') === 'true' : (projectOf(params.id)?.neutralise ?? true)
    const fixed = params.way === 'fixed' || (params.way === 'look' && useFix)
    return new HttpResponse(sampleSvg(params.way === 'look' ? q.get('look') : null, Number(q.get('strength') ?? 1), fixed), {
      headers: { 'Content-Type': 'image/svg+xml' },
    })
  }),
  http.put(at(paths.colourStudioApply), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as { source_ids: number[]; look?: string | null; strength?: number }
    if (body.look && !isValidLook(body.look)) return refused(`there is no look ${body.look}`)
    const bad = body.source_ids.find(id => !p.sourceIds.includes(id))
    if (bad !== undefined) return notFound(`source ${bad} is not in the project ${p.name}`)
    p.sourceLooks ??= {}
    for (const id of body.source_ids) {
      if (body.look) p.sourceLooks[id] = { look: body.look, strength: body.strength ?? 1 }
      else delete p.sourceLooks[id]
    }
    return HttpResponse.json(projectOut(p))
  }),
  http.post(at(paths.colourStudioFitReference), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as {
      reference_source_id: number
      source_ids?: number[]
      method?: string
      luma?: string
    }
    if (!p.sourceIds.includes(body.reference_source_id))
      return notFound(`source ${body.reference_source_id} is not in the project ${p.name}`)
    return HttpResponse.json({
      look_id: 'ref:0123456789abcdef',
      reference_source_id: body.reference_source_id,
      method: body.method ?? 'mkl',
      luma: body.luma ?? 'keep',
      shift: { L: 0.0, a: 2.1, b: -3.4 },
      scale: 1.0,
    })
  }),
  http.post(at(paths.colourStudioMatchSet), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as {
      source_ids?: number[]
      exposure?: number
      match?: number
      look?: string | null
    }
    const nonAudio = p.sourceIds.filter(id => sourceOf(id)?.kind !== 'audio')
    const noPicId = nonAudio[2]
    const ids = (body.source_ids?.length ? body.source_ids : nonAudio).filter(id => sourceOf(id)?.kind !== 'audio' && id !== noPicId)
    return HttpResponse.json({
      members: ids.map((id, i) => ({
        source_id: id,
        look_id: `ref:${String(id).padStart(16, 'a')}`,
        stops: i === 0 ? 0.18 : -0.14,
        shift: { L: 0, a: i === 0 ? -1.2 : 1.1, b: 0.4 },
        scale: 1,
        distance: ids.length > 1 ? 3.5 + i : null,
      })),
      exposure: body.exposure ?? 0.7,
      match: body.match ?? 0,
      target_luma: 0.18,
      spread: ids.length > 1 ? 4.2 : null,
    })
  }),
  http.put(at(paths.colourStudioApplySet), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as { items: { source_id: number; look?: string | null; strength?: number }[] }
    const bad = body.items.find(it => !p.sourceIds.includes(it.source_id))
    if (bad) return notFound(`source ${bad.source_id} is not in the project ${p.name}`)
    p.sourceLooks ??= {}
    for (const it of body.items) {
      if (it.look) p.sourceLooks[it.source_id] = { look: it.look, strength: it.strength ?? 1 }
      else delete p.sourceLooks[it.source_id]
    }
    return HttpResponse.json(projectOut(p))
  }),
  http.post(at(paths.colourStudioPreviewVideo), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const sid = Number(params.source)
    const s = sourceOf(sid)
    if (!s || !p.sourceIds.includes(sid)) return notFound(`source ${String(params.source)} is not in the project ${p.name}`)
    const body = (await request.json()) as { seconds?: number }
    const key = String(sid).padStart(32, '0')
    return HttpResponse.json({
      key,
      url: `/api/looks/video-previews/${key}.mp4`,
      start: 12.5,
      duration: body.seconds ?? 5,
    })
  }),
  http.get(at(paths.lookVideoPreview), () => new HttpResponse(new Uint8Array([0, 0, 0, 24]), { headers: { 'Content-Type': 'video/mp4' } })),
  http.get(at(paths.lookSamples), ({ params }) =>
    projectOf(params.id)
      ? HttpResponse.json(
          (projectOf(params.id)?.sourceIds.length ? [0, 1, 2] : []).map(n => ({
            n,
            source_id: tapeId,
            source_name: sourceOf(tapeId)?.name ?? 'Tape',
            time: 20 + n * 60,
          })),
        )
      : noProject(params.id),
  ),
  http.get(at(paths.lookSample), ({ request }) => {
    const q = new URL(request.url).searchParams
    return new HttpResponse(sampleSvg(q.get('look'), Number(q.get('strength') ?? 1), q.get('fix') === 'true'), {
      headers: { 'Content-Type': 'image/svg+xml' },
    })
  }),
  http.get(at(paths.projects), () => HttpResponse.json(mock.projects.map(p => ({ ...projectOut(p), members: undefined })))),
  http.post(at(paths.projects), async ({ request }) => {
    const { name } = (await request.json()) as { name: string }
    const named = name.split(/\s+/).filter(Boolean).join(' ')
    if (!named || named.length > 200) return refused("a project's name is 1 to 200 characters")
    if (mock.projects.some(p => p.name === named)) return refused(`there is already a project called ${named}`)
    const made = { id: Math.max(0, ...mock.projects.map(p => p.id)) + 1, name: named, created: '2026-12-07T09:00:00Z', sourceIds: [] }
    mock.projects = [...mock.projects, made]
    return HttpResponse.json(projectOut(made), { status: 201 })
  }),
  http.get(at(paths.project), ({ params }) => {
    const p = projectOf(params.id)
    return p ? HttpResponse.json(projectOut(p)) : noProject(params.id)
  }),
  // src/app/filter_kinds.py: what a timeline can hold as filters, each with its settings, and the presets.
  http.get(at(paths.filterKinds), () => HttpResponse.json(filterKinds)),
  http.get(at(paths.projectMotion), ({ params }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const videos = p.sourceIds.flatMap(id => sourceOf(id) ?? []).filter(s => s.kind === 'video')
    return HttpResponse.json(
      videos.map((s, i) => {
        const stored = mockMotion.get(s.id)
        const fallback =
          i === 0
            ? {
                source_id: s.id,
                source_name: s.name,
                frames: 50,
                rate: 25,
                seconds: 2,
                peak: { dx: 0.01, dy: 0.008, zoom: 0.002, roll: 0.3 },
                lost: 0,
                clipped: false,
                track: { rate: 25, dx: [0, 0.01], dy: [0, -0.01], zoom: [0, 0], roll: [0, 0.2] },
              }
            : null
        const m = stored ?? fallback
        return { source_id: s.id, name: s.name, measured: m !== null, motion: m }
      }),
    )
  }),
  http.post(at(paths.sourceMotion), ({ params }) => {
    const s = sourceOf(params.id)
    if (!s) return notFound(`no source ${String(params.id)}`)
    const res = {
      source_id: s.id,
      source_name: s.name,
      frames: 75,
      rate: 25,
      seconds: 3,
      peak: { dx: 0.012, dy: 0.009, zoom: 0.003, roll: 0.4 },
      lost: 0,
      clipped: false,
      track: { rate: 25, dx: [0, 0.012], dy: [0, -0.009], zoom: [0, 0.001], roll: [0, 0.3] },
    }
    mockMotion.set(s.id, res)
    return HttpResponse.json(res)
  }),
  // src/app/timelines.py: a project's one timeline, saved as a revision per edit; an edit on an older revision is a 409.
  http.get(at(paths.timeline), ({ params }) => {
    const p = projectOf(params.id)
    return p ? HttpResponse.json(stateOf(p.id, mock.timelines[p.id])) : noProject(params.id)
  }),
  http.get(at(paths.timelineSteps), ({ params }) => {
    const p = projectOf(params.id)
    return p ? HttpResponse.json(stepsOf(mock.timelines[p.id])) : noProject(params.id)
  }),
  // src/app/timeline_render.py: the timeline rendered in full or as a preview of a window; the same render is found, not made again.
  http.post(at(paths.timelineRender), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const head = mock.timelines[p.id]?.at(-1)
    if (!head) return HttpResponse.json({ detail: 'the timeline is empty: there is nothing to render' }, { status: 400 })
    const body = (await request.json()) as TimelineRenderIn
    const rows = mock.timelineRenders[p.id] ?? []
    const profile = body.profile ?? 'preview'
    const skip = body.skip ?? (profile === 'preview' ? ['colour', 'look'] : []) // the profile's own list unless one is given, even an empty one
    const same = (r: TimelineRender) =>
      r.profile === profile &&
      r.start === (body.start ?? null) &&
      r.end === (body.end ?? null) &&
      JSON.stringify(r.skip) === JSON.stringify(skip) &&
      (r.state === 'done' || r.state === 'queued' || r.state === 'running') // a failed or cancelled one is asked for again
    const made = rows.find(same)
    if (made) return HttpResponse.json(made, { status: 201 })
    const row = timelineRenderOf(Math.max(0, ...rows.map(r => r.id)) + 1, p.id, head.id, { ...body, profile, skip }, 'queued')
    mock.timelineRenders[p.id] = [row, ...rows]
    return HttpResponse.json(row, { status: 201 })
  }),
  http.get(at(paths.timelineRenders), ({ params }) => {
    const p = projectOf(params.id)
    return p ? HttpResponse.json(mock.timelineRenders[p.id] ?? []) : noProject(params.id)
  }),
  http.get(at(paths.timelineRenderFile), () => new HttpResponse(proxyWebm, { headers: { 'Content-Type': 'video/mp4' } })),
  http.post(at(paths.timelineAdd), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as Parameters<typeof addTo>[1]
    const made = addTo(mock.timelines[p.id], body, sourceOf(body.source_id))
    if ('detail' in made) return HttpResponse.json(made, { status: made.status })
    mock.timelines[p.id] = made
    return HttpResponse.json(stateOf(p.id, made), { status: 201 })
  }),
  http.post(at(paths.timelineAddAll), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as Parameters<typeof addAllTo>[1]
    const members = p.sourceIds.map(id => sourceOf(id)).filter(s => s !== undefined)
    const made = addAllTo(mock.timelines[p.id], body, members)
    if ('detail' in made) return HttpResponse.json(made, { status: made.status })
    mock.timelines[p.id] = made
    return HttpResponse.json(stateOf(p.id, made), { status: 201 })
  }),
  http.post(at(paths.timelineAlign), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as { base: number | null; reference_shot_id: string }
    const steps = mock.timelines[p.id] ?? []
    const head = steps.at(-1)
    if ((head?.id ?? null) !== body.base || !head) {
      return HttpResponse.json({ detail: 'The timeline has changed since you loaded it' }, { status: 409 })
    }
    const doc = structuredClone(head.doc)
    const refShot = doc.shots.find(s => s.id === body.reference_shot_id)
    if (!refShot) {
      return HttpResponse.json({ detail: `there is no shot ${body.reference_shot_id} on the timeline` }, { status: 404 })
    }
    const refName = sourceOf(refShot.source_id)?.name ?? `Source ${refShot.source_id}`
    const refAt = seconds(refShot.at)
    const alignments = doc.shots
      .filter(s => s.id !== body.reference_shot_id)
      .map((s, i) => {
        const name = sourceOf(s.source_id)?.name ?? `Source ${s.source_id}`
        const unmatched = name.includes('unmatched') || i >= 2
        return {
          shot_id: s.id,
          source_id: s.source_id,
          source_name: name,
          offset_s: unmatched ? 0 : i === 0 ? -5.0 : 1.5,
          method: unmatched ? ('unchanged' as const) : ('gcc-phat' as const),
          confidence: unmatched ? 1.2 : 42.0,
          applied: !unmatched,
          speed: !unmatched && i === 1 ? 0.9982 : 1,
          drift_ppm: !unmatched && i === 1 ? 1800 : 0,
          sync_points_count: !unmatched && i === 1 ? 8 : 0,
          detail: unmatched && i === 2 ? 'no confident audio match found' : null,
        }
      })
    const desiredAt = new Map<string, number>([[refShot.id, refAt]])
    for (const s of doc.shots) {
      if (s.id === refShot.id) continue
      const a = alignments.find(x => x.shot_id === s.id)
      desiredAt.set(s.id, a?.applied ? refAt + a.offset_s : seconds(s.at))
    }
    const minAt = Math.min(...desiredAt.values())
    const shift = minAt < 0 ? -minAt : 0
    let moved = false
    for (const s of doc.shots) {
      const oldAt = seconds(s.at)
      const nextAt = (desiredAt.get(s.id) ?? oldAt) + shift
      if (Math.abs(nextAt - oldAt) > 1e-6) moved = true
      s.at = String(Math.round(nextAt * 1000) / 1000)
    }
    const occupied = new Map<string, Array<[number, number]>>()
    for (const s of doc.shots) {
      const dom = s.domain ?? 'video'
      let lane = s.lane ?? 0
      const a = seconds(s.at)
      const b = a + seconds(s.end) - seconds(s.start)
      while ((occupied.get(`${dom}:${lane}`) ?? []).some(([ea, eb]) => a < eb && b > ea)) {
        lane += 1
        moved = true
      }
      if (lane === 0) delete s.lane
      else s.lane = lane
      const key = `${dom}:${lane}`
      occupied.set(key, [...(occupied.get(key) ?? []), [a, b]])
    }
    const appliedCount = alignments.filter(a => a.applied).length
    const nextSteps = moved
      ? [
          ...steps,
          {
            id: head.id + 1,
            label: `Aligned ${appliedCount} clip${appliedCount === 1 ? '' : 's'} to ${refName}`,
            created: new Date().toISOString(),
            doc,
          },
        ]
      : steps
    mock.timelines[p.id] = nextSteps
    return HttpResponse.json({
      timeline: stateOf(p.id, nextSteps),
      reference_shot_id: body.reference_shot_id,
      reference_source_name: refName,
      shift_s: Math.round(shift * 1000) / 1000,
      alignments,
    })
  }),
  http.post(at(paths.timelineEdit), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as Parameters<typeof editTo>[1]
    const made = editTo(mock.timelines[p.id], body)
    if ('detail' in made) return HttpResponse.json(made, { status: made.status })
    mock.timelines[p.id] = made
    return HttpResponse.json(stateOf(p.id, made))
  }),
  http.get(
    at(paths.timelineSubtracted),
    () => new HttpResponse(new Uint8Array([0x66, 0x4c, 0x61, 0x43]), { headers: { 'Content-Type': 'audio/flac' } }),
  ),
  http.get(at(paths.timelineLevels), ({ params }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const steps = mock.timelines[p.id] ?? []
    const head = steps.at(-1)
    const levels: Record<string, number> = {}
    const clean_levels: Record<string, number> = {}
    for (const s of head?.doc.shots ?? []) {
      levels[`${s.id}:main`] = s.domain === 'audio' ? -14.0 : -22.0
      if (head?.doc.subtract_audio && s.id !== head.doc.subtract_audio.reference_shot_id) {
        clean_levels[`${s.id}:main`] = -25.0
      }
      for (const st of s.stems ?? []) {
        levels[`${s.id}:${st.stem}`] = -24.0
        if (head?.doc.subtract_audio && s.id !== head.doc.subtract_audio.reference_shot_id) {
          clean_levels[`${s.id}:${st.stem}`] = -27.0
        }
      }
    }
    return HttpResponse.json({ target_lufs: -16.0, levels, clean_levels })
  }),
  http.put(at(paths.projectAspect), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as { aspect_ratio?: string | null }
    const raw = body.aspect_ratio?.trim() ?? ''
    if (raw === '' || raw.toLowerCase() === 'source') {
      p.aspect_ratio = null
      return HttpResponse.json(projectOut(p))
    }
    const parts = raw.split(':')
    const w = Number(parts[0])
    const h = Number(parts[1])
    if (parts.length !== 2 || !Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0 || w / h < 0.2 || w / h > 5) {
      return HttpResponse.json({ detail: `aspect_ratio must be 'W:H', got ${raw}` }, { status: 400 })
    }
    p.aspect_ratio = `${parts[0]?.trim()}:${parts[1]?.trim()}`
    return HttpResponse.json(projectOut(p))
  }),
  http.put(at(paths.projectResolution), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as { output_height?: number | null }
    const h = body.output_height ?? null
    if (h !== null && (!Number.isInteger(h) || h < 144 || h > 4320 || h % 2 !== 0)) {
      return HttpResponse.json({ detail: 'output_height must be an even integer between 144 and 4320' }, { status: 400 })
    }
    p.output_height = h
    return HttpResponse.json(projectOut(p))
  }),
  http.put(at(paths.projectGrain), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const body = (await request.json()) as {
      grain_method?: string | null
      grain_strength?: number
      grain_size?: number
    }
    p.grain_method = body.grain_method ?? null
    p.grain_strength = body.grain_strength ?? 4
    p.grain_size = body.grain_size ?? 1
    return HttpResponse.json(projectOut(p))
  }),
  http.get(at(paths.sourceExports), ({ params, request }) => {
    const url = new URL(request.url)
    const pid = Number(url.searchParams.get('project_id') ?? 1)
    const p = projectOf(pid) ?? mock.projects[0]
    const sid = Number(params.id)
    const key = `${p?.id ?? 1}:${sid}`
    return HttpResponse.json({
      project_id: p?.id ?? 1,
      output_height: p?.output_height ?? null,
      grain_method: p?.grain_method ?? null,
      items: mockExports.get(key) ?? {},
    })
  }),
  http.post(at(paths.sourceExports), async ({ params, request }) => {
    const sid = Number(params.id)
    const body = (await request.json()) as {
      kind: 'source' | 'chapter' | 'scene' | 'shot'
      item_index?: number | null
      project_id?: number | null
    }
    const pid = body.project_id ?? 1
    const target = body.kind === 'source' ? 'source' : `${body.kind}:${body.item_index ?? 0}`
    const id = nextExportId++
    const item = {
      id,
      project_id: pid,
      source_id: sid,
      kind: body.kind,
      item_index: body.item_index ?? null,
      target,
      job_id: id,
      state: 'queued' as const,
      error: null,
      progress: 0,
      progress_text: 'Queued',
      cached: false,
      url: null,
      filename: `export-${id}.mp4`,
      width: 1440,
      height: 1080,
      bytes: null,
      duration_seconds: null,
      created: '2026-12-13T07:00:00Z',
      finished: null,
    }
    const key = `${pid}:${sid}`
    const existing = mockExports.get(key) ?? {}
    existing[target] = item
    mockExports.set(key, existing)
    return HttpResponse.json(item, { status: 201 })
  }),
  http.get(at(paths.exportFile), () => new HttpResponse(new Uint8Array([0, 1, 2]), { headers: { 'Content-Type': 'video/mp4' } })),
  http.get(at(paths.timelineVisionMixer), ({ params }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const head = (mock.timelines[p.id] ?? []).at(-1)
    const vm = (head?.doc.filters ?? []).find(f => f.kind === 'visionmixer')
    const arParts = p.aspect_ratio?.split(':')
    const targetAr = arParts && arParts.length === 2 ? Number(arParts[0]) / Number(arParts[1]) : undefined
    if (!vm && !targetAr) return HttpResponse.json(null)
    const vids = (head?.doc.shots ?? []).filter(s => (s.domain ?? 'video') === 'video')
    const chosen = vm ? vids.slice(0, 2) : vids.slice(0, 1)
    const tiles = chosen.map((s, i, arr) => ({
      shot_id: s.id,
      source_id: s.source_id,
      lane: s.lane ?? i,
      src_start: 0,
      src_end: 4,
      rect: arr.length === 1 ? { x: 0, y: 0, w: 1, h: 1 } : { x: i * 0.5, y: 0, w: 0.5, h: 1 },
      crop: { x: 0.1, y: 0.05, w: 0.8, h: 0.9 },
      src_aspect: 16 / 9,
      speed: 1,
      area_share: 1 / arr.length,
      boost_db: vm ? 4.5 / arr.length : 0,
      score: 0.8,
      mask: 'rect',
      border_color: '',
      crop_end: null,
      rect_end: null,
      mask_end: '',
      border_color_end: '',
      border_width_scale: 1,
      border_width_scale_end: 1,
      motion_ease: 'inout',
      pip_in: '',
      pip_out: '',
    }))
    return HttpResponse.json({
      filter_id: vm ? vm.id : 'aspect-pan-scan',
      bpm: vm ? 120 : 0,
      beats: vm ? [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4] : [],
      output_aspect: targetAr ?? 16 / 9,
      festive_flair: 'none',
      segments:
        tiles.length > 0
          ? [{ start: 0, end: 4, layout: tiles.length === 1 ? 'single' : 'split', transition_in: '', transition_dur: 0, tiles }]
          : [],
    })
  }),
  http.post(at(paths.timelineGreenScreenDetect), () =>
    HttpResponse.json({
      inscribed_rect: [0.24, 0, 0.58, 1],
      outer_rect: [0.04, 0, 0.92, 1],
      screen_hue: 73,
      screen_hex: '#125e33',
      luminance_stops: 1.7,
      green_median: 0.37,
      width: 1920,
      height: 1080,
    }),
  ),
  http.get(
    at(paths.timelineGreenScreenPreview),
    () => new HttpResponse(new Uint8Array([0xff, 0xd8, 0xff, 0xd9]), { headers: { 'Content-Type': 'image/jpeg' } }),
  ),
  http.get(at(paths.timelineGreenScreenExport), ({ request }) => {
    const fmt = new URL(request.url).searchParams.get('fmt') ?? 'rgba_mov'
    const isMov = fmt === 'rgba_mov'
    return new HttpResponse(new Uint8Array([0, 0, 0, 0]), {
      headers: {
        'Content-Type': isMov ? 'video/quicktime' : 'video/mp4',
        'Content-Disposition': `attachment; filename="clip-${isMov ? 'rgba.mov' : fmt === 'matte_mp4' ? 'matte.mp4' : 'fg.mp4'}"`,
      },
    })
  }),
  http.get(
    at(paths.timelineStill),
    () =>
      new HttpResponse(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
        headers: { 'Content-Type': 'image/png', 'Content-Disposition': 'attachment; filename="timeline-00m00s000.png"' },
      }),
  ),
  http.get(
    at(paths.sourceStill),
    () =>
      new HttpResponse(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
        headers: { 'Content-Type': 'image/png', 'Content-Disposition': 'attachment; filename="source-00m00s000.png"' },
      }),
  ),
  http.get(at(paths.sourceRatings), ({ params }) => {
    const id = Number(params.id)
    const list = [...(mock.ratings[id] ?? [])].sort((a, b) => a.at - b.at || a.id - b.id)
    return HttpResponse.json(list)
  }),
  http.post(at(paths.sourceRatings), async ({ params, request }) => {
    const id = Number(params.id)
    const body = (await request.json()) as { at: number; rating: number }
    const src = mock.sources.find(s => s.id === id)
    let clamped = Math.round(Math.max(0, body.at) * 1000) / 1000
    if (src?.duration != null && src.duration > 0) clamped = Math.min(clamped, src.duration)
    const created = { id: nextRatingId++, at: clamped, rating: body.rating }
    const list = [...(mock.ratings[id] ?? []), created].sort((a, b) => a.at - b.at || a.id - b.id)
    mock.ratings[id] = list
    return HttpResponse.json({ rating: created, ratings: list }, { status: 201 })
  }),
  http.patch(at(paths.sourceRating), async ({ params, request }) => {
    const id = Number(params.id)
    const rid = Number(params.ratingId)
    const body = (await request.json()) as { rating: number }
    const existing = (mock.ratings[id] ?? []).find(r => r.id === rid)
    if (!existing) return HttpResponse.json({ detail: 'rating not found' }, { status: 404 })
    const updated = { id: nextRatingId++, at: existing.at, rating: body.rating }
    const list = [...(mock.ratings[id] ?? []).filter(r => r.id !== rid), updated].sort((a, b) => a.at - b.at || a.id - b.id)
    mock.ratings[id] = list
    return HttpResponse.json({ rating: updated, ratings: list })
  }),
  http.delete(at(paths.sourceRating), ({ params }) => {
    const id = Number(params.id)
    const rid = Number(params.ratingId)
    const existing = (mock.ratings[id] ?? []).find(r => r.id === rid)
    if (!existing) return HttpResponse.json({ detail: 'rating not found' }, { status: 404 })
    const list = (mock.ratings[id] ?? []).filter(r => r.id !== rid)
    mock.ratings[id] = list
    return HttpResponse.json(list)
  }),
  http.get(
    at(paths.reelStill),
    () =>
      new HttpResponse(new Uint8Array([0x89, 0x50, 0x4e, 0x47]), {
        headers: { 'Content-Type': 'image/png', 'Content-Disposition': 'attachment; filename="reel-00m00s000.png"' },
      }),
  ),
  // src/app/people.py project_people: each member tape's named people, added up by identity; a tape whose faces are not
  // stored yet (its people say they are waiting) is listed, not counted.
  // src/app/songs.py project_songs: each tape's songs, merged by title and artist; the tapes never asked, or with no music
  // stem yet, are named, not asked.
  http.get(at(paths.projectSongs), ({ params }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const found = new Map<string, ProjectSongs['songs'][number]>()
    const exact = new Map<string, number>()
    const notAsked: string[] = []
    const noMusic: string[] = []
    for (const id of p.sourceIds) {
      const tape = sourceOf(id)
      if (!tape) continue
      const here = mock.songs[id] ?? noSongs(id)
      if (!here.has_music) noMusic.push(tape.name)
      else if (!here.ready) notAsked.push(tape.name)
      for (const s of here.songs) {
        const key = JSON.stringify([s.title.toLowerCase(), s.artist.toLowerCase()])
        const now = found.get(key) ?? { title: s.title, artist: s.artist, url: s.url ?? null, seconds: 0, plays: [] }
        now.url ??= s.url ?? null
        exact.set(key, (exact.get(key) ?? 0) + s.end - s.start)
        now.seconds = Math.round((exact.get(key) ?? 0) * 10) / 10
        now.plays.push({ source_id: id, source_name: tape.name, start: s.start, end: s.end })
        found.set(key, now)
      }
    }
    const songs = [...found.values()].sort((a, b) => b.seconds - a.seconds || a.title.localeCompare(b.title))
    return HttpResponse.json({ songs, not_asked: notAsked, no_music: noMusic } satisfies ProjectSongs)
  }),
  http.get(at(paths.projectPeople), ({ params }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const found = new Map<number, ProjectPeople['people'][number]>()
    const waiting: string[] = []
    for (const id of p.sourceIds) {
      const tape = sourceOf(id)
      const here = peopleOf(id)
      if (!tape || here.waiting !== null) {
        if (tape) waiting.push(tape.name)
        continue
      }
      for (const who of here.people) {
        const now = found.get(who.id) ?? { id: who.id, name: who.name, tracks: 0, seconds: 0, face: who.face, crop: who.crop, tapes: [] }
        now.tracks += who.tracks
        now.seconds = Math.round((now.seconds + who.seconds) * 10) / 10
        now.tapes.push({ source_id: id, source_name: tape.name, tracks: who.tracks, seconds: who.seconds })
        now.tapes.sort((a, b) => b.seconds - a.seconds)
        found.set(who.id, now)
      }
    }
    const people = [...found.values()].sort((a, b) => b.seconds - a.seconds || a.id - b.id)
    return HttpResponse.json({ people, waiting } satisfies ProjectPeople)
  }),
  http.post(at(paths.projectSources), async ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const { source_id } = (await request.json()) as { source_id: number }
    if (!sourceOf(source_id)) return notFound(`there is no source ${source_id}`)
    const added = !p.sourceIds.includes(source_id)
    if (added) p.sourceIds.push(source_id)
    return HttpResponse.json(projectOut(p), { status: added ? 201 : 200 })
  }),
  http.delete(at(paths.projectSource), ({ params }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const id = Number(params.source)
    if (!p.sourceIds.includes(id)) return notFound(`${sourceOf(id)?.name ?? id} is not in the project ${p.name}`)
    p.sourceIds = p.sourceIds.filter(x => x !== id)
    return HttpResponse.json(projectOut(p))
  }),
  // As the upload route does: the file's kind comes from its extension here (the server asks ffprobe), a name the app does not take is
  // refused with its sentence, a name already held is that source again with 200, and anything else is kept with 201.
  http.put(at(paths.projectUploads), ({ params, request }) => {
    const p = projectOf(params.id)
    if (!p) return noProject(params.id)
    const name = new URL(request.url).searchParams.get('name') ?? ''
    const ext = name.slice(name.lastIndexOf('.')).toLowerCase()
    const kind = !(ACCEPT as readonly string[]).includes(ext)
      ? null
      : EXTENSIONS_OF_SOUND.includes(ext)
        ? 'audio'
        : EXTENSIONS_OF_STILLS.includes(ext)
          ? 'image'
          : 'video'
    if (kind === null)
      return refused(`${name} is not a video, sound or picture file this takes (video, audio or still images such as .mp4, .wav, .jpg)`)
    const known = mock.sources.find(s => s.name === name)
    if (known) {
      if (!p.sourceIds.includes(known.id)) p.sourceIds.push(known.id)
      return HttpResponse.json(known)
    }
    const entry: Source = {
      ...readSource(Math.max(0, ...mock.sources.map(s => s.id)) + 1, `/home/ada/.reels/projects/${p.id}/uploads/${name}`),
      kind,
      video: kind === 'audio' ? null : pal,
      duration: kind === 'image' ? null : 61.5,
    }
    mock.sources = [entry, ...mock.sources]
    p.sourceIds.push(entry.id)
    return HttpResponse.json(entry, { status: 201 })
  }),
  // As sources.add does: a path under /missing/ is a file that is not there; a path already held is
  // the same record again with 200; anything else is read and kept with 201.
  http.post(at(paths.sources), async ({ request }) => {
    const { path, project_id } = (await request.json()) as { path: string; project_id?: number | null }
    const project = projectOf(project_id ?? 1)
    if (!project) return noProject(project_id)
    if (path.startsWith('/missing/')) return refused(`there is no file ${path}`)
    const known = mock.sources.find(s => s.path === path)
    if (known) {
      if (!project.sourceIds.includes(known.id)) project.sourceIds.push(known.id)
      return HttpResponse.json(known)
    }
    const entry = readSource(Math.max(0, ...mock.sources.map(s => s.id)) + 1, path)
    mock.sources = [entry, ...mock.sources]
    project.sourceIds.push(entry.id)
    return HttpResponse.json(entry, { status: 201 })
  }),
  http.get(at(paths.source), ({ params }) => {
    const found = sourceOf(params.id)
    return found ? HttpResponse.json(found) : notFound(`there is no source ${String(params.id)}`)
  }),
  http.post(at(paths.sourceSplit), async ({ params, request }) => {
    const s = sourceOf(params.id)
    if (!s) return notFound(`there is no source ${String(params.id)}`)
    const body = (await request.json()) as { at?: number | null; at_frame?: number | null; name?: string | null }
    if (s.kind !== 'video') return refused(`${s.name} is not a video: only videos can be split`)
    if (s.duration == null) return refused(`${s.name} has no known duration to split`)
    if (!mockRawDuration.has(s.path)) mockRawDuration.set(s.path, s.duration)
    const fpsMatch = s.video?.rate?.match(/^(\d+)\/(\d+)$/)
    const fps = fpsMatch ? Number(fpsMatch[1]) / Number(fpsMatch[2]) : Number(s.video?.rate ?? 0) || null
    let splitOffsetS: number
    let splitFrame: number | null = null
    if (body.at_frame != null) {
      if (!fps) return refused(`${s.name} has no frame rate to split by frame`)
      const baseFrame = s.clip_start_frame ?? (s.clip_start != null ? Math.round(s.clip_start * fps) : 0)
      splitFrame = baseFrame + body.at_frame
      splitOffsetS = body.at_frame / fps
      if (splitOffsetS < 0.1 || splitOffsetS > s.duration - 0.1) {
        return refused(`split frame ${body.at_frame} is out of range`)
      }
    } else if (body.at != null) {
      splitOffsetS = body.at
      if (!(splitOffsetS >= 0.1 && splitOffsetS <= s.duration - 0.1)) {
        return refused(`split point ${splitOffsetS}s is out of range`)
      }
      if (fps) {
        const baseFrame = s.clip_start_frame ?? (s.clip_start != null ? Math.round(s.clip_start * fps) : 0)
        splitFrame = baseFrame + Math.round(splitOffsetS * fps)
        splitOffsetS = Math.round(splitOffsetS * fps) / fps
      }
    } else {
      return refused('provide a split frame or timestamp')
    }
    const baseStart = s.clip_start ?? 0
    const oldEnd = s.clip_end ?? baseStart + s.duration
    const splitAt = Math.round((baseStart + splitOffsetS) * 1e6) / 1e6
    const dot = s.name.lastIndexOf('.')
    const defaultName = dot > 0 ? `${s.name.slice(0, dot)} (Part 2)${s.name.slice(dot)}` : `${s.name} (Part 2)`
    const nextId = Math.max(...mock.sources.map(x => x.id)) + 1
    const second: Source = {
      ...s,
      id: nextId,
      name: body.name?.trim() ? body.name.trim() : defaultName,
      duration: Math.round((oldEnd - splitAt) * 1e6) / 1e6,
      clip_start: splitAt,
      clip_end: s.clip_end ?? null,
      clip_start_frame: splitFrame,
      clip_end_frame: s.clip_end_frame ?? null,
    }
    s.clip_end = splitAt
    s.clip_end_frame = splitFrame
    s.duration = Math.round((splitAt - baseStart) * 1e6) / 1e6
    mock.sources.push(second)
    for (const p of mock.projects) {
      const idx = p.sourceIds.indexOf(s.id)
      if (idx >= 0) p.sourceIds.splice(idx + 1, 0, second.id)
    }
    return HttpResponse.json({ first: s, second }, { status: 201 })
  }),
  http.post(at(paths.sourceResetClip), ({ params }) => {
    const s = sourceOf(params.id)
    if (!s) return notFound(`there is no source ${String(params.id)}`)
    if (s.clip_start == null && s.clip_end == null && s.clip_start_frame == null && s.clip_end_frame == null) {
      return refused(`${s.name} is already the full video`)
    }
    const existingWhole = mock.sources.find(
      other => other.path === s.path && other.id !== s.id && other.clip_start == null && other.clip_end == null,
    )
    if (existingWhole) {
      return refused(`cannot reset ${s.name}: full video ${existingWhole.name} (#${existingWhole.id}) already exists`)
    }
    s.clip_start = null
    s.clip_end = null
    s.clip_start_frame = null
    s.clip_end_frame = null
    s.duration = mockRawDuration.get(s.path) ?? initialSources.find(x => x.path === s.path)?.duration ?? s.duration
    if (s.group_id != null) {
      const gid = s.group_id
      s.group_id = null
      const remaining = mockGroupMembers(gid)
      if (remaining.length < 2) {
        for (const r of remaining) r.group_id = null
        mock.sourceGroups = mock.sourceGroups.filter(g => g.id !== gid)
      }
    }
    return HttpResponse.json(s)
  }),
  http.delete(at(paths.deleteChapter), ({ params }) => mockDeleteSegment(params.id, 'chapter', Number(params.chapter))),
  http.delete(at(paths.deleteScene), ({ params }) => mockDeleteSegment(params.id, 'scene', Number(params.scene))),
  http.delete(at(paths.deleteShot), ({ params }) => mockDeleteSegment(params.id, 'shot', Number(params.shot))),
  http.post(at(paths.sourceGroups), async ({ request }) => {
    const body = (await request.json()) as { source_ids: number[]; name?: string | null }
    const ids = [...new Set(body.source_ids)]
    if (ids.length < 2) return refused('choose at least two sources to group')
    const chosen: Source[] = []
    for (const id of ids) {
      const s = sourceOf(id)
      if (!s) return notFound(`there is no source ${id}`)
      if (s.kind !== 'video') return refused(`${s.name} is not a video: only videos can be grouped`)
      chosen.push(s)
    }
    const existingGids = new Set(chosen.map(s => s.group_id).filter((g): g is number => g != null))
    const cleaned = body.name?.trim() || null
    let group = existingGids.size === 1 ? mock.sourceGroups.find(g => g.id === [...existingGids][0]) : undefined
    if (group) {
      if (cleaned) group.name = cleaned
    } else {
      const gid = Math.max(0, ...mock.sourceGroups.map(g => g.id)) + 1
      group = { id: gid, name: cleaned ?? chosen[0].name.replace(/ \(Part \d+\)(\.[^.]+)?$/, '$1') }
      mock.sourceGroups.push(group)
    }
    for (const s of chosen) s.group_id = group.id
    for (const oldGid of existingGids) {
      if (oldGid !== group.id) cleanupMockGroup(oldGid)
    }
    return HttpResponse.json(mockGroupDetail(group), { status: 201 })
  }),
  http.get(at(paths.sourceGroup), ({ params }) => {
    const g = mock.sourceGroups.find(x => x.id === Number(params.id))
    return g ? HttpResponse.json(mockGroupDetail(g)) : notFound(`there is no source group ${String(params.id)}`)
  }),
  http.patch(at(paths.sourceGroup), async ({ params, request }) => {
    const g = mock.sourceGroups.find(x => x.id === Number(params.id))
    if (!g) return notFound(`there is no source group ${String(params.id)}`)
    const body = (await request.json()) as { name: string }
    const cleaned = body.name.trim()
    if (!cleaned) return refused("a group's name is 1 to 512 characters")
    g.name = cleaned
    return HttpResponse.json(mockGroupDetail(g))
  }),
  http.delete(at(paths.sourceGroup), ({ params }) => {
    const gid = Number(params.id)
    const idx = mock.sourceGroups.findIndex(x => x.id === gid)
    if (idx < 0) return notFound(`there is no source group ${String(params.id)}`)
    for (const s of mock.sources) {
      if (s.group_id === gid) s.group_id = null
    }
    mock.sourceGroups.splice(idx, 1)
    return new HttpResponse(null, { status: 204 })
  }),
  http.delete(at(paths.sourceGroupMember), ({ params }) => {
    const gid = Number(params.id)
    const sid = Number(params.source)
    const g = mock.sourceGroups.find(x => x.id === gid)
    if (!g) return notFound(`there is no source group ${String(params.id)}`)
    const s = sourceOf(sid)
    if (!s) return notFound(`there is no source ${String(params.source)}`)
    if (s.group_id !== gid) return refused(`${s.name} is not in group ${g.name}`)
    s.group_id = null
    const dissolved = cleanupMockGroup(gid)
    return HttpResponse.json({ group: dissolved ? null : mockGroupDetail(g) })
  }),
  // The tape (source 5) has every result; the others are still waiting for their scenes.
  http.get(at(paths.scenes), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    return HttpResponse.json(found.id === tapeId ? correctedScenes() : waitingScenes(found.id))
  }),
  // As chapters.mark and chapters.rename do: refused where the server refuses, else answered with the scenes after.
  http.put(at(paths.chapterMark), async ({ params, request }) => {
    if (Number(params.id) !== tapeId) return notFound(`${String(params.id)} has no scenes yet`)
    const scene = Number(params.scene)
    const n = tapeScenes.scenes.length
    if (!(scene > 0 && scene < n)) return refused(`a chapter can be marked at scenes 2 to ${n}, not scene ${scene + 1}`)
    const { start } = (await request.json()) as { start: boolean | null }
    if (start === null) delete mock.marks[scene]
    else mock.marks[scene] = start
    // a changed check: the chapters regrouped, so the person is asked again
    mock.runs[tapeId] = tapeRunDone
    return HttpResponse.json(correctedScenes())
  }),
  // As scenes.mark: refused for the first shot or one there is not, else answered with the scenes after.
  http.put(at(paths.sceneMark), async ({ params, request }) => {
    if (Number(params.id) !== tapeId) return notFound(`${String(params.id)} has no shots yet`)
    const shot = Number(params.shot)
    const n = tapeScenes.scenes.reduce((k, s) => k + s.cuts.length, 0)
    if (!(shot > 0 && shot < n)) return refused(`a scene can start at shots 2 to ${n}, not shot ${shot + 1}`)
    const { start } = (await request.json()) as { start: boolean | null }
    if (start === null) delete mock.cutMarks[shot]
    else mock.cutMarks[shot] = start
    return HttpResponse.json(correctedScenes())
  }),
  http.put(at(paths.chapterTitle), async ({ params, request }) => {
    if (Number(params.id) !== tapeId) return notFound(`${String(params.id)} has no chapters yet`)
    const chapter = correctedScenes().chapters?.find(c => c.scenes[0] === Number(params.scene))
    if (!chapter) return refused(`no chapter starts at scene ${Number(params.scene) + 1} now: read the chapters again`)
    const { title } = (await request.json()) as { title: string | null }
    if (title === null) delete mock.titles[chapter.scenes[0]]
    else if (!title.trim()) return refused('a chapter’s title needs a word or more')
    else mock.titles[chapter.scenes[0]] = title.trim()
    return HttpResponse.json(correctedScenes())
  }),
  // src/app/people.py as the routes answer it: an answer takes its group off the list and counts its tracks; once
  // nothing is left to answer, the gate approves itself and the tape's job goes on.
  http.get(at(paths.people), ({ params }) => {
    const found = sourceOf(params.id)
    return found ? HttpResponse.json(peopleOf(found.id)) : notFound(`there is no source ${String(params.id)}`)
  }),
  http.post(at(paths.people), async ({ params, request }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    const b = (await request.json()) as {
      tracks: string[]
      answer: 'name' | 'not-faces' | 'skip'
      name?: string | null
      person?: number | null
    }
    const p = peopleOf(found.id)
    // The answer may be for part of a group (the person split off the faces that are someone else): those tracks go,
    // and the rest stay a group, as the server regroups what is left.
    const openWhole = p.groups.find(g => b.tracks.length > 0 && b.tracks.every(t => g.tracks.includes(t)))
    const skippedWhole = openWhole
      ? undefined
      : p.skipped_groups.find(g => b.tracks.length > 0 && b.tracks.every(t => g.tracks.includes(t)))
    const whole = openWhole ?? skippedWhole
    if (!whole) return refused(`${b.tracks.join(', ')} are not tracks of this tape left to answer`)
    const chosen = whole.members.filter(m => b.tracks.includes(m.track))
    const group = { tracks: b.tracks, members: chosen, seconds: Math.round(chosen.reduce((n, m) => n + m.seconds, 0) * 10) / 10 }
    if (b.answer === 'name') {
      if (!b.name?.trim() && b.person == null) return refused('a name, or a person known already, is needed to name them')
      let who = b.person == null ? undefined : mock.known.find(k => k.id === b.person)
      if (b.person != null && !who) return notFound(`there is no person ${b.person}`)
      if (!who) {
        who = { id: Math.max(0, ...mock.known.map(k => k.id)) + 1, name: b.name!.trim(), faces: 0 }
        mock.known.push(who)
      }
      who.faces += group.members.length
      const had = p.people.find(x => x.id === who.id)
      if (had) Object.assign(had, { tracks: had.tracks + group.tracks.length, seconds: had.seconds + group.seconds })
      else
        p.people.push({
          id: who.id,
          name: who.name,
          tracks: group.tracks.length,
          seconds: group.seconds,
          face: group.members[0]?.face ?? null,
          crop: group.members[0]?.crop ?? null,
        })
      p.people.sort((x, y) => y.seconds - x.seconds)
      p.named += group.tracks.length
    } else if (b.answer === 'skip') {
      p.skipped += group.tracks.length
      p.skipped_groups.push(groupOf(chosen.map(m => [m.track, m.face, m.seconds, m.start])))
    } else p.not_faces += group.tracks.length
    const rest = whole.members.filter(m => !b.tracks.includes(m.track))
    if (openWhole) {
      p.groups = p.groups.flatMap(g =>
        g !== openWhole
          ? [g]
          : rest.length
            ? [{ ...groupOf(rest.map(m => [m.track, m.face, m.seconds, m.start])), suggested: g.suggested }]
            : [],
      )
      p.open = Math.max(0, p.open - group.tracks.length)
    } else if (skippedWhole) {
      p.skipped_groups = p.skipped_groups.flatMap(g =>
        g !== skippedWhole ? [g] : rest.length ? [groupOf(rest.map(m => [m.track, m.face, m.seconds, m.start]))] : [],
      )
      p.skipped = Math.max(0, p.skipped - group.tracks.length)
    }
    if (!p.groups.length) {
      p.done = true
      if (mock.runs[found.id] === tapeRunNaming) mock.runs[found.id] = tapeRunDone
    }
    mock.people[found.id] = p
    return HttpResponse.json(p)
  }),
  http.get(
    at(paths.faceCrop),
    ({ params }) => new HttpResponse(faceSvg(Number(params.face)), { headers: { 'Content-Type': 'image/svg+xml' } }),
  ),
  http.get(at(paths.known), ({ request }) => {
    const q = new URL(request.url).searchParams.get('q')?.toLowerCase()
    return HttpResponse.json(mock.known.filter(k => !q || k.name.toLowerCase().includes(q)))
  }),
  // src/app/speakers.py as the routes answer it: a save keeps the marks and scores every answer (here, the scores of
  // `tapeSpeakersMarked`); asking the other models queues them, and they have answered by the next read; the label track is the saved marks.
  http.get(at(paths.speakerLabels), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    const s = speakersOf(found.id)
    if (!s.saved) return notFound(`${found.name} has no speaker marks yet`)
    return new HttpResponse(s.marks.map(t => `${t.start.toFixed(3)}\t${t.end.toFixed(3)}\t${t.speaker}\n`).join(''), {
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    })
  }),
  http.get(at(paths.speakerTrack), () => new HttpResponse(proxyWebm, { headers: { 'Content-Type': 'audio/webm' } })),
  http.get(at(paths.speakers), ({ params, request }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    if (mock.asked.delete(found.id)) {
      const now = speakersOf(found.id)
      const all = now.saved ? tapeSpeakersMarked.answers : tapeSpeakersDraft.answers
      mock.speakers[found.id] = { ...now, answers: structuredClone(all), missing: 0, comparing: 0 }
    }
    return HttpResponse.json(shown(speakersOf(found.id), revealed(request)))
  }),
  http.put(at(paths.speakerMarks), async ({ params, request }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    const body = (await request.json()) as {
      turns: [number, number, string][]
      drafted_from: string | null
      checked: [number, number] | null
    }
    const bad = body.turns.find(([a, b]) => b <= a)
    if (bad) return refused(`a turn of ${bad[2]} at ${bad[0]} s ends before it starts`)
    const now: Speakers = {
      ...speakersOf(found.id),
      marks: body.turns.map(([start, end, speaker], i) => ({ id: `m${i}`, start, end, speaker })),
      saved: true,
      drafted_from: body.drafted_from,
      checked: body.checked,
    }
    now.answers = now.answers.map(a => tapeSpeakersMarked.answers.find(m => m.id === a.id) ?? a)
    mock.speakers[found.id] = now
    return HttpResponse.json(shown(now, revealed(request)))
  }),
  http.post(at(paths.speakerCompare), ({ params, request }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    // Queued, as the server answers it: the models still to answer are being asked, and answer by the next read.
    const now = speakersOf(found.id)
    mock.speakers[found.id] = { ...now, comparing: now.missing }
    mock.asked.add(found.id)
    return HttpResponse.json(shown(mock.speakers[found.id], revealed(request)), { status: 202 })
  }),
  http.get(at(paths.stems), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    const base: Stems = mock.stems[found.id] ?? {
      has_audio: true,
      ready: false,
      model: null,
      duration: found.duration,
      sample_rate: null,
      stems: [],
      speakers_ready: false,
      speaker_stems_key: null,
      speakers_degraded: false,
      speaker_tracks: [],
      identities: [],
      turns: stemTurns(found.id),
      turns_stale: false,
      has_turns: speakersOf(found.id).answers.length > 0,
      separating: false,
      extracting_speakers: false,
    }
    if (mock.stemsSeparating.delete(found.id)) {
      mock.stems[found.id] = {
        ...base,
        ready: true,
        model: 'bandit-v2-multi',
        sample_rate: 48000,
        separating: false,
        stems: [
          { name: 'speech', label: 'Speech', url: `/api/sources/${found.id}/stems/file/speech?v=aud1`, level_db: -14.2 },
          { name: 'music', label: 'Music', url: `/api/sources/${found.id}/stems/file/music?v=aud1`, level_db: -22.5 },
          { name: 'sfx', label: 'Sound effects', url: `/api/sources/${found.id}/stems/file/sfx?v=aud1`, level_db: -28.0 },
          { name: 'residual', label: 'Residual', url: `/api/sources/${found.id}/stems/file/residual?v=aud1`, level_db: -38.4 },
        ],
      }
    } else if (mock.stemsExtracting.delete(found.id)) {
      mock.stems[found.id] = {
        ...base,
        speakers_ready: true,
        speaker_stems_key: 'spk1',
        speakers_degraded: false,
        extracting_speakers: false,
        speaker_tracks: [
          { name: 'speaker:S1', label: 'S1', url: `/api/sources/${found.id}/stems/file/speaker%3AS1?v=spk1`, level_db: null },
          { name: 'speaker:S2', label: 'S2', url: `/api/sources/${found.id}/stems/file/speaker%3AS2?v=spk1`, level_db: null },
        ],
      }
    }
    return HttpResponse.json(mock.stems[found.id] ?? base)
  }),
  http.get(at(paths.songs), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    return HttpResponse.json(mock.songs[found.id] ?? noSongs(found.id))
  }),
  http.post(at(paths.songsIdentify), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    if (!mock.stems[found.id]?.ready) return refused(`${found.name} has no audio stems yet`)
    mock.songs[found.id] = {
      ...noSongs(found.id),
      ready: true,
      model: 'shazamio',
      queried: 4,
      music_s: 40,
      named_music_s: 30,
      songs: [
        { start: 20, end: 42, title: 'Carol of the Bells', artist: 'Choir', url: null, backend: 'shazamio' },
        { start: 1220, end: 1460, title: 'Happy New Year', artist: 'ABBA', url: 'https://example.com/song', backend: 'shazamio' },
      ],
    }
    return HttpResponse.json(mock.songs[found.id], { status: 202 })
  }),
  http.post(at(paths.stemsSeparate), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    const next: Stems = {
      ...(mock.stems[found.id] ?? {
        has_audio: true,
        ready: false,
        model: null,
        duration: found.duration,
        sample_rate: null,
        stems: [],
        speakers_ready: false,
        speaker_stems_key: null,
        speakers_degraded: false,
        speaker_tracks: [],
        identities: [],
        turns: stemTurns(found.id),
        turns_stale: false,
        has_turns: speakersOf(found.id).answers.length > 0,
        separating: false,
        extracting_speakers: false,
      }),
      separating: true,
    }
    mock.stems[found.id] = next
    mock.stemsSeparating.add(found.id)
    return HttpResponse.json(next, { status: 202 })
  }),
  http.post(at(paths.stemsSpeakers), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    const cur = mock.stems[found.id]
    if (!cur?.ready) return refused(`${found.name} has no audio stems yet`)
    const next: Stems = { ...cur, extracting_speakers: true }
    mock.stems[found.id] = next
    mock.stemsExtracting.add(found.id)
    return HttpResponse.json(next, { status: 202 })
  }),
  http.get(at(paths.stemsFile), () => new HttpResponse(proxyWebm, { headers: { 'Content-Type': 'audio/flac' } })),
  http.post(at(paths.stemsIdentify), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    const cur = mock.stems[found.id]
    return HttpResponse.json({
      speaker_stems_key: cur?.speaker_stems_key ?? null,
      suggestions: cur?.speakers_ready
        ? {
            S1: [{ identity_id: 7, name: 'Mum', similarity: 0.91, clip_id: 3, source_kind: 'studio' }],
          }
        : {},
    })
  }),
  http.post(at(paths.stemsConfirm), async ({ params, request }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    const body = (await request.json()) as {
      speaker_label: string
      identity_id: number
      name?: string | null
      speaker_stems_key?: string | null
    }
    const cur = mock.stems[found.id]
    if (!cur || (body.speaker_stems_key && body.speaker_stems_key !== cur.speaker_stems_key)) {
      return refused(`${found.name}: speaker stems changed since identification`)
    }
    const nextIdentities = [
      ...cur.identities.filter(i => i.speaker !== body.speaker_label),
      { speaker: body.speaker_label, identity_id: body.identity_id, name: body.name ?? null },
    ]
    const next: Stems = {
      ...cur,
      identities: nextIdentities,
      speaker_tracks: cur.speaker_tracks.map(t =>
        t.name === `speaker:${body.speaker_label}` && body.name ? { ...t, label: `${body.name} (${body.speaker_label})` } : t,
      ),
    }
    mock.stems[found.id] = next
    return HttpResponse.json(next)
  }),
  http.get(at(paths.captureDate), () => HttpResponse.json(null)),
  http.put(at(paths.captureDate), async ({ request }) => {
    const body = (await request.json()) as { date?: string | null; precision?: string | null }
    if (!body.date) return HttpResponse.json(null)
    return HttpResponse.json({ date: body.date, precision: body.precision ?? 'year', source: 'human' })
  }),
  http.get(at(paths.castReferences), () => HttpResponse.json({ capture_date: null, people: [] })),
  http.get(at(paths.castAges), () => HttpResponse.json({ missing_dob: [], people: [], by_chapter: {}, by_scene: {} })),
  http.get(at(paths.castReferencePacks), () => HttpResponse.json({ people: [], running: false })),
  http.post(at(paths.castReferencePacks), () => HttpResponse.json({ people: [], running: false })),
  http.post(at(paths.regeneratePackSlot), ({ params }) =>
    HttpResponse.json({
      id: String(params.packId),
      identity_id: Number(params.identityId),
      target_age: 30,
      gender: null,
      pinned: false,
      slots: [],
    }),
  ),
  http.put(at(paths.chapterCaptureDate), async ({ params, request }) => {
    const scene = Number(params.scene)
    const b = (await request.json()) as { date?: string | null; precision?: string | null }
    const d = correctedScenes()
    const eff = b.date ? { date: b.date, precision: b.precision ?? 'day', source: 'human', inherited_from: 'chapter' as const } : null
    if (d.chapters) {
      d.chapters = d.chapters.map(c => (c.scenes[0] === scene ? { ...c, capture_date: eff, effective_capture_date: eff } : c))
    }
    return HttpResponse.json(d)
  }),
  http.put(at(paths.sceneCaptureDate), async ({ params, request }) => {
    const scene = Number(params.scene)
    const b = (await request.json()) as { date?: string | null; precision?: string | null }
    const d = correctedScenes()
    const eff = b.date ? { date: b.date, precision: b.precision ?? 'day', source: 'human', inherited_from: 'scene' as const } : null
    d.scenes = d.scenes.map(s => (s.index === scene ? { ...s, capture_date: eff, effective_capture_date: eff } : s))
    return HttpResponse.json(d)
  }),
  http.put(at(paths.cutCaptureDate), async ({ params, request }) => {
    const shot = Number(params.shot)
    const b = (await request.json()) as { date?: string | null; precision?: string | null }
    const d = correctedScenes()
    const eff = b.date ? { date: b.date, precision: b.precision ?? 'day', source: 'human', inherited_from: 'cut' as const } : null
    d.scenes = d.scenes.map(s => ({
      ...s,
      cuts: s.cuts.map(c => (c.shot === shot ? { ...c, capture_date: eff, effective_capture_date: eff } : c)),
    }))
    return HttpResponse.json(d)
  }),
  http.get(at(paths.transcript), ({ params }) =>
    Number(params.id) === tapeId
      ? HttpResponse.json(tapeTranscript)
      : HttpResponse.json({ language: null, model: null, waiting: 'Listening for speech (the transcript step).', segments: [] }),
  ),
  http.get(at(paths.peaks), ({ params }) =>
    Number(params.id) === tapeId ? HttpResponse.json(tapePeaks) : notFound('the waveform is not made yet'),
  ),
  // A voice's waveform: the tape's own peaks stand in for each speaker's sound (the handler does not split the audio).
  http.get(at(paths.stemsPeaks), ({ params }) =>
    Number(params.id) === tapeId ? HttpResponse.json(tapePeaks) : notFound('the stem is not made yet'),
  ),
  http.get(at(paths.proxy), () => new HttpResponse(proxyWebm, { headers: { 'Content-Type': 'video/webm' } })),
  http.get(at(paths.chapterClip), () => new HttpResponse(proxyWebm, { headers: { 'Content-Type': 'video/mp4' } })),
  http.get(at(paths.sceneClip), () => new HttpResponse(proxyWebm, { headers: { 'Content-Type': 'video/mp4' } })),
  http.get(at(paths.shotClip), () => new HttpResponse(proxyWebm, { headers: { 'Content-Type': 'video/mp4' } })),
  http.get(at(paths.thumbnail), ({ params }) => {
    const svg = thumbnailSvg(String(params.name))
    return svg ? new HttpResponse(svg, { headers: { 'Content-Type': 'image/svg+xml' } }) : notFound(`no thumbnail ${String(params.name)}`)
  }),
  http.get(at(paths.sourceStills), ({ params }) => {
    const found = sourceOf(params.id)
    if (!found) return notFound(`there is no source ${String(params.id)}`)
    if (found.id !== tapeId) {
      return HttpResponse.json({
        ready: false,
        source_id: found.id,
        duration: found.duration,
        clip_start: found.clip_start ?? null,
        clip_end: found.clip_end ?? null,
        total_in_file: 0,
        stills: [],
      })
    }
    const all = [
      { frame: 50, file_time: 2.0, sharpness: 184.2, faces: 1, reason: 'coverage' as const },
      { frame: 350, file_time: 14.0, sharpness: 245.8, faces: 2, reason: 'pan' as const },
      { frame: 675, file_time: 27.0, sharpness: 212.4, faces: 0, reason: 'pan' as const },
      { frame: 1125, file_time: 45.0, sharpness: 310.1, faces: 3, reason: 'cut' as const },
      { frame: 1800, file_time: 72.0, sharpness: 196.5, faces: 1, reason: 'action' as const },
    ]
    const clipStart = found.clip_start ?? 0
    const clipEnd = found.clip_end ?? null
    const inRange = all
      .filter(s => s.file_time >= clipStart && (clipEnd === null || s.file_time < clipEnd))
      .map(s => ({
        frame: s.frame,
        time: Number(Math.max(0, s.file_time - clipStart).toFixed(3)),
        file_time: s.file_time,
        url: `/api/sources/${found.id}/stills/${String(s.frame).padStart(6, '0')}.jpg?v=mockv1`,
        sharpness: s.sharpness,
        faces: s.faces,
        reason: s.reason,
      }))
    return HttpResponse.json({
      ready: true,
      source_id: found.id,
      duration: found.duration,
      clip_start: found.clip_start ?? null,
      clip_end: found.clip_end ?? null,
      total_in_file: all.length,
      stills: inRange,
    })
  }),
  http.get(at(paths.sourceStillFile), ({ params }) => {
    const svg =
      thumbnailSvg(String(params.name)) ??
      '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180"><rect width="320" height="180" fill="#334"/></svg>'
    return new HttpResponse(svg, { headers: { 'Content-Type': 'image/svg+xml' } })
  }),
  http.get(at(paths.jobCounts), () =>
    HttpResponse.json(Object.fromEntries(Object.entries(Object.groupBy(mock.jobs, j => j.state)).map(([k, v]) => [k, v?.length ?? 0]))),
  ),
  http.get(at(paths.jobs), ({ request }) => {
    const query = new URL(request.url).searchParams
    const states = query.getAll('state')
    const domain = query.get('domain')
    const items = mock.jobs.filter(j => (!states.length || states.includes(j.state)) && (domain === null || j.domain === domain))
    return HttpResponse.json(fresh({ items, next: null, total: items.length }))
  }),
  // As strata-python's queue does: a queued job is cancelled at once, a running one asked to stop; a
  // failed or cancelled one is queued again; anything else is refused with the server's sentence.
  http.post(at(paths.cancel), ({ params }) => {
    const j = mock.jobs.find(x => x.id === Number(params.id))
    if (!j) return notFound(`there is no job ${String(params.id)}`)
    if (j.state === 'queued' || j.state === 'running') j.state = 'cancelled'
    return HttpResponse.json(j)
  }),
  http.post(at(paths.retry), ({ params }) => {
    const j = mock.jobs.find(x => x.id === Number(params.id))
    if (!j) return notFound(`there is no job ${String(params.id)}`)
    if (j.state !== 'failed' && j.state !== 'cancelled')
      return refused(`job ${j.id} is ${j.state}: only a failed or cancelled job can be run again`)
    Object.assign(j, { state: 'queued', error: null, started_at: null, finished_at: null })
    return HttpResponse.json(j)
  }),
  // strata-python's add_workflow: a tape's stages, and running it again (its failed stages are tried
  // again by a queued job, as `enqueue` dedupes on the tape).
  http.get(at(paths.runs), () => HttpResponse.json({ items: mock.sources.map(s => fresh(runOf(s.id))), next: null })),
  http.get(at(paths.run), ({ params }) => {
    const id = subjectId(params.subject)
    return sourceOf(id) ? HttpResponse.json(fresh(runOf(id))) : notFound(`there is no source ${String(id)}`)
  }),
  http.post(at(paths.runAgain), ({ params }) => {
    const id = subjectId(params.subject)
    if (!sourceOf(id)) return notFound(`there is no source ${String(id)}`)
    const now = runOf(id)
    const job = { ...(now.job ?? jobsPage.items[0]), state: 'queued' as const, error: null, progress: null, finished_at: null }
    mock.runs[id] = {
      ...now,
      state: 'blocked',
      failed: [],
      stages: now.stages.map(s => (s.state === 'failed' ? { ...s, state: 'ready' as const } : s)),
      job,
    }
    return HttpResponse.json(fresh(mock.runs[id]))
  }),
  http.post(at(paths.approve), ({ params }) => {
    const id = subjectId(params.subject)
    if (!sourceOf(id)) return notFound(`there is no source ${String(id)}`)
    if (params.stage === 'name_people') {
      mock.people[id] = { ...peopleOf(id), done: true }
      mock.runs[id] = tapeRunDone
      return HttpResponse.json(fresh(mock.runs[id]))
    }
    if (params.stage !== 'check_chapters') return refused(`${String(params.stage)} is a stage, not a gate: it is run, not approved`)
    mock.runs[id] = tapeRunChecked
    return HttpResponse.json(fresh(mock.runs[id]))
  }),
  // src/app/reels.py and renders.py as the routes answer them. Only the tape (5) has grouped scenes to cut from.
  http.get(at(paths.reels), ({ request }) => {
    const project = new URL(request.url).searchParams.get('project')
    return HttpResponse.json(mock.reels.filter(r => project === null || r.project_id === Number(project)).map(listed))
  }),
  http.post(at(paths.reels), async ({ request }) => {
    const { project_id, source_id, target_seconds, name } = (await request.json()) as {
      project_id: number
      source_id: number | null
      target_seconds: number
      name?: string
    }
    const project = projectOf(project_id)
    if (!project) return noProject(project_id)
    // null = the whole project: only the tapes with scenes count (here, tape 5)
    const source = source_id === null ? undefined : sourceOf(source_id)
    if (source_id !== null) {
      if (!source) return notFound(`there is no source ${source_id}`)
      if (!project.sourceIds.includes(source.id)) return refused(`${source.name} is not in the project ${project.name}`)
      if (source.id !== 5) return notFound(`${source.name} has no scenes yet: a reel is cut from them`)
    } else if (!project.sourceIds.includes(5)) {
      return notFound(`no tape in ${project.name} has scenes yet: a reel is cut from them`)
    }
    const label = source?.name ?? 'Whole project'
    if (!(target_seconds > 0)) return refused(`a reel's length is above 0 seconds, not ${target_seconds}`)
    const id = Math.max(0, ...mock.reels.map(r => r.id)) + 1
    const rev = revisionOf(nextRevision(), id, 'proposal', clipsOf(Math.max(1, Math.round(target_seconds / 10)), 40, 600, 10))
    const reel = recount({
      id,
      project_id,
      name: name ?? `${label}, ${Math.floor(target_seconds / 60)}:${String(target_seconds % 60).padStart(2, '0')}`,
      source_id: source?.id ?? null,
      source_name: label,
      target_seconds,
      created: '2026-11-27T09:00:00Z',
      current_id: null,
      current: null,
      open: [rev],
      proposals: 1,
      clips: null,
      duration_seconds: null,
      constraints: [],
    })
    mock.reels = [...mock.reels, reel]
    return HttpResponse.json(reel, { status: 201 })
  }),
  http.get(at(paths.reel), ({ params }) => {
    const r = reelOf(params.id)
    return r ? HttpResponse.json(r) : noReel(params.id)
  }),
  http.post(at(paths.plan), async ({ params, request }) => {
    const r = reelOf(params.id)
    if (!r) return noReel(params.id)
    const { seed } = (await request.json()) as { seed: number }
    const rev = revisionOf(nextRevision(), r.id, 'proposal', clipsOf(9 + (seed % 4), 70 + seed * 13, 650, 12), seed)
    r.open = [rev, ...r.open]
    recount(r)
    return HttpResponse.json(rev, { status: 201 })
  }),
  // Compare-and-swap, as reels.accept: a stale proposal is a 409; the others made on the old current go stale.
  http.post(at(paths.accept), ({ params }) => {
    const r = reelOf(params.id)
    if (!r) return noReel(params.id)
    const v = r.open.find(x => x.id === Number(params.rev))
    if (!v) return notFound(`reel ${r.id} has no open proposal ${String(params.rev)}`)
    if (v.state === 'stale')
      return refused(`The reel has changed since this proposal was made (its current revision is ${r.current_id}): plan it again.`, 409)
    r.open = r.open.filter(x => x !== v).map(x => ({ ...x, state: 'stale' as const }))
    r.current = { ...v, state: 'current', accepted: '2026-11-27T09:05:00Z', accepted_by: 'person' }
    recount(r)
    return HttpResponse.json(r.current)
  }),
  http.post(at(paths.reject), ({ params }) => {
    const r = reelOf(params.id)
    if (!r) return noReel(params.id)
    const v = r.open.find(x => x.id === Number(params.rev))
    if (!v) return refused(`revision ${String(params.rev)} is not an open proposal: only a proposal can be rejected`)
    r.open = r.open.filter(x => x !== v)
    recount(r)
    return HttpResponse.json({ ...v, state: 'rejected' })
  }),
  // A render is queued; one already made for the version is answered again.
  http.post(at(paths.render), ({ params }) => {
    const r = reelOf(params.id)
    if (!r) return noReel(params.id)
    const v = versionOf(r, params.rev)
    if (!v) return notFound(`reel ${r.id} has no revision ${String(params.rev)}`)
    const made = mock.renders.find(x => x.revision_id === v.id && (x.state === 'done' || x.state === 'queued' || x.state === 'running'))
    if (made) return HttpResponse.json(made, { status: 201 })
    const row = renderOf(Math.max(0, ...mock.renders.map(x => x.id)) + 1, v, 'queued')
    mock.renders = [row, ...mock.renders]
    return HttpResponse.json(row, { status: 201 })
  }),
  http.get(at(paths.renders), ({ params }) => {
    const r = reelOf(params.id)
    return r ? HttpResponse.json(mock.renders.filter(x => x.reel_id === r.id)) : noReel(params.id)
  }),
  http.get(at(paths.renderFile), () => new HttpResponse(proxyWebm, { headers: { 'Content-Type': 'video/mp4' } })),
]

// States. A request that never answers is "loading"; 503 is a server that is down. The app's query
// client retries once, so an error shows after about a second (tests turn retries off).

/** Only the pipeline's answer about the tape: the other models not asked yet. */
export function speakersOne() {
  mock.speakers[tapeId] = structuredClone(tapeSpeakersOne)
}
/** The marks saved while the other two models are still being asked (the `speakers` job running). */
export function speakersComparing() {
  mock.speakers[tapeId] = {
    ...structuredClone(tapeSpeakersMarked),
    answers: structuredClone(tapeSpeakersMarked.answers.slice(0, 1)),
    missing: 2,
    comparing: 2,
  }
}
/** The person's marks saved and checked, every answer scored. */
export function speakersMarked() {
  mock.speakers[tapeId] = structuredClone(tapeSpeakersMarked)
}

export const projectsLoading = http.get(at(paths.projects), () => delay('infinite'))
export const projectLoading = http.get(at(paths.project), () => delay('infinite'))
/** The project with no sources in it. */
export const projectEmpty = http.get(at(paths.project), ({ params }) =>
  HttpResponse.json({ ...projectOut(projectOf(params.id) ?? mock.projects[0]), sources: 0, members: [] }),
)
export const projectsEmpty = http.get(at(paths.projects), () => HttpResponse.json([]))
export const projectError = http.get(at(paths.project), down)
export const projectsError = http.get(at(paths.projects), down)
export const addFails = http.post(at(paths.sources), down)
/** The server reads the named file and finds it is not footage. */
export const uploadRefused = (name: string) =>
  http.put(at(paths.projectUploads), ({ request }) =>
    new URL(request.url).searchParams.get('name') === name
      ? refused(`${name} is not footage ffprobe can read: Invalid data found when processing input`)
      : undefined,
  )
/** Sending a file fails: the server cannot answer. */
export const uploadFails = http.put(at(paths.projectUploads), down)

export const systemLoading = http.get(at(paths.system), () => delay('infinite'))
export const systemError = http.get(at(paths.system), down)
export const systemNearlyFull = http.get(at(paths.system), () => HttpResponse.json(nearlyFull))
export const systemModelsDown = http.get(at(paths.system), () => HttpResponse.json(modelsDown))
/** A server installed from a wheel (no source commit) whose home folder's disk could not be read. */
export const systemUnread = http.get(at(paths.system), () =>
  HttpResponse.json({
    ...systemStatus,
    commit: null,
    folders: [{ name: 'home', path: '/home/ada/.reels', exists: true, free_bytes: null, total_bytes: null }],
  }),
)

export const scenesLoading = http.get(at(paths.scenes), () => delay('infinite'))
export const scenesError = http.get(at(paths.scenes), down)
export const scenesPartWay = http.get(at(paths.scenes), () => HttpResponse.json(tapeScenesPartWay))
/** Grouped into chapters, the names still being written: the second has none yet. */
export const scenesUnnamed = http.get(at(paths.scenes), () =>
  HttpResponse.json({
    ...tapeScenes,
    analysis: { ...tapeScenes.analysis, named: 2 },
    chapters: tapeScenes.chapters!.map(c => (c.index === 1 ? { ...c, name: null } : c)),
  }),
)
/** Corrected by the person, and grouped by it: the start of chapter 2 and scene 2's place in chapter 1 marked as the
 *  grouping had them, and chapter 2 under their own title. */
export const scenesCorrected = http.get(at(paths.scenes), () =>
  HttpResponse.json(correctedScenes({ 1: false, 3: true }, { 3: 'Dinner at Grandma’s' })),
)
/** A mark the job has not grouped by yet: the chapters as they were, and the page saying it is regrouping. */
export const scenesRegrouping = http.get(at(paths.scenes), () =>
  HttpResponse.json({ ...tapeScenes, regrouping: true, scenes: tapeScenes.scenes.map(s => (s.index === 2 ? { ...s, mark: true } : s)) }),
)
/** The tape before its scenes are grouped. */
export const scenesWaiting = http.get(at(paths.scenes), () => HttpResponse.json(waitingScenes(tapeId)))
/** The people waiting to be named: three groups left, and the tape's run waiting at the gate. */
export const peopleNaming = [
  http.get(at(paths.people), () => HttpResponse.json(tapePeopleNaming)),
  http.get(at(paths.run), () => HttpResponse.json(fresh(tapeRunNaming))),
  http.get(at(paths.scenes), () =>
    HttpResponse.json({
      ...tapeScenes,
      analysis: { ...tapeScenes.analysis, cast: false, described: 0, chapters: false, named: 0 },
      chapters: null,
      scenes: tapeScenes.scenes.map(s => ({ ...s, description: null, people: null })),
    }),
  ),
]
/** The speakers' states for stories and screenshots, as handlers (tests use `speakersOne`/`speakersMarked`). */
export const speakersMarkedState = http.get(at(paths.speakers), ({ request }) =>
  HttpResponse.json(shown(tapeSpeakersMarked, revealed(request))),
)
export const speakersOneState = http.get(at(paths.speakers), ({ request }) => HttpResponse.json(shown(tapeSpeakersOne, revealed(request))))
export const speakersLoading = http.get(at(paths.speakers), () => delay('infinite'))
export const speakerMarksFailing = http.put(at(paths.speakerMarks), () =>
  HttpResponse.json({ detail: 'the database is not answering' }, { status: 503 }),
)
export const peopleLoading = http.get(at(paths.people), () => delay('infinite'))
export const transcriptWaiting = http.get(at(paths.transcript), () =>
  HttpResponse.json({ language: null, model: null, waiting: 'Listening for speech (the transcript step).', segments: [] }),
)
export const peaksLoading = http.get(at(paths.peaks), () => delay('infinite'))
// The queue's states answer its list and its counts alike (`/api/jobs*`), so the finding agrees with the table.
const queue = (answer: (counts: boolean) => Response | Promise<Response>) =>
  http.get(at(`${paths.jobs}*`), ({ request }) => answer(new URL(request.url).pathname.endsWith('/counts')))
export const jobsLoading = queue(async () => {
  await delay('infinite')
  return down()
})
export const jobsEmpty = queue(counts => HttpResponse.json(counts ? {} : { items: [], next: null, total: 0 }))
export const jobsError = queue(down)
/** More jobs than the page shows: the list is cut, and says so. */
export const jobsMore = http.get(at(paths.jobs), () => HttpResponse.json(fresh({ items: mock.jobs, next: 'c200', total: 1340 })))

/** The tape part way through its pipeline, its job running. */
export const runPartWay = http.get(at(paths.run), () => HttpResponse.json(fresh(tapeRunPartWay)))
/** The tape's faces stage failed, and its job waits to try again. */
export const runFailed = http.get(at(paths.run), () => HttpResponse.json(fresh(tapeRunFailed)))
/** The person has confirmed the chapters. */
export const runChecked = http.get(at(paths.run), () => HttpResponse.json(fresh(tapeRunChecked)))
export const runError = http.get(at(paths.run), down)
/** The tape before its scenes are grouped: the scenes step next, nothing running (as `scenesWaiting`). */
export const runWaiting = http.get(at(paths.run), () =>
  HttpResponse.json(
    fresh(
      tapeRun(tapeId, {
        scenes: 'ready',
        faces: 'ready',
        transcript: 'ready',
        describe: 'blocked',
        chapters: 'blocked',
        name_chapters: 'blocked',
      }),
    ),
  ),
)

export const reelsLoading = http.get(at(paths.reels), () => delay('infinite'))
export const reelsEmpty = http.get(at(paths.reels), () => HttpResponse.json([]))
export const reelsError = http.get(at(paths.reels), down)
export const reelLoading = http.get(at(paths.reel), () => delay('infinite'))
export const reelError = http.get(at(paths.reel), down)
/** The tape's reel with its current version's render waiting on the queue. */
export const renderQueued = http.get(at(paths.renders), () =>
  HttpResponse.json([renderOf(1, initialReels[0].current as Revision, 'queued')]),
)
/** The render failed: the tape changed on disk since it was added. */
export const renderFailed = http.get(at(paths.renders), () =>
  HttpResponse.json([renderOf(1, initialReels[0].current as Revision, 'failed')]),
)
/** The proposal on the tape's reel made on an older version: it cannot be accepted. */
export const reelStale = http.get(at(paths.reel), () =>
  HttpResponse.json({ ...initialReels[0], proposals: 0, open: initialReels[0].open.map(v => ({ ...v, state: 'stale' })) }),
)
/** Accepting answers 409: someone accepted another version meanwhile. */
export const acceptConflict = http.post(at(paths.accept), () =>
  refused('The reel has changed since this proposal was made (its current revision is 4): plan it again.', 409),
)
/** Rendering is refused: a clip's tape is not hashed yet. */
export const renderRefused = http.post(at(paths.render), () =>
  refused("a clip's tape (source 5) is not hashed yet: render it after the hash step"),
)
