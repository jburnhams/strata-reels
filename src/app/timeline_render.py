"""The project's timeline rendered to a file (overview §6d): the full render, or a quick preview of a window, by one pipeline.

- **One pipeline, two settings.** Both are the same function (`plan` reads the timeline into cuts, gaps and effects; `make` hands
  them to `strata_python.render`). A *profile* only says how: the full render is the output's own size and quality with every
  step; the preview is a small, fast encode (360 px, a fast preset, a high CRF, and the platform's hardware encoder where there is one: VideoToolbox on a Mac, NVENC on Windows, as strata-360 does; the full render stays on x264 so its bytes are the same everywhere) that leaves out the steps that cost most and show
  least while editing. The steps are named (`STEPS`): `colour` (each shot's neutralising fix), `look` (the project's LUT), `effects`
  (the timeline's filters) and `stems` (a shot's separated stems mixed in place of its own sound). A preview skips `colour` and
  `look` by default; a person can skip or keep any step on either profile, so "preview with effects" and "full without the look"
  are the same call with a different list.
- **A window.** `start`/`end` (timeline seconds) render only that stretch: shots are cut to it, filters are clipped and moved to
  it, so a short real render shows a filter at work without rendering the project. A filter that is only partly inside the window
  runs over the part that is, so it is a close look, not a bit-exact slice of the full render.
- **Two focus filters meeting at a cut are a transition.** `strata_python.render` blends a focus pull across a cut only when
  the two halves are effects of the cuts themselves, so a `focus` filter that ends where a piece does and one with side `in`
  that starts where the next piece does (no gap between) go on those two pieces (`_focus_pairs`); every other filter is on
  the whole edit, except a camera.
- **A camera is a slice on each shot it covers.** It works on a cut's own pixels, before the fit (`strata_python.effects.camera`), so
  it is an effect of the pieces, one to a cut: `_cameras` cuts the pieces at its edges and gives each inside piece its slice of the
  move (`camera.slice_params`), so the move goes on across a cut and the picture outside the item is the shot untouched. Two overlapping
  cameras are refused. Each half is then confined to its one piece: a breath longer than the piece is shortened, and a colour fix
  that splits a shot shortens it to the last (or first) part.
- **The file's time is the timeline's.** A gap between shots is black and silence (`render.Gap`), so a filter placed at 12 s on the
  timeline is at 12 s in the file. The render begins at its first shot (the render needs picture to take its size from): a timeline
  that starts with a gap, or a window that does, is shifted by that much, and the manifest says by how much (`origin`).
- **Never changes the tape or the document.** A render is a row (`models.TimelineRender`) with the revision it is of, a key (the
  hash of everything the file depends on: each cut's tape SHA-256, stems, fixes, look, effects, recipe, output) and its file under
  the app's home, `timeline-renders/<key>/timeline.mp4`, with `manifest.json` beside it. The same key is rendered once.
- It runs on the job queue (kind `timeline-render`, one job, deduped, holding `disk`), so a long render holds no request."""

import dataclasses
import datetime
import hashlib
import itertools
import json
import math
import os
import re
import subprocess
from collections.abc import Callable, Sequence
from fractions import Fraction
from typing import Any

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from strata_python import effects, files, media, mediatime, render
from strata_python.contracts import ApiModel
from strata_python.effects import camera
from strata_python.grade import Grade, Look
from strata_python.tasks import report_progress
from strata_python.tasks.queue import Job, Queue

from app import (
    colour,
    derived,
    greenscreen,
    looks,
    projects,
    renders,
    results,
    settings,
    timeline_doc,
    timelines,
    visionmixer,
)
from app import sources as sources_mod
from app.models import Project, Source, TimelineRender, TimelineRevision

KIND = "timeline-render"
STEPS: tuple[str, ...] = ("colour", "look", "effects", "stems")
State = renders.State


@dataclasses.dataclass(frozen=True)
class Profile:
    """How a timeline is rendered: the output's size and speed, and which steps run."""

    name: str
    height: int | None
    crf: int
    preset: str
    skip: tuple[str, ...]
    encoder: str = "software"  # "auto": the platform's hardware H.264 encoder where there is one (strata_python.hwenc)
    bitrate: str = "6M"  # what a hardware encoder is asked for; x264 uses the CRF


FULL = Profile("full", renders.OUTPUT.height, renders.OUTPUT.crf, renders.OUTPUT.preset, ())
# 360 px and a fast preset: a window of a minute in well under it on an ordinary machine. The colour fix and the look are what a
# person judges in the full render, not while placing shots; the filters stay, since previewing them is a reason to preview.
PREVIEW = Profile("preview", 360, 30, "veryfast", ("colour", "look"), encoder="auto", bitrate="2M")
PROFILES = {"full": FULL, "preview": PREVIEW}


def profile_of(name: str, skip: Sequence[str] | None = None) -> Profile:
    """The named profile, with `skip` in place of its own list of left-out steps when one is given. ValueError for an unknown
    profile or step."""
    base = PROFILES.get(name)
    if base is None:
        raise ValueError(f"there is no render profile {name!r}; the profiles are {', '.join(PROFILES)}")
    if skip is None:
        return base
    unknown = sorted(set(skip) - set(STEPS))
    if unknown:
        raise ValueError(f"there is no render step {unknown[0]!r}; the steps are {', '.join(STEPS)}")
    return dataclasses.replace(base, skip=tuple(s for s in STEPS if s in skip))


@dataclasses.dataclass(frozen=True)
class Piece:
    """One cut of a tape: a stretch of one source with the fix to apply and the stems to mix (none: its own sound)."""

    shot: str
    source_id: int
    start: Fraction
    end: Fraction
    gain_db: float
    grade: Grade | None
    stems: tuple[tuple[str, str, float, bool], ...] = ()  # (name, path, gain_db, mute) as resolved; part of the key
    stem_key: str = (
        ""  # the stems' combined cache key: new files under the same names (a corrected speaker) change the render
    )
    look: Look | None = None  # this source's own look in the project (`projects.set_source_look`), after the fix
    look_id: str | None = None  # its id (the key and the manifest name a look by id and hash, never by path)
    fx: tuple[effects.Applied, ...] = ()  # its half of a focus transition, in its own time (not `effects`: the module)


@dataclasses.dataclass(frozen=True)
class MixTrack:
    """One enabled audio source (main track or stem) mixed into a multi-track timeline render."""

    shot: str
    source_id: int
    path: str
    label: str
    src_start: Fraction
    src_end: Fraction
    timeline_at: Fraction
    gain_db: float
    stem_key: str
    speed: float = 1.0


@dataclasses.dataclass(frozen=True)
class Plan:
    """What the render is made of, in order: pieces and gaps (a gap is its length in seconds), the effects on the whole edit in
    the edit's own time, and where the edit starts on the timeline."""

    items: tuple[Piece | Fraction, ...]
    effects: tuple[effects.Applied, ...]
    origin: Fraction
    length: Fraction
    custom_audio: bool = False
    mix_audio: tuple[MixTrack, ...] = ()
    vision_mix: visionmixer.VisionMixPlanOut | None = None
    greenscreen_plan: greenscreen.GreenScreenPlanOut | None = None


