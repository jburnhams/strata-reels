"""A project's timeline (overview §6d): its saved revisions, and adding a chapter, scene or shot of any of the project's tapes.

The document and its pure edits are `timeline_doc`; this module stores them. A save names the revision it was made on and wins only
if that is still the newest (`Conflict`, a 409, otherwise), under the timeline's row lock, so two tabs never overwrite each other.
Each save is its own immutable row, so the rows are the undo history. Chapters, scenes and shots are read from the tape's results
as the browser shows them; what they are at the moment of adding is copied onto the timeline as exact ranges, so a later regrouping
of the tape does not move what is already cut."""

import copy
import datetime
from fractions import Fraction
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from strata_python import mediatime
from strata_python.contracts import ApiModel
from strata_python.db.writes import lock_row
from strata_python.tasks import Conflict

from app import chapters, projects, scenes, shots, sources, timeline_doc
from app.models import Project, Source, Timeline, TimelineRevision

Kind = Literal["chapter", "scene", "shot", "source"]
LABEL_CHARS = 200  # the column's width: a long file or group name is kept whole in the document, shortened only in the history's words


def _fit(label: str) -> str:
    return label if len(label) <= LABEL_CHARS else label[: LABEL_CHARS - 1] + "…"


class StepOut(ApiModel):
    """One saved state of the timeline (named apart from reels' `RevisionOut`: the API schema names must be unique)."""

    id: int
    base_id: int | None
    author: str
    label: str
    duration: str = Field(description="exact seconds (mediatime text)")
    duration_seconds: float
    created: datetime.datetime


class TimelineOut(ApiModel):
    """The timeline as the editor loads it: the newest revision's document, or an empty one before the first edit."""

    project_id: int
    revision: int | None = Field(description="the id to name as `base` when saving; None before the first save")
    label: str | None
    duration_seconds: float
    doc: dict[str, Any]


def _utc(t: datetime.datetime) -> datetime.datetime:
    return t.replace(tzinfo=datetime.UTC) if t.tzinfo is None else t.astimezone(datetime.UTC)


def _timeline(db: Session, project: Project) -> Timeline | None:
    return db.scalars(select(Timeline).where(Timeline.project_id == project.id)).first()


def head(db: Session, project: Project) -> TimelineRevision | None:
    """The newest saved revision, None before the first save."""
    tl = _timeline(db, project)
    if tl is None:
        return None
    return db.scalars(
        select(TimelineRevision).where(TimelineRevision.timeline_id == tl.id).order_by(TimelineRevision.id.desc())
    ).first()


def get(db: Session, project: Project) -> TimelineOut:
    rev = head(db, project)
    doc = timeline_doc.empty() if rev is None else rev.doc
    return TimelineOut(
        project_id=project.id,
        revision=None if rev is None else rev.id,
        label=None if rev is None else rev.label,
        duration_seconds=float(timeline_doc.duration(doc)),
        doc=doc,
    )


def revisions(db: Session, project: Project) -> list[StepOut]:
    """Every saved state, newest first: the history an undo walks back through."""
    tl = _timeline(db, project)
    if tl is None:
        return []
    rows = db.scalars(
        select(TimelineRevision).where(TimelineRevision.timeline_id == tl.id).order_by(TimelineRevision.id.desc())
    )
    return [
        StepOut(
            id=r.id,
            base_id=r.base_id,
            author=r.author,
            label=r.label,
            duration=r.duration,
            duration_seconds=float(mediatime.rational(r.duration)),
            created=_utc(r.created),
        )
        for r in rows
    ]


