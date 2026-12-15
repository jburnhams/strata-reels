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


# --- filters ---------------------------------------------------------------------------------------------------------------------


def with_filter():
    doc, ids = td.add(td.empty(), 1, [("0", "4"), ("4", "6")], how="scene", name="Beach")
    doc, f = td.add_filter(
        doc, "vhs", at="1", length="2", params={"rate": 1.5}, seed=3, lane=1, shot=ids[0], label="Glitchy"
    )
    return doc, ids, f


def test_filters_are_items_with_a_lane_a_time_and_a_length_and_may_overlap_anything():
    doc, ids, f = with_filter()
    item = doc["filters"][0]
    assert (item["kind"], item["lane"], item["at"], item["length"], item["seed"], item["label"]) == (
        "vhs",
        1,
        "1",
        "2",
        3,
        "Glitchy",
    )
    assert item["params"] == {"rate": 1.5}
    assert item["attach"] == {"shot": ids[0], "offset": "1"}
    more, g = td.add_filter(
        doc, "focus", at="0", length="10"
    )  # free, past the shots' end, over the same time as the first
    assert [x["id"] for x in more["filters"]] == [f, g]
    assert more["filters"][1]["attach"] is None
    assert doc["filters"][0]["params"] == {"rate": 1.5}
    assert len(doc["filters"]) == 1  # the original is untouched
    assert td.duration(more) == 6  # filters do not lengthen the timeline


def test_an_old_document_without_filters_still_works():
    old = {"version": 1, "seq": 0, "shots": [], "groups": []}
    td.check(old)
    new, _ = td.add_filter(old, "vhs", at="0", length="1")
    assert len(new["filters"]) == 1
    assert "filters" not in old


def test_a_filter_needs_a_length_a_start_a_lane_and_a_shot_that_exists():
    doc, _ids, _ = with_filter()
    with pytest.raises(ValueError, match="needs a length"):
        td.add_filter(doc, "vhs", at="0", length="0")
    with pytest.raises(ValueError, match="before the timeline"):
        td.add_filter(doc, "vhs", at="-1", length="1")
    with pytest.raises(KeyError, match="no shot s99"):
        td.add_filter(doc, "vhs", at="0", length="1", shot="s99")
    with pytest.raises(ValueError, match="lane"):
        td.add_filter(doc, "vhs", at="0", length="1", lane=-1)
    bad = {**doc, "filters": [{**doc["filters"][0], "attach": {"shot": "s99", "offset": "0"}}]}
    with pytest.raises(ValueError, match="not on the timeline"):
        td.check(bad)


def test_an_attached_filter_moves_with_its_shot_or_group_and_a_free_one_stays():
    doc, ids, f = with_filter()
    doc, free = td.add_filter(doc, "focus", at="5", length="1")
    moved = td.move(doc, shot=ids[0], at="10")
    assert {x["id"]: x["at"] for x in moved["filters"]} == {f: "11", free: "5"}
    assert moved["filters"][0]["attach"]["offset"] == "1"  # the same distance from its shot's start
    group = td.move(doc, group_id=doc["groups"][0]["id"], at="20")
    assert {x["id"]: x["at"] for x in group["filters"]} == {f: "21", free: "5"}
    head = td.trim(doc, ids[0], start="1")  # a head trim moves the shot's `at` by 1, and the filter with it
    assert head["shots"][0]["at"] == "1"
    assert head["filters"][0]["at"] == "2"
    assert head["filters"][0]["attach"]["offset"] == "1"
    tail = td.trim(doc, ids[0], end="3")  # a tail trim moves nothing
    assert tail["filters"][0]["at"] == "1"


def test_deleting_a_shot_takes_its_filters_and_leaves_the_others():
    doc, ids, f = with_filter()
    doc, free = td.add_filter(doc, "focus", at="5", length="1")
    after = td.delete(doc, shots=[ids[0]])
    assert [x["id"] for x in after["filters"]] == [free]
    assert [x["id"] for x in td.delete(doc, shots=[ids[1]])["filters"]] == [f, free]
    assert [x["id"] for x in td.delete(doc, groups=[doc["groups"][0]["id"]])["filters"]] == [free]


