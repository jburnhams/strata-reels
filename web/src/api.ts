// The server's endpoints, typed from the server itself. `./app openapi` writes web/openapi.json from the
// FastAPI routes, and `npm run api-types` (strata-react's strata-api-types) turns it into
// api.generated.ts, which is committed and never edited: a route or model change on the Python side
// shows up here as a type error, and CI fails a stale file on both sides (`app openapi --check`,
// `npm run api-types:check`).
//
// Reads go through useLoad and writes through useAsyncAction; both call `api`, a
// createTypedApi over the generated paths, so the path, its {params}, the query, the JSON body and the
// answer are all checked. It puts the app's base before every path (the server gives every page a
// relative <base> back to its root, so the app works behind a reverse proxy at /<prefix>/), and a
// non-2xx answer throws HttpError with the server's own sentence (`detail`) as its `reason`.
import { createTypedApi } from 'strata-react'
import type { paths, Schema } from './api.generated'

export type Source = Schema<'Described'>
export type SourceGroup = Schema<'SourceGroupOut'>
export type SourceGroupDetail = Schema<'SourceGroupDetail'>
export type DeleteSegment = Schema<'DeleteSegmentOut'>
export type ExportItem = Schema<'ExportOut'>
export type SourceExports = Schema<'SourceExportsOut'>
export type ExportKind = ExportItem['kind']
export type Rating = Schema<'RatingOut'>
export type SplitSource = Schema<'SplitSourceOut'>
export type Video = Schema<'Video'>
export type Folder = Schema<'Folder'>
export type Scenes = Schema<'Scenes'>
export type Scene = Schema<'Scene'>
export type SourceStills = Schema<'SourceStills'>
export type StillItem = Schema<'StillItem'>
export type Chapter = Schema<'Chapter'>
export type Transcript = Schema<'Transcript'>
export type Peaks = Schema<'Peaks'>
/** A tape's faces as the People tab shows them (src/app/people.py): groups of tracks to name, people named. */
export type People = Schema<'People'>
export type FaceGroup = Schema<'Group'>
/** One track of a group: its first still, how long it is on screen and when it starts. */
export type FaceMember = Schema<'Member'>
export type Person = Schema<'Person'>
export type CaptureDate = Schema<'CaptureDate'>
export type EffectiveDate = Schema<'EffectiveDate'>
export type CastReference = Schema<'CastReference'>
export type CastPersonReferences = Schema<'CastPersonReferences'>
export type CastReferences = Schema<'CastReferences'>
export type CastAges = Schema<'CastAges'>
export type PersonAgeAt = Schema<'PersonAgeAt'>
export type PersonAgeSummary = Schema<'PersonAgeSummary'>
export type Speakers = Schema<'Speakers'>
export type Answer = Schema<'AnswerOut'>
export type Stems = Schema<'StemsOut'>
export type StemFile = Schema<'StemFileOut'>
/** The songs recognised on a project's tapes, merged by title and artist (src/app/songs.py). */
export type ProjectSongs = Schema<'ProjectSongsOut'>
/** The songs recognised in a tape's music stem (src/app/songs.py). */
export type Songs = Schema<'SongsOut'>
export type SpeakerIdentity = Schema<'SpeakerIdentityOut'>
export type VoiceSuggestion = Schema<'VoiceSuggestionOut'>
export type IdentifyResult = Schema<'IdentifyOut'>
/** Someone the face store knows already, to add a group to. */
export type Known = Schema<'Known'>
export type Job = Schema<'Task'>
export type AlignTimeline = Schema<'AlignTimelineOut'>
export type JobsPage = Schema<'Page_Task_'>
/** A tape's way through its pipeline (`jobs.TAPE`), from strata-python's shared workflow routes. */
export type WorkflowRun = Schema<'WorkflowRun'>
/** `GET /api/system`: strata-python's SystemInfo plus this app's own numbers (src/app/system.py
 *  AppNumbers), merged into one schema by `add_system`. */
export type SystemStatus = Schema<'StrataReelsSystemInfo'>

/** A project in the list, and one with its sources in the order it plays them (src/app/projects.py). */
/** A look the Look tab offers (src/app/looks.py), and a picture of the project's footage to show it on. */
export type Look = Schema<'LookOut'>
export type LookSample = Schema<'SampleOut'>
export type Project = Schema<'ProjectOut'>
export type ProjectDetail = Schema<'ProjectDetail'>

/** A reel in the list, and one with its versions (src/app/reels.py). */
export type Reel = Schema<'ReelOut'>
/** Who is named across a project's tapes, merged by the face store's identity (src/app/people.py). */
export type ProjectPeople = Schema<'ProjectPeople'>
export type ReelDetail = Schema<'ReelDetail'>
/** One version of a reel: its clips, and whether it is a proposal, the current one, past or rejected. */
export type Revision = Schema<'RevisionOut'>
export type Clip = Schema<'Clip'>
/** A version rendered to a file (src/app/renders.py): its job's state, then the file and its manifest. */
export type Render = Schema<'RenderOut'>
export type CastReferencePacks = Schema<'CastReferencePacks'>
export type CastPersonPacks = Schema<'CastPersonPacks'>
export type ReferencePack = Schema<'ReferencePack'>
export type ReferencePackSlot = Schema<'ReferencePackSlot'>

