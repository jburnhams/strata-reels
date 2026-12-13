"""Project resolution/grain settings and full-pipeline source/chapter/scene/shot exports."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from probes import answer
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from strata_python import media, render
from strata_python.clients import models as models_client

from app import exports, jobs, projects, results, sources
from app.models import Source


@pytest.fixture
def engine(db_env: str, monkeypatch: pytest.MonkeyPatch) -> Engine:
    monkeypatch.setattr(models_client, "role_settings", lambda _role: None)
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


TAPE = {
    "format": {"duration": "20.0", "size": "2000", "format_name": "matroska,webm"},
    "streams": [
        {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "width": 720,
            "height": 576,
            "display_aspect_ratio": "4:3",
            "sample_aspect_ratio": "16:15",
            "r_frame_rate": "25/1",
            "avg_frame_rate": "25/1",
            "nb_frames": "500",
        },
        {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000"},
    ],
}


def _seed_source(engine: Engine, tmp_path) -> tuple[int, int]:
    f = tmp_path / "holiday.mkv"
    f.write_bytes(b"tape-bytes" * 200)
    with Session(engine) as s:
        proj = projects.create(s, "Family 1995")
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        src.sha256 = "ab" * 32
        projects.add_source(s, proj, src)
        prov = results.Provenance(role="test")
        sh, _ = results.record(
            s,
            src,
            "shots",
            prov,
            inputs=[src.sha256],
            payload={
                "rate": "25/1",
                "shots": [
                    {"start": "0/1", "end": "8/1", "start_frame": 0, "end_frame": 200, "black": False},
                    {"start": "8/1", "end": "20/1", "start_frame": 200, "end_frame": 500, "black": False},
                ],
            },
        )
        sc, _ = results.record(
            s,
            src,
            "scenes",
            prov,
            inputs=[src.sha256],
            parameters={"shots": sh.cache_key},
            payload={
                "rate": "25/1",
                "scenes": [
                    {"start": "0/1", "end": "8/1", "shots": [0], "confidence": None},
                    {"start": "8/1", "end": "20/1", "shots": [1], "confidence": None},
                ],
                "boundaries": [],
            },
        )
        results.record(
            s,
            src,
            "chapters",
            prov,
            inputs=[src.sha256],
            parameters={"scenes": sc.cache_key},
            payload={
                "chapters": [{"start": "0/1", "end": "20/1", "scenes": [0, 1], "confidence": None}],
                "boundaries": [],
            },
        )
        s.commit()
        return proj.id, src.id


def test_project_resolution_and_grain_routes_and_target_size(client: TestClient, engine: Engine, tmp_path):
    pid, sid = _seed_source(engine, tmp_path)

    # Default resolution is None (match source); 4:3 PAL 720x576 -> square-pixel 768x576.
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        assert exports.target_size(src, None) == (768, 576)
        assert exports.target_size(src, 1080) == (1440, 1080)
        assert exports.target_size(src, 2160) == (2880, 2160)

    r = client.put(f"/api/projects/{pid}/resolution", json={"output_height": 1080})
    assert r.status_code == 200
    assert r.json()["output_height"] == 1080

    # Odd or out-of-range vertical lines are rejected.
    assert client.put(f"/api/projects/{pid}/resolution", json={"output_height": 1081}).status_code == 400
    assert client.put(f"/api/projects/{pid}/resolution", json={"output_height": 100}).status_code == 400

    # Reset back to match source.
    r2 = client.put(f"/api/projects/{pid}/resolution", json={"output_height": None})
    assert r2.status_code == 200
    assert r2.json()["output_height"] is None

    # Grain settings round-trip and validate.
    g = client.put(
        f"/api/projects/{pid}/grain",
        json={"grain_method": "shaped", "grain_strength": 6.5, "grain_size": 1.5},
    )
    assert g.status_code == 200
    body = g.json()
    assert body["grain_method"] == "shaped"
    assert body["grain_strength"] == 6.5
    assert body["grain_size"] == 1.5

    assert client.put(f"/api/projects/{pid}/grain", json={"grain_method": "bogus"}).status_code == 400
    assert (
        client.put(f"/api/projects/{pid}/grain", json={"grain_method": "shaped", "grain_strength": 50}).status_code
        == 400
    )
    assert (
        client.put(f"/api/projects/{pid}/grain", json={"grain_method": "shaped", "grain_size": 0.1}).status_code == 400
    )


def test_export_pipeline_caching_invalidation_and_download(
    client: TestClient, engine: Engine, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    pid, sid = _seed_source(engine, tmp_path)
    assert client.put(f"/api/projects/{pid}/resolution", json={"output_height": 1080}).status_code == 200

    enhance_calls: list[dict[str, Any]] = []
    smart_cut_calls: list[tuple[int, int]] = []

    def fake_smart_cut(path, sf, ef, out_path, **_k):
        smart_cut_calls.append((sf, ef))
        with open(out_path, "wb") as f:
            f.write(b"slice")
        return render.SmartCutPlan(
            mode="smart", start_frame=sf, end_frame=ef, rate=render.mediatime.Rate(render.Fraction(25, 1))
        )

    def fake_models_run(
        role: str,
        params: dict[str, Any],
        app: str,
        *,
        model: str | None = None,
        timeout: float | None = None,
        **_k: Any,
    ) -> dict[str, Any]:
        assert role == "video-enhance"
        assert app == "strata-reels"
        assert timeout is not None
        assert timeout > 0
        enhance_calls.append({"app": app, "model": model, **params})
        out_f = tmp_path / f"enh_{len(enhance_calls)}.mp4"
        out_f.write_bytes(f"enhanced-{model or 'default'}".encode())
        w, h = params["size"]
        return {
            "path": str(out_f),
            "width": w,
            "height": h,
            "fps": 25.0,
            "frames": 200,
            "crops": [],
            "stills": [],
            "quality": {},
            "engine": "grain" if model and "grain" in model else "ffmpeg",
            "model": model or "video-lanczos",
        }

    def fake_render(cuts, out, *, output=None, **_k):
        with open(out, "wb") as f:
            f.write(b"coloured-mp4")
        return render.Rendered(
            probe=media.Probe.from_json(str(out), TAPE),
            frames=200,
            duration=render.Fraction(8),
            rate=render.mediatime.Rate(render.Fraction(25, 1)),
            width=1440,
            height=1080,
            command=["ffmpeg"],
            ffmpeg="ffmpeg 7.1",
            sha256="cc" * 32,
            bytes=12,
            cuts=[],
            effects=[],
            output={},
        )

    monkeypatch.setattr(render, "smart_cut", fake_smart_cut)
    monkeypatch.setattr(models_client, "run", fake_models_run)
    monkeypatch.setattr(render, "render", fake_render)
    monkeypatch.setattr(media, "probe", answer(TAPE))
    monkeypatch.setattr(exports.derive, "interlacing", lambda *_a, **_k: "tff")

    # 1. Start export of shot 0 (cut 1): queues job and reports queued status.
    r1 = client.post(f"/api/sources/{sid}/exports", json={"kind": "shot", "item_index": 0, "project_id": pid})
    assert r1.status_code == 201, r1.text
    e1 = r1.json()
    assert e1["state"] == "queued"
    assert e1["target"] == "shot:0"
    assert e1["width"] == 1440
    assert e1["height"] == 1080
    assert e1["cached"] is False

    # Asking again while queued attaches to the same active export (deduped).
    r1_dup = client.post(f"/api/sources/{sid}/exports", json={"kind": "shot", "item_index": 0, "project_id": pid})
    assert r1_dup.status_code == 201
    assert r1_dup.json()["id"] == e1["id"]

    # List endpoint reports the queued item.
    listing = client.get(f"/api/sources/{sid}/exports?project_id={pid}").json()
    assert listing["items"]["shot:0"]["state"] == "queued"

    # 2. Run the queued job.
    ran = jobs.work(jobs.queue(engine))
    assert len(ran) == 1
    assert ran[0].state == "done", ran[0].error
    assert smart_cut_calls == [(0, 200)]
    assert len(enhance_calls) == 1
    assert enhance_calls[0]["size"] == [1440, 1080]
    assert enhance_calls[0]["deinterlace"] == "bwdif"
    assert enhance_calls[0]["field_order"] == "tff"

    # 3. Requesting the same export again is an instant cache hit (no new job!).
    r2 = client.post(f"/api/sources/{sid}/exports", json={"kind": "shot", "item_index": 0, "project_id": pid})
    assert r2.status_code == 201
    e2 = r2.json()
    assert e2["id"] == e1["id"]
    assert e2["state"] == "done"
    assert e2["cached"] is True
    assert e2["url"] == f"/api/exports/{e1['id']}/file"

    # Download route serves the exported MP4 bytes.
    dl = client.get(e2["url"])
    assert dl.status_code == 200
    assert dl.content == b"coloured-mp4"

    # 4. Enabling film grain invalidates the cache (listing drops shot:0; re-export runs video-grain).
    assert (
        client.put(
            f"/api/projects/{pid}/grain",
            json={"grain_method": "shaped", "grain_strength": 5.0, "grain_size": 1.2},
        ).status_code
        == 200
    )
    listing_invalid = client.get(f"/api/sources/{sid}/exports?project_id={pid}").json()
    assert "shot:0" not in listing_invalid["items"]

    r3 = client.post(f"/api/sources/{sid}/exports", json={"kind": "shot", "item_index": 0, "project_id": pid})
    assert r3.status_code == 201
    e3 = r3.json()
    assert e3["id"] != e1["id"]
    assert e3["state"] == "queued"
    ran2 = jobs.work(jobs.queue(engine))
    assert len(ran2) == 1
    assert ran2[0].state == "done", ran2[0].error
    assert len(enhance_calls) == 3  # 1 (prev) + 1 (enhance) + 1 (video-grain)
    assert enhance_calls[-1]["model"] == "video-grain"
    assert enhance_calls[-1]["grain"] == {"method": "shaped", "strength": 5.0, "size": 1.2}
    dl3 = client.get(f"/api/exports/{e3['id']}/file")
    assert dl3.status_code == 200
    assert dl3.content == b"enhanced-video-grain"

    # 5. Full source export skips smart_cut when unclipped.
    smart_cut_calls.clear()
    rs = client.post(f"/api/sources/{sid}/exports", json={"kind": "source", "project_id": pid})
    assert rs.status_code == 201
    ran3 = jobs.work(jobs.queue(engine))
    assert len(ran3) == 1
    assert ran3[0].state == "done", ran3[0].error
    assert smart_cut_calls == []


def test_exports_edge_cases_and_error_paths(client: TestClient, engine: Engine, tmp_path):
    from strata_python.contracts import Progress

    from app.models import Export

    pid, sid = _seed_source(engine, tmp_path)

    # Chapter & scene resolution, default_project_for, and download_filename fallbacks.
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        proj = exports.default_project_for(s, src, None)
        assert proj.id == pid
        assert exports.default_project_for(s, src, pid).id == pid

        ch_t = exports.resolve_target(s, src, "chapter", 0)
        assert ch_t.kind == "chapter"
        assert ch_t.start_frame == 0
        assert ch_t.end_frame == 500
        sc_t = exports.resolve_target(s, src, "scene", 1)
        assert sc_t.kind == "scene"
        assert sc_t.start_frame == 200

        with pytest.raises(ValueError, match="item_index"):
            exports.resolve_target(s, src, "source", 0)
        with pytest.raises(ValueError, match="requires an item_index"):
            exports.resolve_target(s, src, "shot", None)

        # Row without file yet raises in path_of; missing file returns 404 on download route.
        row = Export(project_id=pid, source_id=sid, kind="shot", item_index=99, key="00" * 32)
        s.add(row)
        s.commit()
        with pytest.raises(ValueError, match="no file yet"):
            exports.path_of(row)
        assert exports.download_filename(s, row).endswith("-shot-100-export.mp4")

        q = jobs.queue(engine)
        # Jobless unfinished row reads as failed (matching renders.py); missing job reports failed; running reports progress.
        assert exports._row_state(q, row)[0] == "failed"  # pyright: ignore[reportPrivateUsage]
        row.job_id = 999999
        assert exports._row_state(q, row)[0] == "failed"  # pyright: ignore[reportPrivateUsage]
        jid = q.enqueue(exports.KIND, {"export_id": row.id})
        j = q.claim([exports.KIND])
        assert j is not None
        q.report(j, Progress(done=50, total=100, text="Halfway"))
        row.job_id = jid
        st, _, prog, ptxt = exports._row_state(q, row)  # pyright: ignore[reportPrivateUsage]
        assert (st, prog, ptxt) == ("running", 0.5, "Halfway")
        q.finish(j, {})
        assert exports._row_state(q, row)[0] == "failed"  # pyright: ignore[reportPrivateUsage]

        row.file = "exports/missing/export.mp4"
        s.commit()
        missing_id = row.id

        # Unhashed source returns empty listing and refuses export start.
        src.sha256 = None
        s.commit()
        assert exports.list_for_source(s, q, proj, src).items == {}
        with pytest.raises(ValueError, match="not hashed yet"):
            exports.start(s, q, proj, src, "source")

    # Unavailable strata-models during role_settings lookup degrades gracefully
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        src.sha256 = "ab" * 32
        s.commit()
        proj = exports.default_project_for(s, src, pid)
        monkeypatch_u = pytest.MonkeyPatch()
        monkeypatch_u.setattr(
            models_client,
            "role_settings",
            lambda _role: (_ for _ in ()).throw(models_client.Unavailable("offline")),
        )
        try:
            snap_offline = exports.snapshot(s, proj, src, "source", None)
            assert snap_offline.enhance_role is None
        finally:
            monkeypatch_u.undo()

    assert client.get(f"/api/exports/{missing_id}/file").status_code == 404
    assert client.get("/api/exports/99999/file").status_code == 404

    # Default project fallback when source is not in any project (Library).
    orphan_f = tmp_path / "orphan.mkv"
    orphan_f.write_bytes(b"orphan" * 100)
    with Session(engine) as s:
        orphan, _ = sources.add(s, str(orphan_f), probe=answer(TAPE))
        s.commit()
        lib = exports.default_project_for(s, orphan, None)
        assert lib.name == projects.LIBRARY


def test_exports_remaining_branches(isolated_env: Any, engine: Engine, tmp_path, monkeypatch: pytest.MonkeyPatch):
    from fractions import Fraction
    from types import SimpleNamespace

    from strata_python.contracts import Progress

    from app import looks, settings
    from app.models import Export

    pid, sid = _seed_source(engine, tmp_path)

    # Probe without nb_frames drives _video_total_frames fallback through resolve_target
    no_frames_tape = {
        "format": {"duration": "10.0", "size": "1000", "format_name": "matroska,webm"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "width": 720,
                "height": 576,
                "r_frame_rate": "25/1",
            }
        ],
    }
    nf_f = tmp_path / "nf.mkv"
    nf_f.write_bytes(b"nf" * 100)

    # _slice_pieces skips non-overlapping pieces
    sliced = exports._slice_pieces(  # pyright: ignore[reportPrivateUsage]
        [(Fraction(0), Fraction(5), None), (Fraction(5), Fraction(10), None)],
        Fraction(5),
        Fraction(10),
    )
    assert sliced == [(Fraction(5), Fraction(10), None)]

    # Audio-only source and zero-fps video source error paths in resolve_target
    audio_f = tmp_path / "song.wav"
    audio_f.write_bytes(b"audio" * 50)
    audio_probe = {
        "format": {"duration": "5.0", "size": "250", "format_name": "wav"},
        "streams": [
            {"index": 0, "codec_type": "audio", "codec_name": "pcm_s16le", "channels": 2, "sample_rate": "48000"}
        ],
    }
    with Session(engine) as s:
        nf_src, _ = sources.add(s, str(nf_f), probe=answer(no_frames_tape))
        nf_target = exports.resolve_target(s, nf_src, "source", None)
        assert nf_target.end_frame == 250

        # Real built-in look flows through snapshot -> _look_key -> key_of
        src = s.get(Source, sid)
        assert src is not None
        proj = exports.default_project_for(s, src, pid)
        first_look = looks.catalogue()[0]
        projects.set_look(s, proj, first_look.id, 0.75)
        snap_with_look = exports.snapshot(s, proj, src, "source", None)
        assert snap_with_look.project_look_key is not None
        assert snap_with_look.project_look_key["id"] == first_look.id
        assert snap_with_look.project_look_key["strength"] == 0.75
        projects.set_look(s, proj, None, 1.0)

        audio_src, _ = sources.add(s, str(audio_f), probe=answer(audio_probe))
        with pytest.raises(ValueError, match="not a video"):
            exports.resolve_target(s, audio_src, "source", None)

        monkeypatch.setattr(sources, "video_rate", lambda _s: None)
        with pytest.raises(ValueError, match="no video frame rate"):
            exports.resolve_target(s, src, "source", None)
        monkeypatch.undo()

        # Empty source span (clip_start_frame >= total) and empty shot span
        src.clip_start_frame = 600
        with pytest.raises(ValueError, match="no frames to export"):
            exports.resolve_target(s, src, "source", None)

        # list_for_source when all targets fail resolve_target -> returns empty items
        proj = exports.default_project_for(s, src, pid)
        q = jobs.queue(engine)
        monkeypatch.setattr(exports, "resolve_target", lambda *_a, **_k: (_ for _ in ()).throw(ValueError("bad")))
        assert exports.list_for_source(s, q, proj, src).items == {}
        monkeypatch.undo()
        src.clip_start_frame = None

        # Empty shot span raises ValueError
        monkeypatch.setattr(exports.clips, "resolve_frame_span", lambda *_a, **_k: (10, 10, Fraction(0), Fraction(0)))
        with pytest.raises(ValueError, match="no frames to export"):
            exports.resolve_target(s, src, "shot", 0)
        monkeypatch.undo()

        # _row_state with zero-total progress and done-with-existing-file, plus _find_reusable skipping failed
        row_done = Export(project_id=pid, source_id=sid, kind="source", item_index=None, key="11" * 32)
        s.add(row_done)
        s.commit()
        jid1 = q.enqueue(exports.KIND, {"export_id": row_done.id})
        j1 = q.claim([exports.KIND])
        assert j1 is not None
        q.report(j1, Progress(done=0, total=0, text="Preparing"))
        row_done.job_id = jid1
        st, _, prog, ptxt = exports._row_state(q, row_done)  # pyright: ignore[reportPrivateUsage]
        assert (st, prog, ptxt) == ("running", None, "Preparing")
        q.finish(j1, {})
        rel = "exports/done_test/export.mp4"
        full_p = tmp_path / "done_check.mp4"
        full_p.write_bytes(b"ok")
        dest_dir = settings.SETTINGS.home() + "/exports/done_test"
        import os

        os.makedirs(dest_dir, exist_ok=True)
        with open(dest_dir + "/export.mp4", "wb") as f:
            f.write(b"ok")
        row_done.file = rel
        s.commit()
        assert exports._row_state(q, row_done) == ("done", None, 1.0, None)  # pyright: ignore[reportPrivateUsage]
        assert exports.file_of(q, row_done).endswith("export.mp4")

        # _find_reusable skips cancelled/failed rows and returns (None, False); file_of refuses unfinished rows
        jid_fail = q.enqueue(exports.KIND, {"export_id": 0})
        q.cancel(jid_fail)
        row_fail = Export(project_id=pid, source_id=sid, kind="source", item_index=None, key="22" * 32, job_id=jid_fail)
        s.add(row_fail)
        s.commit()
        assert exports._find_reusable(s, q, "22" * 32) == (None, False)  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(KeyError, match="not ready"):
            exports.file_of(q, row_fail)

        # list_for_source prefers a completed export over a newer failed export with the same key
        snap = exports.snapshot(s, proj, src, "source", None)
        k_src = exports.key_of(src, snap)
        row_done.key = k_src
        row_newer_fail = Export(
            project_id=pid, source_id=sid, kind="source", item_index=None, key=k_src, job_id=jid_fail
        )
        s.add(row_newer_fail)
        s.commit()
        listed = exports.list_for_source(s, q, proj, src)
        assert listed.items["source"].id == row_done.id
        assert listed.items["source"].state == "done"

        # list_for_source on a fresh source with no chapters/scenes/shots results
        plain_f = tmp_path / "plain.mkv"
        plain_f.write_bytes(b"plain" * 100)
        plain_src, _ = sources.add(s, str(plain_f), probe=answer(TAPE))
        plain_src.sha256 = "cd" * 32
        s.commit()
        assert exports.list_for_source(s, q, proj, plain_src).items == {}

        # download_filename when source is deleted
        ghost = Export(project_id=pid, source_id=999999, kind="source", item_index=None, key="33" * 32)
        ghost.id = 777
        assert exports.download_filename(s, ghost) == "export-777.mp4"

        # run_job missing export row and missing project/source
        with pytest.raises(KeyError, match="no export"):
            exports.run_job(s, SimpleNamespace(options={"export_id": 999999}))  # type: ignore[arg-type]
        orig_get = s.get
        monkeypatch.setattr(s, "get", lambda cls, pk: ghost if cls is Export else orig_get(cls, pk))
        with pytest.raises(KeyError, match="no longer exists"):
            exports.run_job(s, SimpleNamespace(options={"export_id": 777}))  # type: ignore[arg-type]
