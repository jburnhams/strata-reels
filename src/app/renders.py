"""A revision of a reel rendered to a file (plan step 7, spec S8): ffmpeg's frame-exact cut of the clips from the tape as
it was added, joined with no gap (`strata_python.render`), and a manifest of exactly what made it.

- **The tape is never changed.** The render reads each clip's source file (checked against the fingerprint it was added
  with first, as the tape's stages are) and writes a new file under the app's home, `renders/<key>/reel.mp4`, with
  `manifest.json` beside it. Restoration (`video-enhance`) comes later; until then the render reads the raw tape and the
  manifest says which file it read, by SHA-256.
- **A render is a row** (`models.Render`), made when it is asked for and stamped once when its job ends: the
  revision it is of, its key, the job that makes it, then its file, SHA-256 and manifest. Its key is
  hash(the revision's clips, each source's SHA-256, strata-python's render recipe, the output settings), so asking
  again for a revision already rendered (or one with the same clips) finds that file instead of making it again, and
  a changed recipe or setting is a new render.
- **The manifest** is strata-python's (the ffmpeg and x264 builds, the command, each cut's frames and edit time, the
  file's size, frame count and SHA-256) plus this app's part: the reel, the revision and its key, and each clip's id
  and source. The same revision on the same ffmpeg build gives the same bytes (`render.render`'s bitexact settings),
  which the manifest's SHA-256 lets anyone check.
- **It runs on the job queue** (kind `render`, one job per render, deduped, holding the `disk` resource like a tape's
  analysis), so a render of a long reel does not hold a request and the jobs page shows its progress."""

import copy
import dataclasses
import datetime
import hashlib
import json
import os
import re
from fractions import Fraction
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from strata_python import files, grade, mediatime, render
from strata_python.contracts import ApiModel
from strata_python.tasks import report_progress
from strata_python.tasks.queue import Job, Queue

from app import colour, derived, looks, projects, results, settings
from app.models import Project, Reel, Render, Revision, Source

KIND = "render"

# What a reel is rendered as: the tape's own size and rate (never scaled up), H.264 at a quality meant to be watched and
# kept, AAC stereo. Changing a value is a new render (it is in the key).
OUTPUT = render.Output(crf=18, preset="medium")


def output_for(db: Session, reel: Reel) -> render.Output:
    """What `reel` is rendered as: `OUTPUT` with its project's look (`looks`), if it has one. KeyError for a look that is
    no longer one."""
    project = db.get(Project, reel.project_id)
    look = None if project is None else looks.resolve(project.look, project.look_strength)
    return dataclasses.replace(OUTPUT, look=look)


@dataclasses.dataclass(frozen=True)
class Snapshot:
    """What a render's key and its encode must agree on, read once: the output, the look's key entry and, for each clip, its
    pieces (a clip cut where its shots change, each with the fix to apply: `colour.spans`) and the source's own look in the
    project (`projects.source_looks`). Read together so the key a render is checked with and what it is made with cannot differ
    when the person applies another look, or the colour fix is made again, in between."""

    output: render.Output
    look_key: dict[str, Any] | None
    pieces: list[list[tuple[Fraction, Fraction, grade.Grade | None]]]
    cut_looks: list[tuple[grade.Look | None, str | None]]


def snapshot(db: Session, reel: Reel, rev: Revision) -> Snapshot:
    project = db.get(Project, reel.project_id)
    output = output_for(db, reel)
    fix = project is not None and project.neutralise
    own = {} if project is None else projects.source_looks(db, project)
    pieces: list[list[tuple[Fraction, Fraction, grade.Grade | None]]] = []
    cut_looks: list[tuple[grade.Look | None, str | None]] = []
    for c in rev.clips:
        start, end = mediatime.rational(c["start"]), mediatime.rational(c["end"])
        sid = int(c["source_id"])
        source = db.get(Source, sid)
        found = [colour.Piece(start, end, None)] if source is None else colour.spans(db, source, start, end, fix=fix)
        pieces.append([(p.start, p.end, p.grade) for p in found])
        mine_id = own[sid][0] if sid in own else None
        mine = None if mine_id is None else looks.resolve(*own[sid])
        cut_looks.append((mine, mine_id))
    return Snapshot(output, _look_key(output, project), pieces, cut_looks)


def _look_key(output: render.Output, project: Project | None) -> dict[str, Any] | None:
    """The look as the key (and the manifest) name it: its id, the file's hash and the strength, never a path."""
    if output.look is None or project is None:
        return None
    return {"id": project.look, "sha256": output.look.to_json()["sha256"], "strength": output.look.strength}


State = Literal["queued", "running", "done", "failed", "cancelled"]