def _visible_video_slices(
    doc: dict[str, Any], lo: Fraction, hi: Fraction
) -> list[tuple[dict[str, Any], Fraction, Fraction]]:
    """Select the top-most (lowest lane) enabled video shot covering each moment in `[lo, hi)`, merging adjacent slices."""
    placed: list[tuple[dict[str, Any], Fraction, Fraction]] = []
    pts: set[Fraction] = set()
    for s in doc["shots"]:
        if timeline_doc.shot_domain(s) != "video" or s.get("video_mute"):
            continue
        a = mediatime.rational(s["at"])
        b = a + mediatime.rational(s["end"]) - mediatime.rational(s["start"])
        if b <= lo or a >= hi:
            continue
        ca, cb = max(a, lo), min(b, hi)
        placed.append((s, ca, cb))
        pts.add(ca)
        pts.add(cb)
    out: list[tuple[dict[str, Any], Fraction, Fraction]] = []
    for t0, t1 in itertools.pairwise(sorted(pts)):
        covering = [s for s, a, b in placed if a <= t0 and b >= t1]
        if not covering:
            continue
        winner = min(covering, key=lambda s: (timeline_doc.shot_lane(s), s["id"]))
        if out and out[-1][0]["id"] == winner["id"] and out[-1][2] == t0:
            out[-1] = (winner, out[-1][1], t1)
        else:
            out.append((winner, t0, t1))
    return out


def _needs_custom_audio(doc: dict[str, Any]) -> bool:
    """Whether the timeline uses multi-track audio, audio-only tracks, explicit per-shot `mute`, or backing-track subtraction."""
    sub: dict[str, Any] | None = doc.get("subtract_audio")
    if sub is not None and float(sub.get("amount") or 0.0) > 0.0:
        return True
    return any(
        timeline_doc.shot_domain(s) == "audio" or timeline_doc.shot_lane(s) > 0 or "mute" in s for s in doc["shots"]
    )


def _plan_mix_audio(
    db: Session,
    doc: dict[str, Any],
    prof: Profile,
    origin: Fraction,
    total: Fraction,
) -> tuple[MixTrack, ...]:
    """Collect every enabled main audio track and stem across all shots overlapping `[origin, origin + total)`."""
    from app import loudness as loudness_mod
    from app import stems as stems_mod
    from app import subtract as subtract_mod

    sub_cfg: dict[str, Any] | None = doc.get("subtract_audio")
    sub_ref = str(sub_cfg["reference_shot_id"]) if sub_cfg is not None and sub_cfg.get("reference_shot_id") else None
    sub_amt = float(sub_cfg.get("amount") or 0.0) if sub_cfg is not None else 0.0

    hi = origin + total
    tracks: list[MixTrack] = []
    for s in sorted(doc["shots"], key=lambda x: (mediatime.rational(x["at"]), x["id"])):
        a = mediatime.rational(s["at"])
        b = a + mediatime.rational(s["end"]) - mediatime.rational(s["start"])
        if b <= origin or a >= hi:
            continue
        ca, cb = max(a, origin), min(b, hi)
        src_start = mediatime.rational(s["start"]) + (ca - a)
        src_end = src_start + (cb - ca)
        source = db.get(Source, int(s["source_id"]))
        if source is None:
            raise KeyError(f"source {s['source_id']} is gone")
        clip_off, _ = sources_mod.clip_exact_bounds(source)
        tl_at = ca - origin
        s_speed = float(s.get("speed") or 1.0)
        has_audio = media.Probe.from_json(source.path, source.probe).audio is not None

        def _add_split(
            clean_path: str,
            bleed_path: str,
            split_key: str,
            *,
            shot_id: str,
            source_id: int,
            split_start: Fraction,
            split_end: Fraction,
            at_tl: Fraction,
            label: str,
            gain_db: float,
            prefix: str,
        ) -> None:
            tracks.append(
                MixTrack(
                    shot=shot_id,
                    source_id=source_id,
                    path=clean_path,
                    label=label,
                    src_start=split_start,
                    src_end=split_end,
                    timeline_at=at_tl,
                    gain_db=gain_db,
                    stem_key=f"{prefix}clean:{split_key}",
                )
            )
            if sub_amt < 1.0:
                bleed_db = gain_db + 20.0 * math.log10(max(1e-6, 1.0 - sub_amt))
                tracks.append(
                    MixTrack(
                        shot=shot_id,
                        source_id=source_id,
                        path=bleed_path,
                        label=f"{label}:bleed",
                        src_start=split_start,
                        src_end=split_end,
                        timeline_at=at_tl,
                        gain_db=bleed_db,
                        stem_key=f"{prefix}bleed:{split_key}:{round(sub_amt, 3)}",
                    )
                )

        if timeline_doc.main_audio_enabled(s) and has_audio:
            sub_res = (
                subtract_mod.ensure_split(db, doc, s["id"], sub_ref)
                if sub_ref is not None and sub_amt > 0.0 and s["id"] != sub_ref
                else None
            )
            main_norm_db = (
                loudness_mod.track_norm_db(
                    s,
                    source,
                    clean_path=sub_res[0] if sub_res is not None else None,
                    sub_amount=sub_amt if sub_res is not None else 0.0,
                )
                if timeline_doc.shot_normalize(s)
                else 0.0
            )
            main_gain_db = float(s.get("gain_db", 0.0)) + main_norm_db
            if sub_res is not None:
                _add_split(
                    sub_res[0],
                    sub_res[1],
                    sub_res[2],
                    shot_id=s["id"],
                    source_id=source.id,
                    split_start=ca - a,
                    split_end=cb - a,
                    at_tl=tl_at,
                    label="main",
                    gain_db=main_gain_db,
                    prefix="sub:",
                )
            else:
                tracks.append(
                    MixTrack(
                        shot=s["id"],
                        source_id=source.id,
                        path=source.path,
                        label="main",
                        src_start=src_start + clip_off,
                        src_end=src_end + clip_off,
                        timeline_at=tl_at,
                        gain_db=main_gain_db,
                        stem_key="",
                        speed=s_speed,
                    )
                )
        enabled_stems = [st for st in (s.get("stems") or ()) if not st.get("mute")]
        if enabled_stems and "stems" not in prof.skip:
            enabled_by_name = {str(st["stem"]): st for st in enabled_stems}
            mix = {st["stem"]: {"gain_db": st.get("gain_db", 0.0), "mute": False} for st in enabled_stems}
            stem_key, found = stems_mod.resolve_clip_stems(db, source, mix)
            for st in found:
                st_name = str(st["name"])
                if st_name in enabled_by_name and not st["mute"]:
                    st_cfg = enabled_by_name[st_name]
                    st_split = (
                        subtract_mod.ensure_split(db, doc, s["id"], sub_ref, stem=st_name)
                        if sub_ref is not None and sub_amt > 0.0 and s["id"] != sub_ref
                        else None
                    )
                    st_norm_db = (
                        loudness_mod.track_norm_db(
                            s,
                            source,
                            stem_path=str(st["path"]),
                            clean_path=st_split[0] if st_split is not None else None,
                            sub_amount=sub_amt if st_split is not None else 0.0,
                        )
                        if timeline_doc.stem_normalize(st_cfg)
                        else 0.0
                    )
                    st_gain_db = float(st["gain_db"]) + st_norm_db
                    if st_split is not None:
                        _add_split(
                            st_split[0],
                            st_split[1],
                            st_split[2],
                            shot_id=s["id"],
                            source_id=source.id,
                            split_start=ca - a,
                            split_end=cb - a,
                            at_tl=tl_at,
                            label=st_name,
                            gain_db=st_gain_db,
                            prefix=f"sub:{stem_key}:",
                        )
                    else:
                        tracks.append(
                            MixTrack(
                                shot=s["id"],
                                source_id=source.id,
                                path=str(st["path"]),
                                label=st_name,
                                src_start=src_start,
                                src_end=src_end,
                                timeline_at=tl_at,
                                gain_db=st_gain_db,
                                stem_key=stem_key,
                                speed=s_speed,
                            )
                        )
    return tuple(tracks)


