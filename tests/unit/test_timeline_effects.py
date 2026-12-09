"""A timeline's filters as a render's effects (app/timeline_effects.py), against the real `strata_python.effects`."""

from fractions import Fraction
from typing import Any

import pytest
from strata_python import effects, mediatime

from app import timeline_effects as fx

R = mediatime.Rate.parse(25)
CUTS = [fx.Placed(Fraction(0), Fraction(4)), fx.Placed(Fraction(4), Fraction(6)), fx.Placed(Fraction(12), Fraction(3))]


def item(fid: str, kind: str, at: float, length: float, lane: int = 0, seed: int = 0, **params: Any) -> dict[str, Any]:
    return {
        "id": fid,
        "kind": kind,
        "at": mediatime.text(mediatime.rational(str(at))),
        "length": mediatime.text(mediatime.rational(str(length))),
        "lane": lane,
        "seed": seed,
        "params": params,
    }


def test_a_filter_inside_a_shot_goes_on_that_cut_timed_from_its_start():
    p = fx.plan([item("f1", "vhs", 5, 2, seed=7, intensity=0.8)], CUTS, R)
    assert p.on_output == () and p.where == {"f1": 1}  # noqa: PT018
    (made,) = p.on_cuts[1]
    assert (made.effect, made.start, made.end, made.seed, made.params["intensity"]) == ("vhs", 1, 3, 7, 0.8)
    assert p.on_cuts[0] == () and p.transitions == () and p.notes == ()  # noqa: PT018


def test_a_filter_over_several_shots_goes_on_the_output_and_takes_the_lanes_above_it_with_it():
    filters = [item("top", "vhs", 5, 1, lane=1), item("wide", "vhs", 2, 6, lane=0), item("apart", "vhs", 13, 1, lane=2)]
    p = fx.plan(filters, CUTS, R)
    assert [(a.start, a.end) for a in p.on_output] == [(2, 8), (5, 6)]  # lane order, edit time
    assert p.where == {"wide": None, "top": None, "apart": 2}


def test_two_filters_meeting_at_a_cut_are_a_transition():
    filters = [
        item("out", "focus", 2, 2),
        item("in", "focus", 4, 5, side="in"),
        item("v1", "vhs", 1, 3, lane=1, transition="out"),
        item("v2", "vhs", 4, 3, lane=1, transition="in"),
    ]
    p = fx.plan(filters, CUTS, R)
    assert p.transitions == (
        fx.Transition("focus", 0, Fraction(4), "out", "in"),
        fx.Transition("vhs", 0, Fraction(4), "v1", "v2"),
    )
    assert [a.end for a in p.on_cuts[0]] == [None, None] and [a.start for a in p.on_cuts[1]] == [0, 0]  # noqa: PT018
    assert p.notes == ()


def test_a_transition_longer_than_its_shot_is_trimmed_to_it():
    filters = [item("out", "focus", 2, 8, side="out"), item("in", "focus", 10, 2, side="in")]
    cuts = [
        fx.Placed(Fraction(0), Fraction(7)),
        fx.Placed(Fraction(7), Fraction(3)),
        fx.Placed(Fraction(10), Fraction(1)),
    ]
    p = fx.plan(filters, cuts, R)
    assert p.where["out"] == 1 and (p.on_cuts[1][0].start, p.on_cuts[1][0].end) == (0, None)  # noqa: PT018
    assert p.transitions == (fx.Transition("focus", 1, Fraction(10), "out", "in"),)


def test_what_does_not_work_as_placed_is_said():
    filters = [
        item("short", "focus", 1, 1),  # leaving, but ends mid-shot
        item("alone", "focus", 4, 2, side="in"),
        item("gap", "focus", 8, 2),  # before the gap: nothing arrives straight after it
        item("far", "vhs", 40, 1),
    ]
    p = fx.plan(filters, CUTS, R)
    said = " | ".join(p.notes)
    assert "short does not reach the end" in said and "alone has no partner" in said  # noqa: PT018
    assert "gap has no partner" in said and "far is outside the shots" in said  # noqa: PT018
    assert p.transitions == () and "far" not in p.where  # noqa: PT018


def test_nothing_to_do_leaves_a_renders_key_alone_and_filters_change_it():
    assert fx.plan([], CUTS, R).key() is None
    one = fx.plan([item("f", "vhs", 1, 1)], CUTS, R).key()
    two = fx.plan([item("f", "vhs", 1, 1, seed=1)], CUTS, R).key()
    assert one is not None and one != two  # noqa: PT018


def test_settings_an_effect_refuses_are_refused():
    with pytest.raises(ValueError, match="no effect called"):
        fx.plan([item("f", "sepia", 1, 1)], CUTS, R)


def test_a_preview_takes_whole_cuts_until_no_filter_is_split():
    cuts = [fx.Placed(Fraction(i * 2), Fraction(2)) for i in range(6)]
    filters = [item("a", "vhs", 3, 4), item("b", "vhs", 6.5, 2), item("c", "vhs", 11, 1)]
    assert fx.window(filters, cuts, Fraction(4), Fraction(5)) == (1, 5)
    assert fx.window([], cuts, Fraction(4), Fraction(5)) == (2, 3)
    with pytest.raises(ValueError, match="no shot"):
        fx.window([], cuts, Fraction(40), Fraction(41))


def test_cues_are_the_renders_events_in_timeline_time():
    f = item("f", "vhs", 10, 4, seed=3, rate=2.0)
    rows = fx.cues(f, R)
    own = effects.make_schedule(effects.Applied("vhs", {"rate": 2.0}, seed=3), Fraction(4), R).cues()
    assert [r["kind"] for r in rows] == [r["kind"] for r in own] and rows  # noqa: PT018
    assert all(mediatime.rational(r["t"]) >= 10 for r in rows)


@pytest.mark.parametrize("side", ["out", "in"])
def test_every_planned_effect_can_be_scheduled_over_its_cut(side):
    p = fx.plan([item("f", "focus", 1.01, 2.98, side=side)], CUTS, R)
    (made,) = p.on_cuts[0]
    s = effects.make_schedule(made, Fraction(4), R)
    assert s.curves["sigma"]