def save(
    db: Session, project: Project, base: int | None, doc: dict[str, Any], *, label: str, author: str
) -> TimelineRevision:
    """Store `doc` as the timeline's next revision if `base` is still the newest (None for the first save). Conflict otherwise, and
    ValueError for a document that is not valid (`timeline_doc.check`)."""
    timeline_doc.check(doc)
    lock_row(db, Project, project.id)  # first: two first edits both see no timeline, and only one may make it
    tl = _timeline(db, project)
    if tl is None:
        tl = Timeline(project_id=project.id)
        db.add(tl)
        db.flush()
    lock_row(db, Timeline, tl.id)
    newest = db.scalars(
        select(TimelineRevision).where(TimelineRevision.timeline_id == tl.id).order_by(TimelineRevision.id.desc())
    ).first()
    if (None if newest is None else newest.id) != base:
        db.rollback()
        raise Conflict(
            "The timeline has changed since you loaded it: reload it and make the edit again.",
            payload={"current": None if newest is None else newest.id},
        )
    rev = TimelineRevision(
        timeline_id=tl.id,
        base_id=base,
        author=author,
        label=_fit(label),
        doc=doc,
        duration=mediatime.text(timeline_doc.duration(doc)),
    )
    db.add(rev)
    db.commit()
    return rev


def _tape(db: Session, project: Project, source_id: int) -> Source:
    for s in projects.members(db, project):
        if s.id == source_id:
            return s
    raise KeyError(f"source {source_id} is not in the project")


def ranges_of(db: Session, source: Source, kind: Kind, index: int) -> tuple[list[tuple[str, str]], str]:
    """The shots of chapter, scene or shot number `index` (from 0, as the browser numbers them), or the whole `source`
    (video or audio-only, needing no scenes), as exact `(start, end)` ranges in the source's time, and a name for what
    was added. KeyError before the tape's scenes exist or for a number it does not have."""
    if kind == "source":
        if sources.kind(source) not in ("video", "audio"):
            raise ValueError(f"{source.name} is not a video or audio source")
        if source.duration is None or source.duration <= 0:
            raise ValueError(f"{source.name} has no playable duration")
        return [("0", mediatime.text(Fraction(str(source.duration))))], source.name
    cut, grouped = shots.current(db, source), scenes.current(db, source)
    if cut is None or grouped is None or grouped.parameters.get("shots") != cut.cache_key:
        raise KeyError(f"{source.name} has no scenes yet: its shots cannot be added")
    every: list[dict[str, Any]] = cut.payload["shots"]
    scene_list: list[dict[str, Any]] = grouped.payload["scenes"]

    def of_scene(i: int) -> list[int]:
        if not 0 <= i < len(scene_list):
            raise KeyError(f"{source.name} has no scene {i}")
        return list(scene_list[i]["shots"])

    if kind == "shot":
        if not 0 <= index < len(every):
            raise KeyError(f"{source.name} has no shot {index}")
        picked, name = [index], f"{source.name}: shot {index + 1}"
    elif kind == "scene":
        picked, name = of_scene(index), f"{source.name}: scene {index + 1}"
    else:
        made = chapters.current(db, source)
        if made is None:
            raise KeyError(f"{source.name} has no chapters yet")
        if (
            made.parameters.get("scenes") != grouped.cache_key
        ):  # a regrouping landed between the two reads: its chapters count other scenes
            raise ValueError(f"{source.name} is being grouped again: try adding the chapter once that is done")
        listed: list[dict[str, Any]] = made.payload["chapters"]
        if not 0 <= index < len(listed):
            raise KeyError(f"{source.name} has no chapter {index}")
        picked = [k for i in listed[index]["scenes"] for k in of_scene(i)]
        name = chapters.titles(db, source).get(listed[index]["start"]) or f"{source.name}: chapter {index + 1}"
    return [(every[k]["start"], every[k]["end"]) for k in picked], name


