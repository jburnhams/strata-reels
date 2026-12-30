"""The application server: `./app serve` starts the FastAPI backend and serves the built React app.

    ./app serve [--host 127.0.0.1] [--port 8360]

From strata-python: GET /api/health, GET and PUT /api/settings, GET /api/system, /api/docs, /api/openapi.json, the
error answers ({detail, payload}) and the web app's pages. This app's own routes:

    GET /api/sources                  every source, oldest first
    POST /api/reels {project_id, source_id?, target_seconds, name?}   a reel of a source in the project (400 when it is
                                      not), or without source_id across every tape of the project with its scenes grouped
    PUT /api/projects/{id}/uploads?name=<file name>   a file sent as the request body (any video, sound or still picture): saved in the
                                      project's folder and added as its source; 201 new, 200 already a source, 400 not footage
    POST /api/sources {path, project_id?}  add footage (to the Library without a project): 201 when new, 200 when it is already a source, 400 when it cannot be one;
                                      its tape's analysis is queued (`jobs.TAPE`, one job
                                      that runs every stage not yet done)
    GET /api/projects/{id}/songs      the songs recognised on its tapes, merged by title and artist (asks nobody)
    GET /api/projects/{id}/people     who is named across the project's tapes, merged by the face store's identity
    GET /api/projects                 every project; POST {name} makes one; GET /api/projects/{id} has its sources in play
                                      order; PUT {name} renames; POST /api/projects/{id}/sources {source_id} adds a source
                                      (201, or 200 when it was there) and DELETE /api/projects/{id}/sources/{source_id}
                                      takes it out (400 while a reel of the project is cut from it)
    GET /api/projects/{id}/timeline   the project's one timeline: its newest revision's document (empty before the first edit) and the
                                      revision to name as `base`; GET .../timeline/revisions lists every saved state, newest first
    POST /api/projects/{id}/timeline/add {base, source_id, kind: chapter|scene|shot, index, at?}   put a chapter, scene or shot of one
                                      of the project's tapes on the timeline (a chapter or scene as one group) and save it
    POST /api/projects/{id}/timeline/edit {base, op, ...}   group, ungroup, move, trim, delete, audio or restore; and filter_add, filter_move,
                                      filter_trim, filter_set, filter_attach or filter_delete (effects on the timeline); saved as a new revision
                                      (409 when `base` is no longer the newest)
    GET /api/projects/{id}/colour-studio?look=&strength=   the project's sources as shot, fixed and with the look, and how far apart they are
    GET /api/projects/{id}/colour-studio/{source_id}/{shot|fixed|look}?look=&strength=   one such picture (JPEG)
    PUT /api/projects/{id}/colour-studio/apply {source_ids, look, strength}   tag the chosen sources with the look in this project
    POST /api/projects/{id}/colour-studio/fit-reference {reference_source_id, source_ids?, method?, luma?, max_shift?}   fit a `.cube` look from a reference source via strata-models' `colour-transfer`
    POST /api/projects/{id}/colour-studio/match-set {source_ids?, exposure?, match?, look?, strength?, max_shift?}   per-source `.cube` LUTs matching exposure (roll-off) and optional MKL colour across the set
    PUT /api/projects/{id}/colour-studio/apply-set {items: [{source_id, look, strength}]}   tag each source with its own look in this project atomically
    GET /api/looks/export?look=&strength=   download a look (built-in or fitted reference) as a `.cube` file
    PUT /api/projects/{id}/sources/{source_id}/look {look, strength}   this source's own look in this project (None clears it): laid on its
                                      cuts after the shot's colour fix, before the project's look; another project keeps its own
    POST /api/projects/{id}/timeline/render {profile: full|preview, skip?: [colour|look|effects|stems], start?, end?}   render the
                                      timeline's newest revision (or the window [start, end) of it, seconds on the timeline) by the one
                                      pipeline: `full` at the output's size with every step, `preview` small and fast without the colour
                                      fix and the look; `skip` names the steps to leave out in place of the profile's own. 201; the same
                                      render is found, not made again. GET .../timeline/renders lists them, GET .../renders/{id} one with
                                      its manifest, GET .../renders/{id}/file the video
    GET /api/sources/{id}             one source (404 when there is none)
    GET /api/sources/{id}/scenes      its scenes with their pictures, speech, descriptions and faces, as far as the
                                      jobs have got (`browse.Scenes`; `waiting` says what for while there are none)
    PUT /api/sources/{id}/scenes/{n}/chapter-mark {start}   the person's word on whether a chapter starts at scene n
    PUT /api/sources/{id}/shots/{n}/scene-mark {start}      the person's word on whether a scene starts at shot n
                                      (true, false, or null to take it back); queues the tape's job, which groups the
                                      chapters again; answers the scenes as they are now (`regrouping` true meanwhile)
    PUT /api/sources/{id}/scenes/{n}/chapter-title {title}  the person's title for the chapter that starts at scene n
                                      (null: the namer's again; 400 when none starts there now)
    GET /api/sources/{id}/colour      each shot's colour fix (`colour.ShotColour`) and whether the person left it as it was
    PUT /api/sources/{id}/colour/{start_frame} {leave}   leave a shot as it was (true) or fix it again (false); 404 for a
                                      frame no shot starts at
    GET /api/sources/{id}/people      its faces (`people.People`): groups of tracks left to name, the people named
    POST /api/sources/{id}/people {tracks, answer: name|not-faces|skip, name?, person?}   the person's answer for a
                                      group; queues the tape's job (the gate asks again, the cast is made again)
    GET /api/files/{signature}/face-crops/{id}/{face}   one of its faces, cut from its still by strata-models' face
                                      store: the link the People answer gives, read from disk with no database
    GET /api/people?q=                people the face store knows, to add a group to
    GET /api/sources/{id}/speakers[?reveal=true]   who speaks when (`speakers.Speakers`): the person's marks (or the draft
                                      before any), each model's answer named blind (A, B, ...; `reveal` names the
                                      models) with its tracks and its error rate against the marks' checked stretch
    PUT /api/sources/{id}/speakers/marks {turns, drafted_from?, checked?}   keep the person's marks (an override)
    POST /api/sources/{id}/speakers/compare   queue the `speakers` job: each candidate model not yet asked (202)
    GET /api/sources/{id}/speakers/labels     the marks in the checked stretch as an Audacity label track (a download)
    GET /api/sources/{id}/speakers/{answer}/tracks/{voice}   one voice's track of one answer (FLAC)
    GET /api/sources/{id}/transcript  its speech, segment by segment with word timings
    GET /api/sources/{id}/peaks?buckets=4000   its waveform, reduced to that many slices (404 before it is made)
    GET /api/sources/{id}/proxy       the browser copy, with range requests so the player can seek
    GET /api/sources/{id}/thumbnails/{name}, .../keyframes/{name}   a picture named in its result
    GET /api/sources/{id}/chapters/{n}/clip, .../scenes/{n}/clip, .../shots/{n}/clip   streamed stream-copy download of
                                      that chapter, scene or shot straight from the source file

Reels (`reels`, plan step 5): a tape's highlight reel as immutable revisions, proposed by the planner (`planner`)
and accepted by the person; pins, bans and locks are overrides on the reel that every plan keeps:

    GET /api/reels[?source=id]        every reel, with its current revision's length
    POST /api/reels {source_id, target_seconds, name?}   a new reel and its first proposal (404 before the scenes)
    GET /api/reels/{reel}             the reel, its current revision, open proposals and constraints
    GET /api/reels/{reel}/revisions/{rev}   one revision's clips (exact source ranges, with seconds for the page)
    POST /api/reels/{reel}/plan {seed?, target_seconds?}   a new proposal on the current revision
    POST /api/reels/{reel}/revisions/{rev}/accept   make it current: 409 when the reel moved on since it was made
    POST /api/reels/{reel}/revisions/{rev}/reject
    POST /api/reels/{reel}/constraints {kind: pin|ban, scene, source_id?} or {kind: lock, clip}   (source_id names the
                                      tape of the scene; a reel across several tapes needs it)
    DELETE /api/reels/{reel}/constraints/{id}

Renders (`renders`, spec S8): a revision rendered from the tape by ffmpeg on the job queue, frame exact, with a manifest:

    POST /api/reels/{reel}/revisions/{rev}/render   queue its render (or find the one made from the same clips): 201
    GET /api/reels/{reel}/renders                   every render of the reel, newest first, with its job's state
    GET /api/reels/{reel}/renders/{id}              one, with its manifest once made
    GET /api/reels/{reel}/renders/{id}/file         the file, as a download named after the reel

From strata-python's `add_jobs`: GET /api/jobs (newest first, filtered by state, kind or domain), GET
/api/jobs/counts, GET /api/jobs/{id}, POST /api/jobs/{id}/cancel and POST /api/jobs/{id}/retry, which strata-react's
`JobsTable` reads.

From strata-python's `add_workflow`, the tape pipeline's steps (subject `source:<id>`), which strata-react's
`WorkflowSteps` draws:

    GET /api/workflows/tape/subjects                    every tape's run (`?state=failed` for the failed ones)
    GET /api/workflows/tape/subjects/{subject}          each stage's state and last record, and the job advancing it
    GET /api/workflows/tape/subjects/{subject}/stages/{stage}   that stage's history
    POST /api/workflows/tape/subjects/{subject}/run     queue the tape's job again (a retry after a failure)
    POST .../stages/check_chapters/approve              the person says the chapters are right (the gate)
    POST .../stages/name_people/approve                 the person skips the faces left to name (the gate approves
                                                        itself once none are)
    POST .../stages/{stage}/clear                       forget a stage and what follows it, then run

The server runs the job queue (`app.jobs.Runner`) while it is up: jobs start once the database is open.

Every other path serves the web app (`src/app/server/static/index.html` when built with `cd web && npm run build`,
else the plain stand-in `landing.html`), so a reload or a shared link to /settings?tab=appearance opens that screen.
The routes are typed (response models from `sources`), so `./app openapi` writes `web/openapi.json` and the web app's
types are generated from it."""