def _window(doc: dict[str, Any], start: Fraction | None, end: Fraction | None) -> tuple[Fraction, Fraction]:
    lo = max(start or Fraction(0), Fraction(0))
    hi = timeline_doc.end_of(doc) if end is None else min(end, timeline_doc.end_of(doc))
    if hi <= lo:
        raise ValueError("there is nothing on the timeline in that stretch to render")
    return lo, hi


def plan(
    db: Session,
    project: Project,
    doc: dict[str, Any],
    prof: Profile,
    start: Fraction | None = None,
    end: Fraction | None = None,
) -> Plan:
    """Read `doc` (a timeline document) into the render's items for the window `[start, end)` of the timeline. The colour fix
    applies when the project has it on and the profile does not skip it. ValueError when the window holds nothing, or a shot's
    tape has no stems yet where its stems are asked for."""
    from app import stems as stems_mod

    lo, hi = _window(doc, start, end)
    custom_audio = _needs_custom_audio(doc)
    fix = project.neutralise and "colour" not in prof.skip
    own = {} if "look" in prof.skip else projects.source_looks(db, project)
    items: list[Piece | Fraction] = []
    cursor = lo
    origin: Fraction | None = None
    for shot, cut_a, cut_b in _visible_video_slices(doc, lo, hi):
        a = mediatime.rational(shot["at"])
        src_start = mediatime.rational(shot["start"]) + (cut_a - a)
        src_end = src_start + (cut_b - cut_a)
        if origin is None:
            origin, cursor = cut_a, cut_a  # the render begins with picture
        elif cut_a > cursor:
            items.append(cut_a - cursor)
        source = db.get(Source, int(shot["source_id"]))
        if source is None:
            raise KeyError(f"source {shot['source_id']} is gone")
        mix = {
            s["stem"]: {"gain_db": s.get("gain_db", 0.0), "mute": bool(s.get("mute"))} for s in shot.get("stems") or ()
        }
        resolved: tuple[tuple[str, str, float, bool], ...] = ()
        stem_key = ""
        if mix and not custom_audio and "stems" not in prof.skip:
            from app import loudness as loudness_mod

            st_by_name = {str(st["stem"]): st for st in (shot.get("stems") or ())}
            stem_key, found = stems_mod.resolve_clip_stems(db, source, mix)
            resolved = tuple(
                (
                    s["name"],
                    s["path"],
                    float(s["gain_db"])
                    + (
                        loudness_mod.track_norm_db(shot, source, stem_path=str(s["path"]))
                        if timeline_doc.stem_normalize(st_by_name.get(str(s["name"]), {}))
                        else 0.0
                    ),
                    bool(s["mute"]),
                )
                for s in found
            )
        piece_gain_db = float(shot.get("gain_db", 0.0))
        if not custom_audio and not resolved and timeline_doc.shot_normalize(shot):
            from app import loudness as loudness_mod

            piece_gain_db += loudness_mod.track_norm_db(shot, source)
        mine_id = own[source.id][0] if source.id in own else None
        mine = None if mine_id is None else looks.resolve(*own[source.id])
        for p in colour.spans(db, source, src_start, src_end, fix=fix):
            items.append(
                Piece(
                    shot["id"],
                    source.id,
                    p.start,
                    p.end,
                    piece_gain_db,
                    p.grade,
                    resolved,
                    stem_key,
                    mine,
                    mine_id,
                )
            )
        cursor = cut_b
    if origin is None:
        if any(timeline_doc.shot_domain(s) != "video" or s.get("video_mute") for s in doc["shots"]):
            raise ValueError("there are no enabled video shots in that stretch to render")
        raise ValueError("there is nothing on the timeline in that stretch to render")
    total = cursor - origin
    # Focus halves first, on whole shots (a half is laid out against its cut); a camera then divides a shot, carrying them.
    paired, rest = _focus_pairs(items, _effects(doc, prof, origin, total))
    placed, rest = _cameras(paired, rest)
    target_aspect = projects.parse_aspect(project.aspect_ratio)
    vm_plan: visionmixer.VisionMixPlanOut | None = None
    if "effects" not in prof.skip:
        vm_f = visionmixer.active_visionmixer_filter(doc)
        if vm_f is not None:
            cand = visionmixer.plan_vision_mix(db, doc, vm_f, lo=origin, hi=origin + total, target_aspect=target_aspect)
            if cand.segments:
                vm_plan = cand
                custom_audio = True
        if vm_plan is None and target_aspect is not None:
            ps = visionmixer.plan_pan_and_scan(db, doc, target_aspect, lo=origin, hi=origin + total)
            if ps.segments:
                vm_plan = ps
                custom_audio = True
    gs_plan: greenscreen.GreenScreenPlanOut | None = None
    if (
        "effects" not in prof.skip
        and vm_plan is None
        and greenscreen.has_active_greenscreen(doc, origin, origin + total)
    ):
        cand_gs = greenscreen.plan_greenscreen(db, doc, lo=origin, hi=origin + total)
        if cand_gs.segments:
            gs_plan = cand_gs
            custom_audio = True
    mix_audio = _plan_mix_audio(db, doc, prof, origin, total) if custom_audio else ()
    return Plan(
        placed,
        rest,
        origin,
        total,
        custom_audio=custom_audio,
        mix_audio=mix_audio,
        vision_mix=vm_plan,
        greenscreen_plan=gs_plan,
    )