def add(
    db: Session,
    project: Project,
    base: int | None,
    *,
    source_id: int,
    kind: Kind,
    index: int = 0,
    at: str | None = None,
    lane: int | None = None,
    author: str,
) -> TimelineRevision:
    """Add a chapter, scene, shot, or whole source of one of the project's sources to the end of its lane (or at `at`)
    and save it. A chapter or scene arrives as one group; a shot or whole source arrives alone."""
    _stale(head(db, project), base)
    source = _tape(db, project, source_id)
    found, name = ranges_of(db, source, kind, index)
    domain: timeline_doc.ShotDomain = "audio" if sources.kind(source) == "audio" else "video"
    current = head(db, project)
    doc = timeline_doc.empty() if current is None else current.doc
    new, _ = timeline_doc.add(
        doc,
        source.id,
        found,
        how=kind,
        name=name,
        origin={"source_id": source.id, "kind": kind, "index": index},
        at=at,
        lane=0 if lane is None else lane,
        domain=domain,
    )
    return save(db, project, base, new, label=f"Added {name}", author=author)


def add_all(
    db: Session,
    project: Project,
    base: int | None,
    *,
    stack: bool = True,
    author: str,
) -> TimelineRevision:
    """Add every playable video and audio source in the project to the timeline in one revision. When `stack` is true,
    each video goes onto its own video lane at `0` and each audio source onto its own audio lane at `0` (ready for
    multi-clip alignment); when false, sources are placed end-to-end on lane 0 of their domain."""
    _stale(head(db, project), base)
    playable = [
        m for m in projects.members(db, project) if sources.kind(m) in ("video", "audio") and (m.duration or 0) > 0
    ]
    if not playable:
        raise ValueError("there are no video or audio sources in this project to add")
    current = head(db, project)
    doc = timeline_doc.empty() if current is None else current.doc
    next_lane: dict[timeline_doc.ShotDomain, int] = {}
    for dom in ("video", "audio"):
        used = [timeline_doc.shot_lane(s) for s in doc["shots"] if timeline_doc.shot_domain(s) == dom]
        next_lane[dom] = (max(used) + 1) if used else 0
    for m in playable:
        dom: timeline_doc.ShotDomain = "audio" if sources.kind(m) == "audio" else "video"
        found, name = ranges_of(db, m, "source", 0)
        if stack:
            lane = next_lane[dom]
            next_lane[dom] += 1
            at: str | None = "0"
        else:
            lane = 0
            at = None
        doc, _ = timeline_doc.add(
            doc,
            m.id,
            found,
            how="source",
            name=name,
            origin={"source_id": m.id, "kind": "source", "index": 0},
            at=at,
            lane=lane,
            domain=dom,
        )
    return save(db, project, base, doc, label=f"Added all {len(playable)} sources", author=author)


