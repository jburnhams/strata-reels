"""Direct clip downloads (chapter, scene or shot) cut frame-exactly from the source file via
`strata_python.render.stream_smart_cut` (stream-copying complete middle GOPs and re-encoding only partial edges).

This module only resolves a tape's chapter, scene or shot frame span from stored results and picks the downloaded
filename; container selection, smart-cut ffmpeg execution, streaming and process cleanup live in `strata_python.render`."""

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Literal

from sqlalchemy.orm import Session
from strata_python import media, mediatime, render

from app import chapters, jobs, scenes, shots, sources
from app.models import Source

Level = Literal["chapter", "scene", "shot"]


@dataclass(frozen=True)
class Clip:
    """A resolved span of a source file, ready to stream with `strata_python.render.stream_smart_cut`."""

    path: str
    span: mediatime.Span
    container: render.StreamContainer
    filename: str
    start_frame: int | None = None
    end_frame: int | None = None
    rate: mediatime.Rate | None = None


def _slug(text: str, *, limit: int = 60) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", text.strip()).strip("-").lower()
    return cleaned[:limit].rstrip("-")


def _safe_stem(name: str) -> str:
    stem, _ = os.path.splitext(name)
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")
    return cleaned or "tape"


def _resolve_item(db: Session, source: Source, level: Level, index: int) -> dict[str, Any]:
    if level == "chapter":
        grouped = chapters.current(db, source)
        if grouped is None:
            raise KeyError(f"{source.name} has no chapters yet")
        items: list[dict[str, Any]] = grouped.payload["chapters"]
        if index < 0 or index >= len(items):
            raise KeyError(f"{source.name} has no chapter {index + 1}")
        return items[index]
    if level == "scene":
        grouped = scenes.current(db, source)
        if grouped is None:
            raise KeyError(f"{source.name} has no scenes yet")
        items = grouped.payload["scenes"]
        if index < 0 or index >= len(items):
            raise KeyError(f"{source.name} has no scene {index + 1}")
        return items[index]
    cut = shots.current(db, source)
    if cut is None:
        raise KeyError(f"{source.name} has no shots yet")
    items = cut.payload["shots"]
    if index < 0 or index >= len(items):
        raise KeyError(f"{source.name} has no shot {index + 1}")
    return items[index]


def _item_frames(item: dict[str, Any], rate: mediatime.Rate | None) -> tuple[int | None, int | None]:
    if "start_frame" in item and "end_frame" in item:
        return int(item["start_frame"]), int(item["end_frame"])
    if rate is not None:
        return (
            rate.frame_at(rate.snap(mediatime.rational(item["start"]))),
            rate.frame_at(rate.snap(mediatime.rational(item["end"]))),
        )
    return None, None


def resolve_frame_span(
    db: Session, source: Source, level: Level, index: int
) -> tuple[int | None, int | None, Fraction, Fraction]:
    """Resolve `level` `index` (0-based) of `source` into `(start_frame, end_frame, start_s, end_s)` in source-relative
    coordinates."""
    item = _resolve_item(db, source, level, index)
    start, end = mediatime.rational(item["start"]), mediatime.rational(item["end"])
    if end <= start:
        raise ValueError(f"{level} {index + 1} has an empty span")
    sf, ef = _item_frames(item, sources.video_rate(source))
    return sf, ef, start, end


def resolve_span(db: Session, source: Source, level: Level, index: int) -> tuple[Fraction, Fraction]:
    """Resolve `level` `index` (0-based) of `source` into `(start, end)` in source-relative seconds."""
    _, _, start, end = resolve_frame_span(db, source, level, index)
    return start, end


def resolve(db: Session, source: Source, level: Level, index: int) -> Clip:
    """Resolve `level` `index` (0-based) of `source` into a `Clip`, checking the source file is still intact.
    KeyError when the analysis step has not run or the index is out of range; FileNotFoundError / ValueError when the
    source file is missing, changed or has an empty span."""
    stem = _safe_stem(source.name)
    item = _resolve_item(db, source, level, index)
    if level == "chapter":
        title = chapters.titles(db, source).get(item["start"])
        if title is None:
            named = chapters.current_names(db, source).get(item["start"])
            if named is not None:
                title = str(named.payload["name"]["title"])
        slug = _slug(title) if title else ""
        base = f"{stem}-chapter-{index + 1}-{slug}" if slug else f"{stem}-chapter-{index + 1}"
    elif level == "scene":
        base = f"{stem}-scene-{index + 1}"
    else:
        base = f"{stem}-shot-{index + 1}"

    start, end = mediatime.rational(item["start"]), mediatime.rational(item["end"])
    if end <= start:
        raise ValueError(f"{level} {index + 1} has an empty span")
    rate = sources.video_rate(source)
    rel_sf, rel_ef = _item_frames(item, rate)
    base_frame, _ = sources.clip_frame_bounds(source)
    abs_sf = (base_frame + rel_sf) if rel_sf is not None else None
    abs_ef = (base_frame + rel_ef) if rel_ef is not None else None
    if rate is not None and abs_sf is not None and abs_ef is not None:
        start, end = rate.time_of(abs_sf), rate.time_of(abs_ef)
    elif source.clip_start:
        off, _ = sources.clip_exact_bounds(source)
        start, end = start + off, end + off
    jobs.same_footage(source.path, source.fingerprint)
    container = render.stream_container(media.Probe.from_json(source.path, source.probe))
    return Clip(
        path=source.path,
        span=mediatime.Span(start, end),
        container=container,
        filename=f"{base}.{container.ext}",
        start_frame=abs_sf,
        end_frame=abs_ef,
        rate=rate,
    )


def open_stream(clip: Clip) -> Iterator[bytes]:
    """Stream `clip` frame-exactly via `render.stream_smart_cut` (falling back to `render.stream_copy` if frame bounds
    are unavailable)."""
    if clip.start_frame is not None and clip.end_frame is not None and clip.rate is not None:
        _, chunks = render.stream_smart_cut(
            clip.path,
            clip.start_frame,
            clip.end_frame,
            rate=clip.rate,
            container=clip.container,
        )
        return chunks
    _, chunks = render.stream_copy(clip.path, clip.span, container=clip.container)
    return chunks