import contextlib
import os
import threading
from collections.abc import AsyncGenerator, Callable, Sequence
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from strata_python import media, web
from strata_python.client import ServiceClient
from strata_python.clients import models
from strata_python.db.web import DbSession, add_database
from strata_python.tasks.web import add_jobs
from strata_python.workflow.store import DbStore
from strata_python.workflow.web import add_workflow

from app import (
    __version__,
    align,
    browse,
    chapters,
    clips,
    colour,
    colourstudio,
    dates,
    db,
    exports,
    filter_kinds,
    greenscreen,
    jobs,
    looks,
    loudness,
    motion,
    people,
    planner,
    projects,
    ratings,
    reels,
    renders,
    results,
    scenes,
    settings,
    songs,
    sources,
    speakers,
    speech,
    stems,
    still_extract,
    stills,
    system,
    timeline_render,
    timelines,
    uploads,
    visionmixer,
)

# A thumbnail or keyframe URL carries its result's key (`?v=`, browse.py), so a new recipe is a new URL and the browser
# may keep the old one for good. The proxy's URL is the tape's, whichever proxy is current, so it is checked each time.
IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
LANDING = os.path.join(HERE, "landing.html")
COMMIT = web.source_commit(__file__)  # None when installed from a wheel


class SourceIn(BaseModel):
    """Footage to add, to a project (the Library when none is named)."""

    path: str
    project_id: int | None = None


class SplitSourceIn(BaseModel):
    at: float | None = None
    at_frame: int | None = None
    name: str | None = None


class SplitSourceOut(BaseModel):
    first: sources.Described
    second: sources.Described


class GroupSourcesIn(BaseModel):
    source_ids: list[int]
    name: str | None = None


class RenameGroupIn(BaseModel):
    name: str


class GroupMemberRemovedOut(BaseModel):
    group: sources.SourceGroupDetail | None = None


class ProjectIn(BaseModel):
    name: str


class ProjectAspectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt key must not read as match-source and clear the aspect ratio

    aspect_ratio: str | None = None


class ProjectResolutionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output_height: int | None = None


class ProjectGrainIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grain_method: str | None = None
    grain_strength: float = 4.0
    grain_size: float = 1.0


class ExportRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: exports.ExportKind
    item_index: int | None = None
    project_id: int | None = None


class GreenScreenDetectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filter_id: str


class LookIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt key must not read as "no look" and clear the project's look

    look: str | None = None  # the id of a look from /api/looks, None for none
    strength: float = 1.0
    neutralise: bool | None = None  # whether renders get each shot's colour fix; None leaves it as it is


class SourceLookIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt key must not read as "no look" and clear the source's look

    look: str | None = None  # the id of a look from /api/looks, None clears this source's look in the project
    strength: float = 1.0


class StudioApplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_ids: list[int]  # the sources to tag; the look is laid on each of them in this project
    look: str | None = None  # the id of a look from /api/looks, None clears the chosen sources' looks
    strength: float = 1.0


class FitReferenceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reference_source_id: int  # the source whose picture sets the target look
    source_ids: list[int] = []  # target sources to fit against (empty: all other picture sources in the project)
    method: str = "mkl"  # mkl | reinhard | quantile
    luma: str = "keep"  # keep | match
    max_shift: float = 12.0  # Lab cap on any colour move
    fix: bool | None = None  # override project.neutralise for draft studio previews


class MatchSetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_ids: list[int] = []  # empty: every picture-bearing source in the project
    exposure: float = 0.7  # set-target exposure roll-off strength (0..1)
    match: float = 0.0  # optional MKL set colour match strength (0..1)
    look: str | None = None  # optional shared look composed after exposure and set match
    strength: float = 1.0
    max_shift: float = 12.0
    fix: bool | None = None  # override project.neutralise for draft studio previews


class StudioTagItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: int
    look: str | None = None
    strength: float = 1.0


class StudioApplySetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[StudioTagItemIn]


class PreviewVideoIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    look: str | None = None
    strength: float = 1.0
    fix: bool | None = None
    seconds: float = looks.VIDEO_PREVIEW_SECONDS


class ProjectSourceIn(BaseModel):
    source_id: int


class LeaveIn(BaseModel):
    leave: bool  # True: leave the shot as it was; False: fix it again


class MotionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: float = 0.0
    seconds: float = motion.DEFAULT_SECONDS
    highpass: float = motion.DEFAULT_HIGHPASS


class MarkIn(BaseModel):
    """Whether a chapter starts at the scene: True starts one, False keeps it with the chapter before, None leaves it
    to the grouping (the mark taken back)."""

    start: bool | None


class TitleIn(BaseModel):
    """The person's title for a chapter; None goes back to the name the namer gave it."""

    title: str | None


class AnswerIn(BaseModel):
    """The person's answer for a group of a tape's face tracks: name them (a new person called `name`, or `person`, known
    already), say they are not faces, or skip them."""

    tracks: list[str]
    answer: people.Answer
    name: str | None = None
    person: int | None = None


class Known(BaseModel):
    """A person the face store knows, to add a group to."""

    id: int
    name: str | None
    faces: int


class CaptureDateIn(BaseModel):
    """When a tape was recorded (partial ISO `YYYY`, `YYYY-MM`, or `YYYY-MM-DD`, or `None` to clear)."""

    date: str | None = None
    precision: str | None = None


class GeneratePackIn(BaseModel):
    """Trigger 5-pose target-age reference pack generation for one person/age, or for all missing cast ages."""

    identity_id: int | None = None
    target_age: float | None = None
    gender: str | None = None


class RegenerateSlotIn(BaseModel):
    """Regenerate one pose angle in an existing target-age reference pack."""

    pose: str


class ReelIn(BaseModel):
    """A new reel of a tape: its length in seconds, and a name (else the tape's and the length)."""

    project_id: int
    source_id: int | None = None  # None: across every tape of the project that has its scenes
    target_seconds: float
    name: str | None = None


class TimelineAddIn(BaseModel):
    """Add a chapter, scene, shot (numbered from 0 as the browser shows them), or whole source of the project."""

    base: int | None = None
    source_id: int
    kind: Literal["chapter", "scene", "shot", "source"]
    index: int = 0
    at: str | None = None
    lane: int | None = None


class TimelineAddAllIn(BaseModel):
    """Add every playable video and audio source in the project to the timeline."""

    base: int | None = None
    stack: bool = True


class TimelineAlignIn(BaseModel):
    """Align every other shot on the timeline to a chosen reference shot (usually an audio track)."""

    base: int | None = None
    reference_shot_id: str


class TimelineRenderIn(BaseModel):
    """What to render of the timeline: how (`profile`, the steps `skip`ped in place of its own) and which part (a window)."""

    model_config = ConfigDict(extra="forbid")
    profile: Literal["full", "preview"] = "preview"
    skip: list[Literal["colour", "look", "effects", "stems"]] | None = None
    start: str | None = None  # exact seconds on the timeline (mediatime text); None for the beginning
    end: str | None = None  # None for the end


class TimelineEditIn(BaseModel):
    """One edit of the timeline, saved as its own revision. Which fields are read depends on `op`."""

    base: int | None = None
    op: Literal[
        "group", "ungroup", "move", "trim", "delete", "audio", "subtract", "restore",
        "filter_add", "filter_move", "filter_trim", "filter_set", "filter_attach", "filter_delete",
        "filter_preset", "filter_link", "filter_unlink",
    ]  # fmt: skip
    shots: list[str] = []
    group: str | None = None
    name: str = "Group"
    at: str | None = None
    start: str | None = None
    end: str | None = None
    gain_db: float | None = None
    stems: list[dict[str, Any]] | None = None
    mute: bool | None = None
    video_mute: bool | None = None
    normalize: bool | None = None
    reference_shot_id: str | None = None  # subtract: master audio shot to subtract from overlapping clips
    amount: float | None = None  # subtract: 0.0..1.0 subtraction strength
    revision: int | None = None  # restore: the saved state to go back to
    # filters (`filter_*`): `shots[0]` is the shot a filter is attached to (none: free); `at` is its start on the timeline
    filter: str | None = None
    filters: list[str] | None = None
    kind: str | None = None
    length: str | None = None
    lane: int | None = None
    params: dict[str, Any] | None = None
    seed: int | None = None
    label: str | None = None
    link: list[str] | None = None  # filter_add: the filters it is linked to
    other: str | None = None  # filter_link: the filter to link `filter` to
    preset: str | None = None  # filter_preset: a name from the presets of GET /api/filter-kinds
    audio_lane: int | None = None  # filter_preset: the lane of the sound items


