"""A project's timeline (app/timelines.py and its routes): revisions saved by compare-and-swap, and chapters, scenes and shots of its
tapes added as exact ranges. Over the test's migrated database with a tape analysed by the real jobs (`tape_models` stands in for
strata-models)."""

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python.tasks import Conflict

from app import chapters, describe, jobs, projects, scenes, shots, sources, speech, timelines
from app.models import Source


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def analysed(engine: Engine, tmp_path, project_name: str | None = "Holiday") -> tuple[int, int]:
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape.mkv" * 500)
    with Session(engine, expire_on_commit=False) as s:
        source, _ = sources.add(s, str(f), probe=answer(TAPE))
        project = projects.create(s, project_name or "x")
        projects.add_source(s, project, source)
        source.sha256 = (b"tape.mkv".hex() * 64)[:64]
        s.commit()
        shots.detect(s, source)
        shots.keyframes(s, source)
        scenes.find_scenes(s, source)
        speech.transcribe(s, source)
        describe.describe(s, source)
        chapters.find_chapters(s, source)
        return source.id, project.id


def test_a_timeline_starts_empty_and_each_add_is_a_saved_revision(engine, tmp_path, tape_models):
    sid, pid = analysed(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        empty = timelines.get(s, project)
        assert (empty.revision, empty.duration_seconds, empty.doc["shots"]) == (None, 0.0, [])
        one = timelines.add(s, project, None, source_id=sid, kind="scene", index=0, at=None, author="person")
        two = timelines.add(s, project, one.id, source_id=sid, kind="chapter", index=0, at=None, author="person")
        shown = timelines.get(s, project)
        assert shown.revision == two.id
        assert str(shown.label).startswith("Added ")
        assert [g["how"] for g in shown.doc["groups"]] == ["scene", "chapter"]
        assert shown.doc["groups"][0]["origin"] == {"source_id": sid, "kind": "scene", "index": 0}
        assert [r.id for r in timelines.revisions(s, project)] == [two.id, one.id]
        assert two.base_id == one.id


def test_a_save_on_an_old_revision_is_a_conflict_and_changes_nothing(engine, tmp_path, tape_models):
    sid, pid = analysed(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        one = timelines.add(s, project, None, source_id=sid, kind="shot", index=0, at=None, author="a")
        with pytest.raises(Conflict):
            timelines.add(s, project, None, source_id=sid, kind="shot", index=0, at="100", author="b")
        assert timelines.get(s, project).revision == one.id
        assert len(timelines.revisions(s, project)) == 1


def test_adding_names_what_is_missing(engine, tmp_path, tape_models):
    sid, pid = analysed(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        with pytest.raises(KeyError, match="not in the project"):
            timelines.add(s, project, None, source_id=sid + 99, kind="scene", index=0, at=None, author="a")
        for kind in ("shot", "scene", "chapter"):
            with pytest.raises(KeyError, match="has no"):
                timelines.add(s, project, None, source_id=sid, kind=kind, index=99, at=None, author="a")  # type: ignore[arg-type]


def test_the_routes_add_edit_and_list_and_a_stale_base_is_409(client: TestClient, engine, tmp_path, tape_models):
    sid, pid = analysed(engine, tmp_path)
    base = f"/api/projects/{pid}/timeline"
    assert client.get(base).json()["revision"] is None
    r = client.post(f"{base}/add", json={"base": None, "source_id": sid, "kind": "scene", "index": 0})
    assert r.status_code == 201
    body = r.json()
    shot_ids = [x["id"] for x in body["doc"]["shots"]]
    gid = body["doc"]["groups"][0]["id"]
    ungrouped = client.post(f"{base}/edit", json={"base": body["revision"], "op": "ungroup", "group": gid}).json()
    assert ungrouped["doc"]["groups"] == []
    regrouped = client.post(
        f"{base}/edit", json={"base": ungrouped["revision"], "op": "group", "shots": shot_ids, "name": "Mine"}
    ).json()
    assert regrouped["doc"]["groups"][0]["name"] == "Mine"
    moved = client.post(
        f"{base}/edit",
        json={"base": regrouped["revision"], "op": "move", "group": regrouped["doc"]["groups"][0]["id"], "at": "50"},
    ).json()
    assert moved["doc"]["shots"][0]["at"] == "50"
    trimmed = client.post(
        f"{base}/edit", json={"base": moved["revision"], "op": "trim", "shots": [shot_ids[0]], "end": "1"}
    ).json()
    assert trimmed["duration_seconds"] > 0
    audio = client.post(
        f"{base}/edit",
        json={
            "base": trimmed["revision"],
            "op": "audio",
            "shots": [shot_ids[0]],
            "gain_db": -6,
            "stems": [{"stem": "speech"}],
        },
    ).json()
    assert audio["doc"]["shots"][0]["stems"][0]["stem"] == "speech"
    deleted = client.post(
        f"{base}/edit", json={"base": audio["revision"], "op": "delete", "group": audio["doc"]["groups"][0]["id"]}
    ).json()
    assert deleted["doc"]["shots"] == []
    stale = client.post(f"{base}/add", json={"base": body["revision"], "source_id": sid, "kind": "shot", "index": 0})
    assert stale.status_code == 409
    assert len(client.get(f"{base}/revisions").json()) == 7
    assert client.post(f"{base}/edit", json={"base": deleted["revision"], "op": "ungroup"}).status_code == 400
    assert client.post(f"{base}/edit", json={"base": deleted["revision"], "op": "trim"}).status_code == 400
    assert client.post(f"{base}/edit", json={"base": deleted["revision"], "op": "audio"}).status_code == 400
    assert client.get("/api/projects/999/timeline").status_code == 404


def test_a_stale_edit_is_a_conflict_before_it_is_applied_and_a_long_name_fits_the_history(
    engine, tmp_path, tape_models
):
    sid, pid = analysed(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        one = timelines.add(s, project, None, source_id=sid, kind="shot", index=0, at=None, author="a")
        shot = timelines.get(s, project).doc["shots"][0]["id"]
        timelines.edit(s, project, one.id, {"op": "delete", "shots": [shot], "group": None}, author="b")
        # an edit of the deleted shot on the old base: a conflict (409), not a 404 for a shot the other tab removed
        with pytest.raises(Conflict):
            timelines.edit(s, project, one.id, {"op": "move", "shots": [shot], "group": None, "at": "5"}, author="a")
        with pytest.raises(Conflict):
            timelines.add(s, project, one.id, source_id=sid, kind="shot", index=0, at=None, author="a")
        newest = timelines.head(s, project)
        assert newest is not None
        long = timelines.save(s, project, newest.id, newest.doc, label="x" * 500, author="a")
        assert len(long.label) == timelines.LABEL_CHARS
        assert long.label.endswith("…")


def test_a_chapter_made_from_other_scenes_than_the_ones_read_is_refused(engine, tmp_path, tape_models, monkeypatch):
    sid, pid = analysed(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        source = s.get(sources.Source, sid)
        assert source is not None
        made = chapters.current(s, source)
        assert made is not None
        # a regrouping lands between the two reads: `chapters.current` then answers for scenes the shots were not read from
        stale = type(
            "R", (), {"parameters": {**made.parameters, "scenes": "an older grouping"}, "payload": made.payload}
        )()
        monkeypatch.setattr(chapters, "current", lambda db, src: stale)
        with pytest.raises(ValueError, match="grouped again"):
            timelines.add(s, project, None, source_id=sid, kind="chapter", index=0, at=None, author="a")


def test_going_back_to_a_saved_state_saves_it_again_as_the_newest(client: TestClient, engine, tmp_path, tape_models):
    sid, pid = analysed(engine, tmp_path)
    base = f"/api/projects/{pid}/timeline"
    first = client.post(f"{base}/add", json={"base": None, "source_id": sid, "kind": "scene", "index": 0}).json()
    gid = first["doc"]["groups"][0]["id"]
    deleted = client.post(f"{base}/edit", json={"base": first["revision"], "op": "delete", "group": gid}).json()
    assert deleted["doc"]["shots"] == []
    back = client.post(
        f"{base}/edit", json={"base": deleted["revision"], "op": "restore", "revision": first["revision"]}
    )
    assert back.status_code == 200
    assert back.json()["doc"] == first["doc"]
    assert back.json()["revision"] > deleted["revision"]
    assert back.json()["label"].startswith("Went back to: ")
    # a state that is not this timeline's, or none named, is a 404
    assert (
        client.post(
            f"{base}/edit", json={"base": back.json()["revision"], "op": "restore", "revision": 99999}
        ).status_code
        == 404
    )
    assert client.post(f"{base}/edit", json={"base": back.json()["revision"], "op": "restore"}).status_code == 404


def test_a_trim_cannot_reach_past_the_end_of_the_tape(client: TestClient, engine, tmp_path, tape_models):
    sid, pid = analysed(engine, tmp_path)
    base = f"/api/projects/{pid}/timeline"
    added = client.post(f"{base}/add", json={"base": None, "source_id": sid, "kind": "shot", "index": 0}).json()
    shot = added["doc"]["shots"][0]["id"]
    with Session(engine) as s:
        length = s.get(Source, sid).duration
    assert length
    too_far = client.post(
        f"{base}/edit", json={"base": added["revision"], "op": "trim", "shots": [shot], "end": str(length + 5)}
    )
    assert too_far.status_code == 400
    assert "long" in too_far.json()["detail"]
    ok = client.post(f"{base}/edit", json={"base": added["revision"], "op": "trim", "shots": [shot], "end": "1"})
    assert ok.status_code == 200


def test_the_routes_add_move_set_and_delete_filters_and_refuse_bad_settings(
    client: TestClient, engine, tmp_path, tape_models
):
    sid, pid = analysed(engine, tmp_path)
    base = f"/api/projects/{pid}/timeline"
    first = client.post(f"{base}/add", json={"base": None, "source_id": sid, "kind": "scene", "index": 0}).json()
    shot = first["doc"]["shots"][0]["id"]
    added = client.post(
        f"{base}/edit",
        json={"base": first["revision"], "op": "filter_add", "kind": "vhs", "at": "0", "length": "2", "seed": 3},
    )
    assert added.status_code == 200, added.text
    body = added.json()
    fid = body["doc"]["filters"][0]["id"]
    assert body["doc"]["filters"][0]["kind"] == "vhs"
    bad = client.post(
        f"{base}/edit",
        json={"base": body["revision"], "op": "filter_set", "filter": fid, "params": {"no_such_setting": 1}},
    )
    assert bad.status_code == 400
    attached = client.post(
        f"{base}/edit", json={"base": body["revision"], "op": "filter_attach", "filter": fid, "shots": [shot]}
    ).json()
    assert attached["doc"]["filters"][0]["attach"]["shot"] == shot
    gone = client.post(f"{base}/edit", json={"base": attached["revision"], "op": "filter_delete", "filter": fid}).json()
    assert gone["doc"]["filters"] == []


def test_a_preset_adds_the_picture_filter_with_its_sound_as_linked_items(
    client: TestClient, engine, tmp_path, tape_models
):
    sid, pid = analysed(engine, tmp_path)
    base = f"/api/projects/{pid}/timeline"
    first = client.post(f"{base}/add", json={"base": None, "source_id": sid, "kind": "scene", "index": 0}).json()
    got = client.post(
        f"{base}/edit",
        json={"base": first["revision"], "op": "filter_preset", "preset": "pause", "at": "1", "length": "3"},
    )
    assert got.status_code == 200, got.text
    items = got.json()["doc"]["filters"]
    assert [(f["kind"], f["domain"]) for f in items] == [("pause", "picture"), ("gain", "audio"), ("hiss", "audio")]
    assert items[0]["params"]["audio_mode"] == "keep" and items[0]["params"]["hiss"] == 0  # noqa: PT018 (the sound is theirs)
    assert items[1]["params"]["mute"] is True and items[0]["link"] == [items[1]["id"], items[2]["id"]]  # noqa: PT018
    assert [f["lane"] for f in items[1:]] == [0, 1]  # the hiss stacks over the mute, whatever their ids sort as
    unknown = client.post(
        f"{base}/edit",
        json={"base": got.json()["revision"], "op": "filter_preset", "preset": "nope", "at": "0", "length": "1"},
    )
    assert unknown.status_code == 400 and "pause" in unknown.json()["detail"]  # noqa: PT018
    unlinked = client.post(
        f"{base}/edit", json={"base": got.json()["revision"], "op": "filter_unlink", "filter": items[0]["id"]}
    ).json()
    assert unlinked["doc"]["filters"][0]["link"] == []


def test_the_filter_kinds_list_each_with_its_domain_settings_and_the_presets(client: TestClient):
    body = client.get("/api/filter-kinds").json()
    kinds = {k["kind"]: k for k in body["kinds"]}
    assert {"vhs", "focus", "pause", "gain", "hiss"} <= set(kinds)
    assert kinds["gain"]["domain"] == "audio" and kinds["pause"]["domain"] == "picture"  # noqa: PT018
    assert {f["name"] for f in kinds["gain"]["settings"]} == {"mute", "gain_db", "fade"}
    assert body["presets"] == [
        {"name": "pause", "label": "Paused VHS", "kind": "pause", "companions": ["gain", "hiss"]}
    ]


def test_add_source_and_add_all_stack_videos_and_audio_tracks(client: TestClient, engine, tmp_path):
    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "adam.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        v2_f = tmp_path / "hannah.mp4"
        v2_f.write_bytes(b"v2" * 200)
        v2, _ = sources.add(s, str(v2_f), probe=answer(TAPE))
        a1_f = tmp_path / "song.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))
        p = projects.create(s, "Jingle Bells")
        projects.add_source(s, p, v1)
        projects.add_source(s, p, v2)
        projects.add_source(s, p, a1)
        s.commit()
        pid, a1_id = p.id, a1.id

    base = f"/api/projects/{pid}/timeline"
    # Add all sources stacked onto their own lanes at 0:00 (no scenes needed).
    r = client.post(f"{base}/add-all", json={"base": None, "stack": True})
    assert r.status_code == 201, r.text
    body = r.json()
    shots_out = body["doc"]["shots"]
    assert len(shots_out) == 3
    assert [(s.get("domain", "video"), s.get("lane", 0), s["at"]) for s in shots_out] == [
        ("video", 0, "0"),
        ("video", 1, "0"),
        ("audio", 0, "0"),
    ]

    # Single audio source can also be added directly via `kind="source"` onto a new lane.
    r2 = client.post(
        f"{base}/add",
        json={"base": body["revision"], "source_id": a1_id, "kind": "source", "lane": 1, "at": "0"},
    )
    assert r2.status_code == 201, r2.text
    assert len(r2.json()["doc"]["shots"]) == 4

    # Calling add-all with stack=False appends sequentially on lane 0 of each domain.
    r3 = client.post(f"{base}/add-all", json={"base": r2.json()["revision"], "stack": False})
    assert r3.status_code == 201, r3.text
    shots3 = r3.json()["doc"]["shots"]
    assert len(shots3) == 7
    video_lane0 = [s for s in shots3 if s.get("domain", "video") == "video" and s.get("lane", 0) == 0]
    assert len(video_lane0) == 3

    # An image source cannot be added via kind="source".
    img_probe = {
        **TAPE,
        "format": {**TAPE["format"], "format_name": "image2", "duration": "1.0"},
        "streams": [TAPE["streams"][0]],
    }
    with Session(engine) as s:
        img_f = tmp_path / "photo.jpg"
        img_f.write_bytes(b"jpg" * 100)
        img, _ = sources.add(s, str(img_f), probe=answer(img_probe))
        projects.add_source(s, projects.get(s, pid), img)
        s.commit()
        img_id = img.id
    bad_img = client.post(f"{base}/add", json={"base": r3.json()["revision"], "source_id": img_id, "kind": "source"})
    assert bad_img.status_code == 400
    assert "not a video or audio source" in bad_img.json()["detail"]

    # Toggle mute & video_mute across multiple shots via op="audio"
    shot_ids = [shots_out[0]["id"], shots_out[1]["id"]]
    m1 = client.post(
        f"{base}/edit",
        json={"base": r3.json()["revision"], "op": "audio", "shots": shot_ids, "mute": True, "video_mute": True},
    )
    assert m1.status_code == 200, m1.text
    for sid in shot_ids:
        edited = next(sh for sh in m1.json()["doc"]["shots"] if sh["id"] == sid)
        assert edited["mute"] is True
        assert edited["video_mute"] is True

    m2 = client.post(
        f"{base}/edit",
        json={"base": m1.json()["revision"], "op": "audio", "shots": shot_ids, "mute": False, "video_mute": False},
    )
    assert m2.status_code == 200, m2.text
    edited2 = next(sh for sh in m2.json()["doc"]["shots"] if sh["id"] == shot_ids[0])
    assert edited2["mute"] is False
    assert "video_mute" not in edited2

    # Empty shots list is refused
    assert (
        client.post(
            f"{base}/edit", json={"base": m2.json()["revision"], "op": "audio", "shots": [], "mute": True}
        ).status_code
        == 400
    )

    # GET /api/sources/{id}/audio streams audio-only files with audio/* MIME and 404s when missing or video has no proxy
    aud_resp = client.get(f"/api/sources/{a1_id}/audio")
    assert aud_resp.status_code == 200
    assert aud_resp.headers["content-type"].startswith("audio/")
    assert aud_resp.content == b"a1" * 200
    (tmp_path / "song.mp3").unlink()
    assert client.get(f"/api/sources/{a1_id}/audio").status_code == 404
    v1_id = shots_out[0]["source_id"]
    assert client.get(f"/api/sources/{v1_id}/audio").status_code == 404
