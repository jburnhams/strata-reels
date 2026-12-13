"""Full-pipeline exports of a source video, chapter, scene, or shot (cut):
frame-exact extract -> `strata-models` `video-enhance` (deinterlace + upscale/restore to project resolution) ->
colour neutralisation + source look + project look (`strata_python.render`) -> optional project film grain
(`video-grain` / `video-grain-gpu`).

- **Content-addressed cache**: every export row's `key` hashes the source's SHA-256, exact master-file frame bounds,
  target `[width, height]`, colour grades, source/project looks, film grain settings, and render recipe. Asking again
  for the same target with unchanged settings returns the cached file immediately; changing any setting or segment
  boundary produces a new key and invalidates the old cache entry.
- **Background job**: exports run on the app's job queue (kind `export`, holding `disk`) so long upscales never block
  HTTP requests and the UI can replace the Export button with live job status."""

import dataclasses
import datetime
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
from fractions import Fraction
from typing import Any, Literal, cast

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from strata_python import derive, files, grade, media, mediatime, render
from strata_python.clients import models as models_client
from strata_python.contracts import ApiModel
from strata_python.tasks import report_progress
from strata_python.tasks.queue import Job, Queue

from app import chapters, clips, colour, looks, projects, results, scenes, settings, shots
from app import sources as sources_mod
from app.models import Export, Project, Source

KIND = "export"
RECIPE = "export-v1"
OUTPUT = render.Output(crf=18, preset="medium")
MODEL_TIMEOUT_S = 1800.0
JOB_TIMEOUT_S = MODEL_TIMEOUT_S * 2 + 1800.0
_START_LOCK = threading.Lock()

ExportKind = Literal["source", "chapter", "scene", "shot"]
ExportState = Literal["queued", "running", "done", "failed", "cancelled"]

_SLUG = re.compile(r"[^a-zA-Z0-9._-]+")


def _utc(t: datetime.datetime) -> datetime.datetime:
    return t if t.tzinfo is not None else t.replace(tzinfo=datetime.UTC)


def _slug(text: str) -> str:
    return _SLUG.sub("-", text).strip("-.") or "export"


def path_of(row: Export) -> str:
    if row.file is None:
        raise ValueError(f"export {row.id} has no file yet")
    return os.path.join(settings.SETTINGS.home(), row.file)


def target_key(kind: ExportKind, item_index: int | None) -> str:
    return "source" if kind == "source" else f"{kind}:{item_index}"


