"""Who is on the tape (app/people.py, its stages and its routes) over the test's migrated database, with strata-models
stood in for over real HTTP: `tape_faces` answers face-tracks with probes.TRACKS (A in the first two shots, B beside A in
the second and alone in the last), and the stand-in face store (strata-python's `fake_models.faces`) keeps the stills,
the person's decisions and people, and groups tracks by likeness."""

import datetime
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python.clients import faces as fs
from strata_python.clients import models as sm

from app import describe, jobs, overrides, people, projects, results, scenes, settings, shots, sources, speech
from app.models import Source


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def added(engine: Engine, tmp_path, name: str = "tape.mkv", sha: str = "ab") -> Source:
    f = tmp_path / name
    f.write_bytes(b"tape" * 500 + name.encode())
    with Session(engine, expire_on_commit=False) as s:
        source, _ = sources.add(s, str(f), probe=answer(TAPE))
        source.sha256 = sha * 32
        s.commit()
    return source


def tracked(s: Session, src: Source) -> None:
    shots.detect(s, src)
    shots.keyframes(s, src)
    scenes.find_scenes(s, src)
    people.track(s, src)
    people.store(s, src)


def by_group(got: people.People) -> dict[str, list[str]]:
    return {g.tracks[0]: g.tracks for g in got.groups}


def test_tracks_are_asked_shot_by_shot_and_kept_in_a_file(engine, tmp_path, tape_faces):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        with pytest.raises(KeyError, match="no shots yet"):
            people.track(s, src)
        shots.detect(s, src)
        r, new = people.track(s, src)
        assert new
        (job,) = [j for j in tape_faces.jobs if j["role"] == "face-tracks"]
        assert job["params"]["cuts"] == [4.0, 10.0]  # no track runs across a cut
        assert job["params"]["out_dir"].startswith(os.path.join(os.path.dirname(people._file(r)), "stills"))  # pyright: ignore[reportPrivateUsage]
        assert (r.kind, r.model, r.parameters["stills"]) == ("face-tracks", "buffalo_l-tracks", 3)
        assert [t["id"] for t in r.payload["tracks"]] == [1, 2, 3, 4]
        assert r.payload["together"] == [[2, 3]]
        assert "embedding" not in r.payload["tracks"][0]  # the file has those
        assert people.tracks_of(r).tracks[0].embedding == [1.0, 0.0]
        assert people.track(s, src) == (r, False)  # stored: not asked again
        os.remove(people._file(r))  # pyright: ignore[reportPrivateUsage]
        again, _ = people.track(s, src)  # its file gone: asked again, the same row kept (append-only)
        assert again.id == r.id
        assert os.path.isfile(people._file(again))  # pyright: ignore[reportPrivateUsage]
        assert len([j for j in tape_faces.jobs if j["role"] == "face-tracks"]) == 2


def test_every_still_goes_into_the_face_store_under_the_tapes_tag(engine, tmp_path, tape_faces, monkeypatch):
    src = added(engine, tmp_path)
    models: list[str] = []
    index = fs.index
    monkeypatch.setattr(fs, "index", lambda *a, **k: (models.append(k["model"]), index(*a, **k))[1])
    with Session(engine) as s:
        with pytest.raises(KeyError, match="no face tracks"):
            people.store(s, src)
        tracked(s, src)
        kept = people.current_store(s, src)
        assert kept is not None
        assert kept.payload["tag"] == "strata-reels:" + "ab" * 8
        assert {k: len(v) for k, v in kept.payload["faces"].items()} == {"1": 2, "2": 2, "3": 2, "4": 2}
        assert people.store(s, src) == (kept, False)
        tracking = kept.parameters["tracks"]
    # under the embeddings' model (the faces pack's), so every app's search compares them with its photos: not face-tracks' own name
    assert models == ["buffalo_l"] * 8
    store = tape_faces.faces
    assert store.tags == {"strata-reels": True}  # other apps see these faces only when they ask for them
    assert len(store.images) == 8
    first = store.images[1]
    assert (first["app"], first["ref"], first["width"], first["height"]) == (
        "strata-reels",
        f"abababababababab/{tracking[:16]}/t1/1.000",  # a new tracking never answers an earlier one's picture
        720,
        576,
    )
    assert first["tags"] == ["strata-reels", "strata-reels:abababababababab"]
    assert first["faces"][0]["box"] == [40.0, 100.0, 200.0, 300.0]  # a 720-wide tape's stills are not scaled