def _effects(doc: dict[str, Any], prof: Profile, origin: Fraction, total: Fraction) -> tuple[effects.Applied, ...]:
    """The timeline's filters in the edit's time: moved by `origin`, clipped to the render, those outside it left out."""
    if "effects" in prof.skip:
        return ()
    out: list[effects.Applied] = []
    for f in sorted(
        doc.get("filters") or (), key=lambda f: (int(f.get("lane") or 0), mediatime.rational(f["at"]), f["id"])
    ):
        if f.get("kind") in (visionmixer.NAME, greenscreen.NAME):
            continue
        a = mediatime.rational(f["at"]) - origin
        b = a + mediatime.rational(f["length"])
        a0 = a
        a, b = max(a, Fraction(0)), min(b, total)
        if b <= a:
            continue
        params = f.get("params") or {}
        if f["kind"] == camera.NAME and (a > a0 or b < a0 + mediatime.rational(f["length"])):
            # a window of the render takes only part of the move: it is that part of it, not a shorter move
            params = camera.slice_params(params, mediatime.rational(f["length"]), a - a0, b - a0)
        out.append(effects.Applied(f["kind"], params, int(f.get("seed") or 0), a, b))
    return tuple(out)


def _cameras(
    items: Sequence[Piece | Fraction], filters: tuple[effects.Applied, ...]
) -> tuple[tuple[Piece | Fraction, ...], tuple[effects.Applied, ...]]:
    """Put each camera filter on the pieces it covers, the piece cut where the filter begins and ends. A camera works on a cut's
    own pixels before the picture is fitted to the output, so it cannot be an effect of the whole edit; a cut takes one, so an item
    over several shots is one slice of itself on each (`camera.slice_params`: the move goes on across the cut) and a piece it only
    part covers is split at its edge, so the picture outside it is untouched. Returns the items and the other filters. ValueError
    when two cameras overlap, since each shot's picture can have only one window."""
    cams = sorted((f for f in filters if f.effect == camera.NAME), key=lambda f: f.start)
    rest = tuple(f for f in filters if f.effect != camera.NAME)
    for first, second in itertools.pairwise(cams):
        if first.end is not None and second.start < first.end:
            raise ValueError("two camera filters overlap on the timeline; a picture can have only one window at a time")
    out = list(items)
    for cam in cams:
        cam_end = cam.end if cam.end is not None else cam.start  # a filter on the timeline always has a length
        whole = cam_end - cam.start
        placed: list[Piece | Fraction] = []
        cursor = Fraction(0)
        for it in out:
            if isinstance(it, Fraction):
                placed.append(it)
                cursor += it
                continue
            a, b = cursor, cursor + it.end - it.start
            cursor = b
            lo, hi = max(a, cam.start), min(b, cam_end)
            if hi <= lo:
                placed.append(it)
                continue

            def at(t: Fraction, it: Piece = it, a: Fraction = a) -> Fraction:
                return it.start + (t - a)  # a time of the edit as a time of the tape

            # A focus half is one breath over its own stretch of the shot and cannot be cut in two, so it goes to
            # whichever piece holds it; a camera edge strictly inside one is refused rather than shortening the breath.
            span = b - a
            for fx in it.fx:
                f0, f1 = fx.start, span if fx.end is None else fx.end
                if any(f0 < x - a < f1 for x in (lo, hi)):
                    raise ValueError(
                        f"a camera starts or ends in the middle of a focus transition on shot {it.shot}; "
                        "start or end the camera at the focus edge or at the cut"
                    )

            def carried(
                t0: Fraction, t1: Fraction, it: Piece = it, a: Fraction = a, span: Fraction = span
            ) -> tuple[effects.Applied, ...]:
                # the focus halves lying in [t0, t1) of the edit, shifted into that piece's own time
                kept: list[effects.Applied] = []
                for fx in it.fx:
                    f0, f1 = a + fx.start, a + (span if fx.end is None else fx.end)
                    if f0 >= t0 and f1 <= t1:
                        kept.append(dataclasses.replace(fx, start=f0 - t0, end=None if fx.end is None else f1 - t0))
                return tuple(kept)

            if lo > a:
                placed.append(dataclasses.replace(it, end=at(lo), fx=carried(a, lo)))  # before the camera
            inside = dataclasses.replace(it, start=at(lo), end=at(hi))
            params = camera.slice_params(cam.params, whole, lo - cam.start, hi - cam.start)
            placed.append(
                dataclasses.replace(
                    inside, fx=(*carried(lo, hi), effects.Applied(camera.NAME, params, cam.seed, Fraction(0)))
                )
            )
            if hi < b:
                placed.append(dataclasses.replace(it, start=at(hi), fx=carried(hi, b)))
        out = placed
    return tuple(out), rest


#: How near a filter's edge must be to a cut to be at it: half a frame at 25 fps.
_AT_A_CUT = Fraction(1, 50)


def _focus_pairs(
    items: Sequence[Piece | Fraction], filters: tuple[effects.Applied, ...]
) -> tuple[tuple[Piece | Fraction, ...], tuple[effects.Applied, ...]]:
    """Move each pair of focus filters that meet at a cut onto the two pieces either side of it, where the renderer
    blends them: the one leaving runs to the end of the piece before (`end` None), the one arriving from the start of
    the piece after. Returns the items and the filters left for the whole edit. A half with no partner stays where it is."""
    out = list(items)
    left = list(filters)
    cursor = Fraction(0)
    for i in range(len(out) - 1):
        before, after = out[i], out[i + 1]  # read now: the piece may carry the half that arrived at the last cut
        if isinstance(before, Fraction):
            cursor += before
            continue
        start, cut = cursor, cursor + before.end - before.start
        cursor = cut
        if isinstance(after, Fraction):
            continue
        # each half must really be on its own piece: the leaving one starts before the cut, the arriving one ends after it
        leaving = _focus(
            left,
            "out",
            lambda f, c=cut: f.end is not None and abs(f.end - c) <= _AT_A_CUT and f.start < c - _AT_A_CUT,
        )
        arriving = _focus(
            left, "in", lambda f, c=cut: abs(f.start - c) <= _AT_A_CUT and f.end is not None and f.end > c + _AT_A_CUT
        )
        if leaving is None or arriving is None:
            continue
        length = after.end - after.start
        head = length if arriving.end is None else arriving.end - cut
        tail = dataclasses.replace(leaving, start=max(Fraction(0), leaving.start - start), end=None)
        out[i] = dataclasses.replace(before, fx=(*before.fx, tail))
        out[i + 1] = dataclasses.replace(
            after,
            fx=(
                *after.fx,
                dataclasses.replace(arriving, start=Fraction(0), end=None if head >= length - _AT_A_CUT else head),
            ),
        )
        left.remove(leaving)
        left.remove(arriving)
    return tuple(out), tuple(left)


def _focus(
    filters: Sequence[effects.Applied], side: str, there: Callable[[effects.Applied], bool]
) -> effects.Applied | None:
    return next(
        (f for f in filters if f.effect == "focus" and f.params["side"] == side and f.params["blend"] and there(f)),
        None,
    )


