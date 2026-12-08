"""The fix for each shot's colour (overview §6b): a few frames of every shot go to strata-models' `colour-estimate`, and what comes back
(levels, white balance, saturation, each bounded) is kept as a result on the tape, one grade per shot.

Why per shot and why on the tape: light, the camera's own white balance and the tape's wear change at every cut, so a shot is the longest
span with one fix, and the fix belongs to the footage, not to any project that uses it (Jonathan, 2026-12-07). The look laid over it is the
project's (`looks.py`). The frames are the shot's keyframes (`shots.keyframes`: one per `every_s` of the shot, so a long shot has several and
a short one has one), no new pictures are made. A black shot is not asked about and has no grade.

The person can say "leave this shot as it was" (an override on the tape, `LEAVE`), and the render then uses no fix for it; the stored result
is not touched, so a re-run of the estimator never loses the person's word.

The render needs the fix as spans: `spans` cuts a clip at the shot boundaries it crosses (a clip is a scene's worth of shots, and each shot
has its own grade), each piece with the grade to apply (None for none), in frames of the tape so the cut is exact."""

import dataclasses
from fractions import Fraction
from typing import Any

from pydantic import Field
from sqlalchemy.orm import Session
from strata_python import grade as colour
from strata_python import mediatime
from strata_python.clients import models as sm
from strata_python.contracts import ApiModel

from app import derived, overrides, results, shots
from app.models import Override, Result, Source

ROLE = "colour-estimate"
VERSION = (
    "1"  # this module's own recipe (how frames are chosen and the answer stored); the estimator's is in its provenance
)
LEAVE = "colour-leave"  # an override on the tape: {"at": a shot's start frame, "leave": True}: no fix for that shot
IDENTITY = {"black": 0.0, "white": 1.0, "gain": [1.0, 1.0, 1.0], "saturation": 1.0}


def parameters(keys: Result) -> dict[str, Any]:
    return {"keyframes": keys.cache_key, "version": VERSION}


def find_grades(db: Session, source: Source, *, job_id: int | None = None) -> tuple[Result, bool]:
    """A grade for every shot of the tape, asked of strata-models unless the same request is stored. KeyError before the
    keyframes are made."""
    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet")
    found = shots.current(db, source)
    if found is None:
        raise KeyError(f"{source.name} has no shots yet: its colour waits for the keyframes job")
    keys = shots.keyframes_of(db, source, found)
    params = parameters(keys)
    now = sm.role_settings(ROLE)
    if now is not None:
        planned = results.Provenance(role=ROLE, model=now.model, settings_hash=now.settings_hash)
        stored = results.find(db, results.cache_key("colour", [source.sha256], planned, params))
        if stored is not None:
            return stored, False
    folder = derived.path_of(keys)
    frames = {int(f["frame"]): str(f["name"]) for f in keys.payload["frames"]}
    order = sorted(frames)
    asked: list[dict[str, Any]] = []
    for shot in found.payload["shots"]:
        names = [frames[n] for n in shots.frames_in(shot, order)]
        asked.append({"shot": shot, "paths": [] if shot["black"] else [f"{folder}/{n}" for n in names]})
    results.release(db)
    todo = [a for a in asked if a["paths"]]
    answer, served = sm.run_with_provenance(ROLE, {"shots": [a["paths"] for a in todo]}, shots.APP, priority="low")
    each = list(answer.get("shots", []))
    if len(each) != len(todo):
        raise sm.JobFailed(f"strata-models graded {len(each)} of {len(todo)} shots")
    by_start = {int(a["shot"]["start_frame"]): e for a, e in zip(todo, each, strict=True)}
    payload = {
        "shots": [
            {
                "start_frame": int(a["shot"]["start_frame"]),
                "end_frame": int(a["shot"]["end_frame"]),
                "grade": _grade(by_start.get(int(a["shot"]["start_frame"]))),
                "frames": int(by_start.get(int(a["shot"]["start_frame"]), {}).get("frames", 0)),
                "dominant": by_start.get(int(a["shot"]["start_frame"]), {}).get("dominant"),
            }
            for a in asked
        ]
    }
    return results.record(
        db,
        source,
        "colour",
        results.Provenance.of(ROLE, dataclasses.asdict(served)),
        inputs=[source.sha256],
        parameters=params,
        payload=payload,
        job_id=job_id,
    )


class GradeOut(ApiModel):
    black: float
    white: float
    gain: list[float] = Field(description="red, green and blue multipliers (white balance)")
    saturation: float


class ShotColour(ApiModel):
    """One shot's colour fix and whether the person has said to leave the shot as it was."""

    start_frame: int
    end_frame: int
    start: float = Field(description="seconds on the tape")
    end: float
    grade: GradeOut
    frames: int = Field(description="how many keyframes the estimate was made from")
    left: bool = Field(description="the person left this shot as it was: the render applies no fix to it")