class PlanIn(BaseModel):
    """Plan the reel again: another seed for another version, or another length (which becomes the reel's)."""

    seed: int = 0
    target_seconds: float | None = None


class ConstraintIn(BaseModel):
    """A pin or ban names a scene (from 0, the tape's scenes now), a lock a clip of one of the reel's revisions."""

    kind: planner.Kind
    scene: int | None = None
    source_id: int | None = None  # the tape of the scene: needed by a reel across several tapes
    clip: str | None = None


class MarksIn(BaseModel):
    """The person's speaker marks: every turn as [start, end, name] (name `?` for one nobody could make out), the answer
    they started from (its blind name), and the stretch they have been through (None: not said)."""

    turns: list[tuple[float, float, str]]
    drafted_from: str | None = None
    checked: tuple[float, float] | None = None


class SpeakerStemsIn(BaseModel):
    """Request to extract per-speaker stems from the tape's `audio-stems` speech track."""

    separate_overlaps: bool = True


class ConfirmSpeakerIn(BaseModel):
    """Confirm that an anonymous speaker label (e.g. `S1`) belongs to `identity_id`."""

    speaker_label: str
    identity_id: int
    name: str | None = None
    speaker_stems_key: str | None = None


WHO = "person"  # the apps have no logins yet: the same word the shared workflow routes record