def test_a_still_of_a_wide_video_has_its_box_in_the_frames_pixels():
    assert people.still_size(720, 576) == (720, 576)
    assert people.still_size(3840, 2160) == (1600, 900)
    assert people.still_size(1921, 1081) == (1600, 900)


def test_answers_are_read_back_through_the_opt_in_tag(engine, tmp_path, tape_faces, monkeypatch):
    # The face store lists an opt-in tag's pictures only to a caller who names that tag (the stand-in does not): a read by
    # the tape's tag answered nothing on the real service, so every answer looked unanswered after a reload.
    images = fs.images

    def as_the_service(app=None, *, tag=None, page=500):
        hidden = {t for t, opt_in in tape_faces.faces.tags.items() if opt_in and t != tag}
        return (i for i in images(app, tag=tag, page=page) if not hidden & set(i.tags))

    monkeypatch.setattr(fs, "images", as_the_service)
    src = added(engine, tmp_path)
    with Session(engine) as s:
        tracked(s, src)
        people.answer(s, src, ["1", "2"], "name", author="person", name="Ann")
        got = people.people_of(s, src, done=False)
        assert (got.named, got.open, [p.name for p in got.people]) == (2, 2, ["Ann"])
        assert by_group(got) == {"3": ["3", "4"]}


def test_the_tab_keeps_what_the_face_store_said_and_an_answer_shows_at_once(engine, tmp_path, tape_faces, monkeypatch):
    asked: list[str] = []
    for name in ("images", "identity", "group_tracks"):
        real = getattr(fs, name)
        monkeypatch.setattr(fs, name, lambda *a, _real=real, _name=name, **k: (asked.append(_name), _real(*a, **k))[1])
    src = added(engine, tmp_path)
    with Session(engine) as s:
        tracked(s, src)
        people.people_of(s, src, done=False)
        assert sorted(asked) == ["group_tracks", "images"]
        people.people_of(s, src, done=False)  # a reload asks nothing
        assert sorted(asked) == ["group_tracks", "images"]
        people.answer(s, src, ["1", "2"], "name", author="person", name="Ann")
        asked.clear()
        got = people.people_of(s, src, done=False)
        assert ([p.name for p in got.people], got.named, got.open) == (["Ann"], 2, 2)
        assert asked == ["group_tracks"]  # the rest grouped again; the answer and the new name were kept here
        people.answer(s, src, ["3"], "not-faces", author="person")
        assert (people.people_of(s, src, done=False).not_faces, asked.count("images")) == (1, 0)


def test_naming_a_group_skipping_one_and_the_gate(engine, tmp_path, tape_faces, client: TestClient):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        tracked(s, src)
        got = people.people_of(s, src, done=False)
        assert by_group(got) == {"1": ["1", "2"], "3": ["3", "4"]}  # A twice, B twice: two people to name
        assert (got.open, got.named, got.done) == (4, 0, False)
        a = next(g for g in got.groups if g.tracks[0] == "1")
        assert (a.seconds, a.first) == (7.5, 0.5)
        kept = people.current_store(s, src)
        assert kept is not None
        # every track once, the longest first, each with its first still
        assert [(m.track, m.face) for m in a.members] == [(k, kept.payload["faces"][k][0]) for k in ("2", "1")]
        assert people.is_open(s, src)
    sid = src.id
    named = client.post(f"/api/sources/{sid}/people", json={"tracks": ["1", "2"], "answer": "name", "name": "Ann"})
    assert named.status_code == 200
    body = named.json()
    assert [(p["name"], p["tracks"], p["seconds"]) for p in body["people"]] == [("Ann", 2, 7.5)]
    assert [g["tracks"] for g in body["groups"]] == [["3", "4"]]
    assert (body["open"], body["named"]) == (2, 2)
    assert [p["name"] for p in client.get("/api/people", params={"q": "an"}).json()] == ["Ann"]
    skipped = client.post(f"/api/sources/{sid}/people", json={"tracks": ["3", "4"], "answer": "skip"}).json()
    assert (skipped["groups"], skipped["open"], skipped["skipped"]) == ([], 0, 2)
    with Session(engine) as s:
        assert not people.is_open(s, src)  # the gate's policy lets the tape on
        assert len(people.said_key(s, src)) == 2  # both answers are the cast stage's input
        kept = people.current_store(s, src)
        assert kept is not None
        assert people.skipped(s, src, kept) == {"3", "4"}
        # a skip from another tracking is of other tracks, whatever their numbers
        overrides.add(
            s, "tape", src.id, people.SKIP, {"tracks": ["1"], "tracking": "an-earlier-tracking"}, author="ada"
        )
        assert people.skipped(s, src, kept) == {"3", "4"}
    bad = client.post(f"/api/sources/{sid}/people", json={"tracks": ["9"], "answer": "skip"})
    assert (bad.status_code, bad.json()["detail"]) == (400, "no track 9 on tape.mkv")
    nameless = client.post(f"/api/sources/{sid}/people", json={"tracks": ["1"], "answer": "name"})
    assert nameless.json()["detail"] == "a new person needs a name"


