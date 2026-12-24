"""Hierarchical capture-date overrides for a tape: video -> chapter -> scene -> cut.

Every override is stored append-only in `overrides` on `target_kind="tape"` keyed by the chapter/scene/cut start
timestamp (`at`), matching `chapters.rename` so regrouping never misassigns a date. Reading resolves the most
specific override (`cut` -> `scene` -> `chapter` -> `video`) and reports `inherited_from` so the UI and downstream
restoration know where the effective date came from."""

from __future__ import annotations

import datetime
import re
from typing import Any, Literal, cast

from sqlalchemy.orm import Session
from strata_python.contracts import ApiModel

from app import overrides, scenes, shots
from app.models import Override, Source

DateLevel = Literal["video", "chapter", "scene", "cut"]

VIDEO_DATE = "capture-date"
CHAPTER_DATE = "chapter-capture-date"
SCENE_DATE = "scene-capture-date"
CUT_DATE = "cut-capture-date"

LEVEL_KIND: dict[DateLevel, str] = {
    "video": VIDEO_DATE,
    "chapter": CHAPTER_DATE,
    "scene": SCENE_DATE,
    "cut": CUT_DATE,
}
VALID_PRECISIONS = frozenset({"year", "month", "day", "circa"})
_DATE_RE = re.compile(r"^\d{4}(?:-\d{2}(?:-\d{2})?)?$")


class EffectiveDate(ApiModel):
    """A capture date at one level of a tape, with which level it came from."""

    date: str
    precision: str
    source: str = "human"
    inherited_from: DateLevel


def normalise(date: str, precision: str | None) -> tuple[str, str]:
    """Validate and normalise a partial ISO date (`YYYY`, `YYYY-MM`, `YYYY-MM-DD`) and precision."""
    clean = date.strip()
    if not _DATE_RE.match(clean):
        raise ValueError(f"capture date must be YYYY, YYYY-MM or YYYY-MM-DD, not {date!r}")
    parts = [int(p) for p in clean.split("-")]
    year = parts[0]
    if not (1800 <= year <= 2200):
        raise ValueError(f"capture year {year} out of range")
    if len(parts) >= 2 and not (1 <= parts[1] <= 12):
        raise ValueError(f"capture month {parts[1]} out of range")
    if len(parts) == 3:
        datetime.date(year, parts[1], parts[2])
    inferred = "year" if len(parts) == 1 else ("month" if len(parts) == 2 else "day")
    prec = (precision or inferred).strip().lower()
    if prec not in VALID_PRECISIONS:
        raise ValueError(f"precision must be one of {sorted(VALID_PRECISIONS)}, not {precision!r}")
    return clean, prec


def to_timestamp(date: str) -> float:
    """UTC midpoint timestamp for a canonical partial ISO date (`YYYY` -> Jul 1, `YYYY-MM` -> 15th, `YYYY-MM-DD` -> day)."""
    parts = [int(p) for p in date.strip().split("-")]
    year = parts[0]
    month = parts[1] if len(parts) >= 2 else 7
    day = parts[2] if len(parts) >= 3 else (15 if len(parts) == 2 else 1)
    return datetime.datetime(year, month, day, tzinfo=datetime.UTC).timestamp()


def _as_effective(val: dict[str, Any], level: DateLevel) -> EffectiveDate | None:
    raw_date = val.get("date")
    if not isinstance(raw_date, str) or not raw_date.strip():
        return None
    prec = str(val.get("precision") or ("day" if len(raw_date) == 10 else "month" if len(raw_date) == 7 else "year"))
    src = str(val.get("source") or "human")
    return EffectiveDate(date=raw_date, precision=prec, source=src, inherited_from=level)


def video_date(db: Session, source: Source) -> EffectiveDate | None:
    """The video-level capture date override, or None."""
    active = [o for o in overrides.active(db, "tape", source.id) if o.kind == VIDEO_DATE and isinstance(o.value, dict)]
    if not active:
        return None
    return _as_effective(active[-1].value, "video")


def _said_at(db: Session, source: Source, kind: str) -> dict[str, Override]:
    out: dict[str, Override] = {}
    for o in overrides.active(db, "tape", source.id):
        raw: Any = o.value
        if o.kind == kind and isinstance(raw, dict):
            val = cast("dict[str, Any]", raw)
            at = val.get("at")
            if isinstance(at, str):
                out[at] = o
    return out


def level_dates(db: Session, source: Source, level: Literal["chapter", "scene", "cut"]) -> dict[str, EffectiveDate]:
    """Active capture-date overrides at `level`, keyed by the start timestamp string (`at`)."""
    out: dict[str, EffectiveDate] = {}
    for at, o in _said_at(db, source, LEVEL_KIND[level]).items():
        eff = _as_effective(o.value, level)
        if eff is not None:
            out[at] = eff
    return out


def resolve(
    video: EffectiveDate | None,
    chapter: EffectiveDate | None = None,
    scene: EffectiveDate | None = None,
    cut: EffectiveDate | None = None,
) -> EffectiveDate | None:
    """Most specific capture date along the hierarchy: cut -> scene -> chapter -> video."""
    return cut or scene or chapter or video


