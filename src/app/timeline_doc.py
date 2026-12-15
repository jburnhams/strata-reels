"""The timeline document (overview §6d): what a project's timeline holds, as plain JSON, and the pure edits of it.

Everything on the timeline is a shot: an exact half-open stretch `[start, end)` of one source, placed at `at` on the timeline. A
group is only a name and a way it was added (`how`: a chapter, a scene, a lone shot, or a person's own grouping) over an
ordered set of shots; it moves, is selected and is deleted as one, and ungrouping keeps the shots. Audio is per shot: the shot's
own mixed track (always) and, when asked, its separated stems as sub-tracks (`stems`, each with a gain and a mute); a shot with
no `stems` plays its mix.

Every edit takes a document and returns a new one (never mutates), so a revision is a value and undo is the one before. Times are
`mediatime.text` strings (exact rationals), never floats. Nothing here reads the database or a file: `timelines.py` resolves a
chapter, scene or shot to its ranges and stores the result. v1 has one video lane and no overlap, so `check` refuses a document in
which two shots share a moment; gaps are allowed (the renderer will fill them, spec §8).

Filters (picture and sound effects: VHS damage, a focus pull, later the look, grain and enhancement) are items on the same timeline, in
`filters`: a `kind` (an effect of strata-python's `effects`), the `lane` it sits on, where it starts (`at`) and how long it lasts
(`length`), its `params` and `seed`. Unlike shots they may overlap freely: nothing excludes anything (but two cameras, since a picture has one window at a time), and where one should not apply
the person leaves it out of that stretch. A filter may be *attached* to a shot (`attach`: the shot and the filter's `offset` from the
shot's start): it then moves with the shot and goes when the shot does, while a free filter stays at its own time. A trim of a shot's
start moves its `at`, and its attached filters with it. The document keeps `params` as the person set them (`timelines.py` checks them
against the effect); times are on the timeline, so a render maps them to the edit.

A filter is a *picture* or an *audio* filter (`domain`, from its kind: `gain` and `hiss` are sound, every other kind is picture), and
they share one set of lanes (any non-negative number; the screen draws picture and sound items in their own bands). Lane order is
stack order across both: where items overlap, a higher lane is applied after a lower one, so reordering is moving an item to another lane. A picture filter can come with
audio filters (the pause with a mute and a hiss), kept as separate items so each can be tuned, moved or removed alone; `link`
ties such items together (a list of the other items' ids, both ways), and a *move* of one carries the items linked to it by the same
amount, while a trim, a setting change or a delete touches only that item (a deleted item just leaves the links of the others)."""

import copy
import itertools
from collections.abc import Iterable, Sequence
from fractions import Fraction
from typing import Any, Literal

from strata_python import mediatime

VERSION = 1
#: The effects (strata-python `effects`) that act on sound only; every other kind is a picture filter.
AUDIO_KINDS: tuple[str, ...] = ("gain", "hiss")
Domain = Literal["picture", "audio"]
ShotDomain = Literal["video", "audio"]
SHOT_DOMAINS: tuple[str, ...] = ("video", "audio")
How = Literal["chapter", "scene", "shot", "source", "manual"]
HOWS: tuple[str, ...] = ("chapter", "scene", "shot", "source", "manual")
STEMS = ("speech", "music", "sfx", "residual")  # and `speaker:<id>` for a voice


def shot_lane(shot: dict[str, Any]) -> int:
    """The shot's lane within its domain (0 for shots saved before multi-lane timelines). ValueError if invalid."""
    raw = shot.get("lane", 0)
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
        raise ValueError(f"shot {shot.get('id', '?')} is on lane {raw!r}: a lane is a whole number from 0")
    return raw


def shot_domain(shot: dict[str, Any]) -> ShotDomain:
    """Whether the shot is a video clip or an audio-only track (`"video"` for shots saved before audio tracks).
    ValueError if invalid."""
    raw = shot.get("domain", "video")
    if raw not in SHOT_DOMAINS:
        raise ValueError(f"shot {shot.get('id', '?')} has domain {raw!r}: must be video or audio")
    return "audio" if raw == "audio" else "video"


def empty() -> dict[str, Any]:
    """A timeline with nothing on it."""
    return {"version": VERSION, "seq": 0, "shots": [], "groups": [], "filters": []}


def _t(value: Any) -> Fraction:
    return mediatime.rational(value)