def output_of(db: Session, project: Project, prof: Profile, p: Plan) -> render.Output:
    """The output for `p`: the profile's size and quality, the project's look unless left out, the plan's effects."""
    look = None if "look" in prof.skip else looks.resolve(project.look, project.look_strength)
    return render.Output(
        height=prof.height,
        crf=prof.crf,
        preset=prof.preset,
        look=look,
        effects=tuple(p.effects),
        encoder=prof.encoder,
        bitrate=prof.bitrate,
    )


def key_of(db: Session, project: Project, prof: Profile, p: Plan, output: render.Output) -> str:
    """hash(every cut and gap with its tape's SHA-256, stems, fixes, the look, the effects, the recipe, the output)."""
    shas: dict[str, str] = {}
    body: list[Any] = []
    for it in p.items:
        if isinstance(it, Fraction):
            body.append(["gap", mediatime.text(it)])
            continue
        source = db.get(Source, it.source_id)
        if source is None or source.sha256 is None:
            raise ValueError(f"a shot's tape (source {it.source_id}) is not hashed yet: render it after the hash step")
        shas[str(source.id)] = source.sha256
        entry: list[Any] = [
            it.source_id,
            mediatime.text(it.start),
            mediatime.text(it.end),
            it.gain_db,
            None if it.grade is None else it.grade.to_json(),
            [[n, g, m] for n, _, g, m in it.stems],
            it.stem_key,
        ]
        if it.look is not None and it.look.strength > 0.0:  # only where there is one: a key without it is unchanged
            entry.append({"look": [it.look_id, files.sha256_hex(it.look.path), round(it.look.strength, 6)]})
        if it.fx:  # only where there are some: a key without them is unchanged
            entry.append([e.to_json() for e in it.fx])
        body.append(entry)
    out = dataclasses.replace(output, look=None).to_json()
    look = renders._look_key(output, project)  # pyright: ignore[reportPrivateUsage]
    data: dict[str, Any] = {"items": body, "sources": shas, "recipe": render.RECIPE, "output": out, "look": look}
    if p.custom_audio:
        for tr in p.mix_audio:
            source = db.get(Source, tr.source_id)
            if source is None or source.sha256 is None:
                raise ValueError(f"audio source {tr.source_id} is not hashed yet: render it after the hash step")
            shas[str(source.id)] = source.sha256
        data["mix_audio"] = [
            [
                tr.source_id,
                tr.label,
                mediatime.text(tr.src_start),
                mediatime.text(tr.src_end),
                mediatime.text(tr.timeline_at),
                tr.gain_db,
                tr.stem_key,
                tr.speed,
            ]
            for tr in p.mix_audio
        ]
    if p.vision_mix is not None:
        data["vision_mix"] = p.vision_mix.model_dump(mode="json")
        own_vm = {} if "look" in prof.skip else projects.source_looks(db, project)
        if own_vm:
            vm_looks_key: dict[str, list[Any]] = {}
            for sid, (lid, strength) in sorted(own_vm.items()):
                resolved = looks.resolve(lid, strength)
                if resolved is not None and resolved.strength > 0.0:
                    vm_looks_key[str(sid)] = [lid, files.sha256_hex(resolved.path), round(resolved.strength, 6)]
            if vm_looks_key:
                data["vision_mix_looks"] = vm_looks_key
    if p.greenscreen_plan is not None:
        gs_ids = _greenscreen_source_ids(p.greenscreen_plan)
        for sid in gs_ids:
            source = db.get(Source, sid)
            if source is None or source.sha256 is None:
                raise ValueError(
                    f"a green screen source (source {sid}) is not hashed yet: render it after the hash step"
                )
            shas[str(source.id)] = source.sha256
        data["greenscreen_version"] = greenscreen.VERSION
        data["greenscreen_plan"] = p.greenscreen_plan.model_dump(mode="json")
    if project.aspect_ratio is not None:
        data["aspect_ratio"] = project.aspect_ratio
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


# --- rows ------------------------------------------------------------------------------------------------------------------------


class TimelineRenderOut(ApiModel):
    """A render of the timeline: its job's state while it is made, then its file. `url` plays or downloads it once `done`."""

    id: int
    project_id: int
    revision_id: int
    profile: str
    skip: list[str] = Field(description="the steps this render leaves out")
    start: str | None = Field(
        description="exact seconds on the timeline where the window begins; None for the beginning"
    )
    end: str | None
    job_id: int | None
    state: State
    error: str | None = Field(description="why the job failed, in its words")
    created: datetime.datetime
    finished: datetime.datetime | None
    url: str | None = Field(description="the file, relative to the app's base; None until it is made")
    sha256: str | None
    bytes: int | None
    duration_seconds: float | None
    origin_seconds: float | None = Field(description="where on the timeline the file begins (its first shot)")
    manifest: dict[str, Any] | None


def folder(key: str) -> str:
    return os.path.join("timeline-renders", key)


def path_of(r: TimelineRender) -> str:
    """The rendered file's absolute path. KeyError before it is made."""
    if r.file is None:
        raise KeyError(f"render {r.id} has no file yet")
    return os.path.join(settings.SETTINGS.home(), r.file)


def _rational(text: str | None) -> Fraction | None:
    return None if text is None else mediatime.rational(text)


def request(
    db: Session,
    q: Queue,
    project: Project,
    *,
    profile: str,
    skip: Sequence[str] | None = None,
    start: str | None = None,
    end: str | None = None,
) -> TimelineRender:
    """The render of the timeline's newest revision in `profile`: the one already made (its file still there) or being made, else
    a new row and its queued job. ValueError for an empty window, an unknown profile or step, or a tape not hashed yet."""
    rev = timelines.head(db, project)
    if rev is None or not rev.doc["shots"]:
        raise ValueError("the timeline is empty: there is nothing to render")
    prof = profile_of(profile, skip)
    lo, hi = _rational(start), _rational(end)
    p = plan(db, project, rev.doc, prof, lo, hi)
    key = key_of(db, project, prof, p, output_of(db, project, prof, p))
    for r in db.scalars(
        select(TimelineRender)
        .where(TimelineRender.project_id == project.id, TimelineRender.key == key)
        .order_by(TimelineRender.id.desc())
    ):
        if r.file is not None and os.path.isfile(path_of(r)):
            return r
        if r.file is None and r.job_id is not None:
            job = q.get(r.job_id)
            if job is not None and job.state in ("queued", "running"):
                return r
    row = TimelineRender(
        project_id=project.id,
        revision_id=rev.id,
        profile=prof.name,
        skip=list(prof.skip),
        start=None if lo is None else mediatime.text(lo),
        end=None if hi is None else mediatime.text(hi),
        key=key,
    )
    # The row first, then its job: the queue writes on its own connection, which must not wait on this session's.
    db.add(row)
    db.commit()
    row.job_id = q.enqueue(
        KIND, {"render": row.id}, domain=f"timeline-render:{row.id}", resources=["disk"], dedupe=True
    )
    db.commit()
    return row


