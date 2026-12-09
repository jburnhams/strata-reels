"""Measured camera motion tracks (app/motion.py) and their routes."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from probes import STILL, TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import effects

from app import jobs, motion, projects, sources


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs.records()


def _track_answer(params: dict) -> dict:
    return {
        "rate": 25.0,
        "frames": 4,
        "dx": [0.0, 0.01, -0.005, 0.002],
        "dy": [0.0, -0.008, 0.004, -0.001],
        "zoom": [0.0, 0.002, -0.001, 0.0],
        "roll": [0.0, 0.3, -0.2, 0.1],
        "peak": {"dx": 0.01, "dy": 0.008, "zoom": 0.002, "roll": 0.3},
        "lost": 0,
        "clipped": False,
        "seconds": float(params.get("seconds", 30.0)),
        "version": 1,
    }


def test_measure_caches_validates_and_serves_motion_routes(
    client: TestClient, engine, tmp_path, tape_models, fake_models
):
    fake_models.results["camera-motion"] = _track_answer
    fake_models.models["camera-motion"] = "camera-motion-lk"

    tape = tmp_path / "tape.mkv"
    tape.write_bytes(b"v" * 500)
    still = tmp_path / "pic.png"
    still.write_bytes(b"p" * 500)

    with Session(engine, expire_on_commit=False) as s:
        pid = projects.create(s, "Motion").id
        vsrc, _ = sources.add(s, str(tape), probe=answer(TAPE))
        vsrc.sha256 = "ab" * 32
        psrc, _ = sources.add(s, str(still), probe=answer(STILL))
        psrc.sha256 = "cd" * 32
        projects.add_source(s, projects.get(s, pid), vsrc)
        projects.add_source(s, projects.get(s, pid), psrc)
        s.commit()
        vid, sid = vsrc.id, psrc.id

    # Before measuring: source motion is null, project motion lists only video sources with measured=False
    assert client.get(f"/api/sources/{vid}/motion").json() is None
    before = client.get(f"/api/projects/{pid}/motion").json()
    assert before == [{"source_id": vid, "name": "tape.mkv", "measured": False, "motion": None}]

    # Measure via POST
    res = client.post(f"/api/sources/{vid}/motion", json={"start": 0, "seconds": 10, "highpass": 1})
    assert res.status_code == 200
    body = res.json()
    assert body["source_id"] == vid
    assert body["frames"] == 4
    assert body["rate"] == 25.0
    assert body["peak"]["dx"] == 0.01
    # Returned track is accepted directly by strata-python's camera effect
    applied = effects.Applied("camera", {"motion": body["track"]})
    assert applied.params["motion"]["rate"] == 25.0

    # Cached on re-call
    with Session(engine) as s:
        src = s.get(sources.Source, vid)
        assert src is not None
        _, is_new = motion.measure(s, src, start=0, seconds=10, highpass=1)
        assert is_new is False

    # GET source and project motion now return the stored track
    assert client.get(f"/api/sources/{vid}/motion").json()["frames"] == 4
    after = client.get(f"/api/projects/{pid}/motion").json()
    assert after[0]["measured"] is True
    assert after[0]["motion"]["frames"] == 4

    # Non-video and invalid parameters are refused
    assert client.post(f"/api/sources/{sid}/motion", json={}).status_code == 400
    assert client.post(f"/api/sources/{vid}/motion", json={"start": -1}).status_code == 400
    assert client.post(f"/api/sources/{vid}/motion", json={"seconds": 0}).status_code == 400
    assert client.post(f"/api/sources/{vid}/motion", json={"highpass": -1}).status_code == 400
    assert client.get("/api/sources/9999/motion").status_code == 404