def test_a_filter_is_moved_trimmed_set_attached_and_deleted():
    doc, ids, f = with_filter()
    moved = td.move_filter(doc, f, at="2", lane=0)
    assert (moved["filters"][0]["at"], moved["filters"][0]["lane"], moved["filters"][0]["attach"]["offset"]) == (
        "2",
        0,
        "2",
    )
    head = td.trim_filter(doc, f, at="2")  # the start moves, the end (3) stays
    assert (head["filters"][0]["at"], head["filters"][0]["length"]) == ("2", "1")
    assert td.trim_filter(doc, f, length="5")["filters"][0]["length"] == "5"
    both = td.trim_filter(doc, f, at="0", length="9")
    assert (both["filters"][0]["at"], both["filters"][0]["length"]) == ("0", "9")
    with pytest.raises(ValueError, match="no length"):
        td.trim_filter(doc, f, at="3")  # past its own end
    changed = td.set_filter(doc, f, params={"rate": 2}, seed=9, label="Other")
    assert (changed["filters"][0]["params"], changed["filters"][0]["seed"], changed["filters"][0]["label"]) == (
        {"rate": 2},
        9,
        "Other",
    )
    free = td.attach_filter(doc, f, None)
    assert free["filters"][0]["attach"] is None
    again = td.attach_filter(free, f, ids[1])  # keeps its place, offset from the new shot (which starts at 4)
    assert again["filters"][0]["at"] == "1"
    assert again["filters"][0]["attach"] == {"shot": ids[1], "offset": "-3"}
    assert td.delete_filters(doc, [f])["filters"] == []
    with pytest.raises(KeyError, match="no filter f99"):
        td.delete_filters(doc, ["f99"])
    with pytest.raises(KeyError, match="no filter f99"):
        td.move_filter(doc, "f99", at="1")


def _with_shot():
    doc, _ = td.add(td.empty(), 1, [("0", "10")], how="shot", name="x")
    return doc


def test_a_filter_knows_whether_it_is_picture_or_sound_and_the_lanes_are_its_own():
    doc, pic = td.add_filter(_with_shot(), "pause", at="2", length="4", lane=1)
    doc, snd = td.add_filter(doc, "hiss", at="2", length="4", lane=1)
    kinds = {f["id"]: (f["domain"], f["lane"]) for f in doc["filters"]}
    assert kinds == {pic: ("picture", 1), snd: ("audio", 1)}  # the same lane number, two stacks
    assert td.domain_of("gain") == "audio" and td.domain_of("vhs") == "picture"  # noqa: PT018


def test_linked_filters_move_together_but_are_trimmed_set_and_deleted_alone():
    doc, pic = td.add_filter(_with_shot(), "pause", at="2", length="4")
    doc, mute = td.add_filter(doc, "gain", at="2", length="4", link=[pic])
    doc, hiss = td.add_filter(doc, "hiss", at="2", length="4", link=[pic])
    by = {f["id"]: f for f in doc["filters"]}
    assert by[pic]["link"] == [mute, hiss] and by[mute]["link"] == [pic]  # noqa: PT018 (both ways)
    moved = td.move_filter(doc, pic, at="5")
    assert {f["at"] for f in moved["filters"]} == {"5"}  # the sound items went with the picture one
    alone = td.move_filter(doc, hiss, lane=2, at="3")
    assert {f["id"]: f["at"] for f in alone["filters"]} == {pic: "3", mute: "3", hiss: "3"}  # a linked move carries all
    trimmed = td.trim_filter(doc, mute, length="1")
    assert {f["id"]: f["length"] for f in trimmed["filters"]} == {pic: "4", mute: "1", hiss: "4"}
    gone = td.delete_filters(doc, [mute])
    assert {f["id"]: f["link"] for f in gone["filters"]} == {pic: [hiss], hiss: [pic]}  # the others lose only that link
    cut = td.unlink_filter(doc, pic)
    assert all(f["link"] == [] for f in cut["filters"])
    assert td.move_filter(cut, pic, at="9")["filters"][1]["at"] == "2"  # unlinked: it moves alone


def test_a_filter_cannot_be_linked_to_itself_or_to_nothing():
    doc, pic = td.add_filter(_with_shot(), "pause", at="0", length="1")
    with pytest.raises(ValueError, match="itself"):
        td.link_filters(doc, pic, pic)
    with pytest.raises(KeyError, match="no filter"):
        td.add_filter(doc, "hiss", at="0", length="1", link=["f99"])


