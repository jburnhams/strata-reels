"""The colour studio (overview §6e): one look tried on, and tagged onto, several of a project's sources at once.

Its question is "do these look like they came from one camera?". Why it is shaped this way (the design is
`colour-studio-plan.md`, Jonathan's decisions of 2026-12-09):

- **A picture per source, three ways**: as shot, with its own colour fix (`colour`), and with the fix and the chosen look,
  all through the render's own graph (`looks.preview`), so what the studio shows is what a render makes. A video is shown
  by the middle one of its thumbnails; a still is its own picture (its file is the frame).
- **Matched is a number.** For each way, every member's mean colour is put in CIE Lab and measured against the set's median;
  the mean of those distances is the set's spread. "Closer" means the spread fell, and the same measure is the one the colour
  evals use. It is the colour of one frame per source: a rough reading that says which source is the outlier, not a verdict on
  the footage.
- **Nothing changes until it is applied.** The look and strength are a draft that ride on the requests; `apply` writes them to
  the chosen sources' links in the project (`projects.set_source_look`), which is the tag every render of the project reads
  (§6d). Another project keeps its own tags, and a render already made keeps the look it had.
- **Sources with no picture yet** (no thumbnails, or a still that has not been read) are listed and can be tagged, but have
  no tile and no readout; they join the set when the picture exists.
"""

import math
import os
import statistics
from typing import Any

from pydantic import Field
from sqlalchemy.orm import Session
from strata_python import grade, media
from strata_python.clients import models as sm
from strata_python.contracts import ApiModel

from app import browse, colour, looks, projects, results, shots, sources
from app.models import Project, Source

Lab = tuple[float, float, float]
WAYS = ("shot", "fixed", "look")
TRANSFER_ROLE = "colour-transfer"
SET_MATCH_ROLE = "colour-set-match"
TRANSFER_METHODS = ("mkl", "reinhard", "quantile")
TRANSFER_LUMA = ("keep", "match")


class MemberOut(ApiModel):
    """One source of the project in the studio."""

    source_id: int
    name: str
    kind: str = Field(description="video or image (sound has no picture and is left out)")
    has_picture: bool = Field(description="whether the studio has a picture of it to show")
    look: str | None = Field(description="the look this source has in the project now, none for none")
    look_strength: float
    light: colour.LightOut | None = Field(
        description="the light read from the picture, none until the colour step has run"
    )
    distance: dict[str, float | None] = Field(
        description="for each way (shot, fixed, look): how far this source's mean colour is from the set's median, in Lab"
    )


class StudioOut(ApiModel):
    """The project's pictures, ready to compare, and how far apart they are."""

    members: list[MemberOut]
    spread: dict[str, float | None] = Field(
        description="for each way (shot, fixed, look): the mean of the members' distances, none with fewer than two pictures"
    )