def create_app(*, run_jobs: Literal["processes", "threads", "off"] = "processes") -> FastAPI:
    """The server. Jobs run in job processes of their own; the unit tests run them on threads or not at all
    (`"off"` leaves them queued), since a unit test starts no processes."""
    app = web.base_app("strata-reels", __version__, settings.SETTINGS, commit=COMMIT)
    # A SourceError is a ValueError (400) and a missing record a KeyError (404): no try/except in the routes.
    web.add_error_handlers(app)

    @app.exception_handler(models.Unavailable)
    def _models_unavailable(_request: Request, exc: models.Unavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(models.JobFailed)
    def _models_failed(_request: Request, exc: models.JobFailed) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    # Opened and migrated on the first request that needs it, so a server nobody records on makes no database.
    records = add_database(app, db.PROJECT, default=db.default_url)
    if run_jobs != "off":
        # Only warm on boot in real server mode ("processes"); tests run with "threads" or "off" and should not
        # spawn stray background threads against strata-models.
        _run_jobs(
            app,
            jobs.Runner(records, isolate=run_jobs == "processes"),
            warm=(lambda: people.warm_all(records.engine())) if run_jobs == "processes" else None,
        )

    # Annotated with its model, so the schema names the page's fields (`StrataReelsSystemInfo`) and the web app's
    # type is generated, not written beside it.
    def numbers() -> system.AppNumbers:
        with Session(records.engine()) as s:
            n = sources.count(s)
        return system.AppNumbers(sources=n, home_bytes=system.folder_bytes(settings.SETTINGS.home()))

    # strata-models does every analysis step, so the System page says whether it is up (its health, probed per read).
    web.add_system(
        app,
        __version__,
        commit=COMMIT,
        folders={"home": settings.SETTINGS.home},
        services={"strata-models": ServiceClient(models.url, app="strata-reels")},
        extra=numbers,
    )

    @app.get("/api/sources")
    def get_sources(s: DbSession) -> list[sources.Described]:
        return [sources.Described.of(x) for x in sources.all_sources(s)]

    # Projects (`projects`): collections of sources; the per-source pipeline below does not know them.
    @app.get("/api/projects")
    def get_projects(s: DbSession) -> list[projects.ProjectOut]:
        return [projects.out(s, p) for p in projects.all_projects(s)]

    @app.post("/api/projects", status_code=201)
    def post_project(b: ProjectIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.create(s, b.name)
        s.commit()
        return projects.detail(s, project)

    @app.get("/api/projects/{project_id}")
    def get_project(project_id: int, s: DbSession) -> projects.ProjectDetail:
        return projects.detail(s, projects.get(s, project_id))

    @app.put("/api/projects/{project_id}")
    def put_project(project_id: int, b: ProjectIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.rename(s, projects.get(s, project_id), b.name)
        s.commit()
        return projects.detail(s, project)

    @app.put("/api/projects/{project_id}/aspect")
    def put_project_aspect(project_id: int, b: ProjectAspectIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.set_aspect(s, projects.get(s, project_id), b.aspect_ratio)
        s.commit()
        return projects.detail(s, project)

    @app.put("/api/projects/{project_id}/resolution")
    def put_project_resolution(project_id: int, b: ProjectResolutionIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.set_resolution(s, projects.get(s, project_id), b.output_height)
        s.commit()
        return projects.detail(s, project)

    @app.put("/api/projects/{project_id}/grain")
    def put_project_grain(project_id: int, b: ProjectGrainIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.set_grain(s, projects.get(s, project_id), b.grain_method, b.grain_strength, b.grain_size)
        s.commit()
        return projects.detail(s, project)

    @app.get("/api/filter-kinds")
    def get_filter_kinds() -> filter_kinds.FilterKindsOut:
        return filter_kinds.listing()

    @app.get("/api/projects/{project_id}/timeline")
    def get_timeline(project_id: int, s: DbSession) -> timelines.TimelineOut:
        return timelines.get(s, projects.get(s, project_id))

    @app.get("/api/projects/{project_id}/timeline/revisions")
    def get_timeline_revisions(project_id: int, s: DbSession) -> list[timelines.StepOut]:
        return timelines.revisions(s, projects.get(s, project_id))

    @app.post("/api/projects/{project_id}/timeline/add", status_code=201)
    def post_timeline_add(project_id: int, b: TimelineAddIn, s: DbSession) -> timelines.TimelineOut:
        project = projects.get(s, project_id)
        timelines.add(
            s,
            project,
            b.base,
            source_id=b.source_id,
            kind=b.kind,
            index=b.index,
            at=b.at,
            lane=b.lane,
            author=WHO,
        )
        return timelines.get(s, project)

    @app.post("/api/projects/{project_id}/timeline/add-all", status_code=201)
    def post_timeline_add_all(project_id: int, b: TimelineAddAllIn, s: DbSession) -> timelines.TimelineOut:
        project = projects.get(s, project_id)
        timelines.add_all(s, project, b.base, stack=b.stack, author=WHO)
        return timelines.get(s, project)

    @app.post("/api/projects/{project_id}/timeline/align")
    def post_timeline_align(project_id: int, b: TimelineAlignIn, s: DbSession) -> align.AlignTimelineOut:
        project = projects.get(s, project_id)
        return align.align_timeline(s, project, b.base, reference_shot_id=b.reference_shot_id, author=WHO)

    @app.post("/api/projects/{project_id}/timeline/edit")
    def post_timeline_edit(project_id: int, b: TimelineEditIn, s: DbSession) -> timelines.TimelineOut:
        project = projects.get(s, project_id)
        timelines.edit(s, project, b.base, b.model_dump(exclude={"base"}), author=WHO)
        return timelines.get(s, project)

    @app.get("/api/projects/{project_id}/timeline/subtracted/{shot_id}", response_class=FileResponse)
    def get_timeline_subtracted(
        project_id: int,
        shot_id: str,
        s: DbSession,
        part: Literal["clean", "bleed"] = "clean",
        stem: str | None = None,
        rev: int | None = None,
        sig: str | None = None,
    ) -> FileResponse:
        """Stream one half (`clean` or `bleed`) of a shot's main audio or stem split against the timeline's reference backing track."""
        from app import subtract

        del sig  # cache-busting query token tied to alignment
        project = projects.get(s, project_id)
        doc = timelines._revision_of(s, project, rev).doc if rev is not None else timelines.get(s, project).doc  # pyright: ignore[reportPrivateUsage]
        sub: dict[str, Any] | None = doc.get("subtract_audio")
        if sub is None or not sub.get("reference_shot_id"):
            raise KeyError("backing-track subtraction is not active on this timeline")
        res = subtract.ensure_split(s, doc, shot_id, str(sub["reference_shot_id"]), stem=stem)
        if res is None:
            raise KeyError(f"shot {shot_id} has no subtracted audio overlap")
        path = res[0] if part == "clean" else res[1]
        return FileResponse(path, media_type="audio/flac", headers={"Cache-Control": REVALIDATE})

    @app.get("/api/projects/{project_id}/timeline/levels")
    def get_timeline_levels(project_id: int, s: DbSession) -> loudness.TimelineLevelsOut:
        """Per-track perceived loudness (integrated LUFS) for every audio track and stem on the timeline."""
        project = projects.get(s, project_id)
        doc = timelines.get(s, project).doc
        return loudness.timeline_levels(s, doc)

    @app.get("/api/projects/{project_id}/timeline/visionmixer")
    def get_timeline_visionmixer(project_id: int, s: DbSession) -> visionmixer.VisionMixPlanOut | None:
        """Compute the active visionmixer filter's layout plan, or full-screen pan-and-scan when project aspect_ratio is set."""
        project = projects.get(s, project_id)
        doc = timelines.get(s, project).doc
        target_aspect = projects.parse_aspect(project.aspect_ratio)
        vm = visionmixer.active_visionmixer_filter(doc)
        if vm is not None:
            return visionmixer.plan_vision_mix(s, doc, vm, compute_motion=False, target_aspect=target_aspect)
        if target_aspect is not None:
            return visionmixer.plan_pan_and_scan(s, doc, target_aspect)
        return None

    @app.post("/api/projects/{project_id}/timeline/greenscreen/detect")
    def detect_greenscreen(project_id: int, body: GreenScreenDetectIn, s: DbSession) -> greenscreen.DetectScreenOut:
        """Auto-detect the green screen cloth bounds and lighting stats across sampled frames of the shot under `filter_id`."""
        project = projects.get(s, project_id)
        return greenscreen.detect_for_filter(s, project, body.filter_id)

    @app.get(
        "/api/projects/{project_id}/timeline/greenscreen/preview",
        response_class=Response,
        responses={200: {"content": {"image/jpeg": {}}}},
    )
    def preview_greenscreen(
        project_id: int,
        filter_id: str,
        s: DbSession,
        at: float | None = None,
        view: Literal["composite", "alpha"] = "composite",
        v: str | None = None,
    ) -> Response:
        """Render a single keyed JPEG preview frame for a green screen filter."""
        _ = v  # cache-busting query param supplied by the editor
        project = projects.get(s, project_id)
        jpeg = greenscreen.preview_frame(s, project, filter_id, at=at, view=view)
        return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": REVALIDATE})

    @app.get(
        "/api/projects/{project_id}/timeline/greenscreen/export",
        response_class=FileResponse,
        responses={200: {"content": {"video/quicktime": {}, "video/mp4": {}}}},
    )
    def export_greenscreen_clip(
        project_id: int,
        filter_id: str,
        s: DbSession,
        fmt: greenscreen.ExportFormat = "rgba_mov",
    ) -> FileResponse:
        """Export the keyed green screen filter span at native resolution as ProRes 4444 RGBA (.mov), soft alpha matte (.mp4), or despilled foreground (.mp4)."""
        project = projects.get(s, project_id)
        path, filename, media_type = greenscreen.export_clip(s, project, filter_id, fmt=fmt)
        return FileResponse(
            path,
            media_type=media_type,
            filename=filename,
            headers={"Cache-Control": REVALIDATE},
        )

    @app.get(
        "/api/projects/{project_id}/timeline/still",
        response_class=Response,
        responses={200: {"content": {"image/png": {}}}},
    )
    def get_timeline_still(project_id: int, s: DbSession, at: float = 0.0, lane: int | None = None) -> Response:
        """Export a full-resolution, full-pipeline PNG still of the project's timeline at `at` seconds."""
        project = projects.get(s, project_id)
        png, name = stills.timeline_still(s, project, at, lane=lane)
        return Response(
            content=png,
            media_type="image/png",
            headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"},
        )

    @app.get("/api/projects/{project_id}/songs")
    def get_project_songs(project_id: int, s: DbSession) -> songs.ProjectSongsOut:
        return songs.project_songs(s, projects.members(s, projects.get(s, project_id)))

    @app.get("/api/projects/{project_id}/people")
    def get_project_people(project_id: int, s: DbSession) -> people.ProjectPeople:
        return people.project_people(s, projects.members(s, projects.get(s, project_id)))

    # Camera motion (`motion`): a tape's measured handheld motion track, stored as a result and offered as a camera filter's motion source.
    @app.get("/api/projects/{project_id}/motion")
    def get_project_motion(project_id: int, s: DbSession) -> list[motion.MotionSourceOut]:
        return motion.project_sources(s, projects.get(s, project_id))

    @app.get("/api/sources/{source_id}/motion")
    def get_source_motion(source_id: int, s: DbSession) -> motion.MotionOut | None:
        src = one(s, source_id)
        found = motion.current(s, src)
        return None if found is None else motion.out(src, found)

    @app.post("/api/sources/{source_id}/motion")
    def post_source_motion(source_id: int, b: MotionIn, s: DbSession) -> motion.MotionOut:
        src = one(s, source_id)
        found, _ = motion.measure(s, src, start=b.start, seconds=b.seconds, highpass=b.highpass)
        s.commit()
        return motion.out(src, found)

    # Looks (`looks`): a colour treatment for the project's output, chosen on the Look page and applied by every render.
    @app.get("/api/looks")
    def get_looks() -> list[looks.LookOut]:
        return looks.catalogue()

    @app.get("/api/looks/export", response_class=PlainTextResponse)
    def get_look_export(look: str, strength: float = 1.0) -> PlainTextResponse:
        filename, content = looks.export_cube(look, strength)
        return PlainTextResponse(
            content,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/looks/video-previews/{key}.mp4", response_class=FileResponse)
    def get_look_video_preview(key: str) -> FileResponse:
        return FileResponse(looks.video_preview_path(key), media_type="video/mp4", headers={"Cache-Control": IMMUTABLE})

    @app.put("/api/projects/{project_id}/look")
    def put_project_look(project_id: int, b: LookIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.set_look(s, projects.get(s, project_id), b.look, b.strength, b.neutralise)
        s.commit()
        return projects.detail(s, project)

    @app.put("/api/projects/{project_id}/sources/{source_id}/look")
    def put_source_look(project_id: int, source_id: int, b: SourceLookIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.get(s, project_id)
        projects.set_source_look(s, project, one(s, source_id), b.look, b.strength)
        s.commit()
        return projects.detail(s, project)

    # The colour studio (`colourstudio`): one look tried on several of the project's sources and tagged onto the chosen ones.
    @app.get("/api/projects/{project_id}/colour-studio")
    def get_colour_studio(
        project_id: int, s: DbSession, look: str | None = None, strength: float = 1.0, fix: bool | None = None
    ) -> colourstudio.StudioOut:
        out = colourstudio.studio(s, projects.get(s, project_id), look or None, strength, fix=fix)
        results.release(s)
        return out

    @app.get("/api/projects/{project_id}/colour-studio/{source_id}/{way}", response_class=FileResponse)
    def get_colour_studio_picture(
        project_id: int,
        source_id: int,
        way: str,
        s: DbSession,
        look: str | None = None,
        strength: float = 1.0,
        fix: bool | None = None,
    ) -> FileResponse:
        path = colourstudio.picture(
            s, projects.get(s, project_id), one(s, source_id), way, look or None, strength, fix=fix
        )
        results.release(s)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": REVALIDATE})

    @app.post("/api/projects/{project_id}/colour-studio/{source_id}/preview-video")
    def post_colour_studio_preview_video(
        project_id: int, source_id: int, b: PreviewVideoIn, s: DbSession
    ) -> colourstudio.PreviewVideoOut:
        return colourstudio.preview_video(
            s,
            projects.get(s, project_id),
            one(s, source_id),
            b.look or None,
            b.strength,
            fix=b.fix,
            seconds=b.seconds,
        )

    @app.put("/api/projects/{project_id}/colour-studio/apply")
    def put_colour_studio_apply(project_id: int, b: StudioApplyIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.get(s, project_id)
        colourstudio.apply(s, project, b.source_ids, b.look, b.strength)
        s.commit()
        return projects.detail(s, project)

    @app.post("/api/projects/{project_id}/colour-studio/fit-reference")
    def post_colour_studio_fit_reference(
        project_id: int, b: FitReferenceIn, s: DbSession
    ) -> colourstudio.FitReferenceOut:
        return colourstudio.fit_reference(
            s,
            projects.get(s, project_id),
            b.reference_source_id,
            b.source_ids or None,
            method=b.method,
            luma=b.luma,
            max_shift=b.max_shift,
            fix=b.fix,
        )

    @app.post("/api/projects/{project_id}/colour-studio/match-set")
    def post_colour_studio_match_set(project_id: int, b: MatchSetIn, s: DbSession) -> colourstudio.MatchSetOut:
        return colourstudio.match_set(
            s,
            projects.get(s, project_id),
            b.source_ids or None,
            exposure=b.exposure,
            match=b.match,
            look=b.look or None,
            strength=b.strength,
            max_shift=b.max_shift,
            fix=b.fix,
        )

    @app.put("/api/projects/{project_id}/colour-studio/apply-set")
    def put_colour_studio_apply_set(project_id: int, b: StudioApplySetIn, s: DbSession) -> projects.ProjectDetail:
        project = projects.get(s, project_id)
        colourstudio.apply_set(s, project, [(it.source_id, it.look, it.strength) for it in b.items])
        s.commit()
        return projects.detail(s, project)

    @app.get("/api/projects/{project_id}/look/samples")
    def get_look_samples(project_id: int, s: DbSession) -> list[looks.SampleOut]:
        return looks.samples(s, projects.get(s, project_id))

    @app.get("/api/projects/{project_id}/look/samples/{n}", response_class=FileResponse)
    def get_look_sample(
        project_id: int, n: int, s: DbSession, look: str | None = None, strength: float = 1.0, fix: bool = False
    ) -> FileResponse:
        look = look or None  # the page sends no look as an empty value
        project = projects.get(s, project_id)
        frame, grade = looks.pick(s, project, n, fix=fix)  # the shot's colour fix, as the render would lay it
        results.release(s)
        return FileResponse(
            looks.preview(frame, look, strength, grade), media_type="image/jpeg", headers={"Cache-Control": REVALIDATE}
        )

    @app.post("/api/projects/{project_id}/sources", status_code=201)
    def post_project_source(
        project_id: int, b: ProjectSourceIn, s: DbSession, response: Response
    ) -> projects.ProjectDetail:
        project = projects.get(s, project_id)
        if not projects.add_source(s, project, one(s, b.source_id)):
            response.status_code = 200
        s.commit()
        return projects.detail(s, project)

    @app.put(
        "/api/projects/{project_id}/uploads",
        status_code=201,
        openapi_extra={  # the body is read from the stream, so FastAPI cannot see it: say it is the file's bytes
            "requestBody": {
                "required": True,
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    async def put_upload(
        project_id: int, request: Request, s: DbSession, response: Response, name: Annotated[str, Query()]
    ) -> sources.Described:
        """A file sent from the browser as the request body: streamed to the project's folder, then added to the project as a
        source (201; 200 when its content was already a source). 400 for a file that is not footage, 404 for no such project."""
        length = request.headers.get("content-length")
        clean, part = await run_in_threadpool(
            uploads.begin, s, project_id, name, int(length) if length and length.isdigit() else None
        )
        try:
            with open(part, "wb") as out:
                async for chunk in request.stream():  # a dropped connection raises here: the partial file goes below
                    await run_in_threadpool(out.write, chunk)
        except BaseException as e:
            await run_in_threadpool(uploads.discard, part)
            if isinstance(e, OSError):  # the disk filled up, or the folder went: say so, not "internal error"
                raise ValueError(f"{clean} could not be saved: {e.strerror or e}") from e
            raise
        source, new = await run_in_threadpool(uploads.finish, s, project_id, clean, part)
        await run_in_threadpool(jobs.ingest_later, jobs.queue(records.engine()), source, again=not new, by="person")
        if not new:
            response.status_code = 200
        return sources.Described.of(source)

    @app.delete("/api/projects/{project_id}/sources/{source_id}")
    def delete_project_source(project_id: int, source_id: int, s: DbSession) -> projects.ProjectDetail:
        project = projects.get(s, project_id)
        projects.remove_source(s, project, one(s, source_id))
        s.commit()
        return projects.detail(s, project)

    @app.post("/api/sources", status_code=201)
    def post_source(b: SourceIn, s: DbSession, response: Response) -> sources.Described:
        project = projects.get(s, b.project_id) if b.project_id is not None else projects.library(s)
        source, new = sources.add(s, b.path)  # a SourceError is a ValueError: 400 with its sentence
        projects.add_source(s, project, source)
        s.commit()
        jobs.ingest_later(jobs.queue(records.engine()), source, again=not new, by="person")
        if not new:
            response.status_code = 200
        return sources.Described.of(source)

    @app.post("/api/sources/{source_id}/split", status_code=201)
    def post_split_source(source_id: int, b: SplitSourceIn, s: DbSession) -> SplitSourceOut:
        first, second = sources.split(s, one(s, source_id), b.at, at_frame=b.at_frame, name=b.name)
        q = jobs.queue(records.engine())
        jobs.ingest_later(q, first)
        jobs.ingest_later(q, second)
        return SplitSourceOut(first=sources.Described.of(first), second=sources.Described.of(second))

    @app.post("/api/sources/{source_id}/reset-clip")
    def post_reset_source_clip(source_id: int, s: DbSession) -> sources.Described:
        source = sources.reset_clip(s, one(s, source_id))
        jobs.ingest_later(jobs.queue(records.engine()), source)
        return sources.Described.of(source)

    def _delete_segment(s: Session, source_id: int, level: clips.Level, index: int) -> sources.DeleteSegmentOut:
        # Lock the source before resolving the segment span so concurrent deletes cannot apply stale bounds.
        source = s.scalars(select(sources.Source).where(sources.Source.id == source_id).with_for_update()).first()
        if source is None:
            raise KeyError(f"there is no source {source_id}")
        start_frame, end_frame, start, end = clips.resolve_frame_span(s, source, level, index)
        action, first, second, group = sources.delete_span(
            s,
            source,
            float(start),
            float(end),
            start_frame=start_frame,
            end_frame=end_frame,
            label=f"{level} {index + 1}",
        )
        q = jobs.queue(records.engine())
        jobs.ingest_later(q, first)
        if second is not None:
            jobs.ingest_later(q, second)
        return sources.DeleteSegmentOut(
            action=action,
            source=sources.Described.of(first),
            second=sources.Described.of(second) if second is not None else None,
            group=sources.group_out(s, group) if group is not None else None,
        )

    @app.delete("/api/sources/{source_id}/chapters/{chapter}")
    def delete_chapter_segment(source_id: int, chapter: int, s: DbSession) -> sources.DeleteSegmentOut:
        return _delete_segment(s, source_id, "chapter", chapter)

    @app.delete("/api/sources/{source_id}/scenes/{scene}")
    def delete_scene_segment(source_id: int, scene: int, s: DbSession) -> sources.DeleteSegmentOut:
        return _delete_segment(s, source_id, "scene", scene)

    @app.delete("/api/sources/{source_id}/shots/{shot}")
    def delete_shot_segment(source_id: int, shot: int, s: DbSession) -> sources.DeleteSegmentOut:
        return _delete_segment(s, source_id, "shot", shot)

    @app.post("/api/source-groups", status_code=201)
    def post_source_group(b: GroupSourcesIn, s: DbSession) -> sources.SourceGroupDetail:
        group = sources.group_sources(s, b.source_ids, name=b.name)
        return sources.group_detail(s, group)

    @app.get("/api/source-groups/{group_id}")
    def get_source_group(group_id: int, s: DbSession) -> sources.SourceGroupDetail:
        return sources.group_detail(s, sources.get_group(s, group_id))

    @app.patch("/api/source-groups/{group_id}")
    def patch_source_group(group_id: int, b: RenameGroupIn, s: DbSession) -> sources.SourceGroupDetail:
        group = sources.rename_group(s, group_id, b.name)
        return sources.group_detail(s, group)

    @app.delete("/api/source-groups/{group_id}", status_code=204)
    def delete_source_group(group_id: int, s: DbSession) -> None:
        sources.ungroup(s, group_id)

    @app.delete("/api/source-groups/{group_id}/members/{source_id}")
    def delete_source_group_member(group_id: int, source_id: int, s: DbSession) -> GroupMemberRemovedOut:
        remaining = sources.remove_from_group(s, group_id, source_id)
        return GroupMemberRemovedOut(group=sources.group_detail(s, remaining) if remaining is not None else None)

    def one(s: Session, source_id: int) -> sources.Source:
        found = s.get(sources.Source, source_id)
        if found is None:
            raise KeyError(f"there is no source {source_id}")
        return found

    @app.get("/api/sources/{source_id}")
    def get_source(source_id: int, s: DbSession) -> sources.Described:
        return sources.Described.of(one(s, source_id))

    @app.get("/api/sources/{source_id}/scenes")
    def get_scenes(source_id: int, s: DbSession) -> browse.Scenes:
        return browse.scenes_of(s, one(s, source_id))

    @app.put("/api/sources/{source_id}/scenes/{scene}/chapter-mark")
    def put_chapter_mark(source_id: int, scene: int, b: MarkIn, s: DbSession) -> browse.Scenes:
        # An override, and one of the tape's inputs: queueing the tape's job groups its chapters again by it.
        source = one(s, source_id)
        chapters.mark(s, source, scene, b.start, author=WHO)
        jobs.ingest_later(jobs.queue(records.engine()), source, by=WHO)
        return browse.scenes_of(s, source)

    @app.put("/api/sources/{source_id}/shots/{shot}/scene-mark")
    def put_scene_mark(source_id: int, shot: int, b: MarkIn, s: DbSession) -> browse.Scenes:
        # An override, and one of the tape's inputs: queueing the tape's job groups its scenes again by it (and so
        # describes and groups into chapters what changed).
        source = one(s, source_id)
        scenes.mark(s, source, shot, b.start, author=WHO)
        jobs.ingest_later(jobs.queue(records.engine()), source, by=WHO)
        return browse.scenes_of(s, source)

    @app.put("/api/sources/{source_id}/scenes/{scene}/chapter-title")
    def put_chapter_title(source_id: int, scene: int, b: TitleIn, s: DbSession) -> browse.Scenes:
        # The chapter is named by its first scene, which a regroup does not renumber. Laid over the namer's when the
        # chapters are read: nothing to run again.
        source = one(s, source_id)
        chapters.rename(s, source, scene, b.title, author=WHO)
        return browse.scenes_of(s, source)

    @app.put("/api/sources/{source_id}/scenes/{scene}/chapter-capture-date")
    def put_chapter_capture_date(source_id: int, scene: int, b: CaptureDateIn, s: DbSession) -> browse.Scenes:
        source = one(s, source_id)
        dates.set_chapter_date(s, source, scene, b.date, b.precision, author=WHO)
        return browse.scenes_of(s, source)

    @app.put("/api/sources/{source_id}/scenes/{scene}/capture-date")
    def put_scene_capture_date(source_id: int, scene: int, b: CaptureDateIn, s: DbSession) -> browse.Scenes:
        source = one(s, source_id)
        dates.set_scene_date(s, source, scene, b.date, b.precision, author=WHO)
        return browse.scenes_of(s, source)

    @app.put("/api/sources/{source_id}/shots/{shot}/capture-date")
    def put_cut_capture_date(source_id: int, shot: int, b: CaptureDateIn, s: DbSession) -> browse.Scenes:
        source = one(s, source_id)
        dates.set_cut_date(s, source, shot, b.date, b.precision, author=WHO)
        return browse.scenes_of(s, source)

    def named(source: sources.Source) -> bool:
        subject = jobs.subject_of(source)
        store = DbStore(records.engine(), jobs.STAGES, jobs.TAPE)
        return (
            jobs.TAPE.status(store, subject, jobs.inputs_in(records.engine(), subject)).states["name_people"] == "done"
        )

    @app.get("/api/sources/{source_id}/people")
    def get_people(source_id: int, s: DbSession, refresh: bool = False) -> people.People:
        source = one(s, source_id)
        return people.people_of(s, source, done=named(source), refresh=refresh)

    @app.post("/api/sources/{source_id}/people")
    def post_people(source_id: int, b: AnswerIn, s: DbSession) -> people.People:
        # Logged as an override, one of the tape's inputs: the tape's job then asks the gate again and makes the cast.
        source = one(s, source_id)
        people.answer(s, source, b.tracks, b.answer, author=WHO, name=b.name, person=b.person)
        jobs.ingest_later(jobs.queue(records.engine()), source, by=WHO)
        return people.people_of(s, source, done=named(source))

    @app.get("/api/sources/{source_id}/colour")
    def get_colour(source_id: int, s: DbSession) -> list[colour.ShotColour]:
        return colour.shots_of(s, one(s, source_id))

    @app.put("/api/sources/{source_id}/colour/{start_frame}")
    def put_colour(source_id: int, start_frame: int, b: LeaveIn, s: DbSession) -> list[colour.ShotColour]:
        source = one(s, source_id)
        colour.leave(s, source, start_frame, b.leave, author=WHO)
        return colour.shots_of(s, source)

    @app.get("/api/sources/{source_id}/capture-date")
    def get_capture_date(source_id: int, s: DbSession) -> people.CaptureDate | None:
        return people.capture_date_of(s, one(s, source_id))

    @app.put("/api/sources/{source_id}/capture-date")
    def put_capture_date(source_id: int, b: CaptureDateIn, s: DbSession) -> people.CaptureDate | None:
        return people.set_capture_date(s, one(s, source_id), date=b.date, precision=b.precision, author=WHO)

    @app.get("/api/sources/{source_id}/cast-references")
    def get_cast_references(source_id: int, s: DbSession, k: int = 5) -> people.CastReferences:
        return people.cast_references(s, one(s, source_id), k=max(1, min(int(k), 20)))

    @app.get("/api/sources/{source_id}/cast-ages")
    def get_cast_ages(source_id: int, s: DbSession) -> people.CastAges:
        return people.cast_ages(s, one(s, source_id))

    @app.get("/api/sources/{source_id}/cast-reference-packs")
    def get_cast_reference_packs(source_id: int, s: DbSession, refresh: bool = False) -> people.CastReferencePacks:
        return people.cast_reference_packs(s, one(s, source_id), refresh=refresh)

    @app.post("/api/sources/{source_id}/cast-reference-packs")
    def post_cast_reference_packs(source_id: int, b: GeneratePackIn, s: DbSession) -> people.CastReferencePacks:
        return people.generate_cast_reference_packs(
            s, one(s, source_id), identity_id=b.identity_id, target_age=b.target_age, gender=b.gender
        )

    @app.post("/api/people/{identity_id}/reference-packs/{pack_id}/regenerate")
    def post_regenerate_pack_slot(
        identity_id: int, pack_id: str, b: RegenerateSlotIn, s: DbSession
    ) -> people.ReferencePack:
        pack = people.regenerate_reference_pack_slot(identity_id, pack_id, pose=b.pose)
        people.invalidate_cast_packs(s, identity_id=identity_id)
        return pack

    @app.get("/api/people/{identity_id}/reference-packs/{pack_id}/images/{pose}")
    def get_pack_image(identity_id: int, pack_id: str, pose: str, variant: str = "portrait") -> Response:
        data, media_type = people.reference_pack_image(identity_id, pack_id, pose, variant=variant)
        return Response(content=data, media_type=media_type, headers={"Cache-Control": "no-store"})

    # Face crops by the signed links the People answer gives (`people.crop_link`): from disk, no database.
    web.add_files(app, people.links(), fill=people.fill_crop)

    @app.get("/api/people")
    def get_known(s: DbSession, q: str | None = None, refresh: bool = False) -> list[Known]:
        return [Known(id=p.id, name=p.name, faces=p.faces) for p in people.known(s, q=q, refresh=refresh)]

    def speakers_of(s: Session, source: sources.Source, reveal: bool) -> speakers.Speakers:
        q = jobs.queue(records.engine())
        missing = sum(1 for m in speakers.MODELS if m not in {r.model for r in speakers.answers(s, source)})
        return speakers.view(s, source, reveal=reveal, comparing=missing if jobs.comparing(q, source) else 0)

    @app.get("/api/sources/{source_id}/speakers")
    def get_speakers(source_id: int, s: DbSession, reveal: bool = False) -> speakers.Speakers:
        return speakers_of(s, one(s, source_id), reveal)

    @app.put("/api/sources/{source_id}/speakers/marks")
    def put_speaker_marks(source_id: int, b: MarksIn, s: DbSession, reveal: bool = False) -> speakers.Speakers:
        # An override on the tape, superseding the last save: nothing runs again, the agreement is worked out on read.
        source = one(s, source_id)
        drafted = None if b.drafted_from is None else speakers.model_of(s, source, b.drafted_from)
        turns = [speakers.sp.Turn(a, e, who) for a, e, who in b.turns]
        speakers.save_marks(s, source, turns, drafted_from=drafted, checked=b.checked, author=WHO)
        return speakers_of(s, source, reveal)

    @app.post("/api/sources/{source_id}/speakers/compare", status_code=202)
    def post_speaker_compare(source_id: int, s: DbSession, reveal: bool = False) -> speakers.Speakers:
        source = one(s, source_id)
        jobs.compare_later(jobs.queue(records.engine()), source)
        return speakers_of(s, source, reveal)

    @app.get("/api/sources/{source_id}/speakers/labels", response_class=PlainTextResponse)
    def get_speaker_labels(source_id: int, s: DbSession) -> PlainTextResponse:
        source = one(s, source_id)
        marks = speakers.marks_of(s, source)
        if marks is None:
            raise KeyError(f"{source.name} has no speaker marks yet")
        name = f"{os.path.splitext(source.name)[0]}-speakers.txt"
        return PlainTextResponse(
            speakers.labels(marks), headers={"Content-Disposition": f'attachment; filename="{name}"'}
        )

    @app.get("/api/sources/{source_id}/speakers/{result_id}/tracks/{speaker}", response_class=FileResponse)
    def get_speaker_track(source_id: int, result_id: int, speaker: str, s: DbSession) -> FileResponse:
        source = one(s, source_id)
        r = next((x for x in speakers.answers(s, source) if x.id == result_id), None)
        if r is None:
            raise KeyError(f"{source.name} has no answer {result_id}")
        path = speakers.track_path(r, speaker)
        return FileResponse(path, media_type="audio/flac", headers={"Cache-Control": IMMUTABLE})

    def stems_of(s: Session, source: sources.Source) -> stems.StemsOut:
        q = jobs.queue(records.engine())
        return stems.status(
            s,
            source,
            separating=jobs.separating_stems(q, source),
            extracting_speakers=jobs.extracting_speakers(q, source),
        )

    @app.get("/api/sources/{source_id}/stems")
    def get_stems(source_id: int, s: DbSession) -> stems.StemsOut:
        return stems_of(s, one(s, source_id))

    @app.post("/api/sources/{source_id}/stems/separate", status_code=202)
    def post_stems_separate(source_id: int, s: DbSession) -> stems.StemsOut:
        source = one(s, source_id)
        if source.sha256 is None:
            raise ValueError(f"{source.name} has no content hash yet: audio separation waits for the hash job")
        if not speech.has_sound(source):
            raise ValueError(f"{source.name} has no sound: nothing to separate")
        jobs.separate_stems_later(jobs.queue(records.engine()), source)
        return stems_of(s, source)

    def songs_of(s: Session, source: sources.Source) -> songs.SongsOut:
        return songs.status(s, source, identifying=jobs.identifying_songs(jobs.queue(records.engine()), source))

    @app.get("/api/sources/{source_id}/songs")
    def get_songs(source_id: int, s: DbSession) -> songs.SongsOut:
        return songs_of(s, one(s, source_id))

    @app.post("/api/sources/{source_id}/songs/identify", status_code=202)
    def post_songs_identify(source_id: int, s: DbSession) -> songs.SongsOut:
        """Ask the recognition service about the music stem. A person's request only: the clips leave this machine."""
        source = one(s, source_id)
        if stems.current(s, source) is None:
            raise ValueError(f"{source.name} has no audio stems yet: separate audio before looking for songs")
        jobs.identify_songs_later(jobs.queue(records.engine()), source)
        return songs_of(s, source)

    @app.post("/api/sources/{source_id}/stems/speakers", status_code=202)
    def post_stems_speakers(source_id: int, s: DbSession, b: SpeakerStemsIn | None = None) -> stems.StemsOut:
        source = one(s, source_id)
        if stems.current(s, source) is None:
            raise ValueError(f"{source.name} has no audio stems yet: separate audio before extracting speaker stems")
        if not stems.current_turns(s, source):
            raise ValueError(f"{source.name} has no speaker turns yet: diarize or mark speakers first")
        separate_overlaps = True if b is None else b.separate_overlaps
        jobs.extract_speakers_later(jobs.queue(records.engine()), source, separate_overlaps=separate_overlaps)
        return stems_of(s, source)

    @app.get("/api/sources/{source_id}/stems/file/{stem_key:path}", response_class=FileResponse)
    def get_stem_file(source_id: int, stem_key: str, s: DbSession) -> FileResponse:
        path = stems.file_path(s, one(s, source_id), stem_key)
        return FileResponse(path, media_type="audio/flac", headers={"Cache-Control": REVALIDATE})

    @app.get("/api/sources/{source_id}/stems/peaks/{stem_key:path}")
    def get_stem_peaks(source_id: int, stem_key: str, s: DbSession, buckets: int = 2000) -> stems.StemPeaksOut:
        path = stems.file_path(s, one(s, source_id), stem_key)
        results.release(s)  # ffmpeg reads the whole stem: no transaction is held while it runs
        return stems.stem_peaks(path, max(1, min(buckets, 20000)))

    @app.post("/api/sources/{source_id}/stems/identify")
    def post_stems_identify(source_id: int, s: DbSession) -> stems.IdentifyOut:
        source = one(s, source_id)
        spk_res = stems.active_speaker_stems(s, source)
        spk_key = None if spk_res is None else spk_res.cache_key
        raw = stems.identify_speakers(s, source, speaker_stems_result=spk_res) if spk_res is not None else {}
        suggestions = {
            label: [
                stems.VoiceSuggestionOut(
                    identity_id=int(m["identity_id"]) if m.get("identity_id") is not None else None,
                    name=str(m["name"]) if m.get("name") is not None else None,
                    similarity=float(m.get("similarity", 0.0)),
                    clip_id=int(m["clip_id"]) if m.get("clip_id") is not None else None,
                    source_kind=str(m["source_kind"]) if m.get("source_kind") is not None else None,
                )
                for m in matches
            ]
            for label, matches in raw.items()
        }
        return stems.IdentifyOut(speaker_stems_key=spk_key, suggestions=suggestions)

    @app.post("/api/sources/{source_id}/stems/confirm")
    def post_stems_confirm(source_id: int, b: ConfirmSpeakerIn, s: DbSession) -> stems.StemsOut:
        source = one(s, source_id)
        stems.confirm_speaker(
            s,
            source,
            speaker_label=b.speaker_label,
            identity_id=b.identity_id,
            name=b.name,
            author=WHO,
            expected_speaker_stems_key=b.speaker_stems_key,
        )
        return stems_of(s, source)

    @app.get("/api/sources/{source_id}/transcript")
    def get_transcript(source_id: int, s: DbSession) -> browse.Transcript:
        return browse.transcript_of(s, one(s, source_id))

    @app.get("/api/sources/{source_id}/peaks")
    def get_peaks(
        source_id: int,
        s: DbSession,
        buckets: Annotated[int, Query(ge=1, le=browse.MAX_BUCKETS)] = browse.PEAK_BUCKETS,
    ) -> browse.Peaks:
        return browse.peaks_of(s, one(s, source_id), buckets)

    @app.get("/api/sources/{source_id}/proxy", response_class=FileResponse)
    def get_proxy(source_id: int, s: DbSession) -> FileResponse:
        # Starlette answers Range requests from the file, which the <video> needs to seek.
        return FileResponse(
            browse.file_of(s, one(s, source_id), "proxy"), media_type="video/mp4", headers={"Cache-Control": REVALIDATE}
        )

    @app.get(
        "/api/sources/{source_id}/still",
        response_class=Response,
        responses={200: {"content": {"image/png": {}}}},
    )
    def get_source_still(
        source_id: int,
        s: DbSession,
        at: float = 0.0,
        project_id: int | None = None,
        frame: int | None = None,
    ) -> Response:
        """Export a full-resolution, full-pipeline PNG still of a source video at `at` seconds or exact raw `frame`."""
        png, name = stills.source_still(s, one(s, source_id), at, project_id=project_id, frame=frame)
        return Response(
            content=png,
            media_type="image/png",
            headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"},
        )

    @app.get("/api/sources/{source_id}/ratings")
    def get_source_ratings(source_id: int, s: DbSession) -> list[ratings.RatingOut]:
        """List all active 1-5 moment ratings on a source video, sorted by timestamp."""
        return ratings.list_ratings(s, one(s, source_id))

    @app.post("/api/sources/{source_id}/ratings", status_code=201)
    def post_source_rating(source_id: int, body: ratings.RatingIn, s: DbSession) -> ratings.RatingChangeOut:
        """Record a 1-5 moment rating at `body.at` seconds on a source video."""
        return ratings.add_rating(s, one(s, source_id), body.at, body.rating, author=WHO)

    @app.patch("/api/sources/{source_id}/ratings/{rating_id}")
    def patch_source_rating(
        source_id: int, rating_id: int, body: ratings.RatingUpdateIn, s: DbSession
    ) -> ratings.RatingChangeOut:
        """Change the 1-5 score of an existing moment rating on a source video."""
        return ratings.update_rating(s, one(s, source_id), rating_id, body.rating, author=WHO)

    @app.delete("/api/sources/{source_id}/ratings/{rating_id}")
    def delete_source_rating(source_id: int, rating_id: int, s: DbSession) -> list[ratings.RatingOut]:
        """Withdraw an existing moment rating on a source video."""
        return ratings.delete_rating(s, one(s, source_id), rating_id)

    @app.get("/api/sources/{source_id}/audio", response_class=FileResponse)
    def get_audio(source_id: int, s: DbSession) -> FileResponse:
        """Stream a source's main audio (the file directly for audio-only sources, or the proxy MP4 for videos)."""
        source = one(s, source_id)
        if sources.kind(source) == "audio":
            if not os.path.isfile(source.path):
                raise KeyError(f"{source.name}'s file is not on disk")
            fmt = (media.Probe.from_json(source.path, source.probe).format or "").lower()
            parts = {p.strip() for p in fmt.split(",")}
            mime = next(
                (
                    m
                    for keys, m in (
                        ({"mp3"}, "audio/mpeg"),
                        ({"wav"}, "audio/wav"),
                        ({"flac"}, "audio/flac"),
                        ({"ogg"}, "audio/ogg"),
                        ({"m4a", "mp4", "mov"}, "audio/mp4"),
                        ({"aac"}, "audio/aac"),
                        ({"webm", "matroska"}, "audio/webm"),
                        ({"aiff"}, "audio/aiff"),
                    )
                    if parts & keys
                ),
                "audio/mpeg",
            )
            return FileResponse(source.path, media_type=mime, headers={"Cache-Control": REVALIDATE})
        return FileResponse(
            browse.file_of(s, source, "proxy"), media_type="video/mp4", headers={"Cache-Control": REVALIDATE}
        )

    @app.get("/api/sources/{source_id}/thumbnails/{name}", response_class=FileResponse)
    def get_thumbnail(source_id: int, name: str, s: DbSession) -> FileResponse:
        path = browse.file_of(s, one(s, source_id), "thumbnails", name)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": IMMUTABLE})

    @app.get("/api/sources/{source_id}/keyframes/{name}", response_class=FileResponse)
    def get_keyframe(source_id: int, name: str, s: DbSession) -> FileResponse:
        path = browse.file_of(s, one(s, source_id), "keyframes", name)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": IMMUTABLE})

    @app.get("/api/sources/{source_id}/stills", response_model=still_extract.SourceStills)
    def get_source_stills(source_id: int, s: DbSession) -> still_extract.SourceStills:
        """Extracted sharp stills for a video source, filtered to its `[clip_start, clip_end]` range."""
        return still_extract.for_source(s, one(s, source_id))

    @app.get("/api/sources/{source_id}/stills/{name}", response_class=FileResponse)
    def get_source_still_file(source_id: int, name: str, s: DbSession) -> FileResponse:
        path = still_extract.still_file(s, one(s, source_id), name)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": REVALIDATE})

    def _stream_clip(s: Session, source_id: int, level: clips.Level, index: int) -> StreamingResponse:
        clip = clips.resolve(s, one(s, source_id), level, index)
        results.release(s)  # do not hold a database transaction open while streaming video
        return web.stream_download(
            clips.open_stream(clip),
            media_type=clip.container.media_type,
            filename=clip.filename,
        )

    @app.get("/api/sources/{source_id}/chapters/{chapter}/clip", response_class=StreamingResponse)
    def get_chapter_clip(source_id: int, chapter: int, s: DbSession) -> StreamingResponse:
        return _stream_clip(s, source_id, "chapter", chapter)

    @app.get("/api/sources/{source_id}/scenes/{scene}/clip", response_class=StreamingResponse)
    def get_scene_clip(source_id: int, scene: int, s: DbSession) -> StreamingResponse:
        return _stream_clip(s, source_id, "scene", scene)

    @app.get("/api/sources/{source_id}/shots/{shot}/clip", response_class=StreamingResponse)
    def get_shot_clip(source_id: int, shot: int, s: DbSession) -> StreamingResponse:
        return _stream_clip(s, source_id, "shot", shot)

    # Reels (plan step 5, `reels`): planning is a pure function of stored results, quick enough to answer in the request.
    @app.get("/api/reels")
    def get_reels(s: DbSession, source: int | None = None, project: int | None = None) -> list[reels.ReelOut]:
        found = reels.all_reels(
            s, None if source is None else one(s, source), None if project is None else projects.get(s, project)
        )
        return [reels.reel_out(s, r) for r in found]

    @app.post("/api/reels", status_code=201)
    def post_reel(b: ReelIn, s: DbSession) -> reels.ReelDetail:
        reel, _ = reels.create(
            s,
            projects.get(s, b.project_id),
            None if b.source_id is None else one(s, b.source_id),
            reels.length(b.target_seconds),
            name=b.name,
            author=WHO,
        )
        return reels.detail(s, reel)

    @app.get("/api/reels/{reel_id}")
    def get_reel(reel_id: int, s: DbSession) -> reels.ReelDetail:
        return reels.detail(s, reels.get(s, reel_id))

    @app.get(
        "/api/reels/{reel_id}/still",
        response_class=Response,
        responses={200: {"content": {"image/png": {}}}},
    )
    def get_reel_still(reel_id: int, s: DbSession, at: float = 0.0, revision: int | None = None) -> Response:
        """Export a full-resolution, full-pipeline PNG still of a reel at `at` seconds."""
        png, name = stills.reel_still(s, reels.get(s, reel_id), at, revision_id=revision)
        return Response(
            content=png,
            media_type="image/png",
            headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"},
        )

    @app.get("/api/reels/{reel_id}/revisions/{revision_id}")
    def get_revision(reel_id: int, revision_id: int, s: DbSession) -> reels.RevisionOut:
        return reels.revision_out(s, reels.revision(s, reels.get(s, reel_id), revision_id))

    @app.post("/api/reels/{reel_id}/plan", status_code=201)
    def post_plan(reel_id: int, b: PlanIn, s: DbSession) -> reels.RevisionOut:
        target = None if b.target_seconds is None else reels.length(b.target_seconds)
        rev = reels.propose(s, reels.get(s, reel_id), seed=b.seed, target=target, author=WHO)
        return reels.revision_out(s, rev)

    @app.post("/api/reels/{reel_id}/revisions/{revision_id}/accept")
    def post_accept(reel_id: int, revision_id: int, s: DbSession) -> reels.RevisionOut:
        # Compare-and-swap on the reel's current revision: a stale proposal is a 409 (strata_python.tasks.Conflict).
        return reels.revision_out(s, reels.accept(s, reel_id, revision_id, author=WHO))

    @app.post("/api/reels/{reel_id}/revisions/{revision_id}/reject")
    def post_reject(reel_id: int, revision_id: int, s: DbSession) -> reels.RevisionOut:
        return reels.revision_out(s, reels.reject(s, reels.get(s, reel_id), revision_id))

    @app.post("/api/reels/{reel_id}/constraints", status_code=201)
    def post_constraint(reel_id: int, b: ConstraintIn, s: DbSession) -> reels.ReelDetail:
        reel = reels.get(s, reel_id)
        reels.constrain(
            s,
            reel,
            b.kind,
            scene=b.scene,
            clip=b.clip,
            source=None if b.source_id is None else one(s, b.source_id),
            author=WHO,
        )
        return reels.detail(s, reel)

    @app.delete("/api/reels/{reel_id}/constraints/{override_id}")
    def delete_constraint(reel_id: int, override_id: int, s: DbSession) -> reels.ReelDetail:
        reel = reels.get(s, reel_id)
        reels.unconstrain(s, reel, override_id)
        return reels.detail(s, reel)

    # Renders (spec S8, `renders`): a revision rendered by ffmpeg on the job queue, with its manifest.
    @app.post("/api/reels/{reel_id}/revisions/{revision_id}/render", status_code=201)
    def post_render(reel_id: int, revision_id: int, s: DbSession) -> renders.RenderOut:
        reel = reels.get(s, reel_id)
        q = jobs.queue(records.engine())
        return renders.out(s, q, renders.request(s, q, reel, reels.revision(s, reel, revision_id)))

    @app.get("/api/reels/{reel_id}/renders")
    def get_renders(reel_id: int, s: DbSession) -> list[renders.RenderOut]:
        q = jobs.queue(records.engine())
        return [renders.out(s, q, r) for r in renders.of_reel(s, reels.get(s, reel_id))]

    @app.get("/api/reels/{reel_id}/renders/{render_id}")
    def get_render(reel_id: int, render_id: int, s: DbSession) -> renders.RenderOut:
        return renders.out(s, jobs.queue(records.engine()), renders.get(s, reels.get(s, reel_id), render_id))

    @app.get("/api/reels/{reel_id}/renders/{render_id}/file", response_class=FileResponse)
    def get_render_file(reel_id: int, render_id: int, s: DbSession) -> FileResponse:
        reel = reels.get(s, reel_id)
        # A render's file never changes (a new one is a new render), so the browser may keep it.
        return FileResponse(
            renders.file_of(s, reel, render_id),
            media_type="video/mp4",
            filename=f"{reel.name}.mp4",
            headers={"Cache-Control": IMMUTABLE},
        )

    # The timeline rendered (`timeline_render`): full, or a quick preview of a window, by the one pipeline.
    @app.post("/api/projects/{project_id}/timeline/render", status_code=201)
    def post_timeline_render(project_id: int, b: TimelineRenderIn, s: DbSession) -> timeline_render.TimelineRenderOut:
        q = jobs.queue(records.engine())
        row = timeline_render.request(
            s, q, projects.get(s, project_id), profile=b.profile, skip=b.skip, start=b.start, end=b.end
        )
        return timeline_render.out(s, q, row)

    @app.get("/api/projects/{project_id}/timeline/renders")
    def get_timeline_renders(project_id: int, s: DbSession) -> list[timeline_render.TimelineRenderOut]:
        q = jobs.queue(records.engine())
        return [timeline_render.out(s, q, r) for r in timeline_render.of_project(s, projects.get(s, project_id))]

    @app.get("/api/projects/{project_id}/timeline/renders/{render_id}")
    def get_timeline_render(project_id: int, render_id: int, s: DbSession) -> timeline_render.TimelineRenderOut:
        q = jobs.queue(records.engine())
        return timeline_render.out(s, q, timeline_render.get(s, projects.get(s, project_id), render_id))

    @app.get("/api/projects/{project_id}/timeline/renders/{render_id}/file", response_class=FileResponse)
    def get_timeline_render_file(project_id: int, render_id: int, s: DbSession) -> FileResponse:
        project = projects.get(s, project_id)
        # A render's file never changes (a new one is a new render), so the browser may keep it.
        return FileResponse(
            timeline_render.file_of(s, project, render_id),
            media_type="video/mp4",
            filename=f"{project.name}.mp4",
            headers={"Cache-Control": IMMUTABLE},
        )

    @app.get("/api/sources/{source_id}/exports")
    def get_source_exports(source_id: int, s: DbSession, project_id: int | None = None) -> exports.SourceExportsOut:
        source = one(s, source_id)
        project = exports.default_project_for(s, source, project_id)
        return exports.list_for_source(s, jobs.queue(records.engine()), project, source)

    @app.post("/api/sources/{source_id}/exports", status_code=201)
    def post_source_export(source_id: int, b: ExportRequestIn, s: DbSession) -> exports.ExportOut:
        source = one(s, source_id)
        project = exports.default_project_for(s, source, b.project_id)
        return exports.start(s, jobs.queue(records.engine()), project, source, b.kind, b.item_index)

    @app.get("/api/exports/{export_id}/file", response_class=FileResponse)
    def get_export_file(export_id: int, s: DbSession) -> FileResponse:
        from app.models import Export

        row = s.get(Export, export_id)
        if row is None:
            raise KeyError(f"there is no export {export_id}")
        path = exports.file_of(jobs.queue(records.engine()), row)
        return FileResponse(
            path,
            media_type="video/mp4",
            filename=exports.download_filename(s, row),
            headers={"Cache-Control": IMMUTABLE},
        )

    add_jobs(app, lambda: jobs.queue(records.engine()))
    add_workflow(
        app,
        jobs.TAPE,
        store=lambda: DbStore(records.engine(), jobs.STAGES, jobs.TAPE),
        inputs=lambda subject: jobs.inputs_in(records.engine(), subject),
        queue=lambda: jobs.queue(records.engine()),
    )
    web.add_web(app, STATIC, LANDING)  # last: its catch-all serves the web app at every other path
    return app


def _run_jobs(app: FastAPI, runner: jobs.Runner, *, warm: Callable[[], None] | None = None) -> None:
    """Start the runner with the server and stop it before the database is closed (add_database's lifespan is inside
    this one)."""
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a: Any) -> AsyncGenerator[Any]:
        async with inner(a) as state:
            runner.start()
            if warm is not None:
                threading.Thread(target=warm, name="people-warm", daemon=True).start()
            try:
                yield state
            finally:
                runner.stop()

    app.router.lifespan_context = lifespan


def main(argv: Sequence[str] | None = None) -> None:
    web.serve(create_app(), argv, default_port=8360, banner=f"settings and records: {settings.SETTINGS.home()}")