def test_not_faces_and_a_person_known_already(engine, tmp_path, tape_faces):
    src = added(engine, tmp_path)
    ann = fs.create_identity(name="Ann", app="strata-reels")
    with Session(engine) as s:
        tracked(s, src)
        people.answer(s, src, ["1", "2"], "name", author="person", person=ann.id)
        people.answer(s, src, ["3"], "not-faces", author="person")
        got = people.people_of(s, src, done=False)
        assert (got.named, got.not_faces, got.open) == (2, 1, 1)
        assert [p.id for p in got.people] == [ann.id]
        assert by_group(got) == {"4": ["4"]}


def test_a_known_person_is_suggested_and_hidden_faces_wait_for_nobody(engine, tmp_path, tape_faces):
    src = added(engine, tmp_path)
    ann = fs.create_identity(name="Ann", app="strata-reels")
    tape_faces.faces.suggest["1"] = ann.id
    with Session(engine) as s:
        tracked(s, src)
        got_groups = people.people_of(s, src, done=False).groups
        groups = {g.tracks[0]: g for g in got_groups}
        suggested = groups["1"].suggested
        assert suggested is not None
        assert (suggested.id, suggested.name) == (ann.id, "Ann")
        assert groups["3"].suggested is None
        kept = people.current_store(s, src)
        assert kept is not None
        tape_faces.faces.hidden.update(f for ids in kept.payload["faces"].values() for f in ids)  # all under the bar
        assert people.people_of(s, src, done=False).groups == got_groups  # the tab keeps what it was told a while
        people.forget()
        got = people.people_of(s, src, done=False)
        assert (got.groups, got.hidden, got.open) == ([], 4, 0)
        assert not people.is_open(s, src)


def test_the_tracks_state_comes_from_its_stills():
    faces = {"a": [1, 2], "b": [3], "c": [4], "d": [5], "e": [6]}
    said = {1: (7, "confirmed"), 2: (8, "suggested"), 3: (None, "rejected"), 4: (7, "suggested")}
    got = people.decide(faces, said, skips={"c", "b"}, hidden={"e"})
    assert got.status == {"a": "named", "b": "not-face", "c": "skipped", "d": "open", "e": "hidden"}
    assert got.person == {"a": 7}
    assert got.open() == ["d"]


def test_where_a_face_is_in_words():
    assert people.where([0, 0, 100, 200], 720, 576) == "on the left, close to the camera"
    assert people.where([300, 0, 400, 100], 720, 576) == "in the middle"
    assert people.where([600, 0, 640, 40], 720, 576) == "on the right, far away"
    t = sm.FaceTrack(1, 0, 1.0, 2.0, 3, None, [], [[1.0, 1, 2, 3, 4, 0.9], [1.5, 5, 6, 7, 8, 0.9]], [])
    assert people.box_at(t, 1.4) == [5, 6, 7, 8]
    assert people.box_at(t, 2.5) is None


def test_the_cast_says_who_is_in_each_scene_and_where_on_each_keyframe(engine, tmp_path, tape_faces):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        tracked(s, src)
        people.answer(s, src, ["1", "2"], "name", author="person", name="Ann")
        people.answer(s, src, ["3", "4"], "name", author="person", name="Ben")
        r, new = people.cast(s, src)
        assert new
        assert people.cast(s, src) == (r, False)
        assert people.current_cast(s, src) == r
        first, second = r.payload["scenes"]
        assert [(p["name"], p["seconds"]) for p in first["people"]] == [("Ann", 7.5), ("Ben", 3.0)]
        assert [p["name"] for p in second["people"]] == ["Ben"]
        assert people.in_scene(r.payload, "10") == second["people"]
        assert people.in_scene(r.payload, "99") == []
        # the keyframes: 49 (Ann, close, on the left), 174 (Ann and Ben), 324 (Ben)
        assert people.for_describer(r.payload, [49, 174]) == [
            {"name": "Ann", "seen": [{"frame": 1, "where": "on the left, close to the camera"}, {"frame": 2, "where": "on the left"}]},
            {"name": "Ben", "seen": [{"frame": 2, "where": "on the right"}]},
        ]  # fmt: skip
        assert people.for_describer(None, [49]) == []
        # the describer is given them, and a description says who does what
        speech.transcribe(s, src)
        made = describe.describe(s, src)
        asked = [j["params"]["context"]["people"] for j in tape_faces.jobs if j["role"] == "scene-describe"]
        assert [p["name"] for p in asked[0]] == ["Ann", "Ben"]
        assert made[0][0].payload["people"] == asked[0]
        # Ben renamed through this app: a new cast, which the descriptions are keyed on
        people.answer(s, src, ["4"], "name", author="person", name="Benjamin")
        later, _ = people.cast(s, src)
        assert later.id != r.id
        assert [p["name"] for p in later.payload["scenes"][1]["people"]] == ["Benjamin"]