def _put_at(
    db: Session,
    source: Source,
    kind: str,
    at: str,
    date: str | None,
    precision: str | None,
    *,
    author: str,
) -> EffectiveDate | None:
    old = _said_at(db, source, kind).get(at)
    if date is None or not date.strip():
        if old is not None:
            overrides.withdraw(db, old)
        return None
    clean, prec = normalise(date, precision)
    value = {"at": at, "date": clean, "precision": prec, "source": "human"}
    if old is None:
        overrides.add(db, "tape", source.id, kind, value, author=author)
    elif old.value != value:
        overrides.change(db, old, value, author=author)
    level: DateLevel = "chapter" if kind == CHAPTER_DATE else ("scene" if kind == SCENE_DATE else "cut")
    return EffectiveDate(date=clean, precision=prec, source="human", inherited_from=level)


def set_chapter_date(
    db: Session,
    source: Source,
    scene_index: int,
    date: str | None,
    precision: str | None = None,
    *,
    author: str,
) -> EffectiveDate | None:
    """Set or clear the capture date override for the chapter starting at `scene_index`."""
    from app import chapters

    grouped = chapters.current(db, source)
    if grouped is None:
        raise KeyError(f"{source.name} has no chapters yet")
    starts = {int(c["scenes"][0]): str(c["start"]) for c in grouped.payload["chapters"]}
    if scene_index not in starts:
        raise ValueError(f"no chapter starts at scene {scene_index + 1} now")
    res = _put_at(db, source, CHAPTER_DATE, starts[scene_index], date, precision, author=author)
    from app import people

    people._sync_capture_date_to_store(db, source, people.capture_date_of(db, source))  # pyright: ignore[reportPrivateUsage]
    return res


def set_scene_date(
    db: Session,
    source: Source,
    scene_index: int,
    date: str | None,
    precision: str | None = None,
    *,
    author: str,
) -> EffectiveDate | None:
    """Set or clear the capture date override for scene `scene_index`."""
    grouped = scenes.current(db, source)
    if grouped is None:
        raise KeyError(f"{source.name} has no scenes yet")
    found = grouped.payload["scenes"]
    if not 0 <= scene_index < len(found):
        raise ValueError(f"scene {scene_index + 1} is out of range (1..{len(found)})")
    at = str(found[scene_index]["start"])
    res = _put_at(db, source, SCENE_DATE, at, date, precision, author=author)
    from app import people

    people._sync_capture_date_to_store(db, source, people.capture_date_of(db, source))  # pyright: ignore[reportPrivateUsage]
    return res


def set_cut_date(
    db: Session,
    source: Source,
    shot_index: int,
    date: str | None,
    precision: str | None = None,
    *,
    author: str,
) -> EffectiveDate | None:
    """Set or clear the capture date override for cut (shot) `shot_index`."""
    found = shots.current(db, source)
    if found is None:
        raise KeyError(f"{source.name} has no shots yet")
    all_shots = found.payload["shots"]
    if not 0 <= shot_index < len(all_shots):
        raise ValueError(f"shot {shot_index + 1} is out of range (1..{len(all_shots)})")
    at = str(all_shots[shot_index]["start"])
    res = _put_at(db, source, CUT_DATE, at, date, precision, author=author)
    from app import people

    people._sync_capture_date_to_store(db, source, people.capture_date_of(db, source))  # pyright: ignore[reportPrivateUsage]
    return res


def effective_by_shot(db: Session, source: Source) -> dict[int, EffectiveDate | None]:
    """Resolve the effective capture date (cut -> scene -> chapter -> video) for every shot index on `source`."""
    vdate = video_date(db, source)
    c_dates = level_dates(db, source, "chapter")
    s_dates = level_dates(db, source, "scene")
    k_dates = level_dates(db, source, "cut")
    cut_res = shots.current(db, source)
    if cut_res is None:
        return {}
    all_shots: list[dict[str, Any]] = cut_res.payload["shots"]
    grouped_scenes = scenes.current(db, source)
    from app import chapters

    grouped_chapters = chapters.current(db, source)

    scene_for_shot: dict[int, tuple[int, str]] = {}
    if grouped_scenes is not None:
        for si, sc in enumerate(grouped_scenes.payload["scenes"]):
            for sh in sc["shots"]:
                scene_for_shot[int(sh)] = (si, str(sc["start"]))

    chapter_for_scene: dict[int, str] = {}
    if grouped_chapters is not None:
        for ch in grouped_chapters.payload["chapters"]:
            for si in ch["scenes"]:
                chapter_for_scene[int(si)] = str(ch["start"])

    out: dict[int, EffectiveDate | None] = {}
    for sh_idx, sh in enumerate(all_shots):
        k_d = k_dates.get(str(sh["start"]))
        sc_info = scene_for_shot.get(sh_idx)
        s_d = s_dates.get(sc_info[1]) if sc_info is not None else None
        ch_at = chapter_for_scene.get(sc_info[0]) if sc_info is not None else None
        c_d = c_dates.get(ch_at) if ch_at is not None else None
        out[sh_idx] = resolve(vdate, c_d, s_d, k_d)
    return out
