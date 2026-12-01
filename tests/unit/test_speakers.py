"""Who speaks when (app/speakers.py, its stage, its `speakers` job and its routes) over the test's migrated database,
with strata-models stood in for over real HTTP: `tape_models` answers `diarize` with strata-python's sample (S1 from
0.5 to 2.0 and 4.4 to 6.0, S2 from 1.8 to 4.0) and writes each voice's track as a real file, as the service does."""

import os

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import speakers as sp

from app import derived, jobs, overrides, sources, speakers
from app.models import Source


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def added(engine: Engine, tmp_path, probe=TAPE) -> Source:
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape" * 500)
    with Session(engine, expire_on_commit=False) as s:
        source, _ = sources.add(s, str(f), probe=answer(probe))
        source.sha256 = "cd" * 32
        s.commit()
    return source


SAMPLE = [sp.Turn(0.5, 2.0, "S1"), sp.Turn(1.8, 4.0, "S2"), sp.Turn(4.4, 6.0, "S1")]


def test_the_answer_is_kept_with_its_tracks_copied_into_the_home(engine, tmp_path, tape_models):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        r, new = speakers.diarize(s, src)
        assert new
        assert (r.kind, r.model) == ("speakers", "pyannote-community-1")
        assert speakers.turns_of(r) == SAMPLE
        assert r.payload["tracks"] == {"S1": "S1.flac", "S2": "S2.flac"}
        folder = derived.path_of(r)
        assert sorted(os.listdir(folder)) == ["S1.flac", "S2.flac", "answer.json"]
        with open(speakers.track_path(r, "S2"), "rb") as f:
            assert f.read() == b"fLaC S2"  # the service's file, not a reference to its disk
        (job,) = [j for j in tape_models.jobs if j["role"] == "diarize"]
        assert job["params"] == {"path": os.path.abspath(src.path), "tracks": True}
        assert speakers.diarize(s, src) == (r, False)  # stored: not asked again
        assert len([j for j in tape_models.jobs if j["role"] == "diarize"]) == 1
        with pytest.raises(KeyError, match="no track for S9"):
            speakers.track_path(r, "S9")
        os.remove(os.path.join(folder, "S1.flac"))
        with pytest.raises(KeyError, match="S1's track is gone"):
            speakers.track_path(r, "S1")


def test_a_track_the_service_wrote_out_of_reach_is_left_out_and_the_turns_kept(engine, tmp_path, tape_models, caplog):
    from strata_python.testing import MODELS_RESULTS

    tape_models.results["diarize"] = MODELS_RESULTS["diarize"]  # tracks named on the service's disk, not this one
    src = added(engine, tmp_path)
    with Session(engine) as s:
        r, _ = speakers.diarize(s, src)
        assert speakers.turns_of(r) == SAMPLE
        assert r.payload["tracks"] == {}
    assert "S1's track is not readable here" in caplog.text


def test_a_tape_with_no_hash_or_no_sound_is_refused(engine, tmp_path, tape_models):
    silent = {**TAPE, "streams": [x for x in TAPE["streams"] if x["codec_type"] != "audio"]}
    src = added(engine, tmp_path, silent)
    with Session(engine) as s:
        with pytest.raises(ValueError, match="no sound"):
            speakers.diarize(s, s.get(Source, src.id))  # type: ignore[arg-type]
        found = s.get(Source, src.id)
        assert found is not None
        assert speakers.view(s, found).waiting == "no sound on this tape"
        found.sha256 = None
        with pytest.raises(ValueError, match="no content hash"):
            speakers.diarize(s, found)


def test_marks_are_an_override_that_is_scored_over_the_checked_stretch(engine, tmp_path, tape_models):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        speakers.diarize(s, src)
        draft = speakers.view(s, src)
        assert not draft.saved
        assert draft.drafted_from == draft.answers[0].id  # the pipeline's answer, before the person has saved
        assert [(t.start, t.speaker) for t in draft.marks] == [(0.5, "S1"), (1.8, "S2"), (4.4, "S1")]
        assert draft.answers[0].der is None  # nothing to score against yet
        assert draft.missing == 2  # two candidates not asked
        # the person names the voices, hears the last turn is Tom, and marks a stretch nobody could make out
        mine = [sp.Turn(0.5, 2.0, "Mum"), sp.Turn(1.8, 4.0, "Dad"), sp.Turn(4.4, 6.0, "Tom"), sp.Turn(6.0, 7.0, "?")]
        speakers.save_marks(s, src, mine, drafted_from="pyannote-community-1", checked=None, author="ada")
        got = speakers.view(s, src)
        assert got.saved
        assert got.drafted_from == draft.drafted_from
        a = got.answers[0]
        # S1 is mapped onto Tom (1.6 s together beats Mum's 1.5), so Mum's 1.5 s of the 5.3 s marked is the wrong voice;
        # the unclear second is not scored
        assert (a.miss, a.false_alarm) == (0.0, 0.0)
        assert a.confusion == round(1.5 / 5.3, 4)
        # checked only to 4.0: Tom's turn is out of the score, and the answer agrees with every second left
        speakers.save_marks(s, src, mine, drafted_from="pyannote-community-1", checked=(0.0, 4.0), author="ada")
        checked = speakers.view(s, src)
        assert checked.checked == (0.0, 4.0)
        assert checked.answers[0].der == 0.0
        assert len([o for o in overrides.active(s, "tape", src.id) if o.kind == speakers.MARKS]) == 1  # superseded
        marks = speakers.marks_of(s, src)
        assert marks is not None
        assert speakers.labels(marks) == "0.500\t2.000\tMum\n1.800\t4.000\tDad\n"
        speakers.save_marks(s, src, mine, drafted_from=None, checked=(3.0, 7.0), author="ada")
        marks = speakers.marks_of(s, src)
        assert marks is not None
        assert speakers.labels(marks) == "3.000\t4.000\tDad\n4.400\t6.000\tTom\n6.000\t7.000\t?\n"
        assert sp.read_labels(speakers.labels(marks))[1] == [(6.0, 7.0)]  # the unclear stretch comes back as such