def target_size(source: Source, output_height: int | None) -> tuple[int, int]:
    """Compute `(width, height)` for `source` at `output_height` vertical lines, preserving source DAR (even pixels)."""
    info = media.Probe.from_json(source.path, source.probe)
    src_w, src_h = render._display_shape(info)  # pyright: ignore[reportPrivateUsage]
    if output_height is None:
        return src_w, src_h
    target_h = max(2, int(output_height) // 2 * 2)
    video = info.video
    dar = render._display_aspect(video) if video is not None else Fraction(src_w, src_h)  # pyright: ignore[reportPrivateUsage]
    target_w = max(2, round(Fraction(target_h) * dar / 2) * 2)
    return target_w, target_h


@dataclasses.dataclass(frozen=True)
class TargetSpan:
    """Exact master-file frame span and download name for one export target."""

    kind: ExportKind
    item_index: int | None
    start_frame: int
    end_frame: int
    rate: mediatime.Rate
    span: mediatime.Span  # master-file exact seconds
    local_span: mediatime.Span  # clipped-source-relative seconds (for colour.spans)
    filename: str
    full_unclipped: bool


def _video_total_frames(info: media.Probe, rate: mediatime.Rate) -> int:
    v = info.video
    if v is not None and v.frames is not None and v.frames > 0:
        return int(v.frames)
    dur = info.duration or 0.0
    return max(1, round(Fraction(str(dur)) * rate.fps))


def resolve_target(db: Session, source: Source, kind: ExportKind, item_index: int | None) -> TargetSpan:
    """Resolve `(kind, item_index)` on `source` to exact master-file frame bounds and filename."""
    info = media.Probe.from_json(source.path, source.probe)
    if info.video is None:
        raise ValueError(f"{source.name} is not a video")
    rate = sources_mod.video_rate(source)
    if rate is None:
        raise ValueError(f"{source.name} has no video frame rate")

    if kind == "source":
        if item_index is not None:
            raise ValueError("source export does not take an item_index")
        sf, ef = sources_mod.clip_frame_bounds(source)
        total = _video_total_frames(info, rate)
        end_f = ef if ef is not None else total
        if end_f <= sf:
            raise ValueError(f"{source.name} has no frames to export")
        master_span = mediatime.Span(rate.time_of(sf), rate.time_of(end_f))
        local_span = mediatime.Span(Fraction(0), rate.time_of(end_f - sf))
        stem = _slug(os.path.splitext(source.name)[0])
        full_unclipped = sf == 0 and ef is None
        return TargetSpan(
            kind="source",
            item_index=None,
            start_frame=sf,
            end_frame=end_f,
            rate=rate,
            span=master_span,
            local_span=local_span,
            filename=f"{stem}-export.mp4",
            full_unclipped=full_unclipped,
        )

    if item_index is None:
        raise ValueError(f"{kind} export requires an item_index")
    local_sf, local_ef, start_s, end_s = clips.resolve_frame_span(db, source, kind, item_index)
    sf_base, _ = sources_mod.clip_frame_bounds(source)
    sf = sf_base + (local_sf if local_sf is not None else round(start_s * rate.fps))
    ef = sf_base + (local_ef if local_ef is not None else round(end_s * rate.fps))
    if ef <= sf:
        raise ValueError(f"{kind} {item_index} has no frames to export")
    local_s = max(0, sf - sf_base)
    local_e = max(local_s + 1, ef - sf_base)
    local_span = mediatime.Span(rate.time_of(local_s), rate.time_of(local_e))
    stem = _slug(os.path.splitext(source.name)[0])
    return TargetSpan(
        kind=kind,
        item_index=item_index,
        start_frame=sf,
        end_frame=ef,
        rate=rate,
        span=mediatime.Span(rate.time_of(sf), rate.time_of(ef)),
        local_span=local_span,
        filename=f"{stem}-{kind}-{item_index + 1}-export.mp4",
        full_unclipped=False,
    )


@dataclasses.dataclass(frozen=True)
class ExportSnapshot:
    """Everything the export's cache key and its pipeline must agree on, read once."""

    target: TargetSpan
    width: int
    height: int
    output: render.Output
    project_look_key: dict[str, Any] | None
    source_look: grade.Look | None
    source_look_key: dict[str, Any] | None
    pieces: list[tuple[Fraction, Fraction, grade.Grade | None]]
    grain: dict[str, Any] | None
    enhance_role: dict[str, str | None] | None = None


def _look_key(look_id: str | None, resolved: grade.Look | None) -> dict[str, Any] | None:
    if resolved is None or look_id is None:
        return None
    return {"id": look_id, "sha256": resolved.to_json()["sha256"], "strength": resolved.strength}


def _slice_pieces(
    all_pieces: list[tuple[Fraction, Fraction, grade.Grade | None]],
    start: Fraction,
    end: Fraction,
) -> list[tuple[Fraction, Fraction, grade.Grade | None]]:
    out: list[tuple[Fraction, Fraction, grade.Grade | None]] = []
    for ps, pe, g in all_pieces:
        if pe <= start or ps >= end:
            continue
        out.append((max(ps, start), min(pe, end), g))
    return out or [(start, end, None)]


@dataclasses.dataclass(frozen=True)
class _SourceContext:
    width: int
    height: int
    output: render.Output
    project_look_key: dict[str, Any] | None
    source_look: grade.Look | None
    source_look_key: dict[str, Any] | None
    grain: dict[str, Any] | None
    all_pieces: list[tuple[Fraction, Fraction, grade.Grade | None]]
    enhance_role: dict[str, str | None] | None


def _source_context(db: Session, project: Project, source: Source, max_end: Fraction) -> _SourceContext:
    width, height = target_size(source, project.output_height)
    proj_look = looks.resolve(project.look, project.look_strength)
    output = dataclasses.replace(OUTPUT, look=proj_look)
    own_looks = projects.source_looks(db, project)
    src_look_id = own_looks[source.id][0] if source.id in own_looks else None
    src_look = looks.resolve(*own_looks[source.id]) if source.id in own_looks else None
    found = colour.spans(db, source, Fraction(0), max_end, fix=project.neutralise)
    all_pieces = [(p.start, p.end, p.grade) for p in found]
    grain: dict[str, Any] | None = None
    if project.grain_method is not None:
        grain = {
            "method": project.grain_method,
            "strength": round(float(project.grain_strength), 4),
            "size": round(float(project.grain_size), 4),
        }
    try:
        role_info = models_client.role_settings("video-enhance")
    except models_client.Unavailable:
        role_info = None
    enhance_role = (
        {"model": role_info.model, "settings_hash": role_info.settings_hash} if role_info is not None else None
    )
    return _SourceContext(
        width=width,
        height=height,
        output=output,
        project_look_key=_look_key(project.look, proj_look),
        source_look=src_look,
        source_look_key=_look_key(src_look_id, src_look),
        grain=grain,
        all_pieces=all_pieces,
        enhance_role=enhance_role,
    )


def snapshot(db: Session, project: Project, source: Source, kind: ExportKind, item_index: int | None) -> ExportSnapshot:
    target = resolve_target(db, source, kind, item_index)
    ctx = _source_context(db, project, source, target.local_span.end)
    return ExportSnapshot(
        target=target,
        width=ctx.width,
        height=ctx.height,
        output=ctx.output,
        project_look_key=ctx.project_look_key,
        source_look=ctx.source_look,
        source_look_key=ctx.source_look_key,
        pieces=_slice_pieces(ctx.all_pieces, target.local_span.start, target.local_span.end),
        grain=ctx.grain,
        enhance_role=ctx.enhance_role,
    )


def key_of(source: Source, snap: ExportSnapshot) -> str:
    """Content-addressed cache key for one export."""
    if source.sha256 is None:
        raise ValueError(f"{source.name} is not hashed yet: export after the hash step completes")
    body = {
        "recipe": RECIPE,
        "render_recipe": render.RECIPE,
        "enhance_role": snap.enhance_role,
        "source_sha256": source.sha256,
        "start_frame": snap.target.start_frame,
        "end_frame": snap.target.end_frame,
        "rate": f"{snap.target.rate.fps.numerator}/{snap.target.rate.fps.denominator}",
        "size": [snap.width, snap.height],
        "project_look": snap.project_look_key,
        "source_look": snap.source_look_key,
        "pieces": [
            [mediatime.text(s), mediatime.text(e), g.to_json() if g is not None else None] for s, e, g in snap.pieces
        ],
        "grain": snap.grain,
        "output": {k: v for k, v in snap.output.to_json().items() if k != "look"},
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ExportOut(ApiModel):
    """Status and download handle for one full-pipeline export."""

    id: int
    project_id: int
    source_id: int
    kind: ExportKind
    item_index: int | None
    target: str = Field(description='key matching the UI slot: "source", "chapter:0", "scene:0", "shot:0"')
    job_id: int | None
    state: ExportState
    error: str | None = Field(default=None, description="why the job failed, if failed")
    progress: float | None = Field(default=None, description="0..1 job progress while running")
    progress_text: str | None = Field(default=None, description="current stage label while running")
    cached: bool = Field(default=False, description="True when served directly from an already-completed cache entry")
    url: str | None = Field(default=None, description="download URL once done")
    filename: str
    width: int | None = None
    height: int | None = None
    bytes: int | None = None
    duration_seconds: float | None = None
    created: datetime.datetime
    finished: datetime.datetime | None = None


class SourceExportsOut(ApiModel):
    """All cached or in-progress exports for a source video under a project's current settings."""

    project_id: int
    output_height: int | None
    grain_method: str | None
    items: dict[str, ExportOut] = Field(
        default_factory=dict,
        description='map from target key ("source", "chapter:0", "scene:0", "shot:0") to current ExportOut',
    )


def _row_state(queue: Queue, row: Export) -> tuple[ExportState, str | None, float | None, str | None]:
    if row.finished is not None and row.file is not None and os.path.isfile(path_of(row)):
        return "done", None, 1.0, None
    job = None if row.job_id is None else queue.get(row.job_id)
    if job is None:
        return "failed", "export file is missing", None, None
    prog: float | None = None
    text: str | None = None
    if job.progress is not None:
        if job.progress.total and job.progress.total > 0:
            prog = max(0.0, min(1.0, float(job.progress.done) / float(job.progress.total)))
        text = job.progress.text or None
    if job.state == "done":
        if row.file is not None and os.path.isfile(path_of(row)):
            return "done", None, 1.0, None
        return "failed", "export finished without writing a file", None, None
    if job.state in ("queued", "running", "failed", "cancelled"):
        return job.state, job.error, prog, text
    return "failed", job.error, prog, text


def describe(
    queue: Queue,
    row: Export,
    filename: str,
    *,
    cached: bool = False,
    kind: ExportKind | None = None,
    item_index: int | None = None,
    use_requested_target: bool = False,
) -> ExportOut:
    state, error, prog, text = _row_state(queue, row)
    eff_kind = kind if use_requested_target and kind is not None else cast(ExportKind, row.kind)
    eff_idx = item_index if use_requested_target else row.item_index
    return ExportOut(
        id=row.id,
        project_id=row.project_id,
        source_id=row.source_id,
        kind=eff_kind,
        item_index=eff_idx,
        target=target_key(eff_kind, eff_idx),
        job_id=row.job_id,
        state=state,
        error=error,
        progress=prog,
        progress_text=text,
        cached=cached,
        url=f"/api/exports/{row.id}/file" if state == "done" else None,
        filename=filename,
        width=row.width,
        height=row.height,
        bytes=row.bytes,
        duration_seconds=row.duration_seconds,
        created=_utc(row.created),
        finished=None if row.finished is None else _utc(row.finished),
    )


def _find_reusable(db: Session, queue: Queue, key: str) -> tuple[Export | None, bool]:
    """Return `(row, is_cached_done)` for an existing completed or active export matching `key`."""
    rows = list(db.scalars(select(Export).where(Export.key == key).order_by(Export.id.desc())))
    for row in rows:
        state, _, _, _ = _row_state(queue, row)
        if state == "done":
            return row, True
    for row in rows:
        state, _, _, _ = _row_state(queue, row)
        if state in ("queued", "running"):
            return row, False
    return None, False


def file_of(queue: Queue, row: Export) -> str:
    """Absolute path of a completed export's file; raises KeyError unless the export is done and present on disk."""
    state, _, _, _ = _row_state(queue, row)
    if state != "done" or row.file is None:
        raise KeyError(f"export {row.id} is not ready")
    return path_of(row)


def start(
    db: Session,
    queue: Queue,
    project: Project,
    source: Source,
    kind: ExportKind,
    item_index: int | None = None,
) -> ExportOut:
    """Return an instant cached export, attach to an in-progress one, or queue a new export job."""
    from app import jobs

    snap = snapshot(db, project, source, kind, item_index)
    key = key_of(source, snap)
    with _START_LOCK:
        found, is_done = _find_reusable(db, queue, key)
        if found is not None:
            return describe(
                queue,
                found,
                snap.target.filename,
                cached=is_done,
                kind=kind,
                item_index=item_index,
                use_requested_target=True,
            )

        jobs.same_footage(source.path, source.fingerprint)
        row = Export(
            project_id=project.id,
            source_id=source.id,
            kind=kind,
            item_index=item_index,
            key=key,
            width=snap.width,
            height=snap.height,
        )
        db.add(row)
        db.commit()  # release the write transaction before queue.enqueue opens its own connection (SQLite)
        job_id = queue.enqueue(
            KIND,
            {"export_id": row.id},
            domain=f"export:{key[:12]}",
            resources=["disk"],
            dedupe=True,
            timeout_s=JOB_TIMEOUT_S,
        )
        row.job_id = job_id
        db.commit()
        return describe(queue, row, snap.target.filename, cached=False)


def list_for_source(db: Session, queue: Queue, project: Project, source: Source) -> SourceExportsOut:
    """Return current cache/job status for the source video and all its chapters, scenes, and shots."""
    out = SourceExportsOut(
        project_id=project.id,
        output_height=project.output_height,
        grain_method=project.grain_method,
    )
    if source.sha256 is None or sources_mod.video_rate(source) is None:
        return out

    targets: list[tuple[ExportKind, int | None]] = [("source", None)]
    ch_row = chapters.current(db, source)
    if ch_row is not None and ch_row.payload:
        for i in range(len(ch_row.payload.get("chapters", []))):
            targets.append(("chapter", i))
    sc_row = scenes.current(db, source)
    if sc_row is not None and sc_row.payload:
        for i in range(len(sc_row.payload.get("scenes", []))):
            targets.append(("scene", i))
    sh_row = shots.current(db, source)
    if sh_row is not None and sh_row.payload:
        for i in range(len(sh_row.payload.get("shots", []))):
            targets.append(("shot", i))

    resolved: list[TargetSpan] = []
    for kind, idx in targets:
        try:
            resolved.append(resolve_target(db, source, kind, idx))
        except (KeyError, ValueError):
            continue
    if not resolved:
        return out

    max_end = max(t.local_span.end for t in resolved)
    ctx = _source_context(db, project, source, max_end)

    by_key: dict[str, list[tuple[ExportKind, int | None, str]]] = {}
    for t in resolved:
        snap = ExportSnapshot(
            target=t,
            width=ctx.width,
            height=ctx.height,
            output=ctx.output,
            project_look_key=ctx.project_look_key,
            source_look=ctx.source_look,
            source_look_key=ctx.source_look_key,
            pieces=_slice_pieces(ctx.all_pieces, t.local_span.start, t.local_span.end),
            grain=ctx.grain,
            enhance_role=ctx.enhance_role,
        )
        k = key_of(source, snap)
        by_key.setdefault(k, []).append((t.kind, t.item_index, t.filename))

    rows = list(db.scalars(select(Export).where(Export.key.in_(list(by_key.keys()))).order_by(Export.id.desc())))
    best_by_key: dict[str, Export] = {}
    for row in rows:
        prev = best_by_key.get(row.key)
        if prev is None:
            best_by_key[row.key] = row
            continue
        # Prefer a completed export over an active/failed one.
        prev_state, _, _, _ = _row_state(queue, prev)
        cur_state, _, _, _ = _row_state(queue, row)
        if prev_state != "done" and cur_state == "done":
            best_by_key[row.key] = row

    for k, slots in by_key.items():
        row = best_by_key.get(k)
        if row is None:
            continue
        state, _, _, _ = _row_state(queue, row)
        for kind, idx, filename in slots:
            out.items[target_key(kind, idx)] = describe(
                queue, row, filename, cached=(state == "done"), kind=kind, item_index=idx, use_requested_target=True
            )
    return out


def default_project_for(db: Session, source: Source, project_id: int | None) -> Project:
    """Resolve `project_id` if given, else the source's first project, else Library."""
    if project_id is not None:
        return projects.get(db, project_id)
    projs = projects.projects_of(db, source)
    return projs[0] if projs else projects.library(db)


def download_filename(db: Session, row: Export) -> str:
    source = db.get(Source, row.source_id)
    if source is None:
        return f"export-{row.id}.mp4"
    kind = cast(ExportKind, row.kind)
    try:
        return resolve_target(db, source, kind, row.item_index).filename
    except (KeyError, ValueError):
        stem = _slug(os.path.splitext(source.name)[0])
        suffix = "" if row.item_index is None else f"-{row.kind}-{row.item_index + 1}"
        return f"{stem}{suffix}-export.mp4"


def run(job: Job) -> dict[str, Any]:
    """Entry point for the job worker: opens the app's database and runs `run_job`."""
    from app import jobs

    with Session(jobs.records()) as db:
        return run_job(db, job)


def run_job(db: Session, job: Job) -> dict[str, Any]:
    """Execute one full-pipeline export job: extract -> video-enhance -> colour/look -> optional film grain."""
    from app import jobs

    export_id = int(job.options["export_id"])
    row = db.get(Export, export_id)
    if row is None:
        raise KeyError(f"there is no export {export_id}")
    project = db.get(Project, row.project_id)
    source = db.get(Source, row.source_id)
    if project is None or source is None:
        raise KeyError(f"export {export_id}'s project or source no longer exists")
    jobs.same_footage(source.path, source.fingerprint)

    kind = cast(ExportKind, row.kind)
    snap = snapshot(db, project, source, kind, row.item_index)
    actual_key = key_of(source, snap)
    rel = os.path.join("exports", actual_key, "export.mp4")
    dest = os.path.join(settings.SETTINGS.home(), rel)
    os.makedirs(os.path.dirname(dest), exist_ok=True)

    info = media.Probe.from_json(source.path, source.probe)
    src_w, src_h = render._display_shape(info)  # pyright: ignore[reportPrivateUsage]
    fi = derive.interlacing(source.path, info=info)
    deinterlace = "none" if fi == "progressive" else "bwdif"
    field_order = "tff" if fi == "progressive" else fi

    # Release DB connection before long media/model steps.
    db.expunge_all()
    results.release(db)

    with tempfile.TemporaryDirectory(prefix="strata-export-") as tmp:
        # 1. Frame-exact extract of the requested span (or pass untouched master if full unclipped source).
        report_progress(5, 100, "Extracting clip")
        if snap.target.full_unclipped:
            slice_path = source.path
        else:
            slice_container = render.stream_container(info)
            slice_path = os.path.join(tmp, f"slice.{slice_container.ext}")
            render.smart_cut(
                source.path,
                snap.target.start_frame,
                snap.target.end_frame,
                slice_path,
                rate=snap.target.rate,
                probe=info,
                container=slice_container,
            )

        # 2. Upscale / deinterlace / restore via strata-models `video-enhance`.
        report_progress(20, 100, "Enhancing & upscaling")
        enh_raw = models_client.run(
            "video-enhance",
            {
                "path": os.path.abspath(slice_path),
                "deinterlace": deinterlace,
                "field_order": field_order,
                "prep_size": [src_w, src_h],
                "size": [snap.width, snap.height],
                "stills": [],
                "quality": False,
            },
            app=shots.APP,
            timeout=MODEL_TIMEOUT_S,
        )
        enhanced = models_client.EnhancedVideo.from_json(enh_raw)

        # 3. Colour neutralisation + source look + project look via strata_python.render.
        report_progress(60, 100, "Applying colour & look")
        coloured_path = os.path.join(tmp, "coloured.mp4")
        span_start = snap.target.local_span.start
        cuts: list[render.Cut] = []
        for piece_s, piece_e, piece_grade in snap.pieces:
            rel_s = max(Fraction(0), piece_s - span_start)
            rel_e = max(rel_s, piece_e - span_start)
            if rel_e <= rel_s:
                continue
            cuts.append(
                render.Cut(
                    path=enhanced.path,
                    span=mediatime.Span(rel_s, rel_e),
                    grade=piece_grade,
                    look=snap.source_look,
                    interlace="progressive",
                )
            )
        if not cuts:
            cuts = [
                render.Cut(
                    path=enhanced.path,
                    span=mediatime.Span(Fraction(0), snap.target.span.duration),
                    look=snap.source_look,
                    interlace="progressive",
                )
            ]
        rendered = render.render(
            cuts,
            coloured_path,
            output=dataclasses.replace(snap.output, height=snap.height),
        )

        # 4. Optional project film grain via strata-models `video-grain` / `video-grain-gpu`.
        final_src = coloured_path
        grain_meta: dict[str, Any] | None = None
        if snap.grain is not None:
            report_progress(85, 100, "Applying film grain")
            grain_model = "video-grain-gpu" if snap.grain["method"] == "boolean" else "video-grain"
            grain_raw = models_client.run(
                "video-enhance",
                {
                    "path": os.path.abspath(coloured_path),
                    "sources": [coloured_path],
                    "grain": snap.grain,
                    "size": [snap.width, snap.height],
                    "stills": [],
                    "quality": False,
                },
                app=shots.APP,
                model=grain_model,
                timeout=MODEL_TIMEOUT_S,
            )
            grained = models_client.EnhancedVideo.from_json(grain_raw)
            final_src = grained.path
            grain_meta = {"model": grained.model or grain_model, "settings": snap.grain}

        # 5. Atomic placement into exports/<key>/export.mp4 + manifest.json.
        with files.atomic_path(dest) as tmp_out:
            shutil.copy2(final_src, tmp_out)
        final_probe = media.probe(dest)
        final_sha = files.sha256_hex(dest)
        final_bytes = os.path.getsize(dest)
        manifest: dict[str, Any] = {
            "recipe": RECIPE,
            "render_recipe": render.RECIPE,
            "key": actual_key,
            "project_id": row.project_id,
            "source_id": row.source_id,
            "kind": row.kind,
            "item_index": row.item_index,
            "start_frame": snap.target.start_frame,
            "end_frame": snap.target.end_frame,
            "width": snap.width,
            "height": snap.height,
            "enhance": {"engine": enhanced.engine, "model": enhanced.model},
            "project_look": snap.project_look_key,
            "source_look": snap.source_look_key,
            "grain": grain_meta,
            "render_ffmpeg": rendered.ffmpeg,
            "sha256": final_sha,
            "bytes": final_bytes,
            "duration_seconds": final_probe.duration,
        }
        manifest_path = os.path.join(os.path.dirname(dest), "manifest.json")
        with files.atomic_path(manifest_path) as tmp_m, open(tmp_m, "w", encoding="utf-8") as mf:
            json.dump(manifest, mf, indent=2, sort_keys=True)

    # Re-fetch and stamp the Export row under the exact key of the settings that actually rendered it.
    fresh = db.get(Export, export_id)
    if fresh is not None:
        fresh.key = actual_key
        fresh.file = rel
        fresh.sha256 = final_sha
        fresh.bytes = final_bytes
        fresh.width = snap.width
        fresh.height = snap.height
        fresh.duration_seconds = final_probe.duration
        fresh.manifest = manifest
        fresh.finished = datetime.datetime.now(datetime.UTC)
        db.commit()

    report_progress(100, 100, "Done")
    return {"export_id": export_id, "file": rel, "sha256": final_sha, "bytes": final_bytes}