def shots_of(db: Session, source: Source) -> list[ShotColour]:
    """The tape's colour fixes in time order (none before the colour step has run), with the person's word on each."""
    found = shots.current(db, source)
    graded = current(db, source)
    if found is None or graded is None:
        return []
    rate = mediatime.Rate.parse(found.payload["rate"])
    skip = _left(db, source)
    return [
        ShotColour(
            start_frame=int(x["start_frame"]),
            end_frame=int(x["end_frame"]),
            start=float(rate.time_of(int(x["start_frame"]))),
            end=float(rate.time_of(int(x["end_frame"]))),
            grade=GradeOut(**x["grade"]),
            frames=int(x["frames"]),
            left=int(x["start_frame"]) in skip,
        )
        for x in graded.payload["shots"]
    ]


def _grade(item: dict[str, Any] | None) -> dict[str, Any]:
    """The grade strata-models answered for a shot, checked as the render's `Grade` would; the identity when it gave none
    (a black shot) or one the render would refuse."""
    if item is None:
        return dict(IDENTITY)
    try:
        g = item["grade"]
        _as_grade(g)
    except (KeyError, TypeError, ValueError):
        return dict(IDENTITY)
    return {"black": g["black"], "white": g["white"], "gain": list(g["gain"]), "saturation": g["saturation"]}


def _as_grade(g: dict[str, Any]) -> colour.Grade:
    r, gr, b = (float(x) for x in g["gain"])  # ValueError unless there are three
    return colour.Grade(
        black=float(g["black"]), white=float(g["white"]), gain=(r, gr, b), saturation=float(g["saturation"])
    )


def current(db: Session, source: Source) -> Result | None:
    """The tape's grades, if they were made from the keyframes of the shots as they are now. A re-cut (new shots) or a
    re-run keyframes step leaves the old grades on the wrong boundaries, so they count as none until the colour step has run
    again (the render then uses no fix, and says so in its key)."""
    found = shots.current(db, source)
    if found is None:
        return None
    try:
        keys = shots.keyframes_of(db, source, found)
    except KeyError:
        return None
    return next(
        (
            r
            for r in results.current(db, source, "colour")
            if r.span_start is None and r.parameters.get("keyframes") == keys.cache_key
        ),
        None,
    )


def _left(db: Session, source: Source) -> set[int]:
    return {int(o.value["at"]) for o in overrides.active(db, "tape", source.id) if o.kind == LEAVE}


def leave(db: Session, source: Source, start_frame: int, leave_it: bool, *, author: str) -> None:
    """Say a shot (named by its first frame) is left as it was (True), or is fixed again (False). KeyError for a start that
    is not a shot's; saying the same again changes nothing."""
    found = shots.current(db, source)
    if found is None or start_frame not in {int(s["start_frame"]) for s in found.payload["shots"]}:
        raise KeyError(f"there is no shot starting at frame {start_frame}")
    old: Override | None = next(
        (o for o in overrides.active(db, "tape", source.id) if o.kind == LEAVE and int(o.value["at"]) == start_frame),
        None,
    )
    if leave_it and old is None:
        overrides.add(db, "tape", source.id, LEAVE, {"at": start_frame, "leave": True}, author=author)
    elif not leave_it and old is not None:
        overrides.withdraw(db, old)


@dataclasses.dataclass(frozen=True)
class Piece:
    """A stretch of a clip inside one shot, in seconds on the tape, and the grade to apply to it."""

    start: Fraction
    end: Fraction
    grade: colour.Grade | None


def spans(db: Session, source: Source, start: Fraction, end: Fraction, *, fix: bool) -> list[Piece]:
    """`[start, end)` (seconds on the tape) cut at the shot boundaries inside it (on frame starts), each piece with its
    shot's grade; the first piece starts at `start` and the last ends at `end` exactly. One piece with no grade when `fix`
    is off, the tape has none yet, or there are no shots. Adjacent pieces with the same grade are joined, so a clip across
    shots that need the same fix stays one cut."""
    whole = [Piece(start, end, None)]
    found = shots.current(db, source)
    graded = current(db, source)
    if not fix or found is None or graded is None:
        return whole
    rate = mediatime.Rate.parse(found.payload["rate"])
    a, b = rate.frame_at(start), max(rate.frame_at(end - Fraction(1, 10**9)) + 1, rate.frame_at(start) + 1)
    skip = _left(db, source)
    out: list[Piece] = []
    for s in graded.payload["shots"]:
        x, y = max(a, int(s["start_frame"])), min(b, int(s["end_frame"]))
        if y <= x:
            continue
        g = None if int(s["start_frame"]) in skip else _as_grade(s["grade"])
        g = None if g is not None and g.is_identity else g
        if out and out[-1].grade == g:
            out[-1] = Piece(out[-1].start, rate.time_of(y), g)
        else:
            out.append(Piece(rate.time_of(x), rate.time_of(y), g))
    if not out:
        return whole
    out[0] = dataclasses.replace(out[0], start=start)
    out[-1] = dataclasses.replace(out[-1], end=end)
    return out