def of_project(db: Session, project: Project) -> list[TimelineRender]:
    return list(
        db.scalars(
            select(TimelineRender).where(TimelineRender.project_id == project.id).order_by(TimelineRender.id.desc())
        )
    )


def get(db: Session, project: Project, render_id: int) -> TimelineRender:
    r = db.get(TimelineRender, render_id)
    if r is None or r.project_id != project.id:
        raise KeyError(f"project {project.id} has no timeline render {render_id}")
    return r


def file_of(db: Session, project: Project, render_id: int) -> str:
    """The rendered file's path; KeyError before it is made or once it is gone."""
    path = path_of(get(db, project, render_id))
    if not os.path.isfile(path):
        raise KeyError(f"timeline render {render_id}'s file is gone: render the timeline again")
    return path


def _error(r: TimelineRender, job: Any, state: str) -> str | None:
    if state != "failed":
        return None
    if r.file is not None:
        return "The rendered file is gone: render the timeline again."
    return (job.error if job is not None else None) or "The render stopped."


def out(db: Session, q: Queue, r: TimelineRender) -> TimelineRenderOut:
    job = None if r.job_id is None else q.get(r.job_id)
    state: State
    if r.file is not None and os.path.isfile(path_of(r)):
        state = "done"
    elif r.file is not None:
        state = "failed"  # the file was deleted after it was made
    elif job is None:
        state = "failed"
    else:
        state = job.state if job.state in ("queued", "running", "cancelled") else "failed"  # type: ignore[assignment]
    m = r.manifest
    return TimelineRenderOut(
        id=r.id,
        project_id=r.project_id,
        revision_id=r.revision_id,
        profile=r.profile,
        skip=list(r.skip),
        start=r.start,
        end=r.end,
        job_id=r.job_id,
        state=state,
        error=_error(r, job, state),
        created=renders._utc(r.created),  # pyright: ignore[reportPrivateUsage]
        finished=None if r.finished is None else renders._utc(r.finished),  # pyright: ignore[reportPrivateUsage]
        url=None if state != "done" else f"api/projects/{r.project_id}/timeline/renders/{r.id}/file",
        sha256=r.sha256,
        bytes=r.bytes,
        duration_seconds=None if m is None else float(mediatime.rational(m["file"]["duration"])),
        origin_seconds=None if m is None else float(mediatime.rational(m["app"]["origin"])),
        manifest=m,
    )


# --- the job ---------------------------------------------------------------------------------------------------------------------


def hide_looks(arg: str, project_look: str | None) -> str:
    """A command argument with every look's file named, not placed: the whole edit's look (the segment fed by the joined picture,
    `[vj`) as `project_look`, each cut's own (any other segment of the filter graph) as `look:cut`. They are told apart by where
    they sit in the graph, since the two can be the same file."""
    out: list[str] = []
    for seg in arg.split(";"):
        if seg.startswith("[vj") and project_look is not None:
            seg = re.sub(r"file='[^']*'", f"file='{project_look}'", seg)
        elif not seg.startswith("[vj"):
            seg = hide_cut_looks(seg)
        out.append(seg)
    return ";".join(out)


def hide_cut_looks(arg: str) -> str:
    """A command argument with the file of a cut's look (a table on this machine) named `look:cut`; the project's look, already
    shown by its id, is left."""
    return re.sub(r"lut3d=file='(?!look:)[^']*'", "lut3d=file='look:cut'", arg)


