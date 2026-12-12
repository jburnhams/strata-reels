"""Full-pipeline, full-resolution lossless PNG still export at any timestamp of a source, timeline, or reel.

Every exported still runs through the exact same `strata_python.render.render` pipeline as the final full-quality film
(deinterlacing, Rec.709 conversion, per-shot colour neutralisation, per-source & project look LUTs, and timeline camera,
focus, and VHS effects) at full source resolution with lossless H.264 intermediate (`crf=0`), then extracts the exact
frame as a lossless PNG.
"""

from __future__ import annotations

import copy
import dataclasses
import os
import re
import tempfile
from fractions import Fraction

from sqlalchemy import select
from sqlalchemy.orm import Session
from strata_python import media, mediatime, render
from strata_python.grade import Look

from app import colour, looks, projects, reels, renders, results, timeline_doc, timeline_render, timelines
from app.models import Project, ProjectSource, Reel, Revision, Source

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
STILL_TIMEOUT_S = 120.0


def _filename(stem: str, at: float) -> str:
    safe = _SAFE_NAME_RE.sub("-", os.path.splitext(stem)[0]).strip("-") or "still"
    t = max(0.0, float(at))
    total_ms = round(t * 1000)
    ms = total_ms % 1000
    total_s = total_ms // 1000
    mins, secs = divmod(total_s, 60)
    return f"{safe}-{mins:02d}m{secs:02d}s{ms:03d}.png"


def _frame_step(probe: media.Probe) -> Fraction:
    if probe.video is not None and probe.video.fps and probe.video.fps > 0:
        rate = mediatime.rational(f"{probe.video.fps:.6f}")
        if rate > 0:
            return Fraction(1, 1) / rate
    return Fraction(1, 30)


def _render_frame_png(cuts: list[render.Cut | render.Gap], output: render.Output, *, offset_s: float = 0.0) -> bytes:
    """Render `cuts` at full resolution (`crf=0`) through `strata_python.render` and extract one lossless PNG frame."""
    lossless_out = dataclasses.replace(output, height=None, crf=0, preset="ultrafast", encoder="software")
    with tempfile.TemporaryDirectory(prefix="reels-still-") as tmp_dir:
        tmp_mp4 = os.path.join(tmp_dir, "still.mp4")
        render.render(cuts, tmp_mp4, output=lossless_out)
        args: list[str] = []
        if offset_s > 0.0005:
            args += ["-ss", f"{offset_s:.6f}"]
        args += ["-i", tmp_mp4, "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1"]
        png = media.ffmpeg(args, timeout=STILL_TIMEOUT_S)
        if not png:
            raise ValueError("could not extract a video frame at that timestamp")
        return png


def _project_for_source(db: Session, source: Source, project_id: int | None) -> Project | None:
    if project_id is not None:
        return projects.get(db, project_id)
    row = db.scalar(
        select(ProjectSource).where(ProjectSource.source_id == source.id).order_by(ProjectSource.project_id)
    )
    return None if row is None else db.get(Project, row.project_id)


def source_still(db: Session, source: Source, at: float, *, project_id: int | None = None) -> tuple[bytes, str]:
    """Export a full-resolution, full-pipeline PNG still of `source` at `at` seconds."""
    probe = media.Probe.from_json(source.path, source.probe)
    if probe.video is None:
        raise ValueError(f"{source.name} has no video stream to export a still from")
    step = _frame_step(probe)
    dur_s = float(source.duration or probe.duration or 0.0)
    if dur_s <= 0.0:
        raise ValueError(f"{source.name} has no playable duration")
    clamped = max(0.0, min(float(at), max(0.0, dur_s - float(step))))
    t0 = mediatime.rational(f"{clamped:.6f}")
    t1 = min(mediatime.rational(f"{dur_s:.6f}"), t0 + step * 2)
    if t1 <= t0:
        t0 = max(Fraction(0), t1 - step * 2)

    proj = _project_for_source(db, source, project_id)
    fix = proj.neutralise if proj is not None else True
    cut_look: Look | None = None
    out_look: Look | None = None
    if proj is not None:
        own = projects.source_looks(db, proj)
        if source.id in own:
            cut_look = looks.resolve(*own[source.id])
        if proj.look is not None:
            out_look = looks.resolve(proj.look, proj.look_strength)

    spans = colour.spans(db, source, t0, t1, fix=fix)
    grade = spans[0].grade if spans else None
    clip_off = mediatime.rational(f"{source.clip_start:.6f}") if source.clip_start else Fraction(0)
    cuts: list[render.Cut | render.Gap] = [
        render.Cut(source.path, mediatime.Span(t0 + clip_off, t1 + clip_off), grade=grade, look=cut_look)
    ]
    out = render.Output(height=None, crf=0, preset="ultrafast", look=out_look)
    name = _filename(source.name, clamped)
    results.release(db)
    return _render_frame_png(cuts, out), name