def _frame(db: Session, source: Source) -> tuple[str, float | None] | None:
    """The file to show for `source` and the second of the tape it is from (None for a still), or None with no picture yet."""
    if sources.kind(source) == "image":
        # A file moved or deleted since it was hashed has no picture: it must not fail the studio for the others.
        return (source.path, None) if source.sha256 is not None and os.path.isfile(source.path) else None
    found = browse.thumbnails(db, source)
    if not found:
        return None
    name, at = found[len(found) // 2]
    return browse.file_of(db, source, "thumbnails", name), at


def _fix(db: Session, source: Source, at: float | None) -> grade.Grade | None:
    """The colour fix the render would lay on this picture: its shot's, or the still's own; None where there is none."""
    if at is not None:
        return looks.fix_at(db, source, at)
    return colour.still_grade(db, source)


def _light(db: Session, source: Source, at: float | None) -> colour.LightOut | None:
    found = colour.shots_of(db, source)
    if at is None:
        return found[0].light if found else None
    shown = looks.thumb_start(db, source, at)  # the frame the thumbnail shows, as the fix is found
    if shown is None:
        return None
    return next((s.light for s in found if s.start <= float(shown) < s.end), None)


def _lab(rgb: tuple[float, float, float]) -> Lab:
    """sRGB 0-1 to CIE Lab (D65)."""

    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(c) for c in rgb)
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 216 / 24389 else (24389 / 27 * t + 16) / 116

    fx, fy, fz = f(x), f(y), f(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def mean_colour(picture: str) -> Lab:
    """The mean colour of a JPEG, in Lab: ffmpeg's area average to one pixel (the preview is full-range sRGB)."""
    raw = media.ffmpeg(
        ["-i", picture, "-vf", "scale=1:1:flags=area,format=rgb24", "-frames:v", "1", "-f", "rawvideo", "-"]
    )
    if len(raw) != 3:
        raise ValueError(f"expected one RGB pixel from {picture}, got {len(raw)} bytes")
    return _lab((raw[0] / 255.0, raw[1] / 255.0, raw[2] / 255.0))


def _distances(colours: dict[int, Lab]) -> dict[int, float]:
    """Each member's Lab distance (CIE76) to the componentwise median of all of them."""
    middle = tuple(statistics.median(c[i] for c in colours.values()) for i in range(3))
    return {i: sum((a - b) ** 2 for a, b in zip(c, middle, strict=True)) ** 0.5 for i, c in colours.items()}


def studio(
    db: Session,
    project: Project,
    look: str | None,
    strength: float,
    *,
    fix: bool | None = None,
) -> StudioOut:
    """Every picture-bearing source of `project` in the three ways, with each one's distance from the set's median.
    KeyError for an id that is not a look, ValueError for a strength outside 0 to 1."""
    looks.resolve(look, strength)  # refuse a bad look before any picture is made
    use_fix = project.neutralise if fix is None else fix
    tagged = projects.source_looks(db, project)
    made: dict[int, dict[str, str]] = {}
    out: list[MemberOut] = []
    for source in projects.members(db, project):
        kind = sources.kind(source)
        if kind == "audio":
            continue
        frame = _frame(db, source)
        own = tagged.get(source.id)
        member = MemberOut(
            source_id=source.id,
            name=source.name,
            kind=kind,
            has_picture=frame is not None,
            look=None if own is None else own[0],
            look_strength=1.0 if own is None else own[1],
            light=None if frame is None else _light(db, source, frame[1]),
            distance=dict.fromkeys(WAYS),
        )
        out.append(member)
        if frame is None:
            continue
        path, at = frame
        shot_fix = _fix(db, source, at)
        made[source.id] = {
            "shot": looks.preview(path, None, 1.0, None),
            "fixed": looks.preview(path, None, 1.0, shot_fix),
            "look": looks.preview(path, look, strength, shot_fix if use_fix else None),
        }
    spread: dict[str, float | None] = dict.fromkeys(WAYS)
    for way in WAYS:
        colours = {i: mean_colour(pics[way]) for i, pics in made.items()}
        if len(colours) < 2:
            continue
        far = _distances(colours)
        for m in out:
            if m.source_id in far:
                m.distance[way] = round(far[m.source_id], 2)
        spread[way] = round(sum(far.values()) / len(far), 2)
    return StudioOut(members=out, spread=spread)


def picture(
    db: Session,
    project: Project,
    source: Source,
    way: str,
    look: str | None,
    strength: float,
    *,
    fix: bool | None = None,
) -> str:
    """The file of `source`'s picture in one of the three ways. KeyError for a source not in the project, one with no
    picture yet, or a way that is not one of them."""
    if way not in WAYS:
        raise KeyError(f"there is no way {way!r} to show a picture: {', '.join(WAYS)}")
    if source.id not in {s.id for s in projects.members(db, project)}:
        raise KeyError(f"{source.name} is not in the project {project.name}")
    frame = _frame(db, source)
    if frame is None:
        raise KeyError(f"{source.name} has no picture yet")
    path, at = frame
    shot_fix = _fix(db, source, at)
    use_fix = project.neutralise if fix is None else fix
    if way == "shot":
        return looks.preview(path, None, 1.0, None)
    if way == "fixed":
        return looks.preview(path, None, 1.0, shot_fix)
    return looks.preview(path, look, strength, shot_fix if use_fix else None)


class PreviewVideoOut(ApiModel):
    """A short preview clip rendered with the chosen colour fix and look."""

    key: str
    url: str
    start: float = Field(description="start second in the source tape")
    duration: float = Field(description="length of the preview clip in seconds")


def preview_video(
    db: Session,
    project: Project,
    source: Source,
    look: str | None,
    strength: float,
    *,
    fix: bool | None = None,
    seconds: float = looks.VIDEO_PREVIEW_SECONDS,
) -> PreviewVideoOut:
    """Generate (or reuse) a short preview video of `source` with the chosen fix and look.
    KeyError for a source not in the project or an unknown look, ValueError for non-video sources or invalid parameters."""
    if source.id not in {s.id for s in projects.members(db, project)}:
        raise KeyError(f"{source.name} is not in the project {project.name}")
    if sources.kind(source) != "video":
        raise ValueError(f"{source.name} is not a video clip")
    looks.resolve(look, strength)
    if not math.isfinite(seconds) or not 0.5 <= seconds <= 30.0:
        raise ValueError("seconds must be between 0.5 and 30")
    frame = _frame(db, source)
    total = source.duration
    at = frame[1] if frame is not None and frame[1] is not None else (total / 2.0 if total and total > 0 else 0.0)
    clip_dur = min(seconds, total) if total and total > 0 else seconds
    if clip_dur <= 0:
        raise ValueError("source has no duration")
    start = max(0.0, round(at - clip_dur / 2.0, 2))
    if total and total > 0:
        start = min(start, max(0.0, round(total - clip_dur, 2)))
    use_fix = project.neutralise if fix is None else fix
    shot_fix = _fix(db, source, at) if use_fix else None
    probe = media.Probe.from_json(source.path, source.probe) if source.probe else None
    vstream = probe.video if probe is not None else None
    colour_family = grade.source_colour(vstream) if vstream is not None else None
    interlaced = vstream is not None and vstream.raw.get("field_order") not in (None, "", "progressive", "unknown")
    source_path = source.path
    source_sha = source.sha256
    results.release(db)
    key, _ = looks.preview_video(
        source_path,
        start,
        clip_dur,
        look,
        strength,
        shot_fix,
        source_sha=source_sha,
        colour_family=colour_family,
        interlaced=interlaced,
    )
    return PreviewVideoOut(
        key=key,
        url=f"/api/looks/video-previews/{key}.mp4",
        start=start,
        duration=round(clip_dur, 2),
    )


def apply(db: Session, project: Project, source_ids: list[int], look: str | None, strength: float) -> int:
    """Tag each chosen source with the look in this project (None clears it); how many were tagged. KeyError for a source not
    in the project or an id that is not a look, ValueError for a strength outside 0 to 1; nothing is changed when any is wrong."""
    looks.resolve(look, strength)
    chosen = list(dict.fromkeys(source_ids))
    members = {s.id: s for s in projects.members(db, project)}
    for i in chosen:
        if i not in members:
            raise KeyError(f"source {i} is not in the project {project.name}")
    for i in chosen:
        projects.set_source_look(db, project, members[i], look, strength)
    return len(chosen)


class FitReferenceOut(ApiModel):
    """A 3D `.cube` look fitted from a reference source in the project via strata-models' `colour-transfer`."""

    look_id: str = Field(description="the registered `ref:<hash>` look id, usable anywhere a look id is accepted")
    reference_source_id: int
    method: str
    luma: str
    shift: dict[str, float] = Field(description="mean Lab shift (L, a, b) applied by the fitted cube")
    scale: float = Field(description="shift cap scale applied by colour-transfer (1.0 when the cap did not bite)")


def fit_reference(
    db: Session,
    project: Project,
    reference_source_id: int,
    source_ids: list[int] | None = None,
    *,
    method: str = "mkl",
    luma: str = "keep",
    max_shift: float = 12.0,
    fix: bool | None = None,
) -> FitReferenceOut:
    """Fit a `.cube` look that moves the chosen sources' colour statistics toward `reference_source_id`'s picture.

    Each target source is sent after its own per-shot colour fix (when `project.neutralise` is on), so the cube is
    fitted to what the render will feed it. The returned `ref:<hash>` id is registered in the looks folder and ready
    to preview, tag, or export as `.cube`."""
    if method not in TRANSFER_METHODS:
        raise ValueError(f"method must be one of {', '.join(TRANSFER_METHODS)}")
    if luma not in TRANSFER_LUMA:
        raise ValueError(f"luma must be one of {', '.join(TRANSFER_LUMA)}")
    if not math.isfinite(max_shift) or max_shift <= 0:
        raise ValueError("max_shift must be above 0")
    members = {s.id: s for s in projects.members(db, project)}
    if reference_source_id not in members:
        raise KeyError(f"source {reference_source_id} is not in the project {project.name}")
    ref_source = members[reference_source_id]
    ref_frame = _frame(db, ref_source)
    if ref_frame is None:
        raise ValueError(f"{ref_source.name} has no picture yet")
    if source_ids:
        chosen = list(dict.fromkeys(source_ids))
        for i in chosen:
            if i not in members:
                raise KeyError(f"source {i} is not in the project {project.name}")
    else:
        chosen = [s.id for s in members.values() if s.id != reference_source_id and sources.kind(s) != "audio"]
        if not chosen:
            chosen = [reference_source_id]
    use_fix = project.neutralise if fix is None else fix
    src_pics: list[str] = []
    for i in chosen:
        src = members[i]
        frame = _frame(db, src)
        if frame is None:
            if source_ids:
                raise ValueError(f"{src.name} has no picture yet")
            continue
        path, at = frame
        shot_fix = _fix(db, src, at) if use_fix else None
        src_pics.append(looks.preview(path, None, 1.0, shot_fix))
    if not src_pics:
        raise ValueError("none of the chosen sources have a picture yet")
    ref_fix = _fix(db, ref_source, ref_frame[1]) if use_fix else None
    ref_pic = looks.preview(ref_frame[0], None, 1.0, ref_fix)
    results.release(db)
    answer: dict[str, Any] = sm.run(
        TRANSFER_ROLE,
        {"source": src_pics, "reference": [ref_pic], "method": method, "luma": luma, "max_shift": max_shift},
        shots.APP,
        priority="high",
    )
    try:
        cube_path = str(answer.get("cube") or "")
        look_id = looks.register_ref(cube_path)
        raw_shift: Any = answer.get("shift")
        if raw_shift is None:
            raw_shift = {}
        if not isinstance(raw_shift, dict):
            raise TypeError("shift must be a mapping")
        shift = {k: round(float(raw_shift.get(k, 0.0)), 2) for k in ("L", "a", "b")}  # pyright: ignore[reportUnknownMemberType,reportUnknownArgumentType]
        scale = round(float(answer.get("scale", 1.0)), 3)
    except (TypeError, ValueError) as exc:
        raise sm.JobFailed(f"colour-transfer returned a malformed answer: {exc}") from exc
    return FitReferenceOut(
        look_id=look_id,
        reference_source_id=reference_source_id,
        method=str(answer.get("method", method)),
        luma=str(answer.get("luma", luma)),
        shift=shift,
        scale=scale,
    )


class MatchedMemberOut(ApiModel):
    """One member's per-source `.cube` produced by `colour-set-match` (exposure roll-off, optional MKL match, optional look)."""

    source_id: int
    look_id: str = Field(description="the registered `ref:<hash>` look id for this source")
    stops: float = Field(description="exposure offset applied in stops (bounded to +-0.5, +0.25 for dark shots)")
    shift: dict[str, float] = Field(description="mean Lab chroma shift (L, a, b) from optional set colour matching")
    scale: float = Field(description="shift cap scale applied by MKL matching (1.0 when the cap did not bite)")
    distance: float | None = Field(
        default=None, description="Lab distance to the matched set's median, none with fewer than two pictures"
    )


class MatchSetOut(ApiModel):
    """Per-source matched looks for a project's chosen sources and their resulting Lab spread."""

    members: list[MatchedMemberOut]
    exposure: float
    match: float
    target_luma: float
    spread: float | None = Field(
        description="mean Lab distance to the set's median after applying each member's matched look, none with < 2 pictures"
    )


def match_set(
    db: Session,
    project: Project,
    source_ids: list[int] | None = None,
    *,
    exposure: float = 0.7,
    match: float = 0.0,
    look: str | None = None,
    strength: float = 1.0,
    max_shift: float = 12.0,
    fix: bool | None = None,
) -> MatchSetOut:
    """Compute per-source `.cube` LUTs via strata-models' `colour-set-match` (set-target exposure with highlight roll-off,
    optional MKL set colour matching, and optional shared `look` composed on top)."""
    if not (math.isfinite(exposure) and 0.0 <= exposure <= 1.0):
        raise ValueError("exposure must be 0 to 1")
    if not (math.isfinite(match) and 0.0 <= match <= 1.0):
        raise ValueError("match must be 0 to 1")
    if not (math.isfinite(max_shift) and max_shift > 0.0):
        raise ValueError("max_shift must be above 0")
    base_look = looks.resolve(look, strength)
    members = {s.id: s for s in projects.members(db, project)}
    if source_ids:
        chosen = list(dict.fromkeys(source_ids))
        for i in chosen:
            if i not in members:
                raise KeyError(f"source {i} is not in the project {project.name}")
    else:
        chosen = [s.id for s in members.values() if sources.kind(s) != "audio"]

    use_fix = project.neutralise if fix is None else fix
    frames_by_id: dict[int, tuple[str, grade.Grade | None, str]] = {}
    req_members: list[dict[str, Any]] = []
    for i in chosen:
        src = members[i]
        frame = _frame(db, src)
        if frame is None:
            continue
        path, at = frame
        shot_fix = _fix(db, src, at) if use_fix else None
        fixed_pic = looks.preview(path, None, 1.0, shot_fix)
        frames_by_id[i] = (path, shot_fix, fixed_pic)
        req_members.append({"id": i, "paths": [fixed_pic]})
    if not req_members:
        raise ValueError("none of the chosen sources have a picture yet")

    params: dict[str, Any] = {
        "members": req_members,
        "exposure": exposure,
        "match": match,
        "max_shift": max_shift,
    }
    if base_look is not None and base_look.strength > 0.0:
        params["base_cube"] = base_look.path
        params["base_strength"] = base_look.strength

    results.release(db)
    answer: dict[str, Any] = sm.run(SET_MATCH_ROLE, params, shots.APP, priority="high")
    raw_members: list[dict[str, Any]] = list(answer.get("members") or [])
    returned_ids = [int(item["id"]) for item in raw_members if "id" in item]
    if (
        len(raw_members) != len(req_members)
        or len(returned_ids) != len(req_members)
        or set(returned_ids) != set(frames_by_id)
    ):
        raise sm.JobFailed(
            f"strata-models returned unexpected member ids ({returned_ids!r} != {sorted(frames_by_id)!r})"
        )

    out_members: list[MatchedMemberOut] = []
    colours: dict[int, Lab] = {}
    for item in raw_members:
        sid = int(item["id"])
        look_id = looks.register_ref(str(item.get("cube") or ""))
        raw_shift: dict[str, Any] = item.get("shift") or {}
        shift = {k: round(float(raw_shift.get(k, 0.0)), 2) for k in ("L", "a", "b")}
        out_members.append(
            MatchedMemberOut(
                source_id=sid,
                look_id=look_id,
                stops=round(float(item.get("stops", 0.0)), 3),
                shift=shift,
                scale=round(float(item.get("scale", 1.0)), 3),
            )
        )
        path, member_fix, _ = frames_by_id[sid]
        colours[sid] = mean_colour(looks.preview(path, look_id, 1.0, member_fix))

    spread: float | None = None
    if len(colours) >= 2:
        far = _distances(colours)
        for member_out in out_members:
            if member_out.source_id in far:
                member_out.distance = round(far[member_out.source_id], 2)
        spread = round(sum(far.values()) / len(far), 2)
    return MatchSetOut(
        members=out_members,
        exposure=exposure,
        match=match,
        target_luma=round(float(answer.get("target_luma", 0.0)), 4),
        spread=spread,
    )


def apply_set(db: Session, project: Project, items: list[tuple[int, str | None, float]]) -> int:
    """Tag each `(source_id, look, strength)` in `project` atomically (all or nothing). KeyError for a source not in the
    project or an unknown look, ValueError for a strength outside 0 to 1."""
    members = {s.id: s for s in projects.members(db, project)}
    deduped: dict[int, tuple[str | None, float]] = {}
    for sid, look_id, strength in items:
        if sid not in members:
            raise KeyError(f"source {sid} is not in the project {project.name}")
        if not 0.0 <= strength <= 1.0:
            raise ValueError("a look's strength is 0 to 1")
        looks.resolve(look_id, strength)
        deduped[sid] = (look_id, strength)
    for sid, (look_id, strength) in deduped.items():
        projects.set_source_look(db, project, members[sid], look_id, strength)
    return len(deduped)