/** A project's one timeline as the editor loads it, one saved state of it, and one edit of it (src/app/timelines.py). */
export type TimelineState = Schema<'TimelineOut'>
export type Step = Schema<'StepOut'>
/** The timeline rendered to a file, in full or as a quick preview of a window (src/app/timeline_render.py). */
export type TimelineRender = Schema<'TimelineRenderOut'>
export type TimelineRenderIn = Schema<'TimelineRenderIn'>
export type TimelineEdit = Omit<Schema<'TimelineEditIn'>, 'base' | 'name' | 'shots'> & { name?: string; shots?: string[] }

/** What a timeline can hold as filters: each kind with its domain and settings, and the presets (GET /api/filter-kinds). */
export type FilterKinds = Schema<'FilterKindsOut'>
export type DetectScreen = Schema<'DetectScreenOut'>
/** Computed multi-cam vision-mix plan (GET /api/projects/{project_id}/timeline/visionmixer). */
export type VisionMixPlan = Schema<'VisionMixPlanOut'>
export type VisionSegment = Schema<'VisionSegmentOut'>
export type VisionTile = Schema<'VisionTileOut'>

export const api = createTypedApi<paths>()

/** Whether a query key is a project's People tab (`keys.projectPeople`), for the writes that change who is named. */
export const isProjectPeople = (key: readonly unknown[]): boolean => key[0] === 'projects' && key[2] === 'people'

/** The query keys the screens share, so a write can invalidate every read it changes. */
export const keys = {
  system: ['system'],
  sources: ['sources'],
  sourceGroup: (id: number) => ['source-groups', id] as const,
  projects: ['projects'],
  project: (id: number) => ['projects', id] as const,
  projectPeople: (id: number) => ['projects', id, 'people'] as const,
  projectSongs: (id: number) => ['projects', id, 'songs'] as const,
  scenes: (id: number) => ['sources', id, 'scenes'] as const,
  stills: (id: number) => ['sources', id, 'stills'] as const,
  sourceExports: (id: number, projectId?: number) => ['sources', id, 'exports', projectId ?? null] as const,
  ratings: (id: number) => ['sources', id, 'ratings'] as const,
  transcript: (id: number) => ['sources', id, 'transcript'] as const,
  peaks: (id: number) => ['sources', id, 'peaks'] as const,
  people: (id: number) => ['sources', id, 'people'] as const,
  captureDate: (id: number) => ['sources', id, 'capture-date'] as const,
  castReferences: (id: number) => ['sources', id, 'cast-references'] as const,
  castAges: (id: number) => ['sources', id, 'cast-ages'] as const,
  castReferencePacks: (id: number) => ['sources', id, 'cast-reference-packs'] as const,
  speakers: (id: number) => ['sources', id, 'speakers'] as const,
  stems: (id: number) => ['sources', id, 'stems'] as const,
  // The version is the stems' URLs (they carry the stems' key): a new split reads the songs again, not the old ones.
  songs: (id: number, version: string) => ['sources', id, 'songs', version] as const,
  // The version is the speaker stems' key: a rebuild under the same label reads its peaks again, not the old ones.
  stemPeaks: (id: number, stem: string, version: string | null) => ['sources', id, 'stems', 'peaks', stem, version] as const,
  known: ['people'],
  jobs: ['jobs'],
  run: (id: number) => ['sources', id, 'run'] as const,
  runs: ['sources', 'runs'],
  looks: ['looks'],
  colourStudio: (id: number, look: string, strength: number, fix: boolean) =>
    ['projects', id, 'colour-studio', look, strength, fix] as const,
  projectMotion: (id: number) => ['projects', id, 'motion'] as const,
  timeline: (id: number) => ['projects', id, 'timeline'] as const,
  filterKinds: ['filter-kinds'] as const,
  timelineSteps: (id: number) => ['projects', id, 'timeline', 'steps'] as const,
  timelineRenders: (id: number) => ['projects', id, 'timeline', 'renders'] as const,
  reels: ['reels'],
  projectReels: (id: number) => ['reels', 'project', id] as const,
  reel: (id: number) => ['reels', id] as const,
  renders: (id: number) => ['reels', id, 'renders'] as const,
} as const

/** The tape pipeline's name for a source (src/app/jobs.py `subject_of`). */
export const subjectOf = (id: number) => `source:${String(id)}`

/** The queue's task states that mean a job has ended (strata-python's queue). */
export const FINISHED = ['done', 'failed', 'cancelled'] as const

/** Every tape's run (`GET /api/workflows/tape/subjects`), all pages, keyed by source id. */
export async function allRuns(): Promise<Map<number, WorkflowRun>> {
  const runs = new Map<number, WorkflowRun>()
  let after: string | undefined
  do {
    const page = await api.get('/api/workflows/tape/subjects', { query: { limit: 200, ...(after ? { after } : {}) } })
    for (const run of page.items) runs.set(Number(run.subject.replace(/^source:/, '')), run)
    after = page.next ?? undefined
  } while (after)
  return runs
}
