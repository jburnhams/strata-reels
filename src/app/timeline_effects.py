"""A timeline's filters as the effects a render takes (overview §6d): where each one goes, and which two make a transition.

A filter sits on the timeline at `at` for `length` seconds. `strata_python.render` takes effects in two places: on a cut,
timed from the cut's start, or on the joined output, timed from the output's. This module is the pure step between the
two, given where the render put each cut; it reads no database and no file, and the render itself is `renders`' part.

- **A filter inside one cut goes on that cut.** There its sound can follow the cut's own level.
- **A filter over several cuts goes on the output**, and so does any later-lane filter overlapping it, so lanes keep
  stacking in order.
- **A transition is two filters meeting at a cut**: one leaving (`focus` side `out`, `vhs` transition `out`) on the shot
  before, one arriving on the shot after. Both must be on their cuts, which is how the renderer blends a focus pair, so a
  leaving filter that reaches back past its shot's start is trimmed to it (and an arriving one past its end).
- **What it assumes of the render**: `cuts` are the render's cuts in order, which may be pieces of one shot (split where
  its colour fix changes), each with its timeline `at`; `on_cuts[i]` is `render.Cut.effects` of the i-th, `on_output` is
  `render.Output.effects` timed from `cuts[0].at`. A focus pair blends only as `Cut.effects` on two cuts with no gap
  between: the last piece before and the first piece after, the leaving one reaching its cut's end (`end` None) and the
  arriving one starting at 0. A transition filter longer than that one piece is trimmed to it, so a long breath before
  a cut is shortened by a colour boundary inside it.
- **A preview** is a render of just the cuts around a moment, widened until no filter there is cut in two. An effect's
  events depend on its settings, seed and length alone, so they fall where they will in the whole render."""

import dataclasses
from collections.abc import Sequence
from fractions import Fraction
from typing import Any, Literal

from strata_python import effects, mediatime
from strata_python.contracts import ApiModel

Side = Literal["out", "in"]


@dataclasses.dataclass(frozen=True)
class Placed:
    """One cut as the render lays it out: where it starts on the timeline and how long it plays."""

    at: Fraction
    length: Fraction

    @property
    def end(self) -> Fraction:
        return self.at + self.length


@dataclasses.dataclass(frozen=True)
class Transition:
    """Two filters meeting between cut `cut` and the next."""

    kind: str
    cut: int
    at: Fraction
    leaving: str
    arriving: str


@dataclasses.dataclass(frozen=True)
class Plan:
    """What to give the render: `on_cuts[i]` for the i-th cut and `on_output`, which cut each filter went to (None for
    the output), the transitions made, and what the person should be told did not work as placed."""

    on_cuts: tuple[tuple[effects.Applied, ...], ...]
    on_output: tuple[effects.Applied, ...]
    where: dict[str, int | None]
    transitions: tuple[Transition, ...]
    notes: tuple[str, ...]

    def key(self) -> dict[str, Any] | None:
        """What a render's key must hold for these filters; None when there are none, so such a key is unchanged."""
        if not self.on_output and not any(self.on_cuts):
            return None
        return {
            "cuts": [[a.to_json() for a in fx] for fx in self.on_cuts],
            "output": [a.to_json() for a in self.on_output],
        }


def side_of(f: dict[str, Any]) -> Side | None:
    """Which way a filter is a transition: leaving its shot, arriving in it, or neither."""
    params = effects.Applied(f["kind"], f.get("params") or {}).params
    side = params["side"] if f["kind"] == "focus" else params.get("transition")
    return "out" if side == "out" else "in" if side == "in" else None


def _span(f: dict[str, Any]) -> tuple[Fraction, Fraction]:
    at = mediatime.rational(f["at"])
    return at, at + mediatime.rational(f["length"])


def _within(rate: mediatime.Rate, cuts: Sequence[Placed], a: Fraction, b: Fraction, side: Side | None) -> int | None:
    """The cut a filter over `[a, b)` goes on, if one: the cut that holds all of it, or for a transition the cut its
    meeting edge is in (its end leaving, its start arriving)."""
    slack = rate.frame_s / 2
    for i, c in enumerate(cuts):
        if side == "out" and c.at + slack < b <= c.end + slack:
            return i
        if side == "in" and c.at - slack <= a < c.end - slack:
            return i
        if side is None and c.at - slack <= a and b <= c.end + slack:
            return i
    return None


def _applied(f: dict[str, Any], start: Fraction, end: Fraction | None) -> effects.Applied:
    return effects.Applied(f["kind"], f.get("params") or {}, int(f.get("seed") or 0), start, end)


def _on_cut(f: dict[str, Any], rate: mediatime.Rate, cut: Placed) -> effects.Applied | None:
    a, b = _span(f)
    slack = rate.frame_s / 2
    start = max(Fraction(0), rate.snap(a - cut.at))
    # running to the cut's end is said as "to the end": the renderer pairs a transition only when it reaches the cut
    end = None if b >= cut.end - slack else rate.snap(b - cut.at)
    if start >= cut.length or (end is not None and end <= start):
        return None
    return _applied(f, start, end)