def test_the_tape_waits_for_its_people_then_goes_on(engine, tmp_path, tape_faces, client: TestClient, monkeypatch):
    src = added(engine, tmp_path)
    q = jobs.queue(engine)
    jobs.ingest_later(q, src)
    (job,) = jobs.work(q)
    assert job.result is not None
    assert job.result["waiting"] == ["name_people"]
    stages = job.result["stages"]
    assert (stages["store_faces"], stages["cast"], stages["describe"], stages["transcript"]) == (
        "done", "blocked", "blocked", "done",
    )  # fmt: skip
    got = client.get(f"/api/sources/{src.id}/people").json()
    assert (len(got["groups"]), got["done"]) == (2, False)
    member = got["groups"][0]["members"][0]
    face, link = member["face"], member["crop"]
    assert link.startswith("/api/files/")
    assert link.endswith(f"/face-crops/{src.id}/{face}")
    with monkeypatch.context() as m:  # served with no database: a request that opened a session would fail here
        m.setattr(Session, "execute", lambda *_a, **_k: pytest.fail("a crop asked the database"))
        crop = client.get(link)
    assert (crop.status_code, crop.content[:4], crop.headers["content-type"]) == (200, b"\x89PNG", "image/png")
    # only the faces this tape's answer named: another face, or another tape's path, is not reachable with it
    signature = link.split("/")[3]
    assert client.get(f"/api/files/{signature}/face-crops/{src.id}/999").status_code == 404
    assert client.get(f"/api/files/{signature}/face-crops/{src.id + 1}/{face}").status_code == 404
    assert client.get(f"/api/sources/{src.id}/faces/{face}/crop").status_code == 404  # the old route is gone
    # kept once fetched: shown again with the face store out of reach
    assert os.path.isfile(os.path.join(settings.SETTINGS.home(), people.CROPS, str(src.id), str(face)))
    with monkeypatch.context() as m:
        m.setattr(fs, "crop_url", lambda face_id: "http://127.0.0.1:9/nothing")
        again = client.get(link)
        assert (again.status_code, again.content) == (200, crop.content)
    client.post(
        f"/api/sources/{src.id}/people", json={"tracks": got["groups"][0]["tracks"], "answer": "name", "name": "Ann"}
    )
    jobs.work(q)
    assert client.get(f"/api/sources/{src.id}/people").json()["done"] is False  # Ben is left
    # the person skips the rest: the gate's own approve
    subject = jobs.subject_of(src)
    approved = client.post(f"/api/workflows/tape/subjects/{subject}/stages/name_people/approve", json={}).json()
    assert {s["name"]: s["state"] for s in approved["stages"]}["name_people"] == "done"
    jobs.work(q)
    assert client.get(f"/api/sources/{src.id}/people").json()["done"] is True
    scenes_now = client.get(f"/api/sources/{src.id}/scenes").json()
    assert scenes_now["analysis"]["cast"] is True
    assert [[p["name"] for p in sc["people"]] for sc in scenes_now["scenes"]] == [["Ann"], []]
    assert scenes_now["scenes"][0]["description"]["who"] == []  # the stand-in describer says nobody


def test_fill_crop_takes_only_crop_paths_and_reads_a_copy_kept_before_the_links(isolated_env, monkeypatch):
    assert people.fill_crop("face-crops/1") is None
    assert people.fill_crop("face-crops/1/x") is None
    assert people.fill_crop("thumbs/1/2") is None
    old = os.path.join(settings.SETTINGS.home(), people.CROPS, "1", "2.webp")
    os.makedirs(os.path.dirname(old))
    with open(old, "wb") as f:
        f.write(b"RIFF....WEBP")
    monkeypatch.setattr(fs, "crop_url", lambda face_id: pytest.fail("fetched a crop it had"))
    assert people.fill_crop("face-crops/1/2") == b"RIFF....WEBP"


