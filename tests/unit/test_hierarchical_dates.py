"""Hierarchical capture-date overrides (video -> chapter -> scene -> cut) and per-person cast ages + missing DOB."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import dates, jobs, people, results, sources
from app.models import Source
from app.server.app import create_app


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _seed_tape(engine: Engine, tmp_path) -> Source:
    """Create a source with 4 shots, 2 scenes (shots [0,1] and [2,3]), and 2 chapters (scene [0] and [1])."""
    f = tmp_path / "multi-year.mkv"
    f.write_bytes(b"tape" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        src.sha256 = "ab" * 32
        s.commit()

        prov = results.Provenance(role="test", model="stub", settings_hash="h1")
        sh, _ = results.record(
            s,
            src,
            "shots",
            prov,
            inputs=[src.sha256],
            parameters={},
            payload={
                "rate": "25/1",
                "shots": [
                    {"start": "0/1", "end": "10/1", "start_frame": 0, "end_frame": 250, "black": False},
                    {"start": "10/1", "end": "20/1", "start_frame": 250, "end_frame": 500, "black": False},
                    {"start": "20/1", "end": "30/1", "start_frame": 500, "end_frame": 750, "black": False},
                    {"start": "30/1", "end": "40/1", "start_frame": 750, "end_frame": 1000, "black": False},
                ],
            },
        )
        sc, _ = results.record(
            s,
            src,
            "scenes",
            prov,
            inputs=[src.sha256],
            parameters={"shots": sh.cache_key, "marks": {}},
            payload={
                "rate": "25/1",
                "boundaries": [],
                "scenes": [
                    {"start": "0/1", "end": "20/1", "shots": [0, 1], "confidence": None},
                    {"start": "20/1", "end": "40/1", "shots": [2, 3], "confidence": 0.9},
                ],
            },
        )
        results.record(
            s,
            src,
            "chapters",
            prov,
            inputs=[src.sha256],
            parameters={"scenes": sc.cache_key, "marks": {}},
            payload={
                "boundaries": [],
                "chapters": [
                    {"start": "0/1", "end": "20/1", "scenes": [0], "confidence": None},
                    {"start": "20/1", "end": "40/1", "scenes": [1], "confidence": 0.9},
                ],
            },
        )
        tr, _ = results.record(
            s,
            src,
            "face-tracks",
            prov,
            inputs=[src.sha256],
            parameters={"shots": sh.cache_key},
            payload={
                "width": 640,
                "height": 480,
                "fps": 25.0,
                "tracks": [
                    {"id": "t1", "shot": 0, "start": 0.0, "end": 5.0, "faces": 10, "stills": [1.0]},
                    {"id": "t2", "shot": 1, "start": 10.0, "end": 15.0, "faces": 10, "stills": [11.0]},
                ],
                "together": [],
            },
        )
        results.record(
            s,
            src,
            "cast",
            prov,
            inputs=[src.sha256],
            parameters={"scenes": sc.cache_key},
            payload={
                "scenes": [
                    {
                        "start": "0/1",
                        "people": [{"id": 1, "name": "Tom", "seconds": 8.0}, {"id": 2, "name": "Ella", "seconds": 5.0}],
                    },
                    {"start": "20/1", "people": [{"id": 1, "name": "Tom", "seconds": 12.0}]},
                ]
            },
        )
        results.record(
            s,
            src,
            "face-store",
            prov,
            inputs=[src.sha256],
            parameters={"tracks": tr.cache_key},
            payload={"tag": f"tape:{src.id}", "faces": {"t1": [101], "t2": [102]}},
        )
    return src


def test_four_level_cascading_capture_dates_http(engine, tmp_path):
    src = _seed_tape(engine, tmp_path)
    client = TestClient(create_app(run_jobs="off"))

    # 1. Video-level date cascades to every chapter, scene, and cut
    assert (
        client.put(f"/api/sources/{src.id}/capture-date", json={"date": "1989-12-25", "precision": "day"}).status_code
        == 200
    )
    view = client.get(f"/api/sources/{src.id}/scenes").json()
    assert view["capture_date"] == {
        "date": "1989-12-25",
        "precision": "day",
        "source": "human",
        "inherited_from": "video",
    }
    assert view["chapters"][0]["effective_capture_date"]["inherited_from"] == "video"
    assert view["scenes"][1]["cuts"][0]["effective_capture_date"]["date"] == "1989-12-25"

    # 2. Chapter 2 override (scene index 1) cascades to scene 1 and its cuts, without affecting chapter 1
    r = client.put(
        f"/api/sources/{src.id}/scenes/1/chapter-capture-date",
        json={"date": "1991-08", "precision": "month"},
    )
    assert r.status_code == 200
    v2 = r.json()
    assert v2["chapters"][0]["effective_capture_date"]["date"] == "1989-12-25"
    assert v2["chapters"][1]["capture_date"] == {
        "date": "1991-08",
        "precision": "month",
        "source": "human",
        "inherited_from": "chapter",
    }
    assert v2["scenes"][1]["effective_capture_date"]["inherited_from"] == "chapter"
    assert v2["scenes"][1]["cuts"][1]["effective_capture_date"]["date"] == "1991-08"

    # 3. Scene 1 override beats chapter 2; cut 3 override beats scene 1
    v3 = client.put(
        f"/api/sources/{src.id}/scenes/1/capture-date",
        json={"date": "1991-08-14", "precision": "day"},
    ).json()
    assert v3["scenes"][1]["effective_capture_date"] == {
        "date": "1991-08-14",
        "precision": "day",
        "source": "human",
        "inherited_from": "scene",
    }
    assert v3["scenes"][1]["cuts"][0]["effective_capture_date"]["inherited_from"] == "scene"

    v4 = client.put(
        f"/api/sources/{src.id}/shots/3/capture-date",
        json={"date": "1992-01-01", "precision": "day"},
    ).json()
    assert v4["scenes"][1]["cuts"][0]["effective_capture_date"]["date"] == "1991-08-14"
    assert v4["scenes"][1]["cuts"][1]["effective_capture_date"] == {
        "date": "1992-01-01",
        "precision": "day",
        "source": "human",
        "inherited_from": "cut",
    }

    # 4. Clearing cut 3 override falls back to scene 1
    v5 = client.put(f"/api/sources/{src.id}/shots/3/capture-date", json={"date": None}).json()
    assert v5["scenes"][1]["cuts"][1]["capture_date"] is None
    assert v5["scenes"][1]["cuts"][1]["effective_capture_date"]["inherited_from"] == "scene"

    # 5. effective_by_shot resolves every shot accurately
    with Session(engine) as s:
        by_shot = dates.effective_by_shot(s, src)
        assert by_shot[0] is not None
        assert by_shot[0].date == "1989-12-25"
        assert by_shot[2] is not None
        assert by_shot[2].date == "1991-08-14"


def test_cast_ages_and_missing_dob_flagging(engine, tmp_path, monkeypatch):
    src = _seed_tape(engine, tmp_path)
    client = TestClient(create_app(run_jobs="off"))

    # Video = Christmas 1989; Chapter 2 = Christmas 1991
    client.put(f"/api/sources/{src.id}/capture-date", json={"date": "1989-12-25", "precision": "day"})
    client.put(f"/api/sources/{src.id}/scenes/1/chapter-capture-date", json={"date": "1991-12-25", "precision": "day"})

    # Stub face decisions + strata-models identities (Tom has DOB 1983-12-25 -> age 6 in ch1, 8 in ch2; Ella has NO DOB!)
    class _FakeIdent:
        def __init__(self, pid: int, name: str, birth_date: str | None):
            self.id = pid
            self.name = name
            self.fields = {"birth_date": birth_date} if birth_date else {}

    monkeypatch.setattr(people, "decisions", lambda *_a, **_kw: {101: (1, "confirmed"), 102: (2, "confirmed")})
    monkeypatch.setattr(people, "skipped", lambda *_a, **_kw: set())
    # A live strata-models beside the test would estimate Ella's missing DOB; this test is about it staying missing.
    monkeypatch.setattr(people, "_estimate_dob", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        people.fs,
        "identity",
        lambda pid, **_kw: _FakeIdent(1, "Tom", "1983-12-25") if pid == 1 else _FakeIdent(2, "Ella", None),
    )

    resp = client.get(f"/api/sources/{src.id}/cast-ages")
    assert resp.status_code == 200
    body = resp.json()

    # Ella is flagged in missing_dob
    assert body["missing_dob"] == [{"id": 2, "name": "Ella"}]

    # Tom spans ages 6.0 -> 8.0 across chapters 1 & 2
    by_id = {p["id"]: p for p in body["people"]}
    assert by_id[1]["missing_dob"] is False
    assert by_id[1]["min_age_years"] == 6.0
    assert by_id[1]["max_age_years"] == 8.0
    assert by_id[2]["missing_dob"] is True
    assert by_id[2]["min_age_years"] is None

    # Chapter 1 (1989): Tom age 6, Ella missing_dob
    ch0 = {p["id"]: p for p in body["by_chapter"]["0"]}
    assert ch0[1]["age_years"] == 6.0
    assert ch0[1]["age_band"] == "6-12"
    assert ch0[2]["missing_dob"] is True
    assert ch0[2]["age_years"] is None

    # Chapter 2 (1991): Tom age 8
    ch1 = {p["id"]: p for p in body["by_chapter"]["1"]}
    assert ch1[1]["age_years"] == 8.0


def test_cut_level_date_applies_only_to_people_in_that_shot(engine, tmp_path, monkeypatch):
    src = _seed_tape(engine, tmp_path)
    client = TestClient(create_app(run_jobs="off"))

    # Video = Christmas 1989; Shot 1 (Ella's shot only, still inside scene 0) = Christmas 1999
    client.put(f"/api/sources/{src.id}/capture-date", json={"date": "1989-12-25", "precision": "day"})
    client.put(f"/api/sources/{src.id}/shots/1/capture-date", json={"date": "1999-12-25", "precision": "day"})

    class _FakeIdent:
        def __init__(self, pid: int, name: str, birth_date: str):
            self.id = pid
            self.name = name
            self.fields = {"birth_date": birth_date}

    monkeypatch.setattr(people, "decisions", lambda *_a, **_kw: {101: (1, "confirmed"), 102: (2, "confirmed")})
    monkeypatch.setattr(people, "skipped", lambda *_a, **_kw: set())
    monkeypatch.setattr(
        people.fs,
        "identity",
        lambda pid, **_kw: _FakeIdent(1, "Tom", "1983-12-25") if pid == 1 else _FakeIdent(2, "Ella", "1985-12-25"),
    )

    resp = client.get(f"/api/sources/{src.id}/cast-ages")
    assert resp.status_code == 200
    by_id = {p["id"]: p for p in resp.json()["people"]}
    # Tom only has a track in shot 0 (1989 -> age 6.0), NOT shot 1 (1999 -> would be 16.0)
    assert by_id[1]["min_age_years"] == 6.0
    assert by_id[1]["max_age_years"] == 6.0
    # Ella has a track in shot 1 (1999 -> age 14.0) as well as scene 0 (1989 -> age 4.0)
    assert by_id[2]["min_age_years"] == 4.0
    assert by_id[2]["max_age_years"] == 14.0