def edit(db: Session, project: Project, base: int | None, change: dict[str, Any], *, author: str) -> TimelineRevision:
    """Apply one edit (`op`: group, ungroup, move, trim, delete, audio or restore (a saved state's document saved again as the newest, so the history only grows), with the fields `server.app.TimelineEditIn` names) to the
    newest document and save it as a revision whose label says what was done. ValueError for an edit that is missing what it needs."""
    current = head(db, project)
    _stale(current, base)
    doc = timeline_doc.empty() if current is None else current.doc
    op, ids = change["op"], list(change["shots"])
    if op == "restore":
        old = _revision_of(db, project, change.get("revision"))
        return save(db, project, base, copy.deepcopy(old.doc), label=f"Went back to: {old.label}", author=author)
    if op.startswith("filter_"):
        new, label = _edit_filter(doc, op, change)
        return save(db, project, base, new, label=label, author=author)
    if op == "group":
        new, _ = timeline_doc.group(doc, ids, change["name"])
        label = f"Grouped {len(ids)} shots as {change['name']}"
    elif op == "ungroup":
        new, label = timeline_doc.ungroup(doc, _need(change, "group")), "Ungrouped"
    elif op == "move":
        one = ids[0] if len(ids) == 1 and change["group"] is None else None
        new = timeline_doc.move(
            doc, shot=one, group_id=change["group"], at=_need(change, "at"), lane=change.get("lane")
        )
        label = "Moved a group" if change["group"] else "Moved a shot"
    elif op == "trim":
        if len(ids) != 1:
            raise ValueError("trim one shot at a time: name it in `shots`")
        new, label = timeline_doc.trim(doc, ids[0], start=change["start"], end=change["end"]), "Trimmed a shot"
        _within_source(db, project, new, ids[0])
    elif op == "delete":
        new = timeline_doc.delete(doc, shots=ids, groups=[change["group"]] if change["group"] else [])
        label = "Deleted from the timeline"
    elif op == "subtract":
        from app import subtract

        amount = float(change.get("amount") or 0.0)
        new = timeline_doc.set_subtract(doc, change.get("reference_shot_id"), amount)
        label = (
            "Cleared backing track subtraction"
            if "subtract_audio" not in new
            else f"Subtracted backing track ({round(new['subtract_audio']['amount'] * 100)}%)"
        )
        saved = save(db, project, base, new, label=label, author=author)
        if "subtract_audio" in new:
            sub = new["subtract_audio"]
            subtract.precompute_all(db, new, str(sub["reference_shot_id"]))
        return saved
    else:
        if not ids:
            raise ValueError("change at least one shot's sound: name it in `shots`")
        new = doc
        for sid in ids:
            new = timeline_doc.set_audio(
                new,
                sid,
                gain_db=change.get("gain_db"),
                stems=change.get("stems"),
                mute=change.get("mute"),
                video_mute=change.get("video_mute"),
                normalize=change.get("normalize"),
            )
        label = "Changed a shot's track settings" if change.get("video_mute") is not None else "Changed a shot's sound"
    return save(db, project, base, new, label=label, author=author)


def _within_source(db: Session, project: Project, doc: dict[str, Any], shot: str) -> None:
    """ValueError when a trimmed shot reaches past the end of its tape (a tape whose length is not known yet is not checked)."""
    s = timeline_doc.by_id(doc, shot)
    source = db.get(Source, s["source_id"])
    if (
        source is not None
        and source.duration is not None
        and mediatime.rational(s["end"]) > Fraction(str(source.duration))
    ):
        raise ValueError(
            f"{source.name} is {source.duration:g} s long: the shot cannot reach {float(mediatime.rational(s['end'])):g} s"
        )


def _revision_of(db: Session, project: Project, revision: int | None) -> TimelineRevision:
    """One of this project's saved states, for `restore`. KeyError (404) when it is not this project's timeline's."""
    tl = _timeline(db, project)
    rev = None if tl is None or revision is None else db.get(TimelineRevision, revision)
    if rev is None or tl is None or rev.timeline_id != tl.id:
        raise KeyError(f"The timeline has no saved state {revision}.")
    return rev


def _check_effect(kind: str, params: dict[str, Any], seed: int) -> dict[str, Any]:
    """The settings of a filter as strata-python's effect takes them (every setting named, defaults filled in), or ValueError that
    says which one is wrong and why: an unknown effect, a setting out of its bounds."""
    from strata_python import effects

    from app import greenscreen, visionmixer

    if kind == visionmixer.NAME:
        return visionmixer.validate_params(params)
    if kind == greenscreen.NAME:
        return greenscreen.validate_params(params)
    return effects.Applied(kind, params, seed=seed).params


