"""Unit tests for target-age multi-pose cast reference packs on a tape (`app.people` + HTTP routes)."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python.clients import faces as fs

from app import dates, jobs, people, results, sources
from app.models import Source
from app.server.app import create_app


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _seed_source_with_cast(engine: Engine, tmp_path) -> Source:
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        src.sha256 = "cd" * 32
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
                ],
            },
        )
        sc, _ = results.record(
            s,
            src,
            "scenes",
            prov,
            inputs=[sh.cache_key],
            parameters={},
            payload={
                "scenes": [
                    {"start": "0/1", "end": "10/1", "shots": [0]},
                    {"start": "10/1", "end": "20/1", "shots": [1]},
                ]
            },
        )
        tr, _ = results.record(
            s,
            src,
            "face-tracks",
            prov,
            inputs=[src.sha256],
            parameters={"shots": sh.cache_key},
            payload={"width": 640, "height": 480, "fps": 25.0, "tracks": [], "together": []},
        )
        results.record(
            s,
            src,
            "face-store",
            people.STORE,
            inputs=[src.sha256],
            parameters={"tracks": tr.cache_key},
            payload={"tag": "tag1", "faces": {"t1": [101], "t2": [102]}},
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
                    {"start": "0/1", "people": [{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]},
                    {"start": "10/1", "people": [{"id": 1, "name": "Alice"}]},
                ]
            },
        )
        people.set_capture_date(s, src, date="1990-06-15", precision="day", author="test")
        dates.set_scene_date(s, src, 1, date="1992-06-15", precision="day", author="test")
        s.commit()
        return src


def _fake_pack(iid: int, pid: str, target_age: float, status: str = "done") -> dict[str, Any]:
    return {
        "id": pid,
        "identity_id": iid,
        "target_age": target_age,
        "gender": None,
        "pinned": False,
        "slots": [
            {
                "pose": "front",
                "target_yaw": 0.0,
                "status": status,
                "detected_yaw": 0.5 if status == "done" else None,
                "portrait_url": f"/api/identities/{iid}/reference-packs/{pid}/images/front?variant=portrait"
                if status == "done"
                else None,
                "error": "boom" if status == "failed" else None,
            }
        ],
    }


def test_cast_reference_packs_compute_ages_and_generate(engine: Engine, tmp_path, monkeypatch):
    src = _seed_source_with_cast(engine, tmp_path)
    monkeypatch.setattr(people, "decisions", lambda _faces, _tag: {101: (1, "confirmed"), 102: (2, "confirmed")})
    # A live strata-models beside the test would estimate Bob's missing DOB; this test is about it staying missing.
    monkeypatch.setattr(people, "_estimate_dob", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        fs,
        "identity",
        lambda pid, **_kw: fs.Identity(
            id=pid,
            name="Alice" if pid == 1 else "Bob",
            faces=10,
            fields={"birth_date": "1980-06-15"} if pid == 1 else {},
            global_fields={},
            apps={},
            merged_into=None,
        ),
    )

    packs_db: dict[int, list[dict[str, Any]]] = {1: [_fake_pack(1, "pack_a", 10.0, status="done")], 2: []}
    created: list[tuple[int, float]] = []

    def fake_models_json(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if method == "GET" and path.endswith("/reference-packs"):
            iid = int(path.split("/")[3])
            return {"items": packs_db.get(iid, [])}
        if method == "POST" and path.endswith("/reference-packs"):
            iid = int(path.split("/")[3])
            age = float((body or {})["target_age"])
            created.append((iid, age))
            pk = _fake_pack(iid, f"pack_{len(created)}", age, status="queued")
            packs_db.setdefault(iid, []).append(pk)
            return pk
        if method == "POST" and path.endswith("/regenerate"):
            parts = path.split("/")
            return _fake_pack(int(parts[3]), parts[5], 10.0, status="queued")
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(people, "_models_json", fake_models_json)
    monkeypatch.setattr(people, "_models_bytes", lambda _p: (b"PNGDATA", "image/png"))

    with Session(engine) as s:
        got = people.cast_reference_packs(s, src)
        assert got.running is False
        by_id = {p.identity_id: p for p in got.people}
        # Alice appears in 1990 (age 10) and 1992 (age 12); age 10 already has pack_a, so age 12 is missing
        assert by_id[1].target_ages == [10, 12]
        assert by_id[1].missing_ages == [12]
        assert by_id[1].packs[0].slots[0].image_url == "/api/people/1/reference-packs/pack_a/images/front"
        # Bob has no DOB
        assert by_id[2].missing_dob is True
        assert by_id[2].target_ages == []
        assert by_id[2].missing_ages == []

        # Generate all missing -> only queues Alice age 12
        after = people.generate_cast_reference_packs(s, src)
        assert created == [(1, 12.0)]
        assert after.running is True

        # Generate specific person/age
        people.generate_cast_reference_packs(s, src, identity_id=1, target_age=15.0, gender="woman")
        assert created[-1] == (1, 15.0)

        # Regenerate single pose & fetch proxied image
        regen = people.regenerate_reference_pack_slot(1, "pack_a", pose="front")
        assert regen.slots[0].status == "queued"
        raw, ct = people.reference_pack_image(1, "pack_a", "front")
        assert raw == b"PNGDATA"
        assert ct == "image/png"


def test_models_http_helpers_and_routes(engine: Engine, tmp_path, monkeypatch):
    class _FakeResp(io.BytesIO):
        def __init__(self, data: bytes, ct: str = "application/json"):
            super().__init__(data)
            self.headers = {"Content-Type": ct}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        people.urllib.request,
        "urlopen",
        lambda req, timeout=30: _FakeResp(
            json.dumps({"ok": True}).encode() if isinstance(req, people.urllib.request.Request) else b"IMG",
            "application/json" if isinstance(req, people.urllib.request.Request) else "image/png",
        ),
    )
    assert people._models_json("POST", "/test", {"a": 1}) == {"ok": True}
    assert people._models_bytes("/img") == (b"IMG", "image/png")

    src = _seed_source_with_cast(engine, tmp_path)
    monkeypatch.setattr(
        fs,
        "identity",
        lambda pid, **_kw: fs.Identity(
            id=pid,
            name="Alice" if pid == 1 else "Bob",
            faces=10,
            fields={"birth_date": "1980-06-15"} if pid == 1 else {},
            global_fields={},
            apps={},
            merged_into=None,
        ),
    )
    monkeypatch.setattr(
        fs,
        "images",
        lambda *_a, **_kw: [
            fs.IndexedImage(
                id=1,
                app=people.APP,
                ref="r1",
                path=None,
                url=None,
                width=100,
                height=100,
                tags=("tag1",),
                faces=(
                    fs.StoredFace(
                        id=101, image_id=1, box=(0, 0, 10, 10), det_score=0.95, identity_id=1, status="confirmed"
                    ),
                ),
            )
        ],
    )
    monkeypatch.setattr(
        people,
        "_models_json",
        lambda method, path, body=None: (
            {"items": [_fake_pack(1, "pack_a", 10.0, status="done")]}
            if method == "GET"
            else _fake_pack(1, "pack_a", float((body or {}).get("target_age") or 10.0), status="queued")
        ),
    )
    monkeypatch.setattr(people, "_models_bytes", lambda _p: (b"PNG", "image/png"))

    with TestClient(create_app()) as client:
        r_get = client.get(f"/api/sources/{src.id}/cast-reference-packs")
        assert r_get.status_code == 200
        assert client.post(f"/api/sources/{src.id}/cast-reference-packs", json={}).status_code == 200
        assert client.post("/api/people/1/reference-packs/pack_a/regenerate", json={"pose": "front"}).status_code == 200
        img_r = client.get("/api/people/1/reference-packs/pack_a/images/front")
        assert img_r.status_code == 200
        assert img_r.content == b"PNG"