def test_no_stage_holds_a_database_connection_while_strata_models_works(engine, tmp_path, tape_faces):
    """Every stage gives its connection back before it waits on a model (`results.release`): the shared Postgres ends a
    session left idle in a transaction, and a stage that held one for an hour's transcription starved the other apps."""
    held: dict[str, int] = {}
    for role, given in list(tape_faces.results.items()):

        def answering(params, role=role, given=given):
            held[role] = engine.pool.checkedout()  # asked while the stage waits on this job
            return given(params) if callable(given) else given

        tape_faces.results[role] = answering
    src = added(engine, tmp_path)
    q = jobs.queue(engine)
    jobs.ingest_later(q, src)
    jobs.work(q)
    assert {"shot-boundaries", "image-embed", "faces", "face-tracks", "transcribe"} <= set(held)
    assert held == dict.fromkeys(held, 0)


def test_a_project_adds_a_person_up_across_its_tapes_and_lists_the_tapes_not_ready(engine, tmp_path, tape_faces):
    one = added(engine, tmp_path, "one.mkv", "ab")
    two = added(engine, tmp_path, "two.mkv", "cd")
    bare = added(engine, tmp_path, "bare.mkv", "ef")
    ann = fs.create_identity(name="Ann", app="strata-reels")
    with Session(engine) as s:
        tracked(s, one)
        tracked(s, two)
        people.answer(s, one, ["1", "2"], "name", author="person", person=ann.id)
        people.answer(s, two, ["1"], "name", author="person", person=ann.id)
        got = people.project_people(s, [one, bare, two])
        assert got.waiting == ["bare.mkv"]
        (who,) = got.people
        assert (who.id, who.name, who.tracks) == (ann.id, "Ann", 3)
        assert [(t.source_name, t.tracks) for t in who.tapes] == [("one.mkv", 2), ("two.mkv", 1)]
        assert who.seconds == round(sum(t.seconds for t in who.tapes), 1)
        assert (who.crop or "").startswith("/api/files/")
        assert people.project_people(s, []) == people.ProjectPeople(people=[], waiting=[])


def test_the_project_people_route_reads_its_members_and_refuses_a_missing_project(
    engine, tmp_path, tape_faces, client: TestClient
):
    one = added(engine, tmp_path, "one.mkv", "ab")
    with Session(engine) as s:
        tracked(s, one)
        project = projects.create(s, "Both")
        src = s.get(Source, one.id)
        assert src is not None
        projects.add_source(s, project, src)
        s.commit()
        pid = project.id
        people.answer(s, src, ["1", "2"], "name", author="person", name="Ann")
    got = client.get(f"/api/projects/{pid}/people").json()
    assert ([p["name"] for p in got["people"]], got["waiting"]) == (["Ann"], [])
    assert client.get("/api/projects/999/people").status_code == 404


def test_a_cold_project_read_scans_the_apps_pictures_once_however_many_tapes(engine, tmp_path, tape_faces, monkeypatch):
    one = added(engine, tmp_path, "one.mkv", "ab")
    two = added(engine, tmp_path, "two.mkv", "cd")
    scans: list[int] = []
    real = fs.images
    monkeypatch.setattr(fs, "images", lambda *a, **k: (scans.append(1), real(*a, **k))[1])
    with Session(engine) as s:
        tracked(s, one)
        tracked(s, two)
        people.answer(s, one, ["1", "2"], "name", author="person", name="Ann")
        people.answer(s, two, ["1"], "name", author="person", name="Bea")
        people._forget_old()  # pyright: ignore[reportPrivateUsage]
        people.forget()
        scans.clear()
        got = people.project_people(s, [one, two])
        assert sorted(p.name or "" for p in got.people) == ["Ann", "Bea"]
        assert len(scans) == 1


def test_skipped_groups_can_be_listed_and_reanswered(engine, tmp_path, tape_faces):
    one = added(engine, tmp_path, "one.mkv", "ab")
    with Session(engine) as s:
        tracked(s, one)
        # Skip a shorter group (track 2) first, then a longer group (track 1): skipped_groups stays longest-first.
        people.answer(s, one, ["2"], "skip", author="person")
        people.answer(s, one, ["1"], "skip", author="person")
        s.commit()
        after_skip = people.people_of(s, one, done=False)
        assert after_skip.skipped == 2
        assert len(after_skip.skipped_groups) == 2
        assert after_skip.skipped_groups[0].seconds >= after_skip.skipped_groups[1].seconds
        assert {t for g in after_skip.skipped_groups for t in g.tracks} == {"1", "2"}

        # Re-answering one track removes only that track from skipped_groups; marking the rest clears it.
        people.answer(s, one, ["1"], "name", author="person", name="Ann")
        s.commit()
        partial = people.people_of(s, one, done=False)
        assert partial.skipped == 1
        assert [g.tracks for g in partial.skipped_groups] == [["2"]]
        assert [p.name for p in partial.people] == ["Ann"]

        people.answer(s, one, ["2"], "not-faces", author="person")
        s.commit()
        cleared = people.people_of(s, one, done=False)
        assert cleared.skipped == 0
        assert cleared.skipped_groups == []


