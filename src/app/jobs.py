"""Work that runs in the background: each tape's analysis as one strata-python workflow `Pipeline`, advanced by a job on
the durable queue of `strata_python.tasks.queue` in this app's database (overview §6).

A tape's steps are the stages of the `tape` pipeline, one run per source (subject `source:<id>`). Each stage names
what it reads (`needs`), so the pipeline knows the order, what a failure blocks and what a change makes run again;
its records (every attempt, with its answer, metrics, error and time) go in the `workflow_events` table
(`models.STAGES`, `DbStore`). What a stage found stays in reels' own `results` table (spec §6: the cache, keyed on the
request, that the browser reads); a stage's record holds that result's id and cache key, so a stage after it runs
again only when the result it read is another one.

- **One job per tape** (`workflow:tape`, domain `tape:source:<id>`; `ingest_later` queues it, deduped while one is
  queued or running). It runs every stage not done for the tape's current inputs, in order; a stage that fails is
  recorded and the stages that do not need it still run, then the job fails and the queue retries it with its
  backoff, starting at the failed stage. It holds the `disk` resource for the whole run (the hash, the assets and the
  keyframes read the footage), so two tapes are never read from one drive at once; a tape's steps run one after
  another (Jonathan chose this over a job per step, 2026-11-24).
- **The server runs them**: `Runner` starts a `Worker` once the database opens and stops it with the server. Each job
  runs in a job process of its own (strata-python's default), so a cancel ends it and every tool it started.
- **The CLI can too**: `./app work` runs what is queued, in its own process, until the queue is empty.
- **Handlers and stages are module-level functions** (a job process imports them by name) and open the database
  themselves (`_records`, once per process), since a job process is not the server.

Stages (each finds its result stored, and makes nothing, when the same request ran before):

- `hash`: the full SHA-256 of the source's content (`Source.sha256`), its identity in every cache key. Keyed on the
  quick fingerprint the source was added with; the file is checked against it before and after reading, so a file
  changed or replaced under the same path is refused rather than hashed as the source.
- `proxy`, `thumbnails`, `peaks`: the derived assets (`derived`), each a result with a file; their version is their
  recipe, so a changed recipe makes them again. Peaks only for a source with sound (the stage says it skipped).
- `shots`, then `keyframes` (pictures of each shot), then `scenes` (the shots grouped), then `faces` (on the
  keyframes): strata-models' `shot-boundaries`, `image-embed` and `face-detect`.
- `face_tracks`, `store_faces`, then the gate `name_people`, then `cast` (`people`): the faces followed through each
  shot by strata-models' `face-tracks`, their stills kept in its face store, the person naming them a group at a time
  (the gate approves itself once nothing is left to decide, or the person approves it to skip the rest), and who is
  in each scene. The person's answers about faces are the `cast` stage's input (`face_said`), so a later name reaches
  the scenes; the descriptions wait for the cast, so they can say who does what.
- `transcript`: the whole source's speech from strata-models' `transcribe`, for a source with sound.
- `speakers`: who speaks when, from strata-models' `diarize` with one sound file per voice, for a source with sound
  (`speakers`). Nothing reads it yet but the speakers screen; the descriptions will, once a voice is matched to a face.
  The other candidate models are asked only when the person asks to compare them (the `speakers` job, not a stage).
- `audio_stems`: splits the soundtrack into `speech`, `music`, `sfx`, and `residual` FLAC stems via strata-models'
  `separate-audio` (`stems.decompose`), for any source with sound.
- `speaker_stems`: extracts per-speaker FLAC tracks (`speaker:S1`, ...) from the `speech` stem and diarization turns
  (`stems.build_speaker_stems`), after `audio_stems` and `speakers`.
- `describe`: a description of each scene, which needs the scenes, the transcript and the cast, so every description
  has its speech and its named people.
- `chapters`: the scenes grouped by occasion (`chapters.group`, this app's own code over the scenes' pictures and
  descriptions), then `name_chapters`: a title and summary for each from strata-models' `chapter-name`. The person's
  chapter marks are one of the tape's inputs (`chapter_marks`), so a mark groups the chapters again.
- `check_chapters`: a gate, the person saying the chapters are right (`Pipeline.approve`, the shared workflow route's
  approve). It holds until the names it was given for change, so a regroup asks again. Nothing waits on it yet; it is
  the tape's "to check" state, and a checked tape's chapters are what `chapters.fit` learns the weights from.

Restoration (strata-models' `video-enhance`) comes later in the pipeline, from the raw source."""

