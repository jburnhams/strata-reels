"""Footage in: add a file as a source, and list them (milestone R1 step 1, docs/implementation-plan.md).

A source is a video, a sound recording or a still picture (`kind_of`), told apart by what ffprobe finds in it, never by the file's
extension. The tape pipeline is built for video: a sound runs only the stages that read sound, and a still only the hash and its own colour (jobs.py).

Adding reads the file and never writes it: the fingerprint (size and SHA-256 of both ends, seconds even for a tape of several GB) says which
footage it is, and ffprobe says what is in it. A file whose fingerprint is already a source is that source: its path is brought up to date
(the tape was moved) and nothing else changes, so adding is safe to repeat. A file ffprobe cannot read, or one with no video, is refused with
ffprobe's reason, before anything is stored."""

import datetime
import os
import re
from collections.abc import Callable
from fractions import Fraction
from typing import Any, Literal, cast

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from strata_python import files, media, mediatime
from strata_python.contracts import ApiModel

from app.models import Project, ProjectSource, Source, SourceGroup


class SourceError(ValueError):
    """The file cannot be a source: it is missing, unreadable or has neither picture nor sound. The server answers it as a 400 (a ValueError)."""


KINDS = ("video", "audio", "image")


def _picture(info: media.Probe) -> media.Stream | None:
    """The first video stream that is a picture track: not the cover art an MP3 or M4A carries (an attached picture)."""
    for s in info.streams:
        disposition = cast("dict[str, Any]", s.raw.get("disposition") or {})
        if s.kind == "video" and not disposition.get("attached_pic"):
            return s
    return None


def kind_of(info: media.Probe) -> str:
    """What the file is. A still picture is read by ffprobe as a one-frame video in an image container (`image2` for a JPEG, `png_pipe`,
    `webp_pipe`, ... for the rest); an animated GIF has the `gif` container, so it is a video. A file with a picture track is a video,
    and one with only sound is audio (a song with cover art too). Anything else has nothing to work on (the caller refuses it)."""
    pic, fmt = _picture(info), info.format
    if pic is not None and info.audio is None and (fmt == "image2" or fmt.endswith("_pipe")):
        return "image"
    return "video" if pic is not None else "audio"


def kind(s: Source) -> str:
    """`kind_of` for a stored source."""
    return kind_of(media.Probe.from_json(s.path, s.probe))


class Video(ApiModel):
    """The first video stream, as the editor needs it."""

    codec: str | None
    width: int | None
    height: int | None
    rate: str | None  # exact, as ffprobe writes it ("30000/1001"): strata_python.mediatime reads it
    field_order: str | None  # tt/bb/tb/bt for interlaced tape, progressive, or absent


class Described(ApiModel):
    """A source as the API and the CLI show it."""

    id: int
    name: str
    kind: str  # "video", "audio" or "image" (`kind_of`)
    path: str
    size: int
    duration: float | None
    video: Video | None  # None for a sound
    added: datetime.datetime
    clip_start: float | None = None
    clip_end: float | None = None
    clip_start_frame: int | None = None
    clip_end_frame: int | None = None
    group_id: int | None = None

    @classmethod
    def of(cls, s: Source) -> "Described":
        info = media.Probe.from_json(s.path, s.probe)
        kind = kind_of(info)
        v = None if kind == "audio" else info.video
        video = (
            None
            if v is None
            else Video(
                codec=v.codec,
                width=v.width,
                height=v.height,
                rate=v.raw.get("r_frame_rate"),
                field_order=v.raw.get("field_order"),
            )
        )
        a = s.added  # SQLite keeps no zone, so its times come back naive; every time stored here is UTC
        added = a.replace(tzinfo=datetime.UTC) if a.tzinfo is None else a.astimezone(datetime.UTC)
        return cls(
            id=s.id,
            name=s.name,
            kind=kind,
            path=s.path,
            size=s.size,
            duration=s.duration,
            video=video,
            added=added,
            clip_start=s.clip_start,
            clip_end=s.clip_end,
            clip_start_frame=s.clip_start_frame,
            clip_end_frame=s.clip_end_frame,
            group_id=s.group_id,
        )