def test_deleting_a_shot_scrubs_the_links_of_the_filters_that_stay():
    doc, ids, f = with_filter()
    doc, free = td.add_filter(doc, "gain", at="5", length="1", link=[f])
    after = td.delete(doc, shots=[ids[0]])
    assert [x["id"] for x in after["filters"]] == [free]
    assert after["filters"][0]["link"] == []
    td.check(after)  # no dangling link, so it saves


def test_a_linked_move_stops_at_zero_for_the_whole_group_and_keeps_the_spacing():
    doc, _ids, f = with_filter()  # vhs at 1
    doc, g = td.add_filter(doc, "gain", at="0", length="1", link=[f])
    out = td.move_filter(doc, f, at="0")  # delta -1 would put the gain below 0, so neither moves
    assert {x["id"]: x["at"] for x in out["filters"]} == {f: "1", g: "0"}
    out = td.move_filter(doc, f, at="4")
    assert {x["id"]: x["at"] for x in out["filters"]} == {f: "4", g: "3"}


def test_two_cameras_may_not_overlap_but_touching_ones_and_other_filters_may():
    doc, _, _ = with_filter()
    one, _ = td.add_filter(doc, "camera", at="0", length="4", params={"waypoints": [{"t": 0, "zoom": 1}]})
    with pytest.raises(ValueError, match="same moment"):
        td.add_filter(one, "camera", at="3", length="4", params={"waypoints": [{"t": 0, "zoom": 1}]})
    td.add_filter(one, "camera", at="4", length="2", params={"waypoints": [{"t": 0, "zoom": 1}]})
    td.add_filter(one, "focus", at="1", length="2")


def test_multilane_video_and_audio_shots_overlap_across_lanes_but_not_on_the_same_lane():
    doc, v0 = td.add(td.empty(), 1, [("0", "10")], how="source", name="Adam.mov", at="0", lane=0, domain="video")
    doc, v1 = td.add(doc, 2, [("0", "10")], how="source", name="Hannah.mp4", at="0", lane=1, domain="video")
    doc, a0 = td.add(doc, 3, [("0", "10")], how="source", name="song.mp3", at="0", lane=0, domain="audio")
    assert doc["groups"] == []  # `source` adds ungrouped
    assert [(td.shot_domain(s), td.shot_lane(s)) for s in doc["shots"]] == [
        ("video", 0),
        ("video", 1),
        ("audio", 0),
    ]
    # Moving v1 onto lane 0 at the same time overlaps v0 and is refused; moving to lane 2 succeeds.
    with pytest.raises(ValueError, match="same moment"):
        td.move(doc, shot=v1[0], at="0", lane=0)
    moved = td.move(doc, shot=v1[0], at="2", lane=2)
    assert td.shot_lane(td.by_id(moved, v1[0])) == 2
    # Moving back to lane 0 after v0 ends clears the explicit `lane` key.
    back = td.move(moved, shot=v1[0], at="10", lane=0)
    assert "lane" not in td.by_id(back, v1[0])
    # Adding a video with no explicit `at` appends to the end of the whole timeline across all lanes.
    stacked, _ = td.add(doc, 4, [("0", "5")], how="source", name="Late.mp4", at="20", lane=1, domain="video")
    appended, late_ids = td.add(stacked, 5, [("0", "3")], how="source", name="Next.mp4", lane=0, domain="video")
    assert td.by_id(appended, late_ids[0])["at"] == "25"
    assert td.shot_domain(td.by_id(back, a0[0])) == "audio"
    assert td.shot_lane(td.by_id(back, v0[0])) == 0
    # Helpers validate corrupt lane/domain values, and group moves refuse lane changes.
    with pytest.raises(ValueError, match="whole number"):
        td.shot_lane({"id": "bad", "lane": True})
    with pytest.raises(ValueError, match="video or audio"):
        td.shot_domain({"id": "bad", "domain": "audoi"})
    grouped, gid = td.group(doc, [v0[0], v1[0]], "Pair")
    with pytest.raises(ValueError, match="one shot at a time"):
        td.move(grouped, group_id=gid, at="0", lane=2)