def _edit_filter(doc: dict[str, Any], op: str, change: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """One filter edit (`filter_add`, `filter_move`, `filter_trim`, `filter_set`, `filter_attach`, `filter_delete`)."""
    fid = change.get("filter")
    if op == "filter_add":
        kind = _need(change, "kind")
        params = _check_effect(kind, change.get("params") or {}, int(change.get("seed") or 0))
        one = change["shots"][0] if change["shots"] else None
        new, _ = timeline_doc.add_filter(
            doc, kind, at=_need(change, "at"), length=_need(change, "length"), params=params, seed=int(change.get("seed") or 0),
            lane=int(change.get("lane") or 0), shot=one, label=change.get("label") or "",
            link=change.get("link") or (),
        )  # fmt: skip
        return new, f"Added a {kind} filter"
    if op == "filter_preset":
        return _add_preset(doc, change)
    if op == "filter_link":
        return timeline_doc.link_filters(doc, _need(change, "filter"), _need(change, "other")), "Linked two filters"
    if op == "filter_unlink":
        return timeline_doc.unlink_filter(doc, _need(change, "filter")), "Unlinked a filter"
    if op == "filter_delete":
        ids = list(change.get("filters") or ([fid] if fid else []))
        if not ids:
            raise ValueError("filter_delete needs `filter` or `filters`")
        return timeline_doc.delete_filters(doc, ids), "Deleted filters"
    fid = _need(change, "filter")
    if op == "filter_move":
        return timeline_doc.move_filter(doc, fid, at=change.get("at"), lane=change.get("lane")), "Moved a filter"
    if op == "filter_trim":
        return timeline_doc.trim_filter(doc, fid, at=change.get("at"), length=change.get("length")), "Trimmed a filter"
    if op == "filter_attach":
        one = change["shots"][0] if change["shots"] else None
        return timeline_doc.attach_filter(doc, fid, one), "Attached a filter" if one else "Detached a filter"
    # filter_set: the settings are checked against the filter's own effect, with the seed it will have
    f = next((x for x in doc.get("filters", []) if x["id"] == fid), None)
    if f is None:
        raise KeyError(f"there is no filter {fid} on the timeline")
    seed = f["seed"] if change.get("seed") is None else int(change["seed"])
    params = None if change.get("params") is None else _check_effect(f["kind"], change["params"], seed)
    return timeline_doc.set_filter(
        doc, fid, params=params, seed=change.get("seed"), label=change.get("label")
    ), "Changed a filter"


def _add_preset(doc: dict[str, Any], change: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """`filter_preset`: the picture filter of a preset and its sound companions, added together and linked. The picture filter takes
    `lane` and the companions the audio lanes from `audio_lane` (0 by default) upward, in the preset's order, so the hiss stacks over the mute; `params` overrides the picture filter's settings."""
    from . import filter_presets

    preset = filter_presets.get(_need(change, "preset"))
    at, length = _need(change, "at"), _need(change, "length")
    seed = int(change.get("seed") or 0)
    one = change["shots"][0] if change["shots"] else None
    kind = preset["kind"]
    params = _check_effect(kind, {**preset["params"], **(change.get("params") or {})}, seed)
    new, head_id = timeline_doc.add_filter(
        doc, kind, at=at, length=length, params=params, seed=seed, lane=int(change.get("lane") or 0), shot=one,
        label=preset["label"],
    )  # fmt: skip
    for n, (companion, settings, label) in enumerate(
        preset["companions"]
    ):  # each a lane higher: the mute, then the hiss over it
        new, _ = timeline_doc.add_filter(
            new, companion, at=at, length=length, params=_check_effect(companion, settings, seed), seed=seed,
            lane=int(change.get("audio_lane") or 0) + n, shot=one, label=label, link=[head_id],
        )  # fmt: skip
    return new, f"Added a {preset['label']} filter with its sound"


def _need(change: dict[str, Any], field: str) -> str:
    if change.get(field) is None:
        raise ValueError(f"{change['op']} needs `{field}`")
    return str(change[field])


def _stale(current: TimelineRevision | None, base: int | None) -> None:
    """Conflict before an edit is applied to a newer document than the person saw (else a shot another tab deleted answers 404, a
    move 400). `save` checks again under the lock, for a change that lands after this."""
    if (None if current is None else current.id) != base:
        raise Conflict(
            "The timeline has changed since you loaded it: reload it and make the edit again.",
            payload={"current": None if current is None else current.id},
        )
