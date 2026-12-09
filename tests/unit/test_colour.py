"""Each shot's colour fix (src/app/colour.py): asked for from the keyframes, kept on the tape, left alone where the person says, cut
into the render at the shot boundaries, and part of the render's key. The tape is the shared one (probes.SHOTS: three shots, at
frames 0, 100 and 250, the keyframes of each in its own range), and strata-models' answer gives each shot a different grade."""

import pathlib
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient
from probes import STILL, TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import chapters, colour, describe, jobs, projects, reels, renders, scenes, shots, sources, speech
from app.models import Source


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs.records()


def analysed(engine: Engine, tmp_path) -> int:
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape.mkv" * 500)
    with Session(engine, expire_on_commit=False) as s:
        source, _ = sources.add(s, str(f), probe=answer(TAPE))
        projects.add_source(s, projects.library(s), source)
        source.sha256 = (b"tape.mkv".hex() * 64)[:64]
        s.commit()
        shots.detect(s, source)
        shots.keyframes(s, source)
        scenes.find_scenes(s, source)
        speech.transcribe(s, source)
        describe.describe(s, source)
        chapters.find_chapters(s, source)
        colour.find_grades(s, source)
        return source.id


def test_every_shot_has_a_grade_kept_on_the_tape_and_asked_for_once(engine, tmp_path, tape_models):
    sid = analysed(engine, tmp_path)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        r = colour.current(s, src)
        assert r is not None
        got = r.payload["shots"]
        assert [(x["start_frame"], x["end_frame"]) for x in got] == [(0, 100), (100, 250), (250, 400)]
        assert len({tuple(x["grade"]["gain"]) for x in got}) == 3  # each shot has its own
        assert all(x["frames"] >= 1 for x in got)
        again, new = colour.find_grades(s, src)
        assert (again.id, new) == (r.id, False)  # the same request is stored: strata-models is not asked again
    assert [j["role"] for j in tape_models.jobs].count("colour-estimate") == 1


def test_a_clip_is_cut_where_its_shots_change_and_the_ends_stay_exact(engine, tmp_path, tape_models):
    sid = analysed(engine, tmp_path)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        a, b = Fraction(5, 2), Fraction(12)
        pieces = colour.spans(s, src, a, b, fix=True)
        assert [(p.start, p.end) for p in pieces] == [(a, Fraction(4)), (Fraction(4), Fraction(10)), (Fraction(10), b)]
        assert all(p.grade is not None for p in pieces)
        assert len({p.grade for p in pieces}) == 3
        inside = colour.spans(s, src, Fraction(5), Fraction(6), fix=True)
        assert [(p.start, p.end) for p in inside] == [(5, 6)]
        assert inside[0].grade is not None
        off = colour.spans(s, src, a, b, fix=False)
        assert [(p.start, p.end, p.grade) for p in off] == [(a, b, None)]


def test_a_shot_the_person_leaves_has_no_fix_and_the_stored_result_is_untouched(engine, tmp_path, tape_models):
    sid = analysed(engine, tmp_path)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        before = colour.current(s, src)
        assert before is not None
        colour.leave(s, src, 100, True, author="person")
        colour.leave(s, src, 100, True, author="person")  # saying it again changes nothing
        pieces = colour.spans(s, src, Fraction(2), Fraction(12), fix=True)
        assert [p.grade is None for p in pieces] == [False, True, False]
        after = colour.current(s, src)
        assert after is not None
        assert after.id == before.id
        colour.leave(s, src, 100, False, author="person")
        assert all(p.grade is not None for p in colour.spans(s, src, Fraction(2), Fraction(12), fix=True))
        with pytest.raises(KeyError, match="no shot starting at frame 7"):
            colour.leave(s, src, 7, True, author="person")


def test_a_tape_with_no_grades_yet_is_rendered_as_it_is(engine, tmp_path, tape_models):
    sid = analysed(engine, tmp_path)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        s.execute(colour.results.Result.__table__.delete().where(colour.results.Result.kind == "colour"))  # type: ignore[attr-defined]
        s.commit()
        assert [(p.start, p.end, p.grade) for p in colour.spans(s, src, Fraction(1), Fraction(3), fix=True)] == [
            (1, 3, None)
        ]