class SourceGroupOut(ApiModel):
    """A logical group of split sources as shown on a project or after a middle-segment delete."""

    id: int
    name: str
    source_ids: list[int]


class SourceGroupDetail(ApiModel):
    """A source group with its member source records in clip order."""

    id: int
    name: str
    members: list[Described]


DeleteAction = Literal["trim_start", "trim_end", "split"]


class DeleteSegmentOut(ApiModel):
    """Result of deleting a chapter, scene, or shot from a source video."""

    action: DeleteAction
    source: Described
    second: Described | None = None
    group: SourceGroupOut | None = None


def is_clipped(s: Source) -> bool:
    """Whether `s` represents a sub-clip (`[clip_start, clip_end]`) of its underlying file."""
    return (
        s.clip_start is not None
        or s.clip_end is not None
        or s.clip_start_frame is not None
        or s.clip_end_frame is not None
    )


def video_rate(s: Source) -> mediatime.Rate | None:
    """Exact rational frame rate of a video source from its stored probe, or None if unavailable."""
    v = media.Probe.from_json(s.path, s.probe).video
    if v is None:
        return None
    said = v.raw.get("r_frame_rate") or v.raw.get("avg_frame_rate")
    if not said or str(said).startswith("0"):
        return None
    return mediatime.Rate.parse(str(said))


def clip_bounds(s: Source) -> tuple[float, float | None]:
    """`(start_s, end_s)` in underlying-file seconds (`end_s` is None for the file's end)."""
    return (0.0 if s.clip_start is None else float(s.clip_start)), (None if s.clip_end is None else float(s.clip_end))


def clip_frame_bounds(s: Source) -> tuple[int, int | None]:
    """`(start_frame, end_frame)` in zero-based underlying-file frames (`end_frame` is None for the file's end).

    Uses stored `clip_start_frame` / `clip_end_frame` when present, falling back to snapping legacy float
    `clip_start` / `clip_end` against the source's exact frame rate."""
    rate = video_rate(s)
    if s.clip_start_frame is not None:
        sf = int(s.clip_start_frame)
    elif s.clip_start is not None and rate is not None:
        sf = rate.frame_at(rate.snap(mediatime.rational(f"{s.clip_start:.6f}")))
    else:
        sf = 0
    if s.clip_end_frame is not None:
        ef: int | None = int(s.clip_end_frame)
    elif s.clip_end is not None and rate is not None:
        ef = rate.frame_at(rate.snap(mediatime.rational(f"{s.clip_end:.6f}")))
    else:
        ef = None
    return sf, ef


def clip_exact_bounds(s: Source) -> tuple[Fraction, Fraction | None]:
    """Exact rational `(start_s, end_s)` in underlying-file seconds, derived from exact frame bounds when available."""
    rate = video_rate(s)
    if rate is not None and is_clipped(s):
        sf, ef = clip_frame_bounds(s)
        return rate.time_of(sf), (None if ef is None else rate.time_of(ef))
    start = mediatime.rational(f"{s.clip_start:.6f}") if s.clip_start else Fraction(0)
    end = mediatime.rational(f"{s.clip_end:.6f}") if s.clip_end is not None else None
    return start, end


def raw_duration(s: Source) -> float | None:
    """Full duration of the underlying file from ffprobe."""
    return media.Probe.from_json(s.path, s.probe).duration


def as_json(s: Source) -> dict[str, Any]:
    return Described.of(s).model_dump(mode="json")