def _mix_audio_onto(
    target: str,
    tracks: Sequence[MixTrack],
    total_s: float,
    *,
    vision_segments: Sequence[visionmixer.VisionSegmentOut] = (),
    origin_s: float = 0.0,
) -> None:
    """Replace `target`'s audio stream with the ffmpeg mix of every enabled `MixTrack` (or silence when none)."""
    tmp = f"{target}.mix.mp4"
    cmd: list[str] = [media.tool("ffmpeg"), "-nostdin", "-v", "error", "-y", "-i", target]
    try:
        if not tracks:
            cmd += [
                "-f",
                "lavfi",
                "-t",
                f"{max(0.01, total_s):.6f}",
                "-i",
                "anullsrc=r=48000:cl=stereo",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
                tmp,
            ]
            subprocess.run(cmd, check=True)  # noqa: S603 - fixed ffmpeg argv
            os.replace(tmp, target)
            return

        filters: list[str] = []
        labels: list[str] = []
        vision_shots: set[str] = {t.shot_id for seg in vision_segments for t in seg.tiles} if vision_segments else set()
        use_screen_mix = len(vision_shots) > 1
        # Detect backing music/singing span from non-vision audio tracks so off-screen chatter outside the song is muted
        music_tracks = [tr for tr in tracks if tr.shot not in vision_shots] if use_screen_mix else []
        music_span: tuple[float, float] | None = None
        if music_tracks:
            m_lo = min(origin_s + float(tr.timeline_at) for tr in music_tracks)
            m_hi = max(
                origin_s + float(tr.timeline_at) + float(tr.src_end - tr.src_start) / max(1e-5, float(tr.speed))
                for tr in music_tracks
            )
            if m_hi > m_lo + 0.5:
                music_span = (m_lo, m_hi)
        for idx, tr in enumerate(tracks, start=1):
            st = float(tr.src_start)
            dur = max(0.01, float(tr.src_end - tr.src_start))
            delay_ms = max(0, round(float(tr.timeline_at) * 1000))
            cmd += ["-ss", f"{st:.6f}", "-t", f"{dur:.6f}", "-i", tr.path]
            if vision_segments and tr.shot in vision_shots:
                # 1. Clip-wide base gain + rolling perceived-loudness levelling so every part of each camera track
                #    sits at a consistent base level (~-17 LUFS).
                # 2. Screen-size prominence: during singing (`music_span`), duck off-screen cameras to a soft ensemble
                #    bed (-7.5 dB); outside singing (intro/outro banter), mute off-screen cameras (-45 dB) so only
                #    on-screen banter is heard, with smooth 60ms click-free edge ramps.
                vol_expr = visionmixer.audio_boost_expr(
                    tr.shot,
                    0.0 if use_screen_mix else tr.gain_db,
                    vision_segments,
                    origin_s,
                    track_timeline_at_s=float(tr.timeline_at),
                    speed=float(tr.speed),
                    offscreen_duck_db=-7.5 if use_screen_mix else 0.0,
                    ramp_s=0.06 if use_screen_mix else 0.0,
                    music_span=music_span,
                )
                vol_filter = f"volume='{vol_expr}':eval=frame" if "between(" in vol_expr else f"volume={vol_expr}"
                # Tiny 25ms clip-edge fade-in/out prevents waveform clicks at trimmed track boundaries
                edge_f = min(0.025, dur * 0.2)
                clip_fade = f"afade=t=in:d={edge_f:.4f},afade=t=out:st={max(0.0, dur - edge_f):.4f}:d={edge_f:.4f}"
                if use_screen_mix:
                    # Target p=0.32 (~-10 dBFS per camera) so 6 summed cameras + on-screen boost stay well below
                    # 0 dBFS before the safety limiter; asetnsamples=128 (2.67ms) makes volume ramps sample-smooth.
                    chain = (
                        f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                        f"volume={tr.gain_db:.2f}dB,"
                        f"dynaudnorm=f=400:g=13:p=0.32:m=10.0:r=0.18:b=1:s=10,"
                        f"{clip_fade},"
                        f"asetnsamples=n=128:p=0,"
                        f"{vol_filter}"
                    )
                else:
                    chain = (
                        f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                        f"{clip_fade},asetnsamples=n=128:p=0,{vol_filter}"
                    )
            else:
                chain = f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume={tr.gain_db:.2f}dB"
            if abs(tr.speed - 1.0) >= 1e-5:
                chain += f",atempo={tr.speed:.6f}"
            if delay_ms > 0:
                chain += f",adelay={delay_ms}|{delay_ms}"
            out_lbl = f"[a{idx}]"
            filters.append(f"{chain}{out_lbl}")
            labels.append(out_lbl)
        if len(labels) == 1:
            filters.append(f"{labels[0]}apad=whole_dur={max(0.01, total_s):.6f}[amix]")
        else:
            filters.append(
                f"{''.join(labels)}amix=inputs={len(labels)}:duration=longest:dropout_transition=0:normalize=0,"
                f"alimiter=limit=0.84:attack=5:release=80:level=disabled,"
                f"apad=whole_dur={max(0.01, total_s):.6f}[amix]"
            )
        cmd += [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "0:v:0",
            "-map",
            "[amix]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-t",
            f"{max(0.01, total_s):.6f}",
            tmp,
        ]
        subprocess.run(cmd, check=True)  # noqa: S603 - fixed ffmpeg argv
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def make(db: Session, r: TimelineRender, *, job_id: int | None = None) -> TimelineRender:
    """Render `r` into its folder and stamp the row with the file and its manifest."""
    from app import jobs

    rev = db.get(TimelineRevision, r.revision_id)
    project = db.get(Project, r.project_id)
    if rev is None or project is None:
        raise KeyError(f"timeline render {r.id}'s timeline is gone")
    prof = profile_of(r.profile, list(r.skip))
    p = plan(db, project, rev.doc, prof, _rational(r.start), _rational(r.end))
    output = output_of(db, project, prof, p)
    if (
        key_of(db, project, prof, p, output) != r.key
    ):  # a tape's stems, the look or a colour fix changed while it waited
        raise ValueError(
            f"timeline render {r.id}'s stems, look or colour fix changed since it was queued; render again"
        )
    sources: dict[int, Source] = {}
    cuts: list[render.Cut | render.Gap] = []
    stem_labels: dict[str, str] = {}
    for it in p.items:
        if isinstance(it, Fraction):
            cuts.append(render.Gap(it))
            continue
        if it.source_id not in sources:
            s = db.get(Source, it.source_id)
            if s is None:
                raise KeyError(f"source {it.source_id} is gone")
            jobs.same_footage(s.path, s.fingerprint)
            sources[it.source_id] = s
        src = sources[it.source_id]
        clip_off, _ = sources_mod.clip_exact_bounds(src)
        audio = tuple(render.AudioStem(path, gain_db=g, mute=m) for _, path, g, m in it.stems)
        for name, path, _, _ in it.stems:
            stem_labels[path] = f"stem:{src.id}:{name}"
        if audio and clip_off:
            cut_path = derived.media_info(db, src)[0]
            stem_labels[cut_path] = f"source:{src.id}"
            span = mediatime.Span.of(it.start, it.end)
        else:
            cut_path = src.path
            span = mediatime.Span(mediatime.rational(it.start) + clip_off, mediatime.rational(it.end) + clip_off)
        cuts.append(
            render.Cut(
                cut_path,
                span,
                gain_db=it.gain_db,
                audio_stems=audio,
                grade=it.grade,
                look=it.look,
                effects=it.fx,
            )
        )
    if p.custom_audio:
        for tr in p.mix_audio:
            if tr.source_id not in sources:
                s = db.get(Source, tr.source_id)
                if s is None:
                    raise KeyError(f"source {tr.source_id} is gone")
                jobs.same_footage(s.path, s.fingerprint)
                sources[tr.source_id] = s
    vm_source_looks: dict[int, Look] = {}
    vm_face_samples: dict[int, Sequence[visionmixer.FaceSample]] = {}
    if p.vision_mix is not None:
        own_vm = {} if "look" in prof.skip else projects.source_looks(db, project)
        need_faces = p.vision_mix.festive_flair == "festive"
        for seg in p.vision_mix.segments:
            for tile in seg.tiles:
                if tile.source_id not in sources:
                    s = db.get(Source, tile.source_id)
                    if s is None:
                        raise KeyError(f"source {tile.source_id} is gone")
                    jobs.same_footage(s.path, s.fingerprint)
                    sources[tile.source_id] = s
                if need_faces and tile.source_id not in vm_face_samples:
                    vm_face_samples[tile.source_id] = visionmixer.face_samples_for_source(db, sources[tile.source_id])
                if tile.source_id not in vm_source_looks and tile.source_id in own_vm:
                    lid, strength = own_vm[tile.source_id]
                    resolved = looks.resolve(lid, strength)
                    if resolved is not None and resolved.strength > 0.0:
                        vm_source_looks[tile.source_id] = resolved
    if p.greenscreen_plan is not None:
        member_ids = {m.id for m in projects.members(db, project)}
        for sid in _greenscreen_source_ids(p.greenscreen_plan):
            if sid not in sources:
                s = db.get(Source, sid)
                if s is None or s.id not in member_ids:
                    raise KeyError(f"source {sid} is not in the project")
                jobs.same_footage(s.path, s.fingerprint)
                sources[sid] = s
    total = float(p.length)
    rel = os.path.join(folder(r.key), "timeline.mp4")
    home = settings.SETTINGS.home()
    target = os.path.join(home, rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    results.release(db)  # the render takes as long as the timeline and more: nothing in it reads the database
    if p.vision_mix is not None and p.vision_mix.segments:
        if output.height is not None:
            out_h = int(output.height)
        else:
            src_heights = [
                int(pr_s.video.height)
                for s in sources.values()
                if (pr_s := media.Probe.from_json(s.path, s.probe)).video and pr_s.video.height
            ]
            out_h = max(src_heights, default=1080)
        out_w = max(2, round(out_h * p.vision_mix.output_aspect) & ~1)
        visionmixer.render_vision_mix(
            p.vision_mix.segments,
            sources,
            target,
            width=out_w,
            height=out_h,
            crf=output.crf,
            preset=output.preset,
            origin_s=float(p.origin),
            total_s=total,
            source_looks=vm_source_looks or None,
            festive_flair=p.vision_mix.festive_flair,
            face_samples_by_source=vm_face_samples or None,
        )
        _mix_audio_onto(
            target,
            p.mix_audio,
            total,
            vision_segments=p.vision_mix.segments,
            origin_s=float(p.origin),
        )
        pr = media.probe(target)
        vid = pr.video
        rate = mediatime.Rate(Fraction(25, 1))
        made = render.Rendered(
            probe=pr,
            frames=round(float(p.length) * float(rate.fps)),
            duration=p.length,
            rate=rate,
            width=(vid.width if vid and vid.width else out_w),
            height=(vid.height if vid and vid.height else out_h),
            command=["ffmpeg", "visionmixer", target],
            ffmpeg="ffmpeg",
            sha256=files.sha256_hex(target),
            bytes=os.path.getsize(target),
            cuts=[],
            output=output.to_json(),
        )
    elif p.greenscreen_plan is not None and p.greenscreen_plan.segments:
        first_fg = sources[p.greenscreen_plan.segments[0].fg_source_id]
        pr_first = media.Probe.from_json(first_fg.path, first_fg.probe)
        src_w = int(pr_first.video.width) if pr_first.video and pr_first.video.width else 1920
        src_h = int(pr_first.video.height) if pr_first.video and pr_first.video.height else 1080
        out_h = int(output.height) if output.height is not None else src_h
        target_aspect = projects.parse_aspect(project.aspect_ratio)
        eff_aspect = target_aspect if target_aspect is not None else src_w / max(1, src_h)
        out_w = max(2, round(out_h * eff_aspect) & ~1)
        out_h = max(2, out_h & ~1)
        rate_s = pr_first.video.raw.get("r_frame_rate") if pr_first.video else None
        rate = mediatime.Rate(mediatime.rational(rate_s)) if rate_s else mediatime.Rate(Fraction(25, 1))
        greenscreen.render_greenscreen_timeline(
            p.greenscreen_plan,
            sources,
            target,
            width=out_w,
            height=out_h,
            fps=float(rate.fps),
            crf=output.crf,
            preset=output.preset,
            origin_s=float(p.origin),
            total_s=total,
            progress=lambda s: report_progress(int(s), int(total) or None, f"render: {int(s)} s of {int(total)} s"),
        )
        _mix_audio_onto(target, p.mix_audio, total)
        pr = media.probe(target)
        vid = pr.video
        made = render.Rendered(
            probe=pr,
            frames=round(float(p.length) * float(rate.fps)),
            duration=p.length,
            rate=rate,
            width=(vid.width if vid and vid.width else out_w),
            height=(vid.height if vid and vid.height else out_h),
            command=["ffmpeg", "greenscreen", target],
            ffmpeg="ffmpeg",
            sha256=files.sha256_hex(target),
            bytes=os.path.getsize(target),
            cuts=[],
            output=output.to_json(),
        )
    else:
        made = render.render(
            cuts,
            target,
            output=output,
            progress=lambda s: report_progress(int(s), int(total) or None, f"render: {int(s)} s of {int(total)} s"),
        )
        if p.custom_audio:
            _mix_audio_onto(target, p.mix_audio, total)
            made = dataclasses.replace(made, sha256=files.sha256_hex(target), bytes=os.path.getsize(target))
    manifest: dict[str, Any] = {
        "app": {
            "project": r.project_id,
            "timeline_revision": rev.id,
            "key": r.key,
            "job": job_id,
            "profile": prof.name,
            "skip": list(prof.skip),
            "window": [r.start, r.end],
            "origin": mediatime.text(p.origin),
            "sources": [
                {"id": s.id, "name": s.name, "sha256": s.sha256, "fingerprint": s.fingerprint} for s in sources.values()
            ],
            **(
                {
                    "mix_audio": [
                        {
                            "shot": tr.shot,
                            "source_id": tr.source_id,
                            "label": tr.label,
                            "timeline_at": mediatime.text(tr.timeline_at),
                            "start": mediatime.text(tr.src_start),
                            "end": mediatime.text(tr.src_end),
                            "gain_db": tr.gain_db,
                        }
                        for tr in p.mix_audio
                    ]
                }
                if p.custom_audio
                else {}
            ),
        },
        **made.manifest(),
    }
    manifest["command"] = [renders._shown(a, sources, target, stem_labels) for a in manifest["command"]]  # pyright: ignore[reportPrivateUsage]
    shown = None
    if output.look is not None:
        look_key = renders._look_key(output, project)  # pyright: ignore[reportPrivateUsage]
        if look_key is not None:
            manifest["output"]["look"] = look_key
            shown = f"look:{look_key['id']}"
    # The filter graph first, where the two looks are told apart by position; then any other mention of the project look's file
    # (a Hald picture is an `-i` argument), which cannot be a cut's: a cut's look is always a table inside the graph.
    manifest["command"] = [hide_looks(a, shown) for a in manifest["command"]]
    if shown is not None and output.look is not None:
        manifest["command"] = [a.replace(output.look.path, shown) for a in manifest["command"]]
    cut_looks = iter(it for it in p.items if isinstance(it, Piece) and it.look is not None and it.look.strength > 0.0)
    for cut in manifest["cuts"]:
        if (
            "look" in cut
        ):  # a source's own look in the project: named by id and hash, not by the file's place on this machine
            mine = next(cut_looks)
            cut["look"] = {"id": mine.look_id, "sha256": cut["look"]["sha256"], "strength": cut["look"]["strength"]}
        if "path" in cut:
            cut["path"] = renders._shown(cut["path"], sources, target, stem_labels)  # pyright: ignore[reportPrivateUsage]
        for st in cut.get("audio_stems") or ():
            st["path"] = renders._shown(st["path"], sources, target, stem_labels)  # pyright: ignore[reportPrivateUsage]
    files.write_json_atomic(os.path.join(home, folder(r.key), "manifest.json"), manifest)
    r.file, r.sha256, r.bytes, r.manifest = rel, made.sha256, made.bytes, manifest
    r.finished = datetime.datetime.now(datetime.UTC)
    db.commit()
    return r


def _greenscreen_source_ids(gs_plan: greenscreen.GreenScreenPlanOut) -> list[int]:
    """Every unique source ID referenced by a green screen compositing plan (foreground, lower lane, and background source)."""
    ids: set[int] = set()
    for seg in gs_plan.segments:
        ids.add(seg.fg_source_id)
        if seg.bg_source_id is not None:
            ids.add(seg.bg_source_id)
        if seg.params:
            bg_src_id = int(seg.params.get("background_source_id") or 0)
            if bg_src_id > 0:
                ids.add(bg_src_id)
    return sorted(ids)


def run(job: Job) -> dict[str, Any]:
    """The `timeline-render` job: make the render its options name."""
    from app import jobs

    with Session(jobs.records()) as db:
        r = db.get(TimelineRender, int(job.options["render"]))
        if r is None:
            raise KeyError(f"there is no timeline render {job.options['render']}")
        if r.file is None:
            make(db, r, job_id=job.id)
        return {"render": r.id, "file": r.file, "sha256": r.sha256}
