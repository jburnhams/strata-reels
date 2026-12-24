"""Tape capture date overrides and C4 cast reference bundles (app/people.py & server routes)."""

from __future__ import annotations

import datetime
import json

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import jobs, people, scenes, shots, sources
from app.models import Source
from app.server.app import create_app


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _make_source(engine: Engine, tmp_path) -> Source:
    f = tmp_path / "xmas89.mkv"
    f.write_bytes(b"tape" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        src.sha256 = "cd" * 32
        s.commit()
    return src


def test_capture_date_override_lifecycle_and_timestamp(engine, tmp_path):
    src = _make_source(engine, tmp_path)
    with Session(engine) as s:
        assert people.capture_date_of(s, src) is None
        assert people.capture_timestamp(None) is None

        cd = people.set_capture_date(s, src, date="1989-12-25", precision="day", author="person")
        assert cd == people.CaptureDate(date="1989-12-25", precision="day", source="human")
        assert people.capture_date_of(s, src) == cd
        assert people.capture_timestamp(cd) == datetime.datetime(1989, 12, 25, tzinfo=datetime.UTC).timestamp()

        # Supersede with approximate year
        cd2 = people.set_capture_date(s, src, date="1989", precision="circa", author="person")
        assert cd2 == people.CaptureDate(date="1989", precision="circa", source="human")
        assert people.capture_date_of(s, src) == cd2
        assert people.capture_timestamp(cd2) == datetime.datetime(1989, 7, 1, tzinfo=datetime.UTC).timestamp()

        # Invalid partial date raises ValueError
        with pytest.raises(ValueError, match=r"invalid|out of range|does not match"):
            people.set_capture_date(s, src, date="1989-02-29", precision="day", author="person")

        # Clearing withdraws active override
        assert people.set_capture_date(s, src, date=None, author="person") is None
        assert people.capture_date_of(s, src) is None


def test_capture_date_and_cast_references_http_routes(engine, tmp_path, tape_faces, http_server, monkeypatch):
    src = _make_source(engine, tmp_path)
    client = TestClient(create_app(run_jobs="off"))

    assert client.get(f"/api/sources/{src.id}/capture-date").json() is None
    r = client.put(f"/api/sources/{src.id}/capture-date", json={"date": "1989-12-25", "precision": "day"})
    assert r.status_code == 200
    assert r.json() == {"date": "1989-12-25", "precision": "day", "source": "human"}
    assert client.get(f"/api/sources/{src.id}/capture-date").json() == r.json()

    # Before tracks are stored, cast-references returns capture_date and empty people
    empty = client.get(f"/api/sources/{src.id}/cast-references")
    assert empty.status_code == 200
    assert empty.json() == {"capture_date": {"date": "1989-12-25", "precision": "day", "source": "human"}, "people": []}

    # Track, store faces (verifying taken_at + capture_type propagated), and name one track
    with Session(engine) as s:
        shots.detect(s, src)
        shots.keyframes(s, src)
        scenes.find_scenes(s, src)
        people.track(s, src)
        people.store(s, src)
        people.answer(s, src, ["1"], "name", author="person", name="Grandma Rose")

    stored_imgs = list(tape_faces.faces.images.values())
    assert stored_imgs
    assert all(img.get("capture_type") == "video_frame" for img in stored_imgs)
    assert all(img.get("taken_precision") == "day" for img in stored_imgs)

    # Updating or clearing the video capture date sends ONE real HTTP bulk PATCH /api/faces/images/dates request
    http_server.route("PATCH", "/api/faces/images/dates", {"updated": len(stored_imgs), "missing": 0})
    with monkeypatch.context() as mp:
        mp.setenv("STRATA_MODELS_URL", http_server.url)

        r_upd = client.put(f"/api/sources/{src.id}/capture-date", json={"date": "1990-06", "precision": "month"})
        assert r_upd.status_code == 200
        assert len(http_server.requests) == 1
        req = http_server.requests[0]
        assert (req.method, req.path) == ("PATCH", "/api/faces/images/dates")
        payload = json.loads(req.body)
        assert payload["app"] == people.APP
        assert len(payload["items"]) == len(stored_imgs)
        expected_ts = datetime.datetime(1990, 6, 15, tzinfo=datetime.UTC).timestamp()
        assert all(
            it["taken_at"] == expected_ts
            and it["taken_precision"] == "month"
            and it["taken_source"] == "human"
            and it["capture_type"] == "video_frame"
            for it in payload["items"]
        )

        # Clearing the date sends one bulk PATCH with taken_at=None
        r_clr = client.put(f"/api/sources/{src.id}/capture-date", json={"date": None, "precision": None})
        assert r_clr.status_code == 200
        assert len(http_server.requests) == 2
        clr_payload = json.loads(http_server.requests[1].body)
        assert len(clr_payload["items"]) == len(stored_imgs)
        assert all(
            it["taken_at"] is None and it["taken_precision"] is None and it["taken_source"] is None
            for it in clr_payload["items"]
        )

        # Restore 1989-12-25 for the cast-references assertion below
        client.put(f"/api/sources/{src.id}/capture-date", json={"date": "1989-12-25", "precision": "day"})

    # Mock select_references to verify cast_references forwards target_taken_at and maps ReferenceBundle
    seen_calls: list[dict] = []

    def fake_select(identity_id, **kw):
        seen_calls.append({"identity_id": identity_id, **kw})
        return people.fs.ReferenceBundle(
            identity_id=identity_id,
            allowed=True,
            reason=None,
            references=[
                people.fs.SelectedReference(
                    face_id=42,
                    image_id=7,
                    path="/tmp/ref.jpg",
                    taken_at=630_547_200.0,
                    age_gap_years=1.2,
                    iod_px=64.0,
                    norm=22.5,
                    score=0.95,
                    weight=0.95,
                )
            ],
        )

    monkeypatch.setattr(people.fs, "select_references", fake_select)
    refs = client.get(f"/api/sources/{src.id}/cast-references?k=3")
    assert refs.status_code == 200
    body = refs.json()
    assert len(body["people"]) == 1
    p0 = body["people"][0]
    assert p0["name"] == "Grandma Rose"
    assert p0["allowed"] is True
    assert len(p0["references"]) == 1
    assert p0["references"][0]["face_id"] == 42
    assert p0["references"][0]["crop"].startswith("/api/files/")
    assert seen_calls[0]["k"] == 3
    assert seen_calls[0]["target_taken_at"] == datetime.datetime(1989, 12, 25, tzinfo=datetime.UTC).timestamp()
    assert "exclude_day_window_s" not in seen_calls[0]

    # Second call with identical capture date & k is served from `_reuse` cache without re-querying strata-models
    refs_cached = client.get(f"/api/sources/{src.id}/cast-references?k=3")
    assert refs_cached.status_code == 200
    assert len(seen_calls) == 1