def add(db: Session, path: str, probe: Callable[[str], media.Probe] = media.probe) -> tuple[Source, bool]:
    """The source for `path` and whether it is new. Raises SourceError for a file that cannot be one. `probe` is ffprobe; unit tests pass
    one that answers without it (the integration tests run the real one)."""
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise SourceError(f"there is no file {path}")
    try:
        fingerprint = files.quick_fingerprint(path)
    except OSError as e:  # there, but not ours to read (permissions, a drive gone mid-read): a refusal, not a crash
        raise SourceError(f"{os.path.basename(path)} cannot be read: {e.strerror or e}") from e
    existing = all_by_fingerprint(db, fingerprint)
    if existing:
        changed = False
        for row in existing:
            if row.path != path:
                row.path = path
                if not is_clipped(row):
                    row.name = os.path.basename(path)
                changed = True
        if changed:
            db.commit()
        whole = next((r for r in existing if not is_clipped(r)), existing[0])
        return whole, False
    try:
        info = probe(path)
    except media.MediaError as e:
        raise SourceError(f"{os.path.basename(path)} is not footage ffprobe can read: {e}") from e
    if _picture(info) is None and info.audio is None:
        raise SourceError(f"{os.path.basename(path)} has no picture or sound")
    # Re-check after probing (ffprobe can take seconds; another request may have added the same file meanwhile).
    raced = all_by_fingerprint(db, fingerprint)
    if raced:
        whole = next((r for r in raced if not is_clipped(r)), raced[0])
        return whole, False
    source = Source(
        fingerprint=fingerprint,
        path=path,
        name=os.path.basename(path),
        size=os.path.getsize(path),
        duration=None if kind_of(info) == "image" else info.duration,  # a still has no length
        probe=info.raw,
    )
    db.add(source)
    try:
        db.commit()
    except IntegrityError:
        # the same tape added twice at once: both looked, found nothing and probed (seconds), and the other stored it first
        db.rollback()
        other = by_fingerprint(db, fingerprint)
        if other is None:
            raise
        return other, False
    return source, True


def by_fingerprint(db: Session, fingerprint: str) -> Source | None:
    return db.scalars(select(Source).where(Source.fingerprint == fingerprint).order_by(Source.id)).first()


def all_by_fingerprint(db: Session, fingerprint: str) -> list[Source]:
    return list(db.scalars(select(Source).where(Source.fingerprint == fingerprint).order_by(Source.id)))


MIN_SPLIT_S = 0.1
MIN_PART_FRAMES = 2
GROUP_NAME_CHARS = 512
_PART_RE = re.compile(r"^(?P<base>.+?) \(Part (?P<num>\d+)\)$")


def _total_end_frame(source: Source, rate: mediatime.Rate, effective_end: float, old_end_frame: int | None) -> int:
    if old_end_frame is not None:
        return old_end_frame
    v = media.Probe.from_json(source.path, source.probe).video
    if v is not None and v.frames is not None and v.frames > 0:
        return int(v.frames)
    return rate.frame_at(rate.snap(mediatime.rational(f"{effective_end:.6f}")))


def _base_group_name(name: str) -> str:
    stem, ext = os.path.splitext(name)
    m = _PART_RE.match(stem)
    return f"{m.group('base')}{ext}" if m else name


def _clean_group_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned or len(cleaned) > GROUP_NAME_CHARS:
        raise ValueError(f"a group's name is 1 to {GROUP_NAME_CHARS} characters")
    return cleaned


def _next_part_name(db: Session, source: Source) -> str:
    stem, ext = os.path.splitext(source.name)
    m = _PART_RE.match(stem)
    base = m.group("base") if m else stem
    siblings = all_by_fingerprint(db, source.fingerprint)
    used = {s.name for s in siblings}
    n = (int(m.group("num")) + 1) if m else 2
    while f"{base} (Part {n}){ext}" in used:
        n += 1
    return f"{base} (Part {n}){ext}"