def plan(filters: Sequence[dict[str, Any]], cuts: Sequence[Placed], rate: mediatime.Rate) -> Plan:
    """Where every filter goes. `cuts` are in timeline order and do not overlap (gaps between them are allowed); `rate`
    is the output's. ValueError for a filter of a kind or with settings the effects refuse."""
    order = sorted(filters, key=lambda f: (f.get("lane", 0), mediatime.rational(f["at"]), str(f["id"])))
    total = cuts[-1].end if cuts else Fraction(0)
    sides: dict[str, Side | None] = {f["id"]: side_of(f) for f in order}
    target: dict[str, int | None] = {}
    notes: list[str] = []
    kept: list[dict[str, Any]] = []
    for f in order:
        a, b = _span(f)
        if not cuts or b <= cuts[0].at or a >= total:
            notes.append(f"filter {f['id']} is outside the shots, so it does nothing")
            continue
        kept.append(f)
        target[f["id"]] = _within(rate, cuts, a, b, sides[f["id"]])
    # a filter above one that is on the output must be there too, or it would be applied first
    spread: list[dict[str, Any]] = []
    for f in kept:
        a, b = _span(f)
        under = any(a < _span(g)[1] and _span(g)[0] < b for g in spread)
        if under and sides[f["id"]] is None:
            target[f["id"]] = None
        if target[f["id"]] is None:
            spread.append(f)

    on_cuts: list[list[effects.Applied]] = [[] for _ in cuts]
    on_output: list[effects.Applied] = []
    start_of = cuts[0].at if cuts else Fraction(0)
    for f in kept:
        where = target[f["id"]]
        if where is not None:
            made = _on_cut(f, rate, cuts[where])
            if made is None:
                notes.append(f"filter {f['id']} is too short to cover a frame")
                del target[f["id"]]
            else:
                on_cuts[where].append(made)
            continue
        a, b = _span(f)
        start = rate.snap(max(a, start_of) - start_of)
        end = None if b >= total - rate.frame_s / 2 else rate.snap(b - start_of)
        if end is not None and end <= start:
            notes.append(f"filter {f['id']} is too short to cover a frame")
            del target[f["id"]]
            continue
        on_output.append(_applied(f, start, end))

    transitions = _transitions(kept, sides, target, cuts, rate, notes)
    return Plan(tuple(tuple(x) for x in on_cuts), tuple(on_output), target, transitions, tuple(notes))


def _transitions(
    filters: Sequence[dict[str, Any]],
    sides: dict[str, Side | None],
    target: dict[str, int | None],
    cuts: Sequence[Placed],
    rate: mediatime.Rate,
    notes: list[str],
) -> tuple[Transition, ...]:
    slack = rate.frame_s / 2
    leaving: dict[tuple[str, int], str] = {}
    arriving: dict[tuple[str, int], str] = {}
    for f in filters:
        i, side = target.get(f["id"]), sides[f["id"]]
        if i is None or side is None:
            continue
        a, b = _span(f)
        if side == "out" and b >= cuts[i].end - slack:
            leaving[(f["kind"], i)] = f["id"]
        elif side == "in" and a <= cuts[i].at + slack:
            arriving[(f["kind"], i)] = f["id"]
        else:
            edge = "end" if side == "out" else "start"
            notes.append(f"filter {f['id']} does not reach the {edge} of its shot, so it is not part of a transition")
    made = [
        Transition(kind, i, cuts[i].end, out, arriving[(kind, i + 1)])
        for (kind, i), out in sorted(leaving.items(), key=lambda x: x[0][1])
        if (kind, i + 1) in arriving and cuts[i + 1].at - cuts[i].end <= slack
    ]
    joined = {t.leaving for t in made} | {t.arriving for t in made}
    for fid in (*leaving.values(), *arriving.values()):
        if fid not in joined:
            notes.append(f"filter {fid} has no partner on the other side of its cut")
    return tuple(made)


def window(
    filters: Sequence[dict[str, Any]], cuts: Sequence[Placed], start: Fraction, end: Fraction
) -> tuple[int, int]:
    """The cuts (first, one past last) to render to preview `[start, end)`: every cut it touches, widened until no
    filter on them reaches outside. ValueError when no cut is there."""
    inside = [i for i, c in enumerate(cuts) if c.at < end and start < c.end]
    if not inside:
        raise ValueError("there is no shot there to preview")
    first, last = inside[0], inside[-1]
    while True:
        a, b = cuts[first].at, cuts[last].end
        lo, hi = first, last
        for f in filters:
            x, y = _span(f)
            if x < b and a < y:
                touched = [i for i, c in enumerate(cuts) if c.at < y and x < c.end]
                lo, hi = min(lo, touched[0]), max(hi, touched[-1])
        if (lo, hi) == (first, last):
            return first, last + 1
        first, last = lo, hi


class CueOut(ApiModel):
    """One event of a filter: what, and from when to when on the timeline (exact seconds)."""

    kind: str
    t: str
    end: str
    intensity: float


class CuesOut(ApiModel):
    filter: str
    rate: str
    cues: list[CueOut]


def cues_of(doc: dict[str, Any], filter_id: str, rate: mediatime.Rate) -> CuesOut:
    """`cues` of one filter of a timeline document. KeyError when it is not on it."""
    found = next((f for f in doc.get("filters", []) if f["id"] == filter_id), None)
    if found is None:
        raise KeyError(f"there is no filter {filter_id} on the timeline")
    return CuesOut(filter=filter_id, rate=str(rate), cues=[CueOut.model_validate(c) for c in cues(found, rate)])


def cues(f: dict[str, Any], rate: mediatime.Rate) -> list[dict[str, Any]]:
    """A filter's events as they will happen, in timeline seconds, without rendering: what an editor draws on the
    filter's bar and what sound design reads."""
    a, b = _span(f)
    schedule = effects.make_schedule(_applied(f, Fraction(0), None), rate.snap(b - a), rate)
    return schedule.shifted(a).cues()