def test_precompute_persists_people_view_and_serves_without_face_store_calls(engine, tmp_path, tape_faces, monkeypatch):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        tracked(s, src)
        people.answer(s, src, ["1", "2"], "name", author="person", name="Ann")
        monkeypatch.setattr(people, "list_identity_packs", lambda _pid: [])
        row = people.precompute(s, src)
        assert row is not None
        assert row.kind == people.VIEW_KIND

        # Simulate a server restart: RAM caches are empty, durable SQLite snapshot remains.
        people._kept.clear()  # pyright: ignore[reportPrivateUsage]
        people._max_view_id.clear()  # pyright: ignore[reportPrivateUsage]
        people._forgotten_upto.clear()  # pyright: ignore[reportPrivateUsage]

        calls: list[str] = []
        real_images = fs.images
        real_group = fs.group_tracks
        monkeypatch.setattr(fs, "images", lambda *a, **k: (calls.append("images"), real_images(*a, **k))[1])
        monkeypatch.setattr(fs, "group_tracks", lambda *a, **k: (calls.append("group"), real_group(*a, **k))[1])

        got = people.people_of(s, src, done=True)
        assert got.done is True
        assert [p.name for p in got.people] == ["Ann"]
        assert got.named == 2
        assert calls == []

        proj = people.project_people(s, [src])
        assert [p.name for p in proj.people] == ["Ann"]
        assert calls == []

        refreshed = people.people_of(s, src, done=False, refresh=True)
        assert refreshed.done is False
        assert "images" in calls


def test_known_identities_cached_filtered_and_invalidated_on_name(engine, tmp_path, tape_faces, monkeypatch):
    src = added(engine, tmp_path)
    fs.create_identity(name="Ann", app="strata-reels")
    calls: list[str | None] = []
    real_identities = fs.identities
    monkeypatch.setattr(fs, "identities", lambda *a, **k: (calls.append(k.get("q")), real_identities(*a, **k))[1])
    with Session(engine) as s:
        tracked(s, src)
        first = people.known(s)
        assert [p.name for p in first] == ["Ann"]
        assert len(calls) == 1

        filtered = people.known(s, q="an")
        assert [p.name for p in filtered] == ["Ann"]
        assert people.known(s, q="zzz") == []
        assert len(calls) == 1  # filtered in memory, no extra strata-models call

        people.answer(s, src, ["1"], "name", author="person", name="Bea")
        after = people.known(s)
        assert sorted(p.name or "" for p in after) == ["Ann", "Bea"]
        assert len(calls) == 2


def test_cast_reference_packs_caches_settled_skips_running_and_invalidates(engine, tmp_path, tape_faces, monkeypatch):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        tracked(s, src)
        people.answer(s, src, ["1", "2"], "name", author="person", name="Ann")
        ann_id = people.people_of(s, src, done=False).people[0].id

        slot_status = ["running"]
        pack_calls: list[int] = []

        def fake_packs(pid: int) -> list[people.ReferencePack]:
            pack_calls.append(pid)
            return [
                people.ReferencePack(
                    id="pack-1",
                    identity_id=pid,
                    target_age=30.0,
                    slots=[people.ReferencePackSlot(pose="front", status=slot_status[0])],
                )
            ]

        monkeypatch.setattr(people, "list_identity_packs", fake_packs)
        monkeypatch.setattr(people, "_estimate_dob", lambda _db, _who: "1970-01-01")

        # While running=True, every call fetches live without writing SQLite rows on each poll.
        r1 = people.cast_reference_packs(s, src)
        assert r1.running is True
        r2 = people.cast_reference_packs(s, src)
        assert r2.running is True
        assert len(pack_calls) == 2
        assert results.history(s, src, people.PACKS_VIEW_KIND) == []

        # Once settled (running=False), the answer is persisted and reused even across restarts.
        slot_status[0] = "ready"
        r3 = people.cast_reference_packs(s, src)
        assert r3.running is False
        assert len(pack_calls) == 3
        assert len(results.history(s, src, people.PACKS_VIEW_KIND)) == 1

        people._kept.clear()  # pyright: ignore[reportPrivateUsage]
        people._max_view_id.clear()  # pyright: ignore[reportPrivateUsage]
        people._forgotten_upto.clear()  # pyright: ignore[reportPrivateUsage]
        r4 = people.cast_reference_packs(s, src)
        assert r4.running is False
        assert r4.people[0].packs[0].id == "pack-1"
        assert len(pack_calls) == 3  # served from SQLite cast-packs-view

        # Refresh clears in-memory caches and fetches live.
        r4_refreshed = people.cast_reference_packs(s, src, refresh=True)
        assert r4_refreshed.running is False
        assert len(pack_calls) == 4

        # Explicit invalidation (e.g. after slot regeneration) forces a live fetch.
        people.invalidate_cast_packs(s, identity_id=ann_id)
        r5 = people.cast_reference_packs(s, src)
        assert r5.running is False
        assert len(pack_calls) == 5