def _insert_after_in_projects(db: Session, source: Source, second: Source) -> None:
    """Insert `second` directly after `source` in every project `source` belongs to, preserving its look."""
    pids = sorted(db.scalars(select(ProjectSource.project_id).where(ProjectSource.source_id == source.id)))
    if pids:
        list(db.scalars(select(Project).where(Project.id.in_(pids)).order_by(Project.id).with_for_update()))
    memberships = list(
        db.scalars(select(ProjectSource).where(ProjectSource.source_id == source.id).order_by(ProjectSource.project_id))
    )
    for m in memberships:
        later = list(
            db.scalars(
                select(ProjectSource)
                .where(ProjectSource.project_id == m.project_id, ProjectSource.position > m.position)
                .order_by(ProjectSource.position.desc())
            )
        )
        for row in later:
            row.position += 1
        db.add(
            ProjectSource(
                project_id=m.project_id,
                source_id=second.id,
                position=m.position + 1,
                look=m.look,
                look_strength=m.look_strength,
            )
        )


def split(
    db: Session,
    source: Source,
    at: float | None = None,
    *,
    at_frame: int | None = None,
    name: str | None = None,
) -> tuple[Source, Source]:
    """Split a video `source` at `at_frame` frames (or `at` seconds) relative to the start of `source`.

    Prefers exact integer frame numbers when `at_frame` is given (or derives them from `video_rate(source)`). Ends
    `source` at the split point (`clip_end`/`clip_end_frame`) and creates a new `Source` record referencing the same
    underlying file from the split point to the previous end, adding the new source to every project `source` belongs
    to right after it. Raises `ValueError` for non-video sources or an out-of-range split point."""
    if at_frame is None and at is None:
        raise ValueError("provide a split frame or timestamp")
    # Lock and reload `source` so concurrent splits on the same video cannot compute overlapping intervals.
    locked = db.scalars(select(Source).where(Source.id == source.id).with_for_update()).first()
    if locked is None:
        raise KeyError(f"there is no source {source.id}")
    source = locked
    if kind(source) != "video":
        raise ValueError(f"{source.name} is not a video: only videos can be split")
    dur = source.duration
    if dur is None or dur <= MIN_SPLIT_S * 2:
        raise ValueError(f"{source.name} has no known duration to split")

    base_start, old_end = clip_bounds(source)
    raw_dur = raw_duration(source)
    effective_end = old_end if old_end is not None else (base_start + dur if raw_dur is None else raw_dur)
    rate = video_rate(source)
    base_frame, old_end_frame = clip_frame_bounds(source)
    if rate is not None:
        if at_frame is not None:
            rel_frame = int(at_frame)
        else:
            if at is None:
                raise ValueError("provide a split frame or timestamp")
            if not (MIN_SPLIT_S <= at <= dur - MIN_SPLIT_S):
                raise ValueError(
                    f"split point {at:.2f}s must be between {MIN_SPLIT_S:.1f}s and {dur - MIN_SPLIT_S:.2f}s"
                )
            rel_frame = rate.frame_at(rate.snap(mediatime.rational(f"{float(at):.6f}")))
        split_frame: int | None = base_frame + rel_frame
        total_end_frame = _total_end_frame(source, rate, effective_end, old_end_frame)
        if rel_frame < MIN_PART_FRAMES or total_end_frame - split_frame < MIN_PART_FRAMES:
            if at_frame is not None or at is None:
                max_frame = total_end_frame - base_frame - MIN_PART_FRAMES
                raise ValueError(
                    f"split frame {rel_frame} must be between {MIN_PART_FRAMES} and {max_frame} for {source.name}"
                )
            raise ValueError(
                f"split point {at:.2f}s must leave at least {MIN_PART_FRAMES} frames on each side of {source.name}"
            )
        split_file_t = round(float(rate.time_of(split_frame)), 6)
        base_exact = float(rate.time_of(base_frame))
        second_dur = round(float(rate.time_of(total_end_frame - split_frame)), 6)
    else:
        if at_frame is not None:
            raise ValueError(f"{source.name} has no frame rate to split by frame")
        if at is None:
            raise ValueError("provide a split frame or timestamp")
        if not (MIN_SPLIT_S <= at <= dur - MIN_SPLIT_S):
            raise ValueError(f"split point {at:.2f}s must be between {MIN_SPLIT_S:.1f}s and {dur - MIN_SPLIT_S:.2f}s")
        split_frame = None
        split_file_t = round(base_start + float(at), 6)
        base_exact = base_start
        if (split_file_t - base_exact) < MIN_SPLIT_S or (effective_end - split_file_t) < MIN_SPLIT_S:
            raise ValueError(
                f"split point {at:.2f}s must leave at least {MIN_SPLIT_S:.1f}s on each side of {source.name}"
            )
        second_dur = round(effective_end - split_file_t, 6)

    new_name = name.strip() if name and name.strip() else _next_part_name(db, source)
    source.clip_end = split_file_t
    source.clip_end_frame = split_frame
    source.duration = round(split_file_t - base_exact, 6)

    second = Source(
        fingerprint=source.fingerprint,
        path=source.path,
        name=new_name,
        size=source.size,
        duration=second_dur,
        probe=source.probe,
        sha256=source.sha256,
        clip_start=split_file_t,
        clip_end=old_end,
        clip_start_frame=split_frame,
        clip_end_frame=old_end_frame,
        group_id=source.group_id,
    )
    db.add(second)
    db.flush()
    _insert_after_in_projects(db, source, second)
    db.commit()
    return source, second