@pytest.mark.parametrize(
    ("turns", "checked", "message"),
    [
        ([sp.Turn(2.0, 2.0, "Mum")], None, "ends before it starts"),
        ([sp.Turn(1.0, 2.0, "  ")], None, "needs a name"),
        ([], (5.0, 4.0), "checked stretch ends before"),
    ],
)
def test_marks_that_make_no_sense_are_refused(engine, tmp_path, tape_models, turns, checked, message):
    src = added(engine, tmp_path)
    with Session(engine) as s, pytest.raises(ValueError, match=message):
        speakers.save_marks(s, src, turns, drafted_from=None, checked=checked, author="ada")


def test_the_compare_job_asks_each_model_not_yet_asked_and_names_them_blind(engine, tmp_path, tape_models):
    src = added(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        speakers.diarize(s, src)
    job_id = jobs.compare_later(q, src)
    assert jobs.compare_later(q, src) == job_id  # one at a time per tape
    assert jobs.comparing(q, src)
    (ran,) = jobs.work(q)
    assert ran.state == "done"
    assert not jobs.comparing(q, src)
    asked = [j.get("model") for j in tape_models.jobs if j["role"] == "diarize"]
    assert asked == list(speakers.MODELS)  # the role's own (the first) answered in the pipeline
    with Session(engine) as s:
        found = s.get(Source, src.id)
        assert found is not None
        got = speakers.view(s, found)
        assert [a.id for a in got.answers] == ["A", "B", "C"]
        assert {a.model for a in got.answers} == {None}  # blind until asked
        shown = speakers.view(s, found, reveal=True)
        assert sorted(a.model or "" for a in shown.answers) == sorted(speakers.MODELS)
        assert got.missing == 0
        letters = {a.model: a.id for a in shown.answers}
        assert speakers.view(s, found, reveal=True) == shown  # the same names on every read
        assert speakers.model_of(s, found, letters["nemotron-3-diarization"]) == "nemotron-3-diarization"
        with pytest.raises(KeyError, match="no answer Z"):
            speakers.model_of(s, found, "Z")
        assert speakers.compare_all(s, found) == []  # every model has answered


def test_the_routes_show_save_compare_and_hand_out_the_label_track(engine, tmp_path, tape_models, client: TestClient):
    src = added(engine, tmp_path)
    base = f"/api/sources/{src.id}/speakers"
    first = client.get(base).json()
    assert first["answers"] == []
    assert first["waiting"] == "strata-models has not answered yet"
    assert client.get(f"{base}/labels").status_code == 404  # no marks yet
    started = client.post(f"{base}/compare")
    assert started.status_code == 202
    assert started.json()["comparing"] == 3
    jobs.work(jobs.queue(engine))
    got = client.get(base, params={"reveal": True}).json()
    assert len(got["answers"]) == 3
    assert got["comparing"] == 0
    letter = next(a["id"] for a in got["answers"] if a["model"] == "diarizen-large-v2")
    track = got["answers"][0]["tracks"][0]
    heard = client.get(track["url"])
    assert heard.status_code == 200
    assert heard.headers["content-type"] == "audio/flac"
    assert heard.content == f"fLaC {track['speaker']}".encode()
    assert client.get(f"{base}/999/tracks/S1").status_code == 404
    body = {"turns": [[0.5, 2.0, "Mum"], [1.8, 4.0, "Dad"]], "drafted_from": letter, "checked": [0.0, 4.0]}
    saved = client.put(f"{base}/marks", json=body).json()
    assert saved["saved"]
    assert saved["drafted_from"] == letter
    assert saved["checked"] == [0.0, 4.0]
    assert all(a["der"] == 0.0 for a in saved["answers"])  # all three sample answers agree with the marks
    bad = client.put(f"{base}/marks", json={**body, "turns": [[2.0, 1.0, "Mum"]]})
    assert bad.status_code == 400
    assert "ends before it starts" in bad.json()["detail"]
    labels = client.get(f"{base}/labels")
    assert labels.text == "0.500\t2.000\tMum\n1.800\t4.000\tDad\n"
    assert labels.headers["content-disposition"] == 'attachment; filename="tape-speakers.txt"'
    assert client.get("/api/sources/999/speakers").status_code == 404


def test_an_answer_keeps_its_blind_name_when_other_models_answer(engine, tmp_path, tape_models):
    src = added(engine, tmp_path)
    with Session(engine) as s:
        speakers.diarize(s, src)
        (first,) = speakers.view(s, src, reveal=True).answers
        speakers.save_marks(s, src, SAMPLE, drafted_from=first.model, checked=None, author="ada")
        speakers.compare_all(s, src)
        after = {a.model: a.id for a in speakers.view(s, src, reveal=True).answers}
        assert after[first.model] == first.id  # the pipeline's answer is still called what it was
        assert sorted(after.values()) == ["A", "B", "C"]
        assert speakers.model_of(s, src, first.id) == first.model  # a save naming it still means that model
        assert speakers.view(s, src).drafted_from == first.id