def timeline_still(db: Session, project: Project, at: float, *, lane: int | None = None) -> tuple[bytes, str]:
    """Export a full-resolution, full-pipeline PNG still of `project`'s timeline at `at` seconds."""
    doc = copy.deepcopy(timelines.get(db, project).doc)
    end_f = timeline_doc.end_of(doc)
    if end_f <= 0:
        raise ValueError("the timeline has no footage to export a still from")

    at_f = max(Fraction(0), min(mediatime.rational(f"{max(0.0, float(at)):.6f}"), end_f))
    if lane is not None:
        covering_lane = any(
            timeline_doc.shot_domain(s) == "video"
            and timeline_doc.shot_lane(s) == lane
            and not s.get("video_mute")
            and mediatime.rational(s["at"])
            <= at_f
            < mediatime.rational(s["at"]) + mediatime.rational(s["end"]) - mediatime.rational(s["start"])
            for s in doc["shots"]
        )
        if covering_lane:
            for s in doc["shots"]:
                if timeline_doc.shot_domain(s) == "video" and timeline_doc.shot_lane(s) != lane:
                    s["video_mute"] = True

    # Determine frame step from the first video shot on the timeline (default 1/30 s)
    step = Fraction(1, 30)
    for s in doc["shots"]:
        if timeline_doc.shot_domain(s) == "video":
            src = db.get(Source, int(s["source_id"]))
            if src is not None:
                step = _frame_step(media.Probe.from_json(src.path, src.probe))
                break

    lo = min(at_f, max(Fraction(0), end_f - step * 2))
    hi = min(end_f, lo + step * 2)
    prof = timeline_render.profile_of("full", ["stems"])
    p = timeline_render.plan(db, project, doc, prof, lo, hi)
    output = timeline_render.output_of(db, project, prof, p)

    cuts: list[render.Cut | render.Gap] = []
    for it in p.items:
        if isinstance(it, Fraction):
            cuts.append(render.Gap(it))
            continue
        src = db.get(Source, it.source_id)
        if src is None:
            raise KeyError(f"source {it.source_id} is gone")
        clip_off = mediatime.rational(f"{src.clip_start:.6f}") if src.clip_start else Fraction(0)
        span = mediatime.Span(mediatime.rational(it.start) + clip_off, mediatime.rational(it.end) + clip_off)
        cuts.append(render.Cut(src.path, span, grade=it.grade, look=it.look, effects=it.fx))

    offset_s = max(0.0, min(float(at_f - p.origin), float(p.length) - float(step)))
    name = _filename(project.name, float(at_f))
    results.release(db)
    return _render_frame_png(cuts, output, offset_s=offset_s), name


def reel_still(db: Session, reel: Reel, at: float, *, revision_id: int | None = None) -> tuple[bytes, str]:
    """Export a full-resolution, full-pipeline PNG still of `reel` at `at` seconds."""
    rev = db.get(Revision, revision_id) if revision_id is not None else reels.current(db, reel)
    if rev is None or rev.reel_id != reel.id:
        raise KeyError(f"reel {reel.id} has no such revision")
    if not rev.clips:
        raise ValueError("this reel has no clips to export a still from")

    snap = renders.snapshot(db, reel, rev)
    target = max(0.0, float(at))
    cursor = 0.0
    picked_idx = len(rev.clips) - 1
    local_off = 0.0
    for idx, c in enumerate(rev.clips):
        c_start = float(mediatime.rational(c["start"]))
        c_end = float(mediatime.rational(c["end"]))
        c_len = max(0.0, c_end - c_start)
        if target < cursor + c_len or idx == len(rev.clips) - 1:
            picked_idx = idx
            local_off = max(0.0, min(target - cursor, c_len))
            break
        cursor += c_len

    clip = rev.clips[picked_idx]
    src = db.get(Source, int(clip["source_id"]))
    if src is None:
        raise KeyError(f"source {clip['source_id']} is gone")
    probe = media.Probe.from_json(src.path, src.probe)
    if probe.video is None:
        raise ValueError(f"{src.name} has no video stream to export a still from")

    step = _frame_step(probe)
    c_start_f = mediatime.rational(clip["start"])
    c_end_f = mediatime.rational(clip["end"])
    t0 = min(c_start_f + mediatime.rational(f"{local_off:.6f}"), max(c_start_f, c_end_f - step * 2))
    t1 = min(c_end_f, t0 + step * 2)
    if t1 <= t0:
        t0 = max(Fraction(0), t1 - step * 2)

    pieces = snap.pieces[picked_idx]
    mine, _ = snap.cut_looks[picked_idx]
    grade = next((g for a, b, g in pieces if mediatime.rational(a) <= t0 < mediatime.rational(b)), pieces[0][2])
    clip_off = mediatime.rational(f"{src.clip_start:.6f}") if src.clip_start else Fraction(0)
    cuts: list[render.Cut | render.Gap] = [
        render.Cut(src.path, mediatime.Span(t0 + clip_off, t1 + clip_off), grade=grade, look=mine)
    ]
    name = _filename(reel.name, target)
    results.release(db)
    return _render_frame_png(cuts, snap.output), name