def reset_clip(db: Session, source: Source) -> Source:
    """Clear sub-clip bounds on `source`, restoring it to the full underlying file duration.

    Removes `source` from any `SourceGroup` (dissolving the group if fewer than two members remain) and raises
    `ValueError` if `source` is not clipped or if another unclipped `Source` for the same file already exists."""
    locked = db.scalars(select(Source).where(Source.id == source.id).with_for_update()).first()
    if locked is None:
        raise KeyError(f"there is no source {source.id}")
    source = locked
    if not is_clipped(source):
        raise ValueError(f"{source.name} is already the full video")

    existing_whole = db.scalars(
        select(Source).where(
            Source.fingerprint == source.fingerprint,
            Source.id != source.id,
            Source.clip_start.is_(None),
            Source.clip_end.is_(None),
        )
    ).first()
    if existing_whole is not None:
        raise ValueError(
            f"cannot reset {source.name}: full video {existing_whole.name} (#{existing_whole.id}) already exists"
        )

    source.clip_start = None
    source.clip_end = None
    source.clip_start_frame = None
    source.clip_end_frame = None
    source.duration = raw_duration(source)
    old_group_id = source.group_id
    source.group_id = None
    db.flush()
    if old_group_id is not None:
        _cleanup_small_group(db, old_group_id)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        other = db.scalars(
            select(Source).where(
                Source.fingerprint == source.fingerprint,
                Source.id != source.id,
                Source.clip_start.is_(None),
                Source.clip_end.is_(None),
            )
        ).first()
        if other is not None:
            raise ValueError(
                f"cannot reset {source.name}: full video {other.name} (#{other.id}) already exists"
            ) from exc
        raise
    return source