def test_grades_made_from_other_keyframes_than_the_shots_now_have_count_as_none(engine, tmp_path, tape_models):
    sid = analysed(engine, tmp_path)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        r = colour.current(s, src)
        assert r is not None
        r.parameters = {**r.parameters, "keyframes": "of-a-cut-since-moved"}  # the shots were re-cut after the grades
        s.commit()
        assert colour.current(s, src) is None
        assert colour.shots_of(s, src) == []
        assert [p.grade for p in colour.spans(s, src, Fraction(1), Fraction(3), fix=True)] == [None]


def test_the_render_cuts_at_the_shots_with_each_grade_and_the_fix_is_in_the_key(engine, tmp_path, tape_models, made):
    sid = analysed(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        library = projects.library(s)
        reel, rev = reels.create(s, library, src, Fraction(12))
        fixed = renders.key_of(s, rev)
        projects.set_look(s, library, None, 1.0, neutralise=False)
        plain = renders.key_of(s, rev)
        assert plain != fixed  # the fix is part of what was made
        projects.set_look(s, library, None, 1.0, neutralise=True)
        assert renders.key_of(s, rev) == fixed
        colour.leave(s, src, 100, True, author="person")
        assert renders.key_of(s, rev) != fixed  # and so is the person's word on a shot
        colour.leave(s, src, 100, False, author="person")
        row = renders.request(s, q, reel, rev)
        rid = row.id
    jobs.work(q)
    with Session(engine) as s:
        row = s.get(renders.Render, rid)  # type: ignore[attr-defined]
        assert row is not None
        assert row.manifest is not None
        body = pathlib.Path(renders.path_of(row)).read_text(encoding="utf-8")
    assert body.count("Grade(") >= 2  # at least two cuts came with a fix: the clips cross shots


def test_the_route_turns_the_fix_off_and_on_and_leaves_it_when_not_said(client: TestClient):
    pid = client.post("/api/projects", json={"name": "Holidays"}).json()["id"]
    assert client.get(f"/api/projects/{pid}").json()["neutralise"] is True  # on by default
    off = client.put(f"/api/projects/{pid}/look", json={"look": None, "neutralise": False}).json()
    assert off["neutralise"] is False
    same = client.put(f"/api/projects/{pid}/look", json={"look": "builtin:cool-day"}).json()
    assert same["neutralise"] is False  # not said: left as it was
    assert client.put(f"/api/projects/{pid}/look", json={"neutralise": True}).json()["neutralise"] is True


def test_a_sample_picture_is_shown_with_its_own_shots_fix(engine, tmp_path, tape_models, made):
    from app import derived, looks

    sid = analysed(engine, tmp_path)
    with Session(engine, expire_on_commit=False) as s:
        src = s.get(Source, sid)
        assert src is not None
        derived.make(s, src, "thumbnails")
        library = projects.library(s)
        picked = looks.samples(s, library)
        assert picked
        got = [looks.sample_fix(s, library, o.n) for o in picked]
        assert all(g is not None for g in got)
        assert len({g.gain for g in got if g is not None}) >= 2  # samples from different shots have different fixes
        colour.leave(s, src, 0, True, author="person")
        first = [o for o in picked if o.time < 4]
        assert first
        assert looks.sample_fix(s, library, first[0].n) is None  # a shot the person left has none
        with pytest.raises(KeyError, match="no sample"):
            looks.sample_fix(s, library, 99)


def test_a_sample_a_little_after_a_frame_takes_the_next_frames_shot(engine, tmp_path, tape_models, monkeypatch):
    from app import looks

    sid = analysed(engine, tmp_path)
    with Session(engine, expire_on_commit=False) as s:
        library = projects.library(s)
        # shot two starts at frame 100 (4 s at 25 fps); a picture at 3.95 is frame 99's, one at 3.999 is the first frame at or after it: 100's
        sample = lambda t: [(looks.SampleOut(n=0, source_id=sid, source_name="t", time=t), "x.jpg")]  # noqa: E731
        monkeypatch.setattr(looks, "_pool", lambda db, project: sample(3.95))
        before = looks.pick(s, library, 0, fix=True)[1]
        monkeypatch.setattr(looks, "_pool", lambda db, project: sample(3.999))
        after = looks.pick(s, library, 0, fix=True)[1]
        assert before is not None
        assert after is not None
        assert before.gain != after.gain
        assert looks.pick(s, library, 0, fix=False) == ("x.jpg", None)


def test_the_routes_list_a_tapes_shots_and_leave_one(client: TestClient, engine, tmp_path, tape_models):
    sid = analysed(engine, tmp_path)
    got = client.get(f"/api/sources/{sid}/colour").json()
    assert [(x["start_frame"], x["end_frame"], x["left"]) for x in got] == [
        (0, 100, False),
        (100, 250, False),
        (250, 400, False),
    ]
    assert got[1]["start"] == 4.0
    assert set(got[0]["grade"]) == {"black", "white", "gain", "saturation"}
    left = client.put(f"/api/sources/{sid}/colour/100", json={"leave": True}).json()
    assert [x["left"] for x in left] == [False, True, False]
    assert [x["left"] for x in client.put(f"/api/sources/{sid}/colour/100", json={"leave": False}).json()] == [
        False
    ] * 3
    assert client.put(f"/api/sources/{sid}/colour/7", json={"leave": True}).status_code == 404
    assert client.get("/api/sources/99/colour").status_code == 404


def test_a_tape_with_no_grades_lists_none(client: TestClient, engine, tmp_path):
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape.mkv" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        sid = src.id
    assert client.get(f"/api/sources/{sid}/colour").json() == []


def test_each_shot_keeps_the_light_strata_models_read_and_the_route_shows_it(
    client: TestClient, engine, tmp_path, tape_models
):
    sid = analysed(engine, tmp_path)
    got = client.get(f"/api/sources/{sid}/colour").json()
    assert [x["light"]["warmth"] for x in got] == ["warm", "neutral", "cool"]  # each shot has its own
    assert got[0]["light"]["cct"] == 4200
    assert set(got[0]["light"]) >= {"tint", "mean_luma", "exposure", "confidence"}
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        r = colour.current(s, src)
        assert r is not None
        r.payload["shots"][0].pop("light")  # a result from before the light was read
        assert colour.shots_of(s, src)[0].light is None


def still(engine: Engine, tmp_path, name: str = "photo.png") -> int:
    f = tmp_path / name
    f.write_bytes(name.encode() * 1000)
    with Session(engine, expire_on_commit=False) as s:
        source, _ = sources.add(s, str(f), probe=answer(STILL))
        source.sha256 = (name.encode().hex() * 64)[:64]
        s.commit()
        return source.id


def test_a_still_is_graded_from_its_own_file_once_and_the_route_lists_it(
    client: TestClient, engine, tmp_path, tape_models
):
    sid = still(engine, tmp_path)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        assert colour.shots_of(s, src) == []  # not graded yet
        r, new = colour.find_still(s, src)
        again, new_again = colour.find_still(s, src)
        assert (new, new_again, again.id) == (True, False, r.id)
        assert r.payload["frames"] == 1
        assert r.payload["light"]["warmth"] == "neutral"
    jobs_asked = [j for j in tape_models.jobs if j["role"] == "colour-estimate"]
    assert len(jobs_asked) == 1
    assert jobs_asked[0]["params"]["shots"] == [[str(tmp_path / "photo.png")]]
    got = client.get(f"/api/sources/{sid}/colour").json()
    assert [(x["start_frame"], x["frames"], x["left"], x["light"]["cct"]) for x in got] == [(0, 1, False, 5700)]
    assert client.put(f"/api/sources/{sid}/colour/0", json={"leave": True}).status_code == 404  # no shots to leave


def test_only_a_hashed_still_is_graded_by_find_still(engine, tmp_path, tape_models):
    sid = analysed(engine, tmp_path)
    other = still(engine, tmp_path, "b.png")
    with Session(engine) as s:
        tape, photo = s.get(Source, sid), s.get(Source, other)
        assert tape is not None
        assert photo is not None
        with pytest.raises(ValueError, match="not a still"):
            colour.find_still(s, tape)
        photo.sha256 = None
        with pytest.raises(ValueError, match="no content hash"):
            colour.find_still(s, photo)