class RenderOut(ApiModel):
    """A render of a revision: its job's state while it is made, then its file. `url` downloads it once `done`."""

    id: int
    reel_id: int
    revision_id: int
    job_id: int | None
    state: State
    error: str | None = Field(description="why the job failed, in its words")
    created: datetime.datetime
    finished: datetime.datetime | None
    url: str | None = Field(description="the file, relative to the app's base; None until it is made")
    sha256: str | None
    bytes: int | None
    duration_seconds: float | None
    manifest: dict[str, Any] | None = Field(description="what made the file (spec S8); None until it is made")


def _utc(t: datetime.datetime) -> datetime.datetime:
    # SQLite gives back a naive time; it was written in UTC.
    return t if t.tzinfo is not None else t.replace(tzinfo=datetime.UTC)


def key_of(db: Session, rev: Revision, snap: Snapshot | None = None) -> str:
    """hash(clips, sources' SHA-256, stem mix + stem cache keys, recipe, output): two revisions with the same clips
    share a render."""
    from app import stems

    shas: dict[str, str] = {}
    cuts: list[Any] = []
    for c in rev.clips:
        source = db.get(Source, int(c["source_id"]))
        if source is None or source.sha256 is None:
            raise ValueError(
                f"a clip's tape (source {c['source_id']}) is not hashed yet: render it after the hash step"
            )
        shas[str(source.id)] = source.sha256
        mix = c.get("stem_mix")
        if mix:
            skey, resolved = stems.resolve_clip_stems(db, source, mix)
            mix_norm = [[s["name"], s["gain_db"], s["mute"]] for s in resolved]
            cuts.append([c["source_id"], c["start"], c["end"], c.get("gain_db", 0.0), skey, mix_norm])
        else:
            cuts.append([c["source_id"], c["start"], c["end"], c.get("gain_db", 0.0)])
    reel = db.get(Reel, rev.reel_id)
    if reel is None:
        raise KeyError(f"revision {rev.id}'s reel is gone")
    snap = snap if snap is not None else snapshot(db, reel, rev)
    for cut, pieces, (mine, mine_id) in zip(cuts, snap.pieces, snap.cut_looks, strict=True):
        if any(
            g is not None for _, _, g in pieces
        ):  # the colour fix, only where there is one: a key without one is unchanged
            cut.append(
                [[mediatime.text(a), mediatime.text(b), None if g is None else g.to_json()] for a, b, g in pieces]
            )
        if mine is not None and mine.strength > 0.0:
            # The source's own look in the project, only where there is one: keys without one do not change.
            cut.append({"look": {"id": mine_id, "sha256": mine.to_json()["sha256"], "strength": mine.strength}})
    body: dict[str, Any] = {
        "cuts": cuts,
        "sources": shas,
        "recipe": render.RECIPE,
        "output": dataclasses.replace(snap.output, look=None).to_json(),
        "look": snap.look_key,
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def folder(key: str) -> str:
    return os.path.join("renders", key)


def path_of(r: Render) -> str:
    """The rendered file's absolute path. KeyError before it is made."""
    if r.file is None:
        raise KeyError(f"render {r.id} has no file yet")
    return os.path.join(settings.SETTINGS.home(), r.file)


def request(db: Session, q: Queue, reel: Reel, rev: Revision) -> Render:
    """The render of `rev`: the one already made from the same clips (its file still there) or being made, else a new row
    and its queued job. ValueError for a revision with no clips or a tape not hashed yet."""
    if not rev.clips:
        raise ValueError("this revision has no clips: there is nothing to render")
    key = key_of(db, rev)
    for r in db.scalars(select(Render).where(Render.key == key).order_by(Render.id.desc())):
        if r.file is not None and os.path.isfile(path_of(r)):
            if r.revision_id == rev.id:
                return r
            break  # another revision with the same clips: give this one its own row, pointing at the same file
        if r.file is None and r.revision_id == rev.id and r.job_id is not None:
            job = q.get(r.job_id)
            if job is not None and job.state in ("queued", "running"):
                return r
    made = next(
        (
            r
            for r in db.scalars(select(Render).where(Render.key == key, Render.file.is_not(None)))
            if os.path.isfile(path_of(r))
        ),
        None,
    )
    row = Render(reel_id=reel.id, revision_id=rev.id, key=key)
    if made is not None:
        # The same clips were rendered for another revision: the same file, no job. The manifest's app part is this
        # revision's, and says which render made the file (whose manifest.json is the one beside it).
        manifest = copy.deepcopy(made.manifest) if made.manifest is not None else None
        if manifest is not None:
            manifest["app"] = {
                **manifest["app"],
                "reel": reel.id,
                "revision": rev.id,
                "revision_key": rev.key,
                "job": None,
                "made_by": {"render": made.id, "reel": made.reel_id, "revision": made.revision_id},
            }
        row.file, row.sha256, row.bytes, row.manifest = made.file, made.sha256, made.bytes, manifest
        row.finished = datetime.datetime.now(datetime.UTC)
        db.add(row)
        db.commit()
        return row
    # The row first, then its job: the queue writes on its own connection, which must not wait on this session's. A
    # crash between the two leaves a row with no job, which reads as failed and is asked for again.
    db.add(row)
    db.commit()
    row.job_id = q.enqueue(KIND, {"render": row.id}, domain=f"render:{row.id}", resources=["disk"], dedupe=True)
    db.commit()
    return row


def of_reel(db: Session, reel: Reel) -> list[Render]:
    return list(db.scalars(select(Render).where(Render.reel_id == reel.id).order_by(Render.id.desc())))


def get(db: Session, reel: Reel, render_id: int) -> Render:
    r = db.get(Render, render_id)
    if r is None or r.reel_id != reel.id:
        raise KeyError(f"reel {reel.id} has no render {render_id}")
    return r


def file_of(db: Session, reel: Reel, render_id: int) -> str:
    """The rendered file's path; KeyError before it is made or once it is gone."""
    path = path_of(get(db, reel, render_id))
    if not os.path.isfile(path):
        raise KeyError(f"render {render_id}'s file is gone: render the revision again")
    return path


def out(db: Session, q: Queue, r: Render) -> RenderOut:
    job = None if r.job_id is None else q.get(r.job_id)
    state: State
    if r.file is not None:
        state = "done"
    elif job is None:
        state = "failed"
    else:
        state = job.state if job.state in ("queued", "running", "cancelled") else "failed"  # type: ignore[assignment]
    m = r.manifest
    return RenderOut(
        id=r.id,
        reel_id=r.reel_id,
        revision_id=r.revision_id,
        job_id=r.job_id,
        state=state,
        error=None if job is None or state != "failed" else (job.error or "The render stopped."),
        created=_utc(r.created),
        finished=None if r.finished is None else _utc(r.finished),
        url=None if r.file is None else f"api/reels/{r.reel_id}/renders/{r.id}/file",
        sha256=r.sha256,
        bytes=r.bytes,
        duration_seconds=None if m is None else float(mediatime.rational(m["file"]["duration"])),
        manifest=m,
    )


# --- the job ---------------------------------------------------------------------------------------------------------


def make(db: Session, r: Render, *, job_id: int | None = None) -> Render:
    """Render `r`'s revision into its folder and stamp the row with the file and its manifest."""
    rev = db.get(Revision, r.revision_id)
    if rev is None:
        raise KeyError(f"render {r.id}'s revision {r.revision_id} is gone")
    from app import jobs, stems  # the job module imports this one for its handler

    sources: dict[int, Source] = {}
    for c in rev.clips:
        sid = int(c["source_id"])
        if sid not in sources:
            s = db.get(Source, sid)
            if s is None:
                raise KeyError(f"source {sid} is gone")
            jobs.same_footage(s.path, s.fingerprint)
            sources[sid] = s
    reel = db.get(Reel, r.reel_id)
    if reel is None:
        raise KeyError(f"render {r.id}'s reel is gone")
    snap = snapshot(db, reel, rev)
    output, look_key = snap.output, snap.look_key
    if key_of(db, rev, snap) != r.key:  # the stems, the project's look or a colour fix changed while it waited
        raise ValueError(
            f"render {r.id}'s audio stems, look or colour fix changed since it was queued (expected key {r.key[:12]}); request a new render"
        )
    stem_labels: dict[str, str] = {}
    cuts: list[render.Cut] = []
    audio_stem_cls = getattr(render, "AudioStem", None)
    for c, pieces, (mine, _) in zip(rev.clips, snap.pieces, snap.cut_looks, strict=True):
        src = sources[int(c["source_id"])]
        clip_off = mediatime.rational(f"{src.clip_start:.6f}") if src.clip_start else Fraction(0)
        mix = c.get("stem_mix")
        if mix:
            if audio_stem_cls is None:
                raise RuntimeError("stem_mix rendering requires strata-python with render.AudioStem")
            _, resolved = stems.resolve_clip_stems(db, src, mix)
            for st in resolved:
                stem_labels[st["path"]] = f"stem:{src.id}:{st['name']}"
            audio_stems = tuple(audio_stem_cls(st["path"], gain_db=st["gain_db"], mute=st["mute"]) for st in resolved)
            cut_path = derived.media_info(db, src)[0] if clip_off else src.path
            if cut_path != src.path:
                stem_labels[cut_path] = f"source:{src.id}"
            for a, b, g in pieces:
                cuts.append(
                    render.Cut(
                        cut_path,
                        mediatime.Span.of(a, b),
                        gain_db=float(c.get("gain_db", 0.0)),
                        audio_stems=audio_stems,
                        grade=g,
                        look=mine,
                    )
                )
        else:
            for a, b, g in pieces:
                cuts.append(
                    render.Cut(
                        src.path,
                        mediatime.Span(mediatime.rational(a) + clip_off, mediatime.rational(b) + clip_off),
                        gain_db=float(c.get("gain_db", 0.0)),
                        grade=g,
                        look=mine,
                    )
                )
    total = float(sum((mediatime.rational(c["end"]) - mediatime.rational(c["start"]) for c in rev.clips), Fraction(0)))
    rel = os.path.join(folder(r.key), "reel.mp4")
    home = settings.SETTINGS.home()
    target = os.path.join(home, rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    results.release(db)  # the render takes as long as the reel and more: nothing in it reads the database
    made = render.render(
        cuts,
        target,
        output=output,
        progress=lambda s: report_progress(int(s), int(total) or None, f"render: {int(s)} s of {int(total)} s"),
    )
    manifest: dict[str, Any] = {
        "app": {
            "reel": r.reel_id,
            "revision": rev.id,
            "revision_key": rev.key,
            "key": r.key,
            "job": job_id,
            "clips": [
                {"id": c["id"], "source_id": c["source_id"], "start": c["start"], "end": c["end"]} for c in rev.clips
            ],
            "sources": [
                {"id": s.id, "name": s.name, "sha256": s.sha256, "fingerprint": s.fingerprint} for s in sources.values()
            ],
        },
        **made.manifest(),
    }
    # Paths on this machine stay out of what is shown: the command names each source, stem and look by its id.
    manifest["command"] = [_shown(a, sources, target, stem_labels) for a in manifest["command"]]
    shown = None
    if output.look is not None and look_key is not None:
        # The look is named by its id and hash: the file's place on this machine stays out of the manifest too.
        manifest["output"]["look"] = look_key
        shown = f"look:{look_key['id']}"
    manifest["command"] = [hide_looks(a, shown) for a in manifest["command"]]
    if shown is not None and output.look is not None:
        manifest["command"] = [a.replace(output.look.path, shown) for a in manifest["command"]]
    cut_look_ids = iter(
        mine_id
        for pieces, (mine, mine_id) in zip(snap.pieces, snap.cut_looks, strict=True)
        for _ in pieces
        if mine is not None and mine.strength > 0.0
    )
    for cut in manifest["cuts"]:
        if "look" in cut:
            cut["look"] = {
                "id": next(cut_look_ids),
                "sha256": cut["look"]["sha256"],
                "strength": cut["look"]["strength"],
            }
        cut["path"] = _shown(cut["path"], sources, target, stem_labels)
        for st in cut.get("audio_stems") or ():
            st["path"] = _shown(st["path"], sources, target, stem_labels)
    files.write_json_atomic(os.path.join(home, folder(r.key), "manifest.json"), manifest)
    r.file, r.sha256, r.bytes, r.manifest = rel, made.sha256, made.bytes, manifest
    r.finished = datetime.datetime.now(datetime.UTC)
    db.commit()
    return r


def hide_looks(arg: str, project_look: str | None) -> str:
    """A command argument with every look's file named, not placed: the whole edit's look (the segment fed by the joined
    picture, `[vj`) as `project_look`, each cut's own (any other segment of the filter graph) as `look:cut`."""
    out: list[str] = []
    for seg in arg.split(";"):
        if seg.startswith("[vj") and project_look is not None:
            seg = re.sub(r"file='[^']*'", f"file='{project_look}'", seg)
        elif not seg.startswith("[vj"):
            seg = hide_cut_looks(seg)
        out.append(seg)
    return ";".join(out)


def hide_cut_looks(arg: str) -> str:
    """A command argument with the file of a cut's look named `look:cut`; non-look `file=` options are untouched."""
    return re.sub(r"lut3d=file='(?!look:)[^']*'", "lut3d=file='look:cut'", arg)


def _shown(arg: str, sources: dict[int, Source], target: str, stem_labels: dict[str, str] | None = None) -> str:
    if arg == target:
        return "reel.mp4"
    if stem_labels and arg in stem_labels:
        return stem_labels[arg]
    for s in sources.values():
        if arg == s.path:
            return f"source:{s.id}"
    return arg


def run(job: Job) -> dict[str, Any]:
    """The `render` job: make the render its options name."""
    from app import jobs

    with Session(jobs.records()) as db:
        r = db.get(Render, int(job.options["render"]))
        if r is None:
            raise KeyError(f"there is no render {job.options['render']}")
        if r.file is None:
            make(db, r, job_id=job.id)
        return {"render": r.id, "file": r.file, "sha256": r.sha256}