def delete_span(
    db: Session,
    source: Source,
    start: float,
    end: float,
    *,
    start_frame: int | None = None,
    end_frame: int | None = None,
    label: str = "segment",
) -> tuple[DeleteAction, Source, Source | None, SourceGroup | None]:
    """Remove `[start, end]` (seconds relative to `source`, or exact `[start_frame, end_frame)` when given) from a
    video source.

    At the start or end of the source, trims `clip_start`/`clip_start_frame` or `clip_end`/`clip_end_frame` in place.
    In the middle, splits `source` around the gap into two clipped source records and ensures both belong to a
    `SourceGroup` so they can be managed as one item."""
    locked = db.scalars(select(Source).where(Source.id == source.id).with_for_update()).first()
    if locked is None:
        raise KeyError(f"there is no source {source.id}")
    source = locked
    if kind(source) != "video":
        raise ValueError(f"{source.name} is not a video: only videos can have segments deleted")
    dur = source.duration
    if dur is None or dur <= MIN_SPLIT_S:
        raise ValueError(f"{source.name} has no known duration")
    if start < 0.0 or end <= start or start >= dur:
        raise ValueError(f"{label} span [{start:.2f}s, {end:.2f}s] is out of range for {source.name}")
    clamped_end = min(float(end), dur)

    base_start, old_end = clip_bounds(source)
    raw_dur = raw_duration(source)
    effective_end = old_end if old_end is not None else (base_start + dur if raw_dur is None else raw_dur)
    rate = video_rate(source)
    base_frame, old_end_frame = clip_frame_bounds(source)

    def _abs_frame(rel_s: float, rel_f: int | None) -> tuple[int | None, float]:
        if rate is not None:
            f = base_frame + (
                rel_f if rel_f is not None else rate.frame_at(rate.snap(mediatime.rational(f"{rel_s:.6f}")))
            )
            return f, round(float(rate.time_of(f)), 6)
        return None, round(base_start + rel_s, 6)

    first_end_frame, first_end = _abs_frame(float(start), start_frame)
    second_start_frame, second_start = _abs_frame(clamped_end, end_frame)
    base_exact = float(rate.time_of(base_frame)) if rate is not None else base_start

    if rate is not None and first_end_frame is not None and second_start_frame is not None:
        total_end_frame = _total_end_frame(source, rate, effective_end, old_end_frame)
        keep_before = (first_end_frame - base_frame) >= MIN_PART_FRAMES
        keep_after = (total_end_frame - second_start_frame) >= MIN_PART_FRAMES
        after_dur = round(float(rate.time_of(max(0, total_end_frame - second_start_frame))), 6)
    else:
        keep_before = start > MIN_SPLIT_S and (first_end - base_exact) >= MIN_SPLIT_S
        keep_after = (dur - clamped_end) > MIN_SPLIT_S and (effective_end - second_start) >= MIN_SPLIT_S
        after_dur = round(max(0.0, effective_end - second_start), 6)

    if not keep_before and not keep_after:
        raise ValueError(
            f"cannot delete {label} from {source.name}: it covers the entire video; remove the source from the project instead"
        )

    existing_group = db.get(SourceGroup, source.group_id) if source.group_id is not None else None
    if not keep_before:
        source.clip_start = second_start
        source.clip_start_frame = second_start_frame
        source.duration = after_dur
        db.commit()
        return "trim_start", source, None, existing_group

    if not keep_after:
        source.clip_end = first_end
        source.clip_end_frame = first_end_frame
        source.duration = round(first_end - base_exact, 6)
        db.commit()
        return "trim_end", source, None, existing_group

    first_dur = round(first_end - base_exact, 6)
    second_dur = after_dur

    group = existing_group
    if group is None:
        group = SourceGroup(name=_base_group_name(source.name))
        db.add(group)
        db.flush()
        source.group_id = group.id

    new_name = _next_part_name(db, source)
    source.clip_end = first_end
    source.clip_end_frame = first_end_frame
    source.duration = first_dur

    second = Source(
        fingerprint=source.fingerprint,
        path=source.path,
        name=new_name,
        size=source.size,
        duration=second_dur,
        probe=source.probe,
        sha256=source.sha256,
        clip_start=second_start,
        clip_end=old_end,
        clip_start_frame=second_start_frame,
        clip_end_frame=old_end_frame,
        group_id=group.id,
    )
    db.add(second)
    db.flush()
    _insert_after_in_projects(db, source, second)
    db.commit()
    return "split", source, second, group


def _lock_group(db: Session, group_id: int) -> SourceGroup:
    group = db.scalars(select(SourceGroup).where(SourceGroup.id == group_id).with_for_update()).first()
    if group is None:
        raise KeyError(f"there is no source group {group_id}")
    return group


def _cleanup_small_group(db: Session, group_id: int) -> bool:
    """Dissolve `group_id` if fewer than 2 sources remain in it. Returns True if dissolved."""
    group = db.scalars(select(SourceGroup).where(SourceGroup.id == group_id).with_for_update()).first()
    remaining = list(
        db.scalars(select(Source).where(Source.group_id == group_id).order_by(Source.id).with_for_update())
    )
    if len(remaining) >= 2:
        return False
    for s in remaining:
        s.group_id = None
    if group is not None:
        db.delete(group)
    return True