def end_of(doc: dict[str, Any]) -> Fraction:
    """Where the last shot ends on the timeline (0 for none)."""
    return max((_t(s["at"]) + _t(s["end"]) - _t(s["start"]) for s in doc["shots"]), default=Fraction(0))


def duration(doc: dict[str, Any]) -> Fraction:
    return end_of(doc)


def _filters(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """The document's filters (a revision saved before filters existed has none)."""
    return doc.setdefault("filters", [])


def _new_id(doc: dict[str, Any], prefix: str) -> str:
    doc["seq"] += 1
    return f"{prefix}{doc['seq']}"


def check(doc: dict[str, Any]) -> None:
    """ValueError when a shot is empty or backwards, two shots on the same lane share a moment, a group names a shot
    that is not there, or a shot is in two groups."""
    by_lane: dict[tuple[str, int], list[tuple[Fraction, Fraction, str]]] = {}
    ids: set[str] = set()
    for s in doc["shots"]:
        if s["id"] in ids:
            raise ValueError(f"shot {s['id']} is on the timeline twice")
        ids.add(s["id"])
        if _t(s["end"]) <= _t(s["start"]) or _t(s["start"]) < 0:
            raise ValueError(f"shot {s['id']} has no length: its range is {s['start']} to {s['end']}")
        if _t(s["at"]) < 0:
            raise ValueError(f"shot {s['id']} starts before the timeline does")
        raw_lane = shot_lane(s)
        raw_domain = shot_domain(s)
        a = _t(s["at"])
        by_lane.setdefault((raw_domain, raw_lane), []).append((a, a + _t(s["end"]) - _t(s["start"]), s["id"]))
    for placed in by_lane.values():
        placed.sort()
        for (_, e1, i1), (a2, _, i2) in itertools.pairwise(placed):
            if a2 < e1:
                raise ValueError(f"shots {i1} and {i2} would play at the same moment")
    seen_filters: set[str] = set()
    for f in doc.get("filters", []):
        if f["id"] in seen_filters:
            raise ValueError(f"filter {f['id']} is on the timeline twice")
        seen_filters.add(f["id"])
        if _t(f["length"]) <= 0:
            raise ValueError(f"filter {f['id']} has no length: it lasts {f['length']} seconds")
        if _t(f["at"]) < 0:
            raise ValueError(f"filter {f['id']} starts before the timeline does")
        if not isinstance(f["lane"], int) or isinstance(f["lane"], bool) or f["lane"] < 0:
            raise ValueError(f"filter {f['id']} is on lane {f['lane']!r}: a lane is a whole number from 0")
        if f.get("domain", "picture") != domain_of(f["kind"]):
            raise ValueError(f"filter {f['id']} is a {f['kind']}, which is not a {f.get('domain')} filter")
        if f.get("attach") is not None and f["attach"]["shot"] not in ids:
            raise ValueError(
                f"filter {f['id']} is attached to shot {f['attach']['shot']}, which is not on the timeline"
            )
    cams = sorted(
        (_t(f["at"]), _t(f["at"]) + _t(f["length"]), f["id"]) for f in doc.get("filters", []) if f["kind"] == "camera"
    )
    for (_, e1, i1), (a2, _, i2) in itertools.pairwise(cams):
        if a2 < e1:  # a picture has one window at a time, so a render would refuse it: refuse it where it is made
            raise ValueError(f"cameras {i1} and {i2} would move the picture at the same moment")
    for f in doc.get("filters", []):
        for i in f.get("link", []):
            if i not in seen_filters or f["id"] not in next(x for x in doc["filters"] if x["id"] == i).get("link", []):
                raise ValueError(
                    f"filter {f['id']} is linked to {i}, which is not on the timeline or does not link back"
                )
    seen: set[str] = set()
    for g in doc["groups"]:
        for m in g["members"]:
            if m not in ids:
                raise ValueError(f"group {g['id']} names shot {m}, which is not on the timeline")
            if m in seen:
                raise ValueError(f"shot {m} is in two groups")
            seen.add(m)


def by_id(doc: dict[str, Any], shot: str) -> dict[str, Any]:
    for s in doc["shots"]:
        if s["id"] == shot:
            return s
    raise KeyError(f"there is no shot {shot} on the timeline")


def _group(doc: dict[str, Any], group: str) -> dict[str, Any]:
    for g in doc["groups"]:
        if g["id"] == group:
            return g
    raise KeyError(f"there is no group {group} on the timeline")


def _order(shot: dict[str, Any]) -> tuple[Fraction, str]:
    return _t(shot["at"]), str(shot["id"])


def _tidy(doc: dict[str, Any]) -> None:
    doc["groups"] = [g for g in doc["groups"] if g["members"]]
    doc["shots"].sort(key=_order)


def add(
    doc: dict[str, Any],
    source_id: int,
    ranges: Sequence[tuple[str, str]],
    *,
    how: How,
    name: str,
    origin: dict[str, Any] | None = None,
    at: str | None = None,
    lane: int = 0,
    domain: ShotDomain = "video",
) -> tuple[dict[str, Any], list[str]]:
    """Put stretches of a source on the timeline, one after another from `at` (the end of the whole timeline for video,
    or the end of that lane for audio, by default), as shots. A chapter, scene or manual `how` makes them one group
    named `name`; `shot` and `source` add them ungrouped. Returns the new document and the ids of the shots made.
    ValueError for no ranges or an unknown `how`."""
    if how not in HOWS:
        raise ValueError(f"how a shot is added is one of {', '.join(HOWS)}, not {how}")
    if not ranges:
        raise ValueError("there is nothing to add: the range is empty")
    if isinstance(lane, bool) or lane < 0:
        raise ValueError(f"a lane is a whole number from 0, not {lane!r}")
    if domain not in SHOT_DOMAINS:
        raise ValueError(f"a shot's domain is video or audio, not {domain!r}")
    out = copy.deepcopy(doc)
    if at is None:
        if domain == "video":
            cursor = duration(out)
        else:
            same_lane = [s for s in out["shots"] if shot_domain(s) == domain and shot_lane(s) == lane]
            cursor = max((_t(s["at"]) + _t(s["end"]) - _t(s["start"]) for s in same_lane), default=Fraction(0))
    else:
        cursor = _t(at)
    made: list[str] = []
    for start, end in ranges:
        s, e = _t(start), _t(end)
        if e <= s:
            raise ValueError(f"a shot needs a length: {start} to {end}")
        sid = _new_id(out, "s")
        entry: dict[str, Any] = {
            "id": sid,
            "source_id": source_id,
            "start": mediatime.text(s),
            "end": mediatime.text(e),
            "at": mediatime.text(cursor),
            "gain_db": 0.0,
            "stems": [],
        }
        if lane != 0:
            entry["lane"] = lane
        if domain != "video":
            entry["domain"] = domain
        out["shots"].append(entry)
        made.append(sid)
        cursor += e - s
    if how not in ("shot", "source"):
        out["groups"].append(
            {"id": _new_id(out, "g"), "name": name, "how": how, "origin": origin or {}, "members": made}
        )
    _tidy(out)
    check(out)
    return out, made


def group(doc: dict[str, Any], shots: Iterable[str], name: str) -> tuple[dict[str, Any], str]:
    """Make a person's own group of shots, taking them out of any group they were in (a group left empty goes). Returns the new
    document and the group's id."""
    ids = list(dict.fromkeys(shots))
    if not ids:
        raise ValueError("choose at least one shot to group")
    out = copy.deepcopy(doc)
    placed = {s["id"]: _t(s["at"]) for s in out["shots"]}
    for i in ids:
        by_id(out, i)
    for g in out["groups"]:
        g["members"] = [m for m in g["members"] if m not in ids]
    gid = _new_id(out, "g")
    out["groups"].append(
        {
            "id": gid,
            "name": name.strip() or "Group",
            "how": "manual",
            "origin": {},
            "members": sorted(ids, key=placed.__getitem__),
        }
    )
    _tidy(out)
    return out, gid


def ungroup(doc: dict[str, Any], group_id: str) -> dict[str, Any]:
    """Dissolve a group; its shots stay where they are."""
    out = copy.deepcopy(doc)
    _group(out, group_id)
    out["groups"] = [g for g in out["groups"] if g["id"] != group_id]
    return out


def _members(doc: dict[str, Any], shot: str | None, group_id: str | None) -> list[dict[str, Any]]:
    if (shot is None) == (group_id is None):
        raise ValueError("name a shot or a group, one of the two")
    if group_id is not None:
        wanted = set(_group(doc, group_id)["members"])
        return [s for s in doc["shots"] if s["id"] in wanted]
    return [by_id(doc, str(shot))]


def _follow(doc: dict[str, Any], shots: set[str], delta: Fraction) -> None:
    """Move the filters attached to `shots` by `delta` with them. A filter that would start before 0 is held at 0 (its offset follows)."""
    for f in _filters(doc):
        a = f.get("attach")
        if a is not None and a["shot"] in shots and delta != 0:
            new = max(Fraction(0), _t(f["at"]) + delta)
            f["at"] = mediatime.text(new)
            a["offset"] = mediatime.text(new - _t(by_id(doc, a["shot"])["at"]))


def move(
    doc: dict[str, Any],
    *,
    shot: str | None = None,
    group_id: str | None = None,
    at: str,
    lane: int | None = None,
) -> dict[str, Any]:
    """Move a shot, or a whole group keeping its shots' spacing, so the first starts at `at` (and optionally onto
    `lane`). ValueError when it would overlap another shot on the same lane or start before 0."""
    out = copy.deepcopy(doc)
    if lane is not None and group_id is not None:
        raise ValueError("move one shot at a time to another lane")
    moving = _members(out, shot, group_id)
    delta = _t(at) - min(_t(s["at"]) for s in moving)
    for s in moving:
        s["at"] = mediatime.text(_t(s["at"]) + delta)
        if lane is not None:
            if lane == 0:
                s.pop("lane", None)
            else:
                s["lane"] = lane
    _follow(out, {s["id"] for s in moving}, delta)
    _tidy(out)
    check(out)
    return out


def trim(doc: dict[str, Any], shot: str, *, start: str | None = None, end: str | None = None) -> dict[str, Any]:
    """Change which stretch of the source a shot plays. Trimming the start moves `at` by the same amount, so the end stays where it
    was on the timeline (an NLE's head trim); trimming the end leaves `at`. The group is untouched. ValueError for no length or an
    overlap."""
    out = copy.deepcopy(doc)
    s = by_id(out, shot)
    if start is not None:
        delta = _t(start) - _t(s["start"])
        s["start"], s["at"] = mediatime.text(_t(start)), mediatime.text(_t(s["at"]) + delta)
        _follow(out, {shot}, delta)
    if end is not None:
        s["end"] = mediatime.text(_t(end))
    _tidy(out)
    check(out)
    return out


def _attached_shot(f: dict[str, Any]) -> str | None:
    a = f.get("attach")
    return a["shot"] if a else None


def delete(doc: dict[str, Any], *, shots: Iterable[str] = (), groups: Iterable[str] = ()) -> dict[str, Any]:
    """Take shots, and every shot of the named groups, off the timeline (the rest stay where they are: no ripple)."""
    out = copy.deepcopy(doc)
    gone = set(shots)
    for g in groups:
        gone |= set(_group(out, g)["members"])
    for i in gone:
        by_id(out, i)
    out["shots"] = [s for s in out["shots"] if s["id"] not in gone]
    for g in out["groups"]:
        g["members"] = [m for m in g["members"] if m not in gone]
    removed = {f["id"] for f in _filters(out) if _attached_shot(f) in gone}  # attached ones go with it
    out["filters"] = [f for f in _filters(out) if f["id"] not in removed]
    for f in out["filters"]:
        f["link"] = [i for i in _links(f) if i not in removed]  # as delete_filters: no dangling links
    sub: dict[str, Any] | None = out.get("subtract_audio")
    if sub is not None and sub.get("reference_shot_id") in gone:
        out.pop("subtract_audio", None)
    _tidy(out)
    return out


def _gain(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:  # value != value is NaN
        raise ValueError(f"a gain is a number of decibels, not {value!r}")
    return float(value)


def set_audio(
    doc: dict[str, Any],
    shot: str,
    *,
    gain_db: float | None = None,
    stems: list[dict[str, Any]] | None = None,
    mute: bool | None = None,
    video_mute: bool | None = None,
    normalize: bool | None = None,
) -> dict[str, Any]:
    """A shot's sound and visibility: its gain, main-audio `mute`, `video_mute`, `normalize`, and the stems it plays
    (each `{stem, gain_db, mute, normalize?}`). ValueError for a stem name that is not speech, music, sfx, residual or
    a `speaker:` voice."""
    out = copy.deepcopy(doc)
    s = by_id(out, shot)
    if gain_db is not None:
        s["gain_db"] = _gain(gain_db)
    if mute is not None:
        s["mute"] = bool(mute)
    if normalize is not None:
        s["normalize"] = bool(normalize)
    if video_mute is not None:
        if video_mute:
            s["video_mute"] = True
        else:
            s.pop("video_mute", None)
    if stems is not None:
        for st in stems:
            if st["stem"] not in STEMS and not str(st["stem"]).startswith("speaker:"):
                raise ValueError(f"{st['stem']} is not a stem: use {', '.join(STEMS)} or speaker:<voice>")
        s["stems"] = [
            {
                "stem": st["stem"],
                "gain_db": _gain(st.get("gain_db", 0.0)),
                "mute": bool(st.get("mute", False)),
                **({"normalize": True} if st.get("normalize") else {}),
            }
            for st in stems
        ]
    return out


def shot_normalize(shot: dict[str, Any]) -> bool:
    """Whether `shot`'s main audio is normalized relative to perceived loudness (defaults True for video, False for audio)."""
    if "normalize" in shot:
        return bool(shot["normalize"])
    return shot_domain(shot) == "video"


def stem_normalize(st: dict[str, Any]) -> bool:
    """Whether an individual stem entry is normalized relative to perceived loudness (defaults False)."""
    return bool(st.get("normalize", False))


def main_audio_enabled(shot: dict[str, Any]) -> bool:
    """Whether `shot`'s main audio track is enabled in the mix.

    Explicit `mute` always wins; for legacy shots saved before `mute` existed, enabling stems replaces the main mix."""
    if "mute" in shot:
        return not bool(shot["mute"])
    return not bool(shot.get("stems"))


def set_subtract(doc: dict[str, Any], reference_shot_id: str | None, amount: float) -> dict[str, Any]:
    """Set or clear timeline-level backing-track subtraction (`reference_shot_id`, `amount` in `[0.0, 1.0]`).

    Passing `reference_shot_id=None` clears subtraction. Keeping `amount=0.0` with a `reference_shot_id` preserves the
    split `(clean, bleed)` halves so the browser can adjust subtraction in real time without reloading audio.
    """
    if isinstance(amount, bool) or amount != amount or not (0.0 <= float(amount) <= 1.0):
        raise ValueError(f"subtract amount must be between 0 and 1, not {amount!r}")
    out = copy.deepcopy(doc)
    val = round(float(amount), 2)
    if reference_shot_id is None:
        out.pop("subtract_audio", None)
        return out
    by_id(out, reference_shot_id)
    out["subtract_audio"] = {"reference_shot_id": reference_shot_id, "amount": val}
    return out


# --- filters ---------------------------------------------------------------------------------------------------------------------


def _filter(doc: dict[str, Any], filter_id: str) -> dict[str, Any]:
    for f in _filters(doc):
        if f["id"] == filter_id:
            return f
    raise KeyError(f"there is no filter {filter_id} on the timeline")


def domain_of(kind: str) -> Domain:
    """Whether a filter of this kind acts on the picture or on the sound."""
    return "audio" if kind in AUDIO_KINDS else "picture"


def _links(f: dict[str, Any]) -> list[str]:
    """The ids a filter is linked to (a filter saved before links existed has none)."""
    return f.setdefault("link", [])


def _linked(doc: dict[str, Any], f: dict[str, Any]) -> list[dict[str, Any]]:
    """`f` and every filter linked to it, directly or through others."""
    seen, todo = {f["id"]}, [f]
    for item in todo:
        for i in _links(item):
            if i not in seen:
                seen.add(i)
                todo.append(_filter(doc, i))
    return todo


def _attachment(doc: dict[str, Any], shot: str | None, at: Fraction) -> dict[str, str] | None:
    if shot is None:
        return None
    return {"shot": shot, "offset": mediatime.text(at - _t(by_id(doc, shot)["at"]))}


def add_filter(
    doc: dict[str, Any],
    kind: str,
    *,
    at: str,
    length: str,
    params: dict[str, Any] | None = None,
    seed: int = 0,
    lane: int = 0,
    shot: str | None = None,
    label: str = "",
    link: Iterable[str] = (),
) -> tuple[dict[str, Any], str]:
    """Put a filter (an effect of `kind`) on the timeline from `at` for `length` seconds, on `lane`. With `shot` it is attached to that
    shot and moves with it. Overlap with other filters, and with shots, is allowed. `link` names filters it is linked to (see the module
    text). Returns the new document and the filter's id. ValueError for no length or a start before 0; KeyError for a shot or a
    filter that is not there."""
    out = copy.deepcopy(doc)
    start, span = _t(at), _t(length)
    if span <= 0:
        raise ValueError(f"a filter needs a length: {length}")
    if start < 0:
        raise ValueError("a filter cannot start before the timeline does")
    fid = _new_id(out, "f")
    _filters(out).append(
        {
            "id": fid,
            "kind": kind,
            "lane": lane,
            "at": mediatime.text(start),
            "length": mediatime.text(span),
            "params": copy.deepcopy(params or {}),
            "seed": int(seed),
            "label": label,
            "attach": _attachment(out, shot, start),
            "domain": domain_of(kind),
            "link": [],
        }
    )
    for other in link:
        out = link_filters(out, fid, other)
    check(out)
    return out, fid


def move_filter(
    doc: dict[str, Any], filter_id: str, *, at: str | None = None, lane: int | None = None
) -> dict[str, Any]:
    """Move a filter in time and/or to another lane; an attached filter keeps its shot and takes the new offset from it."""
    out = copy.deepcopy(doc)
    f = _filter(out, filter_id)
    if at is not None:
        delta = _t(at) - _t(f["at"])
        items = list(_linked(out, f))  # items linked to it, however far round, keep their place relative to it
        delta = max(
            delta, -min(_t(i["at"]) for i in items)
        )  # one clamp for the group, so none passes 0 and spacing holds
        for item in items:
            item["at"] = mediatime.text(_t(item["at"]) + delta)
            if item.get("attach") is not None:
                item["attach"]["offset"] = mediatime.text(_t(item["at"]) - _t(by_id(out, item["attach"]["shot"])["at"]))
    if lane is not None:
        f["lane"] = lane  # a lane is the item's own: its place in the stack
    check(out)
    return out


def trim_filter(
    doc: dict[str, Any], filter_id: str, *, at: str | None = None, length: str | None = None
) -> dict[str, Any]:
    """Change when a filter starts and how long it lasts. Moving the start (`at`) with no `length` keeps the end where it was
    (an NLE's head trim); a new `length` alone keeps the start."""
    out = copy.deepcopy(doc)
    f = _filter(out, filter_id)
    end = _t(f["at"]) + _t(f["length"])
    if at is not None:
        f["at"] = mediatime.text(_t(at))
        if length is None:
            f["length"] = mediatime.text(end - _t(at))
        if f.get("attach") is not None:
            f["attach"]["offset"] = mediatime.text(_t(at) - _t(by_id(out, f["attach"]["shot"])["at"]))
    if length is not None:
        f["length"] = mediatime.text(_t(length))
    check(out)
    return out


def set_filter(
    doc: dict[str, Any],
    filter_id: str,
    *,
    params: dict[str, Any] | None = None,
    seed: int | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Change a filter's settings (all of `params` replaces the old ones), its seed (another random draw of the same settings) or its label."""
    out = copy.deepcopy(doc)
    f = _filter(out, filter_id)
    if params is not None:
        f["params"] = copy.deepcopy(params)
    if seed is not None:
        f["seed"] = int(seed)
    if label is not None:
        f["label"] = label
    return out


def attach_filter(doc: dict[str, Any], filter_id: str, shot: str | None) -> dict[str, Any]:
    """Attach a filter to a shot (it keeps its place and moves with the shot from now on), or with None leave it free."""
    out = copy.deepcopy(doc)
    f = _filter(out, filter_id)
    f["attach"] = _attachment(out, shot, _t(f["at"]))
    return out


def delete_filters(doc: dict[str, Any], filter_ids: Iterable[str]) -> dict[str, Any]:
    """Take filters off the timeline; nothing else moves."""
    out = copy.deepcopy(doc)
    gone = set(filter_ids)
    for i in gone:
        _filter(out, i)
    out["filters"] = [f for f in _filters(out) if f["id"] not in gone]
    for f in out["filters"]:
        f["link"] = [i for i in _links(f) if i not in gone]  # a deleted item just leaves the others' links
    return out


def link_filters(doc: dict[str, Any], filter_id: str, other: str) -> dict[str, Any]:
    """Link two filters, both ways, so that moving either carries the other. ValueError for a filter linked to itself."""
    if filter_id == other:
        raise ValueError("a filter cannot be linked to itself")
    out = copy.deepcopy(doc)
    a, b = _filter(out, filter_id), _filter(out, other)
    for x, y in ((a, b), (b, a)):
        if y["id"] not in _links(x):
            _links(x).append(y["id"])
    return out


def unlink_filter(doc: dict[str, Any], filter_id: str) -> dict[str, Any]:
    """Cut a filter loose from every filter it is linked to."""
    out = copy.deepcopy(doc)
    f = _filter(out, filter_id)
    for i in _links(f):
        other = _filter(out, i)
        other["link"] = [x for x in _links(other) if x != filter_id]
    f["link"] = []
    return out