def test_warm_all_and_server_refresh_and_regenerate_invalidation(client, engine, tmp_path, tape_faces, monkeypatch):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        tracked(s, src)
        people.answer(s, src, ["1", "2"], "name", author="person", name="Ann")
        s.commit()
        sid = src.id

    pack_calls: list[int] = []

    def fake_packs(pid: int) -> list[people.ReferencePack]:
        pack_calls.append(pid)
        return [
            people.ReferencePack(
                id="pack-1",
                identity_id=pid,
                target_age=30.0,
                slots=[people.ReferencePackSlot(pose="front", status="ready")],
            )
        ]

    monkeypatch.setattr(people, "list_identity_packs", fake_packs)
    monkeypatch.setattr(people, "_estimate_dob", lambda _db, _who: "1970-01-01")
    monkeypatch.setattr(
        people,
        "regenerate_reference_pack_slot",
        lambda pid, pack_id, *, pose: people.ReferencePack(
            id=pack_id,
            identity_id=pid,
            target_age=30.0,
            slots=[people.ReferencePackSlot(pose=pose, status="queued")],
        ),
    )

    # warm_all populates people-view, cast-packs-view, and known identities.
    people.warm_all(engine)
    assert len(pack_calls) == 1

    # Subsequent HTTP GETs hit the warm caches without extra strata-models calls.
    ident_calls: list[int] = []
    real_identities = fs.identities
    monkeypatch.setattr(fs, "identities", lambda *a, **k: (ident_calls.append(1), real_identities(*a, **k))[1])
    img_calls: list[int] = []
    real_images = fs.images
    monkeypatch.setattr(fs, "images", lambda *a, **k: (img_calls.append(1), real_images(*a, **k))[1])

    assert client.get(f"/api/sources/{sid}/people").status_code == 200
    assert client.get(f"/api/sources/{sid}/cast-reference-packs").status_code == 200
    assert client.get("/api/people").status_code == 200
    assert (img_calls, pack_calls, ident_calls) == ([], [pack_calls[0]], [])

    # ?refresh=true bypasses caches on all three endpoints.
    assert client.get(f"/api/sources/{sid}/people?refresh=true").status_code == 200
    assert len(img_calls) == 1
    assert client.get(f"/api/sources/{sid}/cast-reference-packs?refresh=true").status_code == 200
    assert len(pack_calls) == 2
    assert client.get("/api/people?refresh=true").status_code == 200
    assert len(ident_calls) == 1

    # Regenerating a pack slot via HTTP invalidates the cached cast-packs-view.
    ann_id = client.get(f"/api/sources/{sid}/people").json()["people"][0]["id"]
    regen = client.post(f"/api/people/{ann_id}/reference-packs/pack-1/regenerate", json={"pose": "front"})
    assert regen.status_code == 200
    assert client.get(f"/api/sources/{sid}/cast-reference-packs").status_code == 200
    assert len(pack_calls) == 3