def get_group(db: Session, group_id: int) -> SourceGroup:
    group = db.get(SourceGroup, group_id)
    if group is None:
        raise KeyError(f"there is no source group {group_id}")
    return group


def group_members(db: Session, group_id: int) -> list[Source]:
    return list(
        db.scalars(
            select(Source)
            .where(Source.group_id == group_id)
            .order_by(Source.clip_start.asc().nulls_first(), Source.id.asc())
        )
    )


def group_out(db: Session, group: SourceGroup) -> SourceGroupOut:
    return SourceGroupOut(id=group.id, name=group.name, source_ids=[s.id for s in group_members(db, group.id)])


def group_detail(db: Session, group: SourceGroup) -> SourceGroupDetail:
    return SourceGroupDetail(
        id=group.id, name=group.name, members=[Described.of(s) for s in group_members(db, group.id)]
    )


def group_sources(db: Session, source_ids: list[int], *, name: str | None = None) -> SourceGroup:
    """Group two or more video sources into a single logical `SourceGroup`."""
    ids = list(dict.fromkeys(source_ids))
    if len(ids) < 2:
        raise ValueError("choose at least two sources to group")
    rows = list(db.scalars(select(Source).where(Source.id.in_(ids)).order_by(Source.id).with_for_update()))
    by_id = {r.id: r for r in rows}
    for sid in ids:
        if sid not in by_id:
            raise KeyError(f"there is no source {sid}")
    chosen = [by_id[sid] for sid in ids]
    for s in chosen:
        if kind(s) != "video":
            raise ValueError(f"{s.name} is not a video: only videos can be grouped")

    cleaned = _clean_group_name(name) if name is not None else None
    existing_gids = {s.group_id for s in chosen if s.group_id is not None}
    group: SourceGroup | None = None
    if len(existing_gids) == 1:
        gid = next(iter(existing_gids))
        group = db.scalars(select(SourceGroup).where(SourceGroup.id == gid).with_for_update()).first()
        if group is not None and cleaned is not None:
            group.name = cleaned
    if group is None:
        group = SourceGroup(name=cleaned or _base_group_name(chosen[0].name))
        db.add(group)
        db.flush()

    for s in chosen:
        s.group_id = group.id
    db.flush()
    for old_gid in sorted(existing_gids):
        if old_gid != group.id:
            _cleanup_small_group(db, old_gid)
    db.commit()
    return group


def rename_group(db: Session, group_id: int, name: str) -> SourceGroup:
    group = _lock_group(db, group_id)
    group.name = _clean_group_name(name)
    db.commit()
    return group


def ungroup(db: Session, group_id: int) -> None:
    group = _lock_group(db, group_id)
    for s in db.scalars(select(Source).where(Source.group_id == group_id).order_by(Source.id).with_for_update()):
        s.group_id = None
    db.delete(group)
    db.commit()


def remove_from_group(db: Session, group_id: int, source_id: int) -> SourceGroup | None:
    """Remove `source_id` from `group_id`. Dissolves the group if fewer than two members remain."""
    group = _lock_group(db, group_id)
    source = db.scalars(select(Source).where(Source.id == source_id).with_for_update()).first()
    if source is None:
        raise KeyError(f"there is no source {source_id}")
    if source.group_id != group_id:
        raise ValueError(f"{source.name} is not in group {group.name}")
    source.group_id = None
    db.flush()
    dissolved = _cleanup_small_group(db, group_id)
    db.commit()
    return None if dissolved else group


def all_sources(db: Session) -> list[Source]:
    """Every source, oldest first."""
    return list(db.scalars(select(Source).order_by(Source.id)))


def count(db: Session) -> int:
    """How many sources there are (the System page shows it)."""
    return db.scalar(select(func.count()).select_from(Source)) or 0
