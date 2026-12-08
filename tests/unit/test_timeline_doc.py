"""The timeline document (app/timeline_doc.py): pure edits of plain JSON, with no database. Each edit returns a new document."""

import pytest

from app import timeline_doc as td


def two_groups():
    doc, a = td.add(td.empty(), 1, [("0", "4"), ("4", "6")], how="scene", name="Beach")
    doc, b = td.add(doc, 2, [("10", "13")], how="chapter", name="Dinner")
    return doc, a, b


def test_adding_places_shots_one_after_another_and_groups_by_how_they_came():
    doc, a, b = two_groups()
    assert [(s["at"], s["start"], s["end"]) for s in doc["shots"]] == [
        ("0", "0", "4"),
        ("4", "4", "6"),
        ("6", "10", "13"),
    ]
    assert [(g["name"], g["how"], g["members"]) for g in doc["groups"]] == [
        ("Beach", "scene", a),
        ("Dinner", "chapter", b),
    ]
    assert td.duration(doc) == 9
    lone, ids = td.add(doc, 1, [("20", "22")], how="shot", name="x", at="30")
    assert len(lone["groups"]) == 2
    assert (lone["shots"][-1]["id"], lone["shots"][-1]["at"]) == (ids[0], "30")
    assert (doc["shots"][-1]["at"], len(doc["shots"])) == ("6", 3)  # the original is untouched


def test_add_refuses_nothing_backwards_and_an_unknown_way():
    with pytest.raises(ValueError, match="empty"):
        td.add(td.empty(), 1, [], how="shot", name="x")
    with pytest.raises(ValueError, match="needs a length"):
        td.add(td.empty(), 1, [("5", "5")], how="shot", name="x")
    with pytest.raises(ValueError, match="one of"):
        td.add(td.empty(), 1, [("0", "1")], how="clip", name="x")  # type: ignore[arg-type]


def test_group_regroups_and_drops_a_group_left_empty_and_ungroup_keeps_the_shots():
    doc, _a, b = two_groups()
    first = doc["groups"][0]["members"]
    moved, gid = td.group(doc, [first[0], b[0]], "Mixed")
    groups = {g["id"]: g for g in moved["groups"]}
    assert (groups[gid]["how"], groups[gid]["members"]) == ("manual", [first[0], b[0]])
    assert len(moved["groups"]) == 2  # the chapter lost its only shot and went
    assert td.ungroup(moved, gid)["shots"] == moved["shots"]
    assert [g["id"] for g in td.ungroup(moved, gid)["groups"]] != [g["id"] for g in moved["groups"]]
    with pytest.raises(ValueError, match="at least one"):
        td.group(doc, [], "x")
    with pytest.raises(KeyError, match="no shot"):
        td.group(doc, ["nope"], "x")
    with pytest.raises(KeyError, match="no group"):
        td.ungroup(doc, "nope")


def test_moving_a_group_keeps_its_spacing_and_refuses_an_overlap():
    doc, _a, b = two_groups()
    gid = doc["groups"][0]["id"]
    out = td.move(doc, group_id=gid, at="20")
    assert [s["at"] for s in out["shots"]] == ["6", "20", "24"]
    with pytest.raises(ValueError, match="same moment"):
        td.move(doc, shot=b[0], at="2")
    with pytest.raises(ValueError, match="before the timeline"):
        td.move(doc, shot=b[0], at="-1")
    with pytest.raises(ValueError, match="one of the two"):
        td.move(doc, at="1")


def test_trimming_the_start_keeps_the_end_where_it_was_and_the_end_leaves_the_start():
    doc, a, _ = two_groups()
    out = td.trim(doc, a[1], start="5")
    shot = next(s for s in out["shots"] if s["id"] == a[1])
    assert (shot["start"], shot["end"], shot["at"]) == ("5", "6", "5")
    out = td.trim(doc, a[0], end="3")
    assert next(s for s in out["shots"] if s["id"] == a[0])["end"] == "3"
    with pytest.raises(ValueError, match="no length"):
        td.trim(doc, a[0], end="0")


def test_delete_takes_shots_and_whole_groups_and_leaves_no_empty_group():
    doc, a, b = two_groups()
    assert [s["id"] for s in td.delete(doc, groups=[doc["groups"][0]["id"]])["shots"]] == b
    left = td.delete(doc, shots=b)
    assert (len(left["groups"]), [s["id"] for s in left["shots"]]) == (1, a)
    with pytest.raises(KeyError):
        td.delete(doc, shots=["nope"])


def test_audio_sets_gain_and_stems_and_names_only_real_stems():
    doc, a, _ = two_groups()
    out = td.set_audio(
        doc, a[0], gain_db=-3, stems=[{"stem": "music", "mute": True}, {"stem": "speaker:S1", "gain_db": 2}]
    )
    shot = next(s for s in out["shots"] if s["id"] == a[0])
    assert (shot["gain_db"], shot["stems"]) == (
        -3.0,
        [
            {"stem": "music", "gain_db": 0.0, "mute": True},
            {"stem": "speaker:S1", "gain_db": 2.0, "mute": False},
        ],
    )
    with pytest.raises(ValueError, match="not a stem"):
        td.set_audio(doc, a[0], stems=[{"stem": "bass"}])


def test_check_finds_a_broken_document():
    doc, a, _ = two_groups()
    doc["groups"][0]["members"].append("ghost")
    with pytest.raises(ValueError, match="not on the timeline"):
        td.check(doc)
    doc, a, _b = two_groups()
    doc["groups"][1]["members"].append(a[0])
    with pytest.raises(ValueError, match="two groups"):
        td.check(doc)
    doc, a, _ = two_groups()
    doc["shots"].append(dict(doc["shots"][0]))
    with pytest.raises(ValueError, match="twice"):
        td.check(doc)


def test_a_gain_must_be_a_number():
    doc, a, _ = two_groups()
    for bad in (None, "loud", float("nan"), True):
        with pytest.raises(ValueError, match="decibels"):
            td.set_audio(doc, a[0], stems=[{"stem": "music", "gain_db": bad}])
    with pytest.raises(ValueError, match="decibels"):
        td.set_audio(doc, a[0], gain_db="3")  # type: ignore[arg-type]
