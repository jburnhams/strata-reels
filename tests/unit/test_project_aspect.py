"""Unit tests for per-project aspect ratio, pan-and-scan framing, and visionmixer target aspect."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import jobs, projects, results, settings, sources, timeline_render, timelines, visionmixer


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def test_parse_and_normalize_aspect() -> None:
    assert projects.parse_aspect(None) is None
    assert projects.parse_aspect("") is None
    assert projects.parse_aspect("source") is None
    assert projects.parse_aspect("16:9") == pytest.approx(16 / 9)
    assert projects.parse_aspect("9:16") == pytest.approx(9 / 16)
    assert projects.parse_aspect(" 1.85 : 1 ") == pytest.approx(1.85)
    assert projects.normalize_aspect(" 5 : 4 ") == "5:4"
    assert projects.normalize_aspect("016:09") == "16:9"
    assert projects.normalize_aspect("16.0:9.0") == "16:9"
    assert projects.normalize_aspect(" 1.85 : 1 ") == "1.85:1"
    assert projects.normalize_aspect("source") is None
    assert projects.normalize_aspect(None) is None

    for bad in ("16", "a:b", "0:9", "-4:3", "nan:1", "10:1", "1:10"):
        with pytest.raises(ValueError, match="aspect_ratio"):
            projects.parse_aspect(bad)


def test_project_aspect_api_pan_and_scan_and_visionmixer(
    client: TestClient, engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    home = Path(settings.SETTINGS.home())
    with Session(engine, expire_on_commit=False) as db:
        project = projects.create(db, "Vertical Edit")
        f = tmp_path / "wide.mp4"
        f.write_bytes(b"wide" * 300)
        src, _ = sources.add(db, str(f), probe=answer(TAPE))
        src.sha256 = hashlib.sha256(f.read_bytes()).hexdigest()
        projects.add_source(db, project, src)
        db.flush()
        r_sh, _ = results.record(
            db,
            src,
            "shots",
            results.Provenance(role="shot-boundaries", model="test"),
            inputs=[src.sha256],
            payload={"shots": [{"start": "0", "end": "10"}]},
        )
        ft_rel = "derived/test-aspect-ft"
        os.makedirs(home / ft_rel, exist_ok=True)
        (home / ft_rel / "tracks.json").write_text(
            json.dumps(
                {
                    "width": 1280,
                    "height": 720,
                    "tracks": [
                        {
                            "id": 1,
                            "start": 0.0,
                            "end": 10.0,
                            "boxes": [[2.0, 900, 150, 1080, 350, 0.95], [6.0, 910, 150, 1090, 350, 0.95]],
                            "stills": [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        results.record(
            db,
            src,
            "face-tracks",
            results.Provenance(role="face-tracks", model="test"),
            inputs=[src.sha256],
            parameters={"shots": r_sh.cache_key},
            file=ft_rel,
        )
        db.commit()
        timelines.add_all(db, project, None, stack=True, author="test")
        pid = project.id

    # Default is match source -> aspect_ratio is None, visionmixer endpoint returns None
    proj_json = client.get(f"/api/projects/{pid}").json()
    assert proj_json["aspect_ratio"] is None
    assert client.get(f"/api/projects/{pid}/timeline/visionmixer").json() is None

    # Invalid aspect -> 400; misspelt extra key -> 422 (must not clear aspect_ratio)
    assert client.put(f"/api/projects/{pid}/aspect", json={"aspect_ratio": "bad"}).status_code == 400
    assert client.put(f"/api/projects/{pid}/aspect", json={"aspect": "9:16"}).status_code == 422

    # Set project aspect to 9:16 vertical -> pan-and-scan plan returned with face-centred crop
    r_set = client.put(f"/api/projects/{pid}/aspect", json={"aspect_ratio": "9:16"})
    assert r_set.status_code == 200
    assert r_set.json()["aspect_ratio"] == "9:16"

    ps = client.get(f"/api/projects/{pid}/timeline/visionmixer").json()
    assert ps["filter_id"] == visionmixer.PAN_SCAN_FILTER_ID
    assert ps["output_aspect"] == pytest.approx(9 / 16, abs=1e-3)
    assert len(ps["segments"]) >= 1
    tile0 = ps["segments"][0]["tiles"][0]
    assert tile0["boost_db"] == 0.0
    # Face is on the right side (~0.77) so pan-and-scan crop shifts right of centre at exact aspect-matched width!
    expected_w = (9 / 16) / tile0["src_aspect"]
    assert tile0["crop"]["w"] == pytest.approx(expected_w, abs=0.01)
    assert tile0["crop"]["x"] > 0.45
    assert tile0["crop"]["x"] <= 0.77 <= tile0["crop"]["x"] + tile0["crop"]["w"]

    # timeline_render.plan picks up pan-and-scan, honours skip=("effects",), and changes cache key with aspect_ratio
    with Session(engine, expire_on_commit=False) as db:
        proj = projects.get(db, pid)
        doc = timelines.get(db, proj).doc
        no_fx = timeline_render.profile_of("preview", skip=("effects",))
        assert timeline_render.plan(db, proj, doc, no_fx).vision_mix is None
        # Missing/deleted source is skipped cleanly rather than fabricating a 16:9 crop
        stale_doc = {
            "shots": [
                {"id": "gone", "source_id": 999999, "domain": "video", "lane": 0, "at": "0", "start": "0", "end": "5"}
            ]
        }
        assert visionmixer.plan_pan_and_scan(db, stale_doc, 9 / 16).segments == []
        p_vert = timeline_render.plan(db, proj, doc, timeline_render.PREVIEW)
        assert p_vert.vision_mix is not None
        assert p_vert.vision_mix.filter_id == visionmixer.PAN_SCAN_FILTER_ID
        k_vert = timeline_render.key_of(
            db,
            proj,
            timeline_render.PREVIEW,
            p_vert,
            timeline_render.output_of(db, proj, timeline_render.PREVIEW, p_vert),
        )
        projects.set_aspect(db, proj, "1:1")
        db.commit()
        p_sq = timeline_render.plan(db, proj, doc, timeline_render.PREVIEW)
        k_sq = timeline_render.key_of(
            db, proj, timeline_render.PREVIEW, p_sq, timeline_render.output_of(db, proj, timeline_render.PREVIEW, p_sq)
        )
        assert k_vert != k_sq

    # Visionmixer filter also targets the project's aspect ratio ("1:1")
    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (120.0, [round(i * 0.5, 4) for i in range(21)]),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])
    tl = client.get(f"/api/projects/{pid}/timeline").json()
    r_vm = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={"base": tl["revision"], "op": "filter_add", "kind": "visionmixer", "at": "0", "length": "8"},
    )
    assert r_vm.status_code == 200
    vm_plan = client.get(f"/api/projects/{pid}/timeline/visionmixer").json()
    assert vm_plan["output_aspect"] == pytest.approx(1.0, abs=1e-3)

    # Reset back to match source
    r_reset = client.put(f"/api/projects/{pid}/aspect", json={"aspect_ratio": None})
    assert r_reset.status_code == 200
    assert r_reset.json()["aspect_ratio"] is None