import functools
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from strata_python import files
from strata_python.db import url_for
from strata_python.db.web import Database
from strata_python.tasks.queue import Handler, Job, Queue, Worker
from strata_python.workflow import Context, Pipeline, gate, request_key, step
from strata_python.workflow.store import DbStore, enqueue

from app import (
    chapters,
    colour,
    db,
    derived,
    describe,
    people,
    scenes,
    shots,
    songs,
    sources,
    speakers,
    speech,
    stems,
    still_extract,
)
from app.models import JOBS, STAGES, Result, Source

log = logging.getLogger(__name__)


class SourceChanged(ValueError):
    """The file at a source's path is no longer that footage (edited, or another file in its place)."""


def queue(engine: Engine) -> Queue:
    return Queue(engine, JOBS)


@dataclass(frozen=True)
class Tape:
    """What a stage is given (`Context.app`): the source it is about and the job running it (for the results'
    provenance)."""

    source_id: int
    job_id: int | None = None


def subject_of(source: Source | int) -> str:
    return f"source:{source if isinstance(source, int) else source.id}"


def source_id_of(subject: str) -> int:
    m = re.fullmatch(r"source:(\d+)", subject)
    if m is None:
        raise KeyError(f"{subject!r} is not a tape: a subject is source:<id>")
    return int(m.group(1))


def inputs_of(subject: str) -> dict[str, Any]:
    """A tape's inputs now: what the `hash` stage is keyed on. KeyError (404) for a source there is not."""
    return inputs_in(_records(), subject)


def inputs_in(engine: Engine, subject: str) -> dict[str, Any]:
    """`inputs_of` on a given database (the server's, which it opened itself). The person's marks on the cuts are an
    input of the `scenes` stage, so a mark groups the scenes again; their chapter marks are an input
    of the `chapters` stage, so a new mark groups the chapters again (and names those that changed); their answers
    about the tape's faces (`people.said_key`) are the `cast` stage's, so a name given after the gate reaches the scenes."""
    source_id = source_id_of(subject)
    with Session(engine) as s:
        source = s.get(Source, source_id)
        if source is None:
            raise KeyError(f"there is no source {source_id}")
        return {
            "fingerprint": source.fingerprint,
            "clip": [source.clip_start, source.clip_end],
            "scene_marks": scenes.marks_key(scenes.marks(s, source)),
            "chapter_marks": chapters.marks_key(chapters.marks(s, source)),
            "face_said": people.said_key(s, source),
        }


def _source(s: Session, ctx: Context) -> Source:
    tape: Tape = ctx.app
    source = s.get(Source, tape.source_id)
    if source is None:
        raise KeyError(f"there is no source {tape.source_id}")
    return source


def _found(ctx: Context, r: Result, new: bool, **more: Any) -> dict[str, Any]:
    """A stage's answer: the result it stands on (id and cache key, so a stage after it runs again only when this is
    another result) and what it says in brief; whether it was made now is a metric, not part of the answer."""
    ctx.measure(new=new)
    return {"result": r.id, "key": r.cache_key, **more}


def _hash(ctx: Context) -> dict[str, Any]:
    with Session(_records()) as s:
        source = _source(s, ctx)
        path, expected, known = source.path, source.fingerprint, source.sha256
    _same_footage(path, expected)
    if known is not None:  # read before (a tape from before the pipeline): its fingerprint still matches, so it stands
        return {"sha256": known}
    digest = files.sha256_hex(path)
    _same_footage(path, expected)  # and still: a file rewritten while it was read is not the source either
    with Session(_records()) as s:
        source = _source(s, ctx)
        source.sha256 = digest
        s.commit()
    return {"sha256": digest}


