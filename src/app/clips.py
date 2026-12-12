"""Direct clip downloads (chapter, scene or shot) streamed straight from the source file via `strata_python.render.stream_copy`.

This module only resolves a tape's chapter, scene or shot span from stored results and picks the downloaded filename;
container selection (fragmented MP4 vs Matroska), ffmpeg `-c copy` streaming and process cleanup live in
`strata_python.render`."""

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Literal

from sqlalchemy.orm import Session
from strata_python import media, mediatime, render

from app import chapters, jobs, scenes, shots
from app.models import Source

Level = Literal["chapter", "scene", "shot"]


@dataclass(frozen=True)
class Clip:
    """A resolved span of a source file, ready to stream with `strata_python.render.stream_copy`."""

    path: str
    span: mediatime.Span
    container: render.StreamContainer
    filename: str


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


def resolve_span(db: Session, source: Source, level: Level, index: int) -> tuple[Fraction, Fraction]:
    """Resolve `level` `index` (0-based) of `source` into `(start, end)` in source-relative seconds."""
    item = _resolve_item(db, source, level, index)
    start, end = mediatime.rational(item["start"]), mediatime.rational(item["end"])
    if end <= start:
        raise ValueError(f"{level} {index + 1} has an empty span")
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
    if source.clip_start:
        off = mediatime.rational(f"{source.clip_start:.6f}")
        start, end = start + off, end + off
    jobs.same_footage(source.path, source.fingerprint)
    container = render.stream_container(media.Probe.from_json(source.path, source.probe))
    return Clip(
        path=source.path,
        span=mediatime.Span(start, end),
        container=container,
        filename=f"{base}.{container.ext}",
    )


def open_stream(clip: Clip) -> Iterator[bytes]:
    """Stream `clip` directly from ffmpeg with `-c copy`."""
    _, chunks = render.stream_copy(clip.path, clip.span, container=clip.container)
    return chunks
