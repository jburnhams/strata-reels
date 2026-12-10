"""Measured camera motion tracks (overview §6d): a video tape's handheld shake measured by strata-models'
`camera-motion` role and stored as an append-only `Result` on the tape (`kind = "motion"`), so a `camera`
filter on any project's timeline can replay that clip's shake on a still or another shot.

Why on the tape: the motion belongs to the footage itself, not to any project; each tape keeps its latest
measured track, reused without re-running the model when the tape's SHA-256, strata-models' settings hash,
and `(start, seconds, highpass)` match. The stored track is validated against
`strata_python.effects.camera.MotionTrack` so the timeline editor can pass it straight into `camera`'s
`motion` param."""

from __future__ import annotations

import dataclasses
import math
from typing import Any

from pydantic import Field
from sqlalchemy.orm import Session
from strata_python.clients import models as sm
from strata_python.contracts import ApiModel
from strata_python.effects import camera as camera_fx

from app import jobs, projects, results, shots, sources
from app.models import Project, Result, Source

ROLE = "camera-motion"
KIND = "motion"
VERSION = "1"
DEFAULT_SECONDS = 30.0
MAX_SECONDS = 120.0
DEFAULT_HIGHPASS = 1.0


class MotionOut(ApiModel):
    """A measured camera motion track stored on a video source, ready to hand to `camera`'s `motion` param."""

    source_id: int
    source_name: str
    frames: int
    rate: float
    seconds: float
    peak: dict[str, float] = Field(description="largest absolute dx, dy, zoom and roll in the track")
    lost: int = Field(description="steps where too few features matched and motion held")
    clipped: bool = Field(description="whether any step was clipped to MotionTrack's limits")
    track: dict[str, Any] = Field(description="MotionTrack dict {rate, dx, dy, zoom, roll} for the camera filter")


class MotionSourceOut(ApiModel):
    """One video source of a project, with its stored motion track if it has been measured."""

    source_id: int
    name: str
    measured: bool
    motion: MotionOut | None = None


def current(db: Session, source: Source) -> Result | None:
    """The latest stored motion track for `source`, or None before it has been measured."""
    found = results.current(db, source, KIND)
    return found[0] if found else None


def _track_dict(payload: dict[str, Any]) -> dict[str, Any]:
    mt = camera_fx.MotionTrack(
        rate=float(payload["rate"]),
        dx=tuple(float(x) for x in payload["dx"]),
        dy=tuple(float(x) for x in payload["dy"]),
        zoom=tuple(float(x) for x in payload.get("zoom") or ()),
        roll=tuple(float(x) for x in payload.get("roll") or ()),
    )
    return {
        "rate": mt.rate,
        "dx": list(mt.dx),
        "dy": list(mt.dy),
        "zoom": list(mt.zoom),
        "roll": list(mt.roll),
    }


def out(source: Source, result: Result) -> MotionOut:
    """Format a stored `motion` result for the API."""
    p = result.payload
    track = _track_dict(p)
    raw_peak: dict[str, Any] = p.get("peak") or {}
    peak = {k: round(float(raw_peak.get(k, 0.0)), 4) for k in ("dx", "dy", "zoom", "roll")}
    return MotionOut(
        source_id=source.id,
        source_name=source.name,
        frames=int(p.get("frames", len(track["dx"]))),
        rate=float(track["rate"]),
        seconds=round(float(p.get("seconds", len(track["dx"]) / track["rate"])), 2),
        peak=peak,
        lost=int(p.get("lost", 0)),
        clipped=bool(p.get("clipped", False)),
        track=track,
    )


def measure(
    db: Session,
    source: Source,
    *,
    start: float = 0.0,
    seconds: float = DEFAULT_SECONDS,
    highpass: float = DEFAULT_HIGHPASS,
    job_id: int | None = None,
) -> tuple[Result, bool]:
    """Measure `source`'s camera motion via strata-models' `camera-motion` role and store it as a tape result,
    returning `(result, is_new)`. ValueError for a non-video, unhashed source, or out-of-range parameters."""
    if sources.kind(source) != "video":
        raise ValueError(f"{source.name} is not a video: camera motion is measured from video footage")
    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet")
    if not (math.isfinite(start) and start >= 0.0):
        raise ValueError("start must be 0 or greater")
    if not (math.isfinite(seconds) and 0.0 < seconds <= MAX_SECONDS):
        raise ValueError(f"seconds must be between 0 and {MAX_SECONDS:g}")
    if not (math.isfinite(highpass) and highpass >= 0.0):
        raise ValueError("highpass must be 0 or greater")

    params: dict[str, Any] = {
        "start": round(float(start), 3),
        "seconds": round(float(seconds), 3),
        "highpass": round(float(highpass), 3),
        "version": VERSION,
    }
    now = sm.role_settings(ROLE)
    if now is not None:
        planned = results.Provenance(role=ROLE, model=now.model, settings_hash=now.settings_hash)
        stored = results.find(db, results.cache_key(KIND, [source.sha256], planned, params))
        if stored is not None:
            return stored, False

    if source.duration is not None:
        if start >= source.duration:
            raise ValueError(f"start {start:.2f}s is past the end of {source.name} ({source.duration:.2f}s)")
        seconds = min(seconds, source.duration - start)
    jobs.same_footage(source.path, source.fingerprint)
    path = source.path
    file_start = start + (source.clip_start or 0.0)
    results.release(db)
    answer, served = sm.run_with_provenance(
        ROLE,
        {"path": path, "start": file_start, "seconds": seconds, "highpass": highpass},
        shots.APP,
        priority="high",
    )
    track = _track_dict(answer)  # validate against MotionTrack before storing
    raw_peak: dict[str, Any] = answer.get("peak") or {}
    payload: dict[str, Any] = {
        "rate": track["rate"],
        "frames": int(answer.get("frames", len(track["dx"]))),
        "dx": track["dx"],
        "dy": track["dy"],
        "zoom": track["zoom"],
        "roll": track["roll"],
        "peak": {k: float(raw_peak.get(k, 0.0)) for k in ("dx", "dy", "zoom", "roll")},
        "lost": int(answer.get("lost", 0)),
        "clipped": bool(answer.get("clipped", False)),
        "seconds": float(answer.get("seconds", len(track["dx"]) / track["rate"])),
    }
    return results.record(
        db,
        source,
        KIND,
        results.Provenance.of(ROLE, dataclasses.asdict(served)),
        inputs=[source.sha256],
        parameters=params,
        payload=payload,
        job_id=job_id,
    )


def project_sources(db: Session, project: Project) -> list[MotionSourceOut]:
    """Every video source in `project`, with its stored motion track if measured."""
    items: list[MotionSourceOut] = []
    for src in projects.members(db, project):
        if sources.kind(src) != "video":
            continue
        res = current(db, src)
        items.append(
            MotionSourceOut(
                source_id=src.id,
                name=src.name,
                measured=res is not None,
                motion=None if res is None else out(src, res),
            )
        )
    return items