def _clip(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        if not sources.is_clipped(source):
            return {"result": None, "skipped": "whole file"}
        _same_footage(source.path, source.fingerprint)
        r, new = derived.make_clip(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new, file=r.file)


def _video_only(stage: Callable[[Context], dict[str, Any]]) -> Callable[[Context], dict[str, Any]]:
    """A stage that reads pictures over time: a sound or a still is not worked on by it, and the stage says so. Its answer
    has no result, as a stage with no sound has none, so the stages after it skip the same way."""

    @functools.wraps(stage)
    def run(ctx: Context) -> dict[str, Any]:
        with Session(_records()) as s:
            kind = sources.kind(_source(s, ctx))
        if kind != "video":
            return {"result": None, "skipped": f"a {kind}, not a video"}
        return stage(ctx)

    return run


def _not_video(ctx: Context) -> bool:
    """A gate's policy for a source with no pictures to check: there is nothing for a person to decide."""
    with Session(_records()) as s:
        return sources.kind(_source(s, ctx)) != "video"


def _asset(kind: str) -> Callable[[Context], dict[str, Any]]:
    def make(ctx: Context) -> dict[str, Any]:
        with Session(_records(), expire_on_commit=False) as s:
            source = _source(s, ctx)
            if kind not in derived.wanted(source):
                return {
                    "result": None,
                    "skipped": "no sound" if kind == "peaks" else f"a {sources.kind(source)}, not a video",
                }
            _same_footage(source.path, source.fingerprint)
            r, new = derived.make(s, source, kind, job_id=ctx.app.job_id)
            return _found(ctx, r, new, file=r.file)

    make.__name__ = make.__qualname__ = f"make_{kind}"
    return make


def _stills(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        _same_footage(source.path, source.fingerprint)
        r, new = still_extract.extract(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new, stills=len(r.payload["stills"]), file=r.file)


def _shots(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        _same_footage(source.path, source.fingerprint)
        r, new = shots.detect(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new, shots=len(r.payload["shots"]))


def _keyframes(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        _same_footage(source.path, source.fingerprint)
        r, new = shots.keyframes(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new, file=r.file)


def _scenes(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        r, new = scenes.find_scenes(s, _source(s, ctx), job_id=ctx.app.job_id)
        return _found(ctx, r, new, scenes=len(r.payload["scenes"]))


def _faces(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        r, new = describe.find_faces(s, _source(s, ctx), job_id=ctx.app.job_id)
        return _found(ctx, r, new, faces=sum(len(f["faces"]) for f in r.payload["frames"]))


def _colour(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        r, new = colour.find_grades(s, _source(s, ctx), job_id=ctx.app.job_id)
        return _found(ctx, r, new, shots=len(r.payload["shots"]))


def _still_colour(ctx: Context) -> dict[str, Any]:
    """A still's own colour fix and light, from the file itself (a video's come from its keyframes, per shot)."""
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        if sources.kind(source) != "image":
            return {"result": None, "skipped": f"a {sources.kind(source)}, not a still picture"}
        _same_footage(
            source.path, source.fingerprint
        )  # the file itself goes to strata-models, stored under the hash it was read as
        r, new = colour.find_still(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new)


def _face_tracks(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        _same_footage(source.path, source.fingerprint)
        r, new = people.track(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new, tracks=len(r.payload["tracks"]))


def _store_faces(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        r, new = people.store(s, source, job_id=ctx.app.job_id)
        source_id = source.id
        result = _found(ctx, r, new, tracks=len(r.payload["faces"]))
        try:
            people.precompute(s, source, job_id=ctx.app.job_id)
        except Exception:
            log.warning("precompute after store_faces failed for source %s", source_id, exc_info=True)
        return result


def _all_named(ctx: Context) -> bool:
    """The `name_people` gate's policy: approved once no track of the tape is left for the person to decide."""
    with Session(_records()) as s:
        source = _source(s, ctx)
        return sources.kind(source) != "video" or not people.is_open(s, source)


def _cast(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        r, new = people.cast(s, source, job_id=ctx.app.job_id)
        source_id = source.id
        result = _found(ctx, r, new, people=len(r.payload["names"]))
        try:
            people.precompute(s, source, job_id=ctx.app.job_id)
        except Exception:
            log.warning("precompute after cast failed for source %s", source_id, exc_info=True)
        return result


def _transcript(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        if not speech.has_sound(source):
            return {"result": None, "skipped": "no sound"}
        _same_footage(source.path, source.fingerprint)
        r, new = speech.transcribe(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new, segments=len(r.payload["segments"]))


def _speakers(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        if not speech.has_sound(source):
            return {"result": None, "skipped": "no sound"}
        _same_footage(source.path, source.fingerprint)
        r, new = speakers.diarize(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new, voices=r.payload["voices"])


def _audio_stems(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        if not speech.has_sound(source):
            return {"result": None, "skipped": "no sound"}
        _same_footage(source.path, source.fingerprint)
        r, new = stems.decompose(s, source, job_id=ctx.app.job_id)
        return _found(ctx, r, new, stems=len(r.payload.get("stems") or {}))


def _speaker_stems(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        source = _source(s, ctx)
        if not speech.has_sound(source):
            return {"result": None, "skipped": "no sound"}
        audio_res = stems.current(s, source)
        if audio_res is None:
            return {"result": None, "skipped": "no audio stems"}
        turns = stems.current_turns(s, source)
        if not turns:
            return {"result": None, "skipped": "no speaker turns"}
        _same_footage(source.path, source.fingerprint)
        audio_res = stems.ensure_speech_stems(s, source, audio_res, turns, job_id=ctx.app.job_id)
        r, new = stems.build_speaker_stems(
            s, source, stems_result=audio_res, turns=turns, separate_overlaps=True, job_id=ctx.app.job_id
        )
        return _found(
            ctx,
            r,
            new,
            tracks=len(r.payload.get("speaker_tracks") or {}),
            degraded=bool(r.payload.get("degraded")),
        )


def _describe(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        made = describe.describe(s, _source(s, ctx), job_id=ctx.app.job_id)
        described = sum(new for _, new in made)
        ctx.measure(new=described)
        # each scene's result, so a stage after this one would run again when any description is another
        return {"results": [r.id for r, _ in made], "key": request_key(*(r.cache_key for r, _ in made))}


def _chapters(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        r, new = chapters.find_chapters(s, _source(s, ctx), job_id=ctx.app.job_id)
        return _found(ctx, r, new, chapters=len(r.payload["chapters"]))


def _name_chapters(ctx: Context) -> dict[str, Any]:
    with Session(_records(), expire_on_commit=False) as s:
        made = chapters.name(s, _source(s, ctx), job_id=ctx.app.job_id)
        ctx.measure(new=sum(new for _, new in made))
        return {"results": [r.id for r, _ in made], "key": request_key(*(r.cache_key for r, _ in made))}


def _version(*parts: Any) -> str:
    """A stage's version from what this app asks of it (its parameters), so a release that asks otherwise runs it again.
    What strata-models answers with (its model and settings) is checked by the stage itself, against its stored result,
    when the tape is added again (`ingest_later(again=True)`)."""
    return request_key(*parts)[:12]


def _recipe(kind: str) -> str:
    """A derived stage's version: its recipe (reels' parameters and strata-python's), so a changed one runs it again."""
    return request_key(derived.parameters(kind))[:12]


TAPE = Pipeline(
    "tape",
    [
        step("hash", _hash, keys=("fingerprint",), resources=("disk",), label="Read the whole file"),
        step("clip", _clip, needs=("hash",), keys=("clip",), version=_version(derived.CLIP), resources=("disk",), label="Cut the clip"),
        step("proxy", _asset("proxy"), needs=("clip",), version=_recipe("proxy"), resources=("disk",), label="Make a browser copy"),
        step("thumbnails", _asset("thumbnails"), needs=("clip",), version=_recipe("thumbnails"), resources=("disk",), label="Make thumbnails"),
        step("peaks", _asset("peaks"), needs=("clip",), version=_recipe("peaks"), resources=("disk",), label="Draw the sound"),
        step("shots", _video_only(_shots), needs=("clip",), version=_version(shots.ASK, str(shots.BLACK_SHARE)), label="Find the shots"),
        step("keyframes", _video_only(_keyframes), needs=("shots",), version=_version(shots.KEYFRAMES), resources=("disk",), label="Take pictures of each shot"),
        step("scenes", _video_only(_scenes), needs=("shots", "keyframes"), keys=("scene_marks",), version=scenes.VERSION, label="Group the shots into scenes"),
        step("colour", _video_only(_colour), needs=("keyframes",), version=colour.VERSION, label="Work out each shot's colour fix"),
        step("still_colour", _still_colour, needs=("hash",), version=colour.VERSION, label="Work out a still's colour fix"),
        step("faces", _video_only(_faces), needs=("keyframes",), version=_version(describe.FACE_FIELDS), label="Find the faces"),
        step("face_tracks", _video_only(_face_tracks), needs=("shots",), version=_version(people.ASK), resources=("disk",), label="Follow the faces"),
        step("stills", _video_only(_stills), needs=("hash", "face_tracks"), version=_version(still_extract.PARAMETERS), resources=("disk",), label="Extract sharp stills"),
        step("store_faces", _video_only(_store_faces), needs=("face_tracks",), version=_version(people.TAG), label="Keep the faces"),
        gate("name_people", needs=("store_faces",), auto=_all_named, label="Name the people"),
        step("cast", _video_only(_cast), needs=("name_people", "scenes", "keyframes"), keys=("face_said",), version=people.VERSION, label="Find who is in each scene"),
        step("transcript", _transcript, needs=("clip",), version=_version(speech.PARAMETERS, speech.AUDIO_PARAMETERS), label="Write down what is said"),
        step("speakers", _speakers, needs=("clip",), version=_version(speakers.PARAMETERS), label="Tell the voices apart"),
        step("audio_stems", _audio_stems, needs=("clip",), version=_version(stems.PARAMETERS), label="Split the sound into stems"),
        step(
            "speaker_stems",
            _speaker_stems,
            needs=("audio_stems", "speakers"),
            version=_version(stems.SPEAKER_STEMS_KIND, stems.SAMPLE_RATE, stems.FALLBACK_SPEECH_MODEL),
            label="Split each voice into a track",
        ),
        step("describe", _video_only(_describe), needs=("scenes", "transcript", "cast"), version=_version(describe.PRESET, describe.FRAMES, speech.SAID_CHARS), label="Describe the scenes"),
        step("chapters", _video_only(_chapters), needs=("scenes", "describe"), keys=("chapter_marks",), version=_version(chapters.VERSION, chapters.PARAMETERS), label="Group the scenes into chapters"),
        step("name_chapters", _video_only(_name_chapters), needs=("chapters",), version=_version(chapters.NAME_PRESET, chapters.NAME_VERSION, chapters.NAMED_SCENES, chapters.SAID_CHARS), label="Name the chapters"),
        gate("check_chapters", needs=("name_chapters",), auto=_not_video, label="Check the chapters"),
    ],
)  # fmt: skip


def store() -> DbStore:
    """The tape pipeline's records in this process's database."""
    return DbStore(_records(), STAGES, TAPE)


# The stages that stand on what is outside the pipeline's keys: a file in the app's home (which can be deleted) or
# strata-models' model and settings (which can change). Each checks those against its stored result when it runs.
RECHECKED = (
    "clip",
    "proxy",
    "thumbnails",
    "stills",
    "peaks",
    "shots",
    "transcript",
    "speakers",
    "audio_stems",
    "still_colour",  # a still has no shots to reach it through; added again, it asks whether strata-models' estimator changed
    "cast",
)  # cast: a person renamed elsewhere


def ingest_later(q: Queue, source: Source | int, *, again: bool = False, by: str | None = None) -> int:
    """Queue the job that advances a tape through every stage not done; its id (the one already queued or running for
    the tape, if there is one). A tape whose stages are all done for its inputs runs nothing, unless it is `again` (the
    tape added again): then every stage after the hash runs, and each makes again only what it finds missing or out of
    date (a deleted browser copy, a new model on strata-models) and otherwise finds its stored result."""
    subject = subject_of(source)
    if again:
        s = store()
        for name in RECHECKED:  # each clears what needs it, so everything after the hash
            TAPE.clear(s, subject, name, by=by)
    return enqueue(q, TAPE, subject)


# The kinds of job before the tape pipeline (one per step, each queueing the next): left queued they would wait for
# ever, since no worker has their handlers. `adopt` cancels them and queues each tape's one job instead.
OLD_KINDS = ("hash", "proxy", "thumbnails", "peaks", "shots", "keyframes", "scenes", "faces", "transcript", "describe")


def adopt(q: Queue) -> list[int]:
    """Bring a queue from before the tape pipeline onto it: cancel the old kinds of job still waiting or running, and
    queue the tape job of every source the pipeline has no record of, or has a stage ready for that is not done (a
    stage a newer release added); the sources queued (a tape whose job is already queued keeps that one). Cheap when there is nothing
    to do, so the server and `./app work` call it every time they start."""
    for kind in OLD_KINDS:
        while page := q.page(state=("queued", "running"), kind=kind, limit=200).items:
            for t in page:
                q.cancel(int(t.id))
            if all(t.state == "running" for t in page):  # asked to stop: they leave the list when they do
                break
    st = store()
    known = set(st.subjects())
    with Session(_records()) as s:
        ids = list(s.scalars(select(Source.id).order_by(Source.id)))
    queued = [i for i in ids if subject_of(i) not in known or _unstarted(st, subject_of(i))]
    for i in queued:
        ingest_later(q, i)
    return queued


def _unstarted(st: DbStore, subject: str) -> bool:
    """A tape the pipeline knows with a stage ready to run that no job is running: a stage added by a newer release
    (the chapters, for a tape analysed before them), or a version raised. Its job runs only those, the rest stand."""
    try:
        inputs = inputs_of(subject)
    except KeyError:  # the source is gone
        return False
    return any(state in ("ready", "stale") for state in TAPE.status(st, subject, inputs).states.values())


def checked(st: DbStore, source: Source | int) -> bool:
    """Whether the person has said the tape's chapters (as they stand) are right: its `check_chapters` gate holds."""
    subject = subject_of(source)
    return TAPE.status(st, subject, inputs_of(subject)).states.get("check_chapters") == "done"


def advance_tape(job: Job) -> dict[str, Any]:
    """The `workflow:tape` job: advance one tape as far as it goes. Raises the first stage's error after the stages
    that do not need it have run, so the queue retries it and the next attempt starts there. If the tape's inputs
    change mid-run (e.g. a split or mark while a stage was running), re-advances once with the fresh inputs."""
    subject: str = job.options["subject"]  # not str(): a job without one is a bug, failed at once
    tape = Tape(source_id_of(subject), job.id)
    while True:
        inputs = inputs_of(subject)
        result = TAPE.advance(store(), subject, inputs, tape, stopping=lambda: job.stopping).as_json()
        if job.stopping or inputs_of(subject) == inputs:
            return result


def render_reel(job: Job) -> dict[str, Any]:
    """The `render` job (`renders.run`): imported here when it runs, since `renders` reads this module's records."""
    from app import renders

    return renders.run(job)


def render_timeline(job: Job) -> dict[str, Any]:
    """The `timeline-render` job (`timeline_render.run`): imported here when it runs, like the reel's."""
    from app import timeline_render

    return timeline_render.run(job)


def run_export(job: Job) -> dict[str, Any]:
    """The `export` job (`exports.run`): imported here when it runs, like the reel's."""
    from app import exports

    return exports.run(job)


COMPARE = "speakers"  # the job that asks the other candidate models who speaks when, for the speakers screen


def compare_speakers(job: Job) -> dict[str, Any]:
    """The `speakers` job: ask each candidate model that has not answered about one tape (`speakers.compare_all`)."""
    with Session(_records(), expire_on_commit=False) as s:
        source = s.get(Source, int(job.options["source"]))
        if source is None:
            raise KeyError(f"there is no source {job.options['source']}")
        return {"results": [r.id for r in speakers.compare_all(s, source, job_id=job.id)]}


def compare_later(q: Queue, source: Source | int) -> int:
    """Queue the `speakers` job for a tape; its id (the one already queued or running, if there is one)."""
    sid = source if isinstance(source, int) else source.id
    return q.enqueue(COMPARE, {"source": sid}, domain=f"speakers:{sid}", dedupe=True)


def comparing(q: Queue, source: Source | int) -> bool:
    """Whether a `speakers` job for the tape is queued or running."""
    sid = source if isinstance(source, int) else source.id
    return bool(q.page(state=("queued", "running"), kind=COMPARE, domain=f"speakers:{sid}", limit=1).items)


AUDIO_STEMS = "audio-stems"
SPEAKER_STEMS = "speaker-stems"


def separate_audio_stems(job: Job) -> dict[str, Any]:
    """The `audio-stems` job: split a tape's soundtrack into `speech`, `music`, `sfx`, and `residual` FLAC stems."""
    with Session(_records(), expire_on_commit=False) as s:
        source = s.get(Source, int(job.options["source"]))
        if source is None:
            raise KeyError(f"there is no source {job.options['source']}")
        _same_footage(source.path, source.fingerprint)
        r, new = stems.decompose(s, source, job_id=job.id)
        return {"result": r.id, "key": r.cache_key, "new": new}


def separate_stems_later(q: Queue, source: Source | int) -> int:
    """Queue the `audio-stems` job for a tape; returns the queued/running job id (deduped per source)."""
    sid = source if isinstance(source, int) else source.id
    return q.enqueue(AUDIO_STEMS, {"source": sid}, domain=f"audio-stems:{sid}", dedupe=True)


def _tape_stage_pending(q: Queue, source: Source | int, stage: str, *, include_blocked: bool = False) -> bool:
    sid = source if isinstance(source, int) else source.id
    if not q.page(state=("queued", "running"), kind=TAPE.kind, domain=f"tape:source:{sid}", limit=1).items:
        return False
    subject = subject_of(sid)
    try:
        state = TAPE.status(store(), subject, inputs_of(subject)).states.get(stage)
    except KeyError:
        return False
    active = (
        ("ready", "running", "failed", "stale", "blocked")
        if include_blocked
        else ("ready", "running", "failed", "stale")
    )
    return state in active


def separating_stems(q: Queue, source: Source | int) -> bool:
    """Whether an `audio-stems` job or the tape pipeline's `audio_stems` stage is queued or running for the source."""
    if isinstance(source, Source) and not speech.has_sound(source):
        return False
    sid = source if isinstance(source, int) else source.id
    if q.page(state=("queued", "running"), kind=AUDIO_STEMS, domain=f"audio-stems:{sid}", limit=1).items:
        return True
    return _tape_stage_pending(q, sid, "audio_stems", include_blocked=True)


SONGS = "songs"


def identify_songs(job: Job) -> dict[str, Any]:
    """The `songs` job: name the songs in a tape's music stem with strata-models' `music-recognise`. Started by the
    person, never by the pipeline: the clips go to an outside recognition service (see `songs`)."""
    with Session(_records(), expire_on_commit=False) as s:
        source = s.get(Source, int(job.options["source"]))
        if source is None:
            raise KeyError(f"there is no source {job.options['source']}")
        _same_footage(source.path, source.fingerprint)
        r, new = songs.identify(s, source, job_id=job.id)
        return {"result": r.id, "key": r.cache_key, "new": new, "songs": len(r.payload.get("songs") or [])}


def identify_songs_later(q: Queue, source: Source | int) -> int:
    """Queue the `songs` job for a tape; returns the queued/running job id (deduped per source)."""
    sid = source if isinstance(source, int) else source.id
    return q.enqueue(SONGS, {"source": sid}, domain=f"songs:{sid}", dedupe=True)


def identifying_songs(q: Queue, source: Source | int) -> bool:
    """Whether a `songs` job for the tape is queued or running."""
    sid = source if isinstance(source, int) else source.id
    return bool(q.page(state=("queued", "running"), kind=SONGS, domain=f"songs:{sid}", limit=1).items)


def extract_speaker_stems(job: Job) -> dict[str, Any]:
    """The `speaker-stems` job: build per-speaker FLAC stems from the tape's `audio-stems` speech track and turns."""
    with Session(_records(), expire_on_commit=False) as s:
        source = s.get(Source, int(job.options["source"]))
        if source is None:
            raise KeyError(f"there is no source {job.options['source']}")
        audio_res = stems.current(s, source)
        if audio_res is None:
            raise ValueError(f"{source.name} has no audio stems yet: separate audio before extracting speaker stems")
        turns = stems.current_turns(s, source)
        if not turns:
            raise ValueError(f"{source.name} has no speaker turns yet: diarize or mark speakers first")
        _same_footage(source.path, source.fingerprint)
        audio_res = stems.ensure_speech_stems(s, source, audio_res, turns, job_id=job.id)
        separate_overlaps = bool(job.options.get("separate_overlaps", True))
        r, new = stems.build_speaker_stems(
            s,
            source,
            stems_result=audio_res,
            turns=turns,
            separate_overlaps=separate_overlaps,
            job_id=job.id,
        )
        return {"result": r.id, "key": r.cache_key, "new": new, "degraded": bool(r.payload.get("degraded"))}


def extract_speakers_later(q: Queue, source: Source | int, *, separate_overlaps: bool = True) -> int:
    """Queue the `speaker-stems` job for a tape; returns the queued/running job id (deduped per source)."""
    sid = source if isinstance(source, int) else source.id
    return q.enqueue(
        SPEAKER_STEMS,
        {"source": sid, "separate_overlaps": bool(separate_overlaps)},
        domain=f"speaker-stems:{sid}",
        dedupe=True,
    )


def extracting_speakers(q: Queue, source: Source | int) -> bool:
    """Whether a `speaker-stems` job or the tape pipeline's `speaker_stems` stage is queued or running for the source."""
    sid = source if isinstance(source, int) else source.id
    if q.page(state=("queued", "running"), kind=SPEAKER_STEMS, domain=f"speaker-stems:{sid}", limit=1).items:
        return True
    return _tape_stage_pending(q, sid, "speaker_stems")


HANDLERS: dict[str, Handler] = {
    TAPE.kind: advance_tape,
    "render": render_reel,
    "timeline-render": render_timeline,
    "export": run_export,
    COMPARE: compare_speakers,
    AUDIO_STEMS: separate_audio_stems,
    SPEAKER_STEMS: extract_speaker_stems,
    SONGS: identify_songs,
}


def stages_of(job: Job) -> dict[str, str]:
    """Each stage's state now for the tape a `workflow:tape` job advances (what `./app work` prints under it); empty
    for any other job, or one whose source is gone."""
    subject = job.options.get("subject")
    if job.kind != TAPE.kind or not isinstance(subject, str):
        return {}
    try:
        inputs = inputs_of(subject)
    except KeyError:
        return {}
    return dict(TAPE.status(store(), subject, inputs).states)


def work(q: Queue) -> list[Job]:
    """Run every job that is ready, one at a time in this process, until none is; the jobs as they ended. A failed job
    that will retry later is left queued, so this ends even when one keeps failing."""
    ran: list[Job] = []
    while (job := q.step(HANDLERS)) is not None:
        ran.append(q.get(job.id) or job)  # as stored: its result, error and next state
    return ran


class Runner:
    """The server's workers. `start` returns at once: the database is opened in the background (a server nobody
    records on still starts, and a database that cannot be opened yet is tried again every `retry_s`), then a `Worker`
    claims and runs jobs until `stop`."""

    def __init__(
        self,
        records: Database,
        *,
        concurrency: int = 2,
        retry_s: float = 30.0,
        isolate: bool = True,
        poll_s: float = 1.0,
    ) -> None:
        self.records = records
        self.concurrency = concurrency
        self.isolate = isolate  # False runs jobs on this process's threads: the unit tests
        self.poll_s = poll_s
        self.retry_s = retry_s
        self.worker: Worker | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._open, name="reels-jobs", daemon=True)
        self._thread.start()

    def _open(self) -> None:
        while not self._stop.is_set():
            try:
                engine = self.records.engine()
            except Exception:  # a bad URL or a failed migration: the requests say why; keep trying
                log.exception("jobs wait for the database")
                self._stop.wait(self.retry_s)
                continue
            worker = Worker(
                queue(engine), HANDLERS, concurrency=self.concurrency, isolate=self.isolate, poll_s=self.poll_s
            )
            if not self._stop.is_set():
                adopt(worker.queue)
                self.worker = worker.start()
            return

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        if self.worker is not None:
            self.worker.stop()
            self.worker = None


_engines: dict[str, Engine] = {}
_engines_lock = threading.Lock()


def _records() -> Engine:
    """This process's engine on the app's database, opened (and migrated) on first use and kept, since a job process
    runs many jobs. Keyed by the URL the settings name now, so a test, or a CLI run with another REELS_HOME, gets its
    own."""
    url = url_for(db.PROJECT.app, db.PROJECT.schema, default=db.default_url())
    with _engines_lock:
        if url not in _engines:
            _engines[url] = db.PROJECT.open(url)
        return _engines[url]


def records() -> Engine:
    """This process's engine on the app's database (a job other than the tape's, such as a render, opens it here)."""
    return _records()


def same_footage(path: str, fingerprint: str) -> None:
    """Refuse a source whose file is missing or is no longer the footage it was added as (before reading it)."""
    _same_footage(path, fingerprint)


def close_records() -> None:
    """Dispose this process's engines (a test's teardown: a SQLite file left open cannot be removed on Windows)."""
    with _engines_lock:
        for e in _engines.values():
            e.dispose()
        _engines.clear()


def _same_footage(path: str, fingerprint: str) -> None:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"{path} is not there: add the tape again from where it is now")
    if files.quick_fingerprint(path) != fingerprint:
        raise SourceChanged(f"{os.path.basename(path)} has changed since it was added: it is not the same footage")
