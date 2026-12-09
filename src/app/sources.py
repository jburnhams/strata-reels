"""Footage in: add a file as a source, and list them (milestone R1 step 1, docs/implementation-plan.md).

A source is a video, a sound recording or a still picture (`kind_of`), told apart by what ffprobe finds in it, never by the file's
extension. The tape pipeline is built for video: a sound runs only the stages that read sound, and a still only the hash and its own colour (jobs.py).

Adding reads the file and never writes it: the fingerprint (size and SHA-256 of both ends, seconds even for a tape of several GB) says which
footage it is, and ffprobe says what is in it. A file whose fingerprint is already a source is that source: its path is brought up to date
(the tape was moved) and nothing else changes, so adding is safe to repeat. A file ffprobe cannot read, or one with no video, is refused with
ffprobe's reason, before anything is stored."""

import datetime
import os
from collections.abc import Callable
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from strata_python import files, media
from strata_python.contracts import ApiModel

from app.models import Source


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
            id=s.id, name=s.name, kind=kind, path=s.path, size=s.size, duration=s.duration, video=video, added=added
        )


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
    found = by_fingerprint(db, fingerprint)
    if found is not None:
        if found.path != path:
            found.path, found.name = path, os.path.basename(path)
            db.commit()
        return found, False
    try:
        info = probe(path)
    except media.MediaError as e:
        raise SourceError(f"{os.path.basename(path)} is not footage ffprobe can read: {e}") from e
    if _picture(info) is None and info.audio is None:
        raise SourceError(f"{os.path.basename(path)} has no picture or sound")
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
    return db.scalars(select(Source).where(Source.fingerprint == fingerprint)).first()


def all_sources(db: Session) -> list[Source]:
    """Every source, oldest first."""
    return list(db.scalars(select(Source).order_by(Source.id)))


def count(db: Session) -> int:
    """How many sources there are (the System page shows it)."""
    return db.scalar(select(func.count()).select_from(Source)) or 0