def test_stale_while_revalidate_serves_immediately_and_refreshes_once_in_background(
    engine, tmp_path, tape_faces, monkeypatch
):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        tracked(s, src)
        people.answer(s, src, ["1", "2"], "name", author="person", name="Ann")
        monkeypatch.setattr(people, "list_identity_packs", lambda _pid: [])
        row = people.precompute(s, src)
        assert row is not None
        # Age the persisted snapshot past KEEP_S.
        row.created = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=people.KEEP_S + 60)
        s.commit()

        # Mutate the face store externally (hide all remaining open tracks) so a fresh read differs.
        kept = people.current_store(s, src)
        assert kept is not None
        tape_faces.faces.hidden.update(f for ids in kept.payload["faces"].values() for f in ids)

        started: list[int] = []
        entered = threading.Event()
        release = threading.Event()
        real_images = fs.images

        def slow_images(*a, **k):
            started.append(1)
            entered.set()
            release.wait(timeout=5.0)
            return real_images(*a, **k)

        monkeypatch.setattr(fs, "images", slow_images)

        # Two back-to-back stale reads both return the stale payload immediately and spawn only one background refresh.
        first = people.people_of(s, src, done=False)
        assert entered.wait(timeout=5.0)
        second = people.people_of(s, src, done=False)
        assert first.open == 2
        assert second.open == 2
        release.set()

        # Wait for the background revalidation thread to record the refreshed snapshot.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            s.expire_all()
            cur = results.current(s, src, people.VIEW_KIND)
            if cur and cur[0].id != row.id:
                break
            time.sleep(0.02)

        assert len(started) == 1
        refreshed = people.people_of(s, src, done=False)
        assert refreshed.open == 0
        assert refreshed.hidden == 2


def test_cast_packs_invalidation_during_fetch_and_cross_tape_generate(engine, tmp_path, tape_faces, monkeypatch):
    one = added(engine, tmp_path, "one.mkv", "ab")
    two = added(engine, tmp_path, "two.mkv", "cd")
    with Session(engine) as s:
        tracked(s, one)
        tracked(s, two)
        ann = fs.create_identity(name="Ann", app="strata-reels")
        people.answer(s, one, ["1"], "name", author="person", person=ann.id)
        people.answer(s, two, ["1"], "name", author="person", person=ann.id)

        pack_calls: list[int] = []

        def fake_packs(pid: int) -> list[people.ReferencePack]:
            pack_calls.append(pid)
            return [
                people.ReferencePack(
                    id="p1",
                    identity_id=pid,
                    target_age=30.0,
                    slots=[people.ReferencePackSlot(pose="front", status="ready")],
                )
            ]

        monkeypatch.setattr(people, "list_identity_packs", fake_packs)
        monkeypatch.setattr(people, "_estimate_dob", lambda _db, _who: "1970-01-01")
        monkeypatch.setattr(
            people,
            "create_identity_pack",
            lambda pid, **_k: people.ReferencePack(
                id="p2",
                identity_id=pid,
                target_age=35.0,
                slots=[people.ReferencePackSlot(pose="front", status="ready")],
            ),
        )

        # Populate settled snapshots for both tapes.
        people.cast_reference_packs(s, one)
        people.cast_reference_packs(s, two)
        assert len(pack_calls) == 2

        # Generating a pack on tape `one` also invalidates tape `two`'s cached snapshot for the same identity.
        people.generate_cast_reference_packs(s, one, identity_id=ann.id, target_age=35.0)
        assert len(pack_calls) == 3
        people.cast_reference_packs(s, two)
        assert len(pack_calls) == 4

        # An invalidation occurring while a live fetch is in flight prevents that fetch from saving a settled snapshot.
        def invalidating_packs(pid: int) -> list[people.ReferencePack]:
            pack_calls.append(pid)
            people.invalidate_cast_packs(s, identity_id=pid)
            return [
                people.ReferencePack(
                    id="p-stale",
                    identity_id=pid,
                    target_age=30.0,
                    slots=[people.ReferencePackSlot(pose="front", status="ready")],
                )
            ]

        monkeypatch.setattr(people, "list_identity_packs", invalidating_packs)
        people.cast_reference_packs(s, one, refresh=True)
        # Restore normal packs; next read must fetch live because the raced fetch did not overwrite the invalidation.
        monkeypatch.setattr(people, "list_identity_packs", fake_packs)
        before = len(pack_calls)
        people.cast_reference_packs(s, one)
        assert len(pack_calls) == before + 1

        # Recording a new chapters grouping invalidates the cached cast-packs-view.
        found_shots = shots.current(s, one)
        assert found_shots is not None
        sc_res, _ = results.record(
            s,
            one,
            "scenes",
            results.Provenance(role="scenes"),
            inputs=[one.sha256 or ""],
            parameters={"shots": found_shots.cache_key},
            payload={"scenes": [{"start": "0", "end": "10", "shots": [0]}]},
        )
        results.record(
            s,
            one,
            "chapters",
            results.Provenance(role="chapters"),
            inputs=[one.sha256 or ""],
            parameters={"scenes": sc_res.cache_key, "rev": 1},
            payload={"chapters": [{"start": "0", "scenes": [0]}]},
        )
        people.cast_reference_packs(s, one)
        assert len(pack_calls) == before + 2
