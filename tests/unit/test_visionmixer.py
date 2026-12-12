"""Unit tests for the `visionmixer` multi-cam timeline filter (`src/app/visionmixer.py`)."""

from __future__ import annotations

import json
import math
import os
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import media

from app import (
    filter_kinds,
    jobs,
    projects,
    ratings,
    results,
    settings,
    sources,
    timeline_render,
    timelines,
    visionmixer,
)


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def test_filter_kinds_lists_visionmixer() -> None:
    kinds = {k.kind: k for k in filter_kinds.listing().kinds}
    assert visionmixer.NAME in kinds
    vm = kinds[visionmixer.NAME]
    assert vm.domain == "picture"
    names = [s["name"] for s in vm.settings]
    assert "cut_rate" in names
    assert "normalize_scores" in names
    assert "layout_mode" in names
    assert "audio_boost_db" in names
    norm = next(s for s in vm.settings if s["name"] == "normalize_scores")
    assert norm["default"] is True


def test_validate_params_defaults_and_errors() -> None:
    defaults = visionmixer.validate_params({})
    assert defaults["normalize_scores"] is True
    assert defaults["layout_mode"] == "auto"
    assert defaults["cut_rate"] == 1.0
    assert defaults["max_simultaneous"] == 16

    custom = visionmixer.validate_params(
        {
            "cut_rate": 2.0,
            "normalize_scores": False,
            "layout_mode": "weighted",
            "max_simultaneous": 2,
            "audio_boost_db": 6.0,
        }
    )
    assert custom["cut_rate"] == 2.0
    assert custom["normalize_scores"] is False
    assert custom["layout_mode"] == "weighted"
    assert custom["max_simultaneous"] == 2
    assert custom["audio_boost_db"] == 6.0

    with pytest.raises(ValueError, match="no setting"):
        visionmixer.validate_params({"bogus": 1})
    with pytest.raises(ValueError, match="boolean"):
        visionmixer.validate_params({"normalize_scores": 1})
    with pytest.raises(ValueError, match="must be one of"):
        visionmixer.validate_params({"layout_mode": "mosaic"})
    with pytest.raises(ValueError, match="integer"):
        visionmixer.validate_params({"max_simultaneous": 2.5})
    with pytest.raises(ValueError, match="between"):
        visionmixer.validate_params({"max_simultaneous": 99})
    with pytest.raises(ValueError, match="finite number"):
        visionmixer.validate_params({"cut_rate": math.nan})
    with pytest.raises(ValueError, match="between"):
        visionmixer.validate_params({"cut_rate": 10.0})


def test_detect_beats_from_pcm_click_tracks_and_fallbacks() -> None:
    sr = 11025
    # Short / silent fallbacks
    bpm_short, beats_short = visionmixer.detect_beats_from_pcm(np.zeros(100, dtype=np.float32), sr=sr)
    assert bpm_short == 120.0
    assert beats_short[0] == 0.0

    bpm_silent, beats_silent = visionmixer.detect_beats_from_pcm(np.zeros(sr * 4, dtype=np.float32), sr=sr)
    assert bpm_silent == 120.0
    assert len(beats_silent) >= 4

    # Synthetic 120 BPM click track (period = 0.5 s)
    dur = 8.0
    n = int(sr * dur)
    click_120 = np.zeros(n, dtype=np.float32)
    t_env = np.arange(int(0.03 * sr), dtype=np.float32) / sr
    burst = (np.sin(2.0 * np.pi * 1000.0 * t_env) * np.exp(-t_env * 80.0)).astype(np.float32)
    for k in range(int(dur / 0.5)):
        idx = int(k * 0.5 * sr)
        click_120[idx : idx + len(burst)] += burst
    bpm120, beats120 = visionmixer.detect_beats_from_pcm(click_120, sr=sr)
    assert 112.0 <= bpm120 <= 128.0
    assert len(beats120) >= 10

    # Synthetic 150 BPM click track (period = 0.4 s)
    click_150 = np.zeros(n, dtype=np.float32)
    for k in range(int(dur / 0.4)):
        idx = int(k * 0.4 * sr)
        if idx + len(burst) <= n:
            click_150[idx : idx + len(burst)] += burst
    bpm150, beats150 = visionmixer.detect_beats_from_pcm(click_150, sr=sr)
    assert bpm150 > bpm120
    assert len(beats150) >= 12


def test_evaluate_rating_at_respects_cuts() -> None:
    cuts = [(0.0, 10.0), (10.0, 20.0)]
    pts = [(2.0, 1), (8.0, 5), (15.0, 2)]
    # Before first rating in cut 1 -> flat from first point
    assert visionmixer.evaluate_rating_at(0.5, pts, cuts) == pytest.approx(1.0)
    # Midpoint in cut 1 -> linear interpolation between (2,1) and (8,5) -> 3.0
    assert visionmixer.evaluate_rating_at(5.0, pts, cuts) == pytest.approx(3.0)
    # After last rating in cut 1 -> flat at 5.0 (does NOT interpolate to cut 2's 2.0)
    assert visionmixer.evaluate_rating_at(9.5, pts, cuts) == pytest.approx(5.0)
    # Inside cut 2 -> flat at 2.0 (only one point in cut 2)
    assert visionmixer.evaluate_rating_at(10.5, pts, cuts) == pytest.approx(2.0)
    assert visionmixer.evaluate_rating_at(19.0, pts, cuts) == pytest.approx(2.0)
    # No ratings -> None
    assert visionmixer.evaluate_rating_at(5.0, [], cuts) is None


def test_is_mid_word() -> None:
    words = [(1.0, 1.5), (2.0, 2.6)]
    assert visionmixer._is_mid_word(1.25, words) is True  # pyright: ignore[reportPrivateUsage]
    assert visionmixer._is_mid_word(1.01, words) is False  # pyright: ignore[reportPrivateUsage]
    assert visionmixer._is_mid_word(1.75, words) is False  # pyright: ignore[reportPrivateUsage]
    assert visionmixer._is_mid_word(2.3, words) is True  # pyright: ignore[reportPrivateUsage]


def test_layout_rects_and_compute_crop() -> None:
    for mode in ("single", "split", "weighted"):
        for n in (1, 2, 3, 4, 5, 6, 8, 12):
            rects = visionmixer.layout_rects(n, mode)
            assert len(rects) == (1 if mode == "single" else n)
            area = sum(r[2] * r[3] for r in rects)
            assert area == pytest.approx(1.0, abs=1e-3)
    for n in (3, 6, 9):
        wn = visionmixer.layout_rects(n, "weighted")
        assert wn[0][2] * wn[0][3] > wn[1][2] * wn[1][3]

    # Face focus on right half, small tile (area_share=0.25) with face_zoom=0.8 -> zooms tighter on face
    face_r = [((0.65, 0.25, 0.77, 0.45), 0.9)]
    full_crop = visionmixer.compute_crop(
        src_aspect=16 / 9,
        tile_aspect=16 / 9,
        area_share=1.0,
        focus_box=None,
        face_zoom=0.8,
        face_boxes=face_r,
    )
    small_crop = visionmixer.compute_crop(
        src_aspect=16 / 9,
        tile_aspect=16 / 9,
        area_share=0.25,
        focus_box=None,
        face_zoom=0.8,
        face_boxes=face_r,
    )
    assert small_crop.w < full_crop.w
    assert 0.0 <= small_crop.x <= 1.0 - small_crop.w + 1e-6
    assert 0.0 <= small_crop.y <= 1.0 - small_crop.h + 1e-6
    # Face center (0.71, 0.35) should lie inside the small tile's crop
    assert small_crop.x <= 0.71 <= small_crop.x + small_crop.w
    assert small_crop.y <= 0.35 <= small_crop.y + small_crop.h

    # Two widely separated faces in a narrow 1:2 tile: must NEVER partially slice either face
    far_faces = [((0.10, 0.25, 0.22, 0.45), 0.95), ((0.78, 0.25, 0.90, 0.45), 0.5)]
    narrow_crop = visionmixer.compute_crop(
        src_aspect=16 / 9,
        tile_aspect=0.5,
        area_share=0.25,
        focus_box=None,
        face_zoom=0.7,
        face_boxes=far_faces,
    )
    assert not visionmixer._clips_any_face(  # pyright: ignore[reportPrivateUsage]
        narrow_crop.x, narrow_crop.y, narrow_crop.w, narrow_crop.h, [b for b, _ in far_faces]
    )

    # Two faces too close to exclude one without clipping in a narrow tile -> allows blank space (keeps both intact!)
    wide_group = [((0.10, 0.20, 0.48, 0.60), 0.95), ((0.52, 0.20, 0.90, 0.60), 0.90)]
    protected_crop = visionmixer.compute_crop(
        src_aspect=16 / 9,
        tile_aspect=0.6,
        area_share=0.33,
        focus_box=None,
        face_zoom=0.7,
        face_boxes=wide_group,
    )
    assert not visionmixer._clips_any_face(  # pyright: ignore[reportPrivateUsage]
        protected_crop.x, protected_crop.y, protected_crop.w, protected_crop.h, [b for b, _ in wide_group]
    )
    # Both faces must be fully inside the protected crop
    assert protected_crop.x <= 0.10 + 1e-3
    assert protected_crop.x + protected_crop.w >= 0.90 - 1e-3


def test_audio_boost_expr() -> None:
    seg = visionmixer.VisionSegmentOut(
        start=2.0,
        end=5.0,
        layout="single",
        tiles=[
            visionmixer.VisionTileOut(
                shot_id="s1",
                source_id=1,
                lane=0,
                src_start=0.0,
                src_end=3.0,
                rect=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                crop=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                area_share=1.0,
                boost_db=4.5,
                score=0.9,
            )
        ],
    )
    assert visionmixer.audio_boost_expr("s2", -1.5, [seg], 0.0) == "-1.50dB"
    expr = visionmixer.audio_boost_expr("s1", 0.0, [seg], 1.0)
    assert "between(t,1.000,4.000)" in expr
    assert "4.50" in expr
    # Offset by track_timeline_at_s=1.0 and speed=1.5 -> (2-2)*1.5=0.0, (5-2)*1.5=4.5
    expr_shifted = visionmixer.audio_boost_expr("s1", 0.0, [seg], 1.0, track_timeline_at_s=1.0, speed=1.5)
    assert "between(t,0.000,4.500)" in expr_shifted
    # Segment ending before track starts is skipped
    assert visionmixer.audio_boost_expr("s1", -2.0, [seg], 1.0, track_timeline_at_s=5.0) == "-2.00dB"


def _make_multicam_project(engine: Engine, tmp_path: Path) -> tuple[int, list[int]]:
    """Create a project with two stacked video sources, ratings, and speech."""
    sids: list[int] = []
    srcs: list[Any] = []
    with Session(engine, expire_on_commit=False) as db:
        project = projects.create(db, "Jingle Bells")
        for i in range(2):
            f = tmp_path / f"cam{i}.mp4"
            f.write_bytes(f"cam{i}".encode() * 400)
            src, _ = sources.add(db, str(f), probe=answer(TAPE))
            src.sha256 = (f"cam{i}".encode().hex() * 32)[:64]
            projects.add_source(db, project, src)
            sids.append(src.id)
            srcs.append(src)
        db.commit()

        # Add ratings: cam0 rated 5 throughout, cam1 rated 2 throughout
        src0, src1 = srcs[0], srcs[1]
        ratings.add_rating(db, src0, 1.0, 5)
        ratings.add_rating(db, src0, 10.0, 5)
        ratings.add_rating(db, src1, 1.0, 2)
        ratings.add_rating(db, src1, 10.0, 2)

        # Add speech words on cam0 to test speech_guard
        results.record(
            db,
            src0,
            "transcript",
            results.Provenance(role="transcribe", model="test"),
            inputs=[src0.sha256 or "cam0"],
            payload={
                "segments": [
                    {
                        "start": 1.0,
                        "end": 3.0,
                        "text": "jingle bells",
                        "words": [
                            {"start": 1.0, "end": 1.8, "word": "jingle"},
                            {"start": 2.0, "end": 2.8, "word": "bells"},
                        ],
                    }
                ]
            },
        )
        # Add shots for cut-aware rating lookup
        shots_res = None
        for src in (src0, src1):
            r_sh, _ = results.record(
                db,
                src,
                "shots",
                results.Provenance(role="shot-boundaries", model="test"),
                inputs=[src.sha256 or "cam"],
                payload={"shots": [{"start": "0", "end": "16"}]},
            )
            if src.id == src0.id:
                shots_res = r_sh
        assert shots_res is not None
        # Add face tracks on cam0 to exercise face-aware cropping
        results.record(
            db,
            src0,
            "face-tracks",
            results.Provenance(role="face-tracks", model="test"),
            inputs=[src0.sha256 or "cam0"],
            parameters={"shots": shots_res.cache_key},
            payload={
                "width": 1280,
                "height": 720,
                "tracks": [
                    {
                        "id": 1,
                        "start": 0.0,
                        "end": 16.0,
                        "boxes": [
                            [1.0, 800, 150, 960, 310, 0.95],
                            [4.0, 790, 145, 955, 310, 0.94],
                            [8.0, 780, 140, 950, 310, 0.92],
                        ],
                        "stills": [],
                    }
                ],
            },
        )
        db.commit()

        # Stack both sources on timeline
        rev = timelines.add_all(db, project, None, stack=True, author="test")
        assert rev.id is not None
        return project.id, sids


def test_plan_vision_mix_and_api_route(client: TestClient, engine: Engine, tmp_path: Path, monkeypatch: Any) -> None:
    pid, sids = _make_multicam_project(engine, tmp_path)

    # Stub beat detection & motion grid so unit test needs no real media files
    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (
            120.0,
            [round(i * 0.5, 4) for i in range(max(1, int(duration / 0.5) + 1))],
        ),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])

    # No visionmixer filter yet -> API returns null
    r0 = client.get(f"/api/projects/{pid}/timeline/visionmixer")
    assert r0.status_code == 200
    assert r0.json() is None

    # Add visionmixer filter via timeline edit API
    tl = client.get(f"/api/projects/{pid}/timeline").json()
    base = tl["revision"]
    r_add = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={
            "base": base,
            "op": "filter_add",
            "kind": "visionmixer",
            "at": "0",
            "length": "16",
            "params": {
                "cut_rate": 1.5,
                "normalize_scores": True,
                "layout_mode": "single",
                "audio_boost_db": 4.0,
            },
        },
    )
    assert r_add.status_code == 200
    tl2 = r_add.json()
    fid = tl2["doc"]["filters"][0]["id"]

    # Fetch plan via API
    r_plan = client.get(f"/api/projects/{pid}/timeline/visionmixer")
    assert r_plan.status_code == 200
    plan = r_plan.json()
    assert plan["filter_id"] == fid
    assert plan["bpm"] == 120.0
    assert len(plan["segments"]) >= 2

    # With normalize_scores=True, both cameras get meaningful screentime despite cam0=5 vs cam1=2
    time_by_src: dict[int, float] = {sids[0]: 0.0, sids[1]: 0.0}
    for seg in plan["segments"]:
        dur = seg["end"] - seg["start"]
        assert len(seg["tiles"]) == 1
        t = seg["tiles"][0]
        assert t["boost_db"] == pytest.approx(4.0 * t["area_share"], abs=1e-2)
        time_by_src[t["source_id"]] += dur
    assert time_by_src[sids[0]] > 2.0
    assert time_by_src[sids[1]] > 2.0

    # Turn off normalize_scores -> cam0 (rated 5) dominates cam1 (rated 2)
    r_upd = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={
            "base": tl2["revision"],
            "op": "filter_set",
            "filter": fid,
            "params": {"normalize_scores": False, "layout_mode": "single", "cut_rate": 1.5},
        },
    )
    assert r_upd.status_code == 200
    plan_raw = client.get(f"/api/projects/{pid}/timeline/visionmixer").json()
    raw_by_src: dict[int, float] = {sids[0]: 0.0, sids[1]: 0.0}
    for seg in plan_raw["segments"]:
        raw_by_src[seg["tiles"][0]["source_id"]] += seg["end"] - seg["start"]
    assert raw_by_src[sids[0]] > raw_by_src[sids[1]]

    # Higher cut_rate produces more segments than lower cut_rate
    r_slow = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={
            "base": r_upd.json()["revision"],
            "op": "filter_set",
            "filter": fid,
            "params": {"cut_rate": 0.4, "layout_mode": "auto"},
        },
    )
    plan_slow = client.get(f"/api/projects/{pid}/timeline/visionmixer").json()
    r_fast = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={
            "base": r_slow.json()["revision"],
            "op": "filter_set",
            "filter": fid,
            "params": {"cut_rate": 2.5, "layout_mode": "weighted"},
        },
    )
    assert r_fast.status_code == 200
    plan_fast = client.get(f"/api/projects/{pid}/timeline/visionmixer").json()
    assert len(plan_fast["segments"]) > len(plan_slow["segments"])
    assert any(len(seg["tiles"]) == 2 for seg in plan_fast["segments"])


def test_render_vision_mix_and_timeline_render_mocked_ffmpeg(tmp_path: Path, engine: Engine, monkeypatch: Any) -> None:
    clip_a = tmp_path / "a.mp4"
    clip_b = tmp_path / "b.mp4"
    clip_a.write_bytes(b"a" * 500)
    clip_b.write_bytes(b"b" * 500)

    with Session(engine, expire_on_commit=False) as db:
        src_a, _ = sources.add(db, str(clip_a), probe=answer(TAPE))
        src_b, _ = sources.add(db, str(clip_b), probe=answer(TAPE))
        db.commit()

    with pytest.raises(ValueError, match="no segments"):
        visionmixer.render_vision_mix([], {src_a.id: src_a}, str(tmp_path / "empty.mp4"), width=320, height=180)

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(cmd))
        # Write dummy output file at the last argument
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(media, "tool", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)

    segs = [
        visionmixer.VisionSegmentOut(
            start=0.0,
            end=0.6,
            layout="single",
            tiles=[
                visionmixer.VisionTileOut(
                    shot_id="sa",
                    source_id=src_a.id,
                    lane=0,
                    src_start=0.0,
                    src_end=0.6,
                    rect=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                    crop=visionmixer.RectOut(x=0.1, y=0.1, w=0.8, h=0.8),
                    area_share=1.0,
                    boost_db=4.5,
                    score=1.0,
                )
            ],
        ),
        visionmixer.VisionSegmentOut(
            start=0.6,
            end=1.2,
            layout="split",
            tiles=[
                visionmixer.VisionTileOut(
                    shot_id="sa",
                    source_id=src_a.id,
                    lane=0,
                    src_start=0.6,
                    src_end=1.2,
                    rect=visionmixer.RectOut(x=0, y=0, w=0.5, h=1),
                    crop=visionmixer.RectOut(x=0.2, y=0.0, w=0.5, h=1.0),
                    area_share=0.5,
                    boost_db=2.25,
                    score=0.8,
                ),
                visionmixer.VisionTileOut(
                    shot_id="sb",
                    source_id=src_b.id,
                    lane=1,
                    src_start=0.6,
                    src_end=1.2,
                    rect=visionmixer.RectOut(x=0.5, y=0, w=0.5, h=1),
                    crop=visionmixer.RectOut(x=0.2, y=0.0, w=0.5, h=1.0),
                    area_share=0.5,
                    boost_db=2.25,
                    score=0.7,
                ),
            ],
        ),
    ]
    out_mp4 = tmp_path / "mixed.mp4"
    visionmixer.render_vision_mix(
        segs,
        {src_a.id: src_a, src_b.id: src_b},
        str(out_mp4),
        width=320,
        height=180,
        fps=25.0,
        preset="ultrafast",
    )
    assert out_mp4.is_file()
    # 2 segment encodes + 1 concat
    assert len(calls) == 3
    assert any("overlay=" in " ".join(c) for c in calls)
    assert any("-f" in c and "concat" in c for c in calls)

    # Leading & trailing gap padding keeps output synced to [origin_s, origin_s + total_s]
    calls.clear()
    padded_mp4 = tmp_path / "padded.mp4"
    visionmixer.render_vision_mix(
        segs[:1],
        {src_a.id: src_a},
        str(padded_mp4),
        width=320,
        height=180,
        fps=25.0,
        preset="ultrafast",
        origin_s=-0.5,
        total_s=2.0,
    )
    assert padded_mp4.is_file()
    # Leading black gap + segment + trailing black gap + concat = 4 ffmpeg invocations
    assert len(calls) == 4

    # Single-segment render with no gaps uses os.replace directly (no concat)
    one_mp4 = tmp_path / "one.mp4"
    visionmixer.render_vision_mix(
        segs[:1],
        {src_a.id: src_a},
        str(one_mp4),
        width=320,
        height=180,
        fps=25.0,
        preset="ultrafast",
    )
    assert one_mp4.is_file()

    # Also exercise error handling when ffmpeg fails
    def fail_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.CalledProcessError(1, cmd, b"", b"boom")

    monkeypatch.setattr(subprocess, "run", fail_run)
    with pytest.raises(subprocess.CalledProcessError):
        visionmixer.render_vision_mix(segs[:1], {src_a.id: src_a}, str(tmp_path / "fail.mp4"), width=320, height=180)


def test_detect_beats_and_motion_grid_mocked_and_cached(tmp_path: Path, monkeypatch: Any) -> None:
    clip = tmp_path / "moving.mp4"
    clip.write_bytes(b"moving" * 200)

    # Build synthetic 120 BPM float32 PCM for detect_beats
    sr = 11025
    n = sr * 4
    pcm = np.zeros(n, dtype=np.float32)
    t_env = np.arange(int(0.03 * sr), dtype=np.float32) / sr
    burst = (np.sin(2.0 * np.pi * 1000.0 * t_env) * np.exp(-t_env * 80.0)).astype(np.float32)
    for k in range(8):
        idx = int(k * 0.5 * sr)
        pcm[idx : idx + len(burst)] += burst

    # Build synthetic 64x36 grayscale frames with a moving white square for motion grid
    w, h = 64, 36
    frames = np.zeros((5, h, w), dtype=np.uint8)
    for i in range(5):
        frames[i, 10:20, 5 + i * 8 : 15 + i * 8] = 255

    ffmpeg_calls = {"audio": 0, "video": 0}

    def fake_ffmpeg(args: list[str], **kw: Any) -> bytes:
        if "f32le" in args:
            ffmpeg_calls["audio"] += 1
            return pcm.tobytes()
        ffmpeg_calls["video"] += 1
        return frames.tobytes()

    monkeypatch.setattr(media, "ffmpeg", fake_ffmpeg)

    # First call decodes and caches; second call hits disk cache (no extra ffmpeg call)
    bpm1, beats1 = visionmixer.detect_beats(str(clip), start=0.5, duration=4.0)
    bpm2, beats2 = visionmixer.detect_beats(str(clip), start=0.5, duration=4.0)
    assert bpm1 == bpm2
    assert beats1 == beats2
    assert 112.0 <= bpm1 <= 128.0
    assert ffmpeg_calls["audio"] == 1
    assert visionmixer.detect_beats(str(clip), start=0.0, duration=0.0) == (120.0, [0.0])

    # allow_decode=False returns [] on cache miss without calling ffmpeg, but still reads disk cache
    assert visionmixer._motion_grid_for_source(str(clip), start=0.5, duration=2.5, fps=2.0, allow_decode=False) == []  # pyright: ignore[reportPrivateUsage]
    assert ffmpeg_calls["video"] == 0
    m1 = visionmixer._motion_grid_for_source(str(clip), start=0.5, duration=2.5, fps=2.0)  # pyright: ignore[reportPrivateUsage]
    m2 = visionmixer._motion_grid_for_source(str(clip), start=0.5, duration=2.5, fps=2.0, allow_decode=False)  # pyright: ignore[reportPrivateUsage]
    assert m1 == m2
    assert len(m1) == 4
    assert any(box is not None for _, _, box in m1)
    assert ffmpeg_calls["video"] == 1
    assert visionmixer._motion_grid_for_source(str(tmp_path / "missing.mp4"), start=0.0, duration=2.0) == []  # pyright: ignore[reportPrivateUsage]

    # MediaError fallbacks
    def raise_media(*a: Any, **kw: Any) -> bytes:
        raise media.MediaError("no ffmpeg")

    monkeypatch.setattr(media, "ffmpeg", raise_media)
    bpm_err, beats_err = visionmixer.detect_beats(str(clip), start=1.0, duration=2.0)
    assert bpm_err == 120.0
    assert len(beats_err) >= 4
    assert visionmixer._motion_grid_for_source(str(clip), start=1.0, duration=2.0) == []  # pyright: ignore[reportPrivateUsage]


def test_timeline_render_make_with_visionmixer(
    client: TestClient, engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    pid, _ = _make_multicam_project(engine, tmp_path)
    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (
            120.0,
            [round(i * 0.5, 4) for i in range(max(1, int(duration / 0.5) + 1))],
        ),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])
    tl = client.get(f"/api/projects/{pid}/timeline").json()
    r_add = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={
            "base": tl["revision"],
            "op": "filter_add",
            "kind": "visionmixer",
            "at": "0",
            "length": "8",
            "params": {"cut_rate": 1.0, "layout_mode": "split", "audio_boost_db": 4.0},
        },
    )
    assert r_add.status_code == 200

    # Stub render_vision_mix, _mix_audio_onto, and media.probe to exercise timeline_render.make()
    monkeypatch.setattr(
        visionmixer,
        "render_vision_mix",
        lambda segs, srcs, dest, **kw: Path(dest).write_bytes(b"rendered-vm-video"),
    )
    monkeypatch.setattr(timeline_render, "_mix_audio_onto", lambda *a, **kw: None)
    monkeypatch.setattr(media, "probe", answer(TAPE))

    with Session(engine, expire_on_commit=False) as db:
        proj = projects.get(db, pid)
        doc = timelines.get(db, proj).doc
        p = timeline_render.plan(db, proj, doc, timeline_render.PREVIEW)
        assert p.vision_mix is not None
        assert len(p.vision_mix.segments) >= 1
        row = timeline_render.request(db, jobs.queue(engine), proj, profile="preview")
        out = timeline_render.make(db, row, job_id=0)
        assert out.file is not None
        assert os.path.isfile(timeline_render.path_of(out))


def test_face_samples_and_focus_boxes_and_stills(engine: Engine, tmp_path: Path) -> None:
    f = tmp_path / "face.mp4"
    f.write_bytes(b"face" * 200)
    with Session(engine, expire_on_commit=False) as db:
        src, _ = sources.add(db, str(f), probe=answer(TAPE))
        src.sha256 = (b"face".hex() * 16)[:64]
        db.commit()
        r_sh, _ = results.record(
            db,
            src,
            "shots",
            results.Provenance(role="shot-boundaries", model="test"),
            inputs=[src.sha256],
            payload={"shots": [{"start": "0", "end": "10"}]},
        )
        home = Path(settings.SETTINGS.home())
        boxes_dir = "derived/test-ft-boxes"
        os.makedirs(home / boxes_dir, exist_ok=True)
        (home / boxes_dir / "tracks.json").write_text(
            json.dumps(
                {
                    "width": 1000,
                    "height": 500,
                    "tracks": [
                        {
                            "id": 1,
                            "start": 0.0,
                            "end": 10.0,
                            "boxes": [[2.0, 200, 100, 400, 300, 0.9], [4.0, 220, 110, 420, 310, 0.85]],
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
            file=boxes_dir,
        )
        db.commit()
        samples = visionmixer._face_samples_for_source(db, src)  # pyright: ignore[reportPrivateUsage]
        assert len(samples) == 2
        boxes, prom, pids, embs = visionmixer._face_tracks_in(samples, 1.5, 4.5)  # pyright: ignore[reportPrivateUsage]
        assert len(boxes) == 1
        assert prom > 0.0
        assert pids == frozenset()
        assert embs == []
        assert visionmixer._face_tracks_in([], 0.0, 2.0) == ([], 0.0, frozenset(), [])  # pyright: ignore[reportPrivateUsage]

        # Supersede with stills-only track
        stills_dir = "derived/test-ft-stills"
        os.makedirs(home / stills_dir, exist_ok=True)
        (home / stills_dir / "tracks.json").write_text(
            json.dumps(
                {
                    "width": 1000,
                    "height": 500,
                    "tracks": [
                        {
                            "id": 1,
                            "start": 0.0,
                            "end": 10.0,
                            "boxes": [],
                            "stills": [{"time": 3.0, "bbox": [100, 50, 300, 250], "det_score": 0.8, "file": "a.jpg"}],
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
            results.Provenance(role="face-tracks", model="test-v2"),
            inputs=[src.sha256],
            parameters={"shots": r_sh.cache_key},
            file=stills_dir,
        )
        db.commit()
        samples2 = visionmixer._face_samples_for_source(db, src)  # pyright: ignore[reportPrivateUsage]
        assert len(samples2) == 1


def test_plan_vision_mix_three_cams_with_reference_audio(
    client: TestClient, engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    """Exercise 3 stacked video cams + an aligned reference audio track, multi-cut ratings, and speech without word timings."""
    from probes import AUDIO

    with Session(engine, expire_on_commit=False) as db:
        project = projects.create(db, "Jingle 3Cam")
        vid_srcs: list[Any] = []
        for i in range(3):
            f = tmp_path / f"v{i}.mp4"
            f.write_bytes(f"v{i}".encode() * 300)
            src, _ = sources.add(db, str(f), probe=answer(TAPE))
            src.sha256 = (f"v{i}".encode().hex() * 32)[:64]
            projects.add_source(db, project, src)
            vid_srcs.append(src)
        aud_f = tmp_path / "song.mp3"
        aud_f.write_bytes(b"song" * 300)
        aud_src, _ = sources.add(db, str(aud_f), probe=answer(AUDIO))
        aud_src.sha256 = (b"song".hex() * 16)[:64]
        projects.add_source(db, project, aud_src)
        db.commit()

        # Multi-cut shots with a gap between cuts on cam0
        results.record(
            db,
            vid_srcs[0],
            "shots",
            results.Provenance(role="shot-boundaries", model="test"),
            inputs=[vid_srcs[0].sha256 or "v0"],
            payload={"shots": [{"start": "1", "end": "5"}, {"start": "6", "end": "14"}]},
        )
        # Speech with doubtful segment + segment without word timings
        results.record(
            db,
            vid_srcs[0],
            "transcript",
            results.Provenance(role="transcribe", model="test"),
            inputs=[vid_srcs[0].sha256 or "v0"],
            payload={
                "segments": [
                    {"start": 0.5, "end": 1.0, "text": "noise", "doubtful": True},
                    {"start": 2.0, "end": 3.0, "text": "hello"},
                ]
            },
        )
        ratings.add_rating(db, vid_srcs[0], 3.0, 4)
        ratings.add_rating(db, vid_srcs[1], 3.0, 4)
        ratings.add_rating(db, vid_srcs[2], 3.0, 4)
        db.commit()
        timelines.add_all(db, project, None, stack=True, author="test")
        pid = project.id

    beat_paths: list[str] = []

    def fake_beats(path: str, *, start: float = 0.0, duration: float = 0.0) -> tuple[float, list[float]]:
        beat_paths.append(path)
        return 132.0, [round(i * (60.0 / 132.0), 4) for i in range(max(1, int(duration / (60.0 / 132.0)) + 1))]

    monkeypatch.setattr(visionmixer, "detect_beats", fake_beats)
    monkeypatch.setattr(
        visionmixer,
        "_motion_grid_for_source",
        lambda path, *, start, duration, fps=2.0, **kw: [(start + 1.0, 0.7, (0.2, 0.2, 0.5, 0.6))],
    )

    tl = client.get(f"/api/projects/{pid}/timeline").json()
    r_add = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={
            "base": tl["revision"],
            "op": "filter_add",
            "kind": "visionmixer",
            "at": "0",
            "length": "14",
            "params": {
                "cut_rate": 1.2,
                "layout_mode": "auto",
                "max_simultaneous": 3,
                "normalize_scores": True,
                "motion_weight": 0.6,
            },
        },
    )
    assert r_add.status_code == 200
    plan = client.get(f"/api/projects/{pid}/timeline/visionmixer").json()
    assert plan["bpm"] == 132.0
    # Beat detection prioritised the reference audio track
    assert any("song.mp3" in p for p in beat_paths)
    assert len(plan["segments"]) >= 2
    assert visionmixer._file_cache_key("beats", str(tmp_path / "nope.mp4"), 0.0, 1.0) is None  # pyright: ignore[reportPrivateUsage]


def test_plan_vision_mix_never_duplicates_same_person(
    client: TestClient, engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    """Two cameras showing the same identified person must never appear simultaneously in the same segment."""
    home = Path(settings.SETTINGS.home())
    sids: list[int] = []
    with Session(engine, expire_on_commit=False) as db:
        project = projects.create(db, "No Dupes")
        # Cam 0 & Cam 1 both show person #42; Cam 2 shows person #99
        person_for_cam = [42, 42, 99]
        for i, pid_person in enumerate(person_for_cam):
            f = tmp_path / f"p{i}.mp4"
            f.write_bytes(f"p{i}".encode() * 300)
            src, _ = sources.add(db, str(f), probe=answer(TAPE))
            src.sha256 = (f"p{i}".encode().hex() * 32)[:64]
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
            r_sc, _ = results.record(
                db,
                src,
                "scenes",
                results.Provenance(role="scenes", model="test"),
                inputs=[src.sha256],
                parameters={"shots": r_sh.cache_key},
                payload={"scenes": [{"start": "0", "end": "10"}]},
            )
            ft_rel = f"derived/test-dedup-{i}"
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
                                "boxes": [[t, 400, 150, 600, 350, 0.95] for t in (1.0, 3.0, 5.0, 7.0, 9.0)],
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
            results.record(
                db,
                src,
                "cast",
                results.Provenance(role="reels-cast"),
                inputs=[src.sha256],
                parameters={"scenes": r_sc.cache_key, "people": [["1", pid_person]]},
                payload={"scenes": [], "frames": {}, "names": {}},
            )
            sids.append(src.id)
        db.commit()
        timelines.add_all(db, project, None, stack=True, author="test")
        proj_id = project.id

    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (120.0, [round(i * 0.5, 4) for i in range(21)]),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])

    tl = client.get(f"/api/projects/{proj_id}/timeline").json()
    r_add = client.post(
        f"/api/projects/{proj_id}/timeline/edit",
        json={
            "base": tl["revision"],
            "op": "filter_add",
            "kind": "visionmixer",
            "at": "0",
            "length": "10",
            "params": {"layout_mode": "split", "max_simultaneous": 16, "cut_rate": 1.0},
        },
    )
    assert r_add.status_code == 200
    plan = client.get(f"/api/projects/{proj_id}/timeline/visionmixer").json()
    assert len(plan["segments"]) >= 2
    for seg in plan["segments"]:
        shown = {t["source_id"] for t in seg["tiles"]}
        # Cam 0 and Cam 1 both show person #42 -> never shown together!
        assert not ({sids[0], sids[1]} <= shown)
        # Cam 2 (person #99) can pair with one of Cam 0/1 -> 2 cams shown
        assert len(shown) == 2
        assert sids[2] in shown


def test_plan_vision_mix_dedups_unnamed_embeddings(
    client: TestClient, engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    """Unnamed faces with matching embeddings never appear simultaneously in the same segment."""
    home = Path(settings.SETTINGS.home())
    sids: list[int] = []
    # Cam 0 & Cam 1 share nearly identical face embeddings (unnamed); Cam 2 has an orthogonal embedding.
    embs = [
        [1.0, 0.0, 0.0, 0.0],
        [0.98, 0.1, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
    ]
    with Session(engine, expire_on_commit=False) as db:
        project = projects.create(db, "Embed Dedup")
        for i, emb in enumerate(embs):
            f = tmp_path / f"e{i}.mp4"
            f.write_bytes(f"e{i}".encode() * 300)
            src, _ = sources.add(db, str(f), probe=answer(TAPE))
            src.sha256 = (f"e{i}".encode().hex() * 32)[:64]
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
            ft_rel = f"derived/test-emb-{i}"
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
                                "embedding": emb,
                                "boxes": [[t, 400, 150, 600, 350, 0.95] for t in (1.0, 3.0, 5.0, 7.0, 9.0)],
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
            sids.append(src.id)
        db.commit()
        timelines.add_all(db, project, None, stack=True, author="test")
        proj_id = project.id

    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (120.0, [round(i * 0.5, 4) for i in range(21)]),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])

    tl = client.get(f"/api/projects/{proj_id}/timeline").json()
    r_add = client.post(
        f"/api/projects/{proj_id}/timeline/edit",
        json={
            "base": tl["revision"],
            "op": "filter_add",
            "kind": "visionmixer",
            "at": "0",
            "length": "10",
            "params": {"layout_mode": "split", "max_simultaneous": 16, "cut_rate": 1.0},
        },
    )
    assert r_add.status_code == 200
    plan = client.get(f"/api/projects/{proj_id}/timeline/visionmixer").json()
    assert len(plan["segments"]) >= 2
    for seg in plan["segments"]:
        shown = {t["source_id"] for t in seg["tiles"]}
        # Cam 0 and Cam 1 share matching unnamed embeddings -> never shown together
        assert not ({sids[0], sids[1]} <= shown)
        assert len(shown) == 2
        assert sids[2] in shown


def test_visionmixer_edge_cases_and_store_fallback(engine: Engine, tmp_path: Path, monkeypatch: Any) -> None:
    """Cover _track_person_map store fallback, fingerprint dedup, zero embeddings, and crop/window edge cases."""
    from fractions import Fraction

    from app import people

    assert visionmixer._unit_embedding([0.0, 0.0]) is None  # pyright: ignore[reportPrivateUsage]
    assert visionmixer.evaluate_rating_at(5.0, [(2.0, 4)], []) is None
    assert visionmixer.evaluate_rating_at(25.0, [(2.0, 4)], [(0.0, 10.0)]) is None

    # Portrait source in landscape tile (ratio >= 1.0), face_zoom=0, and motion-only focus_box
    p_crop = visionmixer.compute_crop(
        src_aspect=9 / 16,
        tile_aspect=16 / 9,
        area_share=0.5,
        focus_box=(0.4, 0.3, 0.6, 0.5),
        face_zoom=0.8,
    )
    assert 0.0 <= p_crop.y <= 1.0 - p_crop.h + 1e-6
    f0_crop = visionmixer.compute_crop(
        src_aspect=16 / 9,
        tile_aspect=16 / 9,
        area_share=1.0,
        focus_box=None,
        face_zoom=0.0,
        face_boxes=[((0.3, 0.2, 0.5, 0.5), 0.9)],
    )
    assert f0_crop.w == pytest.approx(1.0)
    assert visionmixer._place_crop_avoiding_clips(0.2, 0.2, (0.1, 0.1, 0.8, 0.8), []) is None  # pyright: ignore[reportPrivateUsage]
    # Narrow tall crop with tall face -> expand width toward tile_aspect
    tall_crop = visionmixer.compute_crop(
        src_aspect=9 / 16,
        tile_aspect=16 / 9,
        area_share=0.5,
        focus_box=None,
        face_zoom=0.7,
        face_boxes=[((0.1, 0.05, 0.9, 0.95), 0.9)],
    )
    assert tall_crop.h >= 0.85

    with Session(engine, expire_on_commit=False) as db:
        project = projects.create(db, "Fallback")
        f = tmp_path / "split.mp4"
        f.write_bytes(b"split-file" * 200)
        src1, _ = sources.add(db, str(f), probe=answer(TAPE))
        src1.sha256 = (b"split1".hex() * 16)[:64]
        projects.add_source(db, project, src1)
        db.commit()

        # Create a second split source sharing src1's fingerprint
        _, src2 = sources.split(db, src1, 8.0)
        src2.sha256 = (b"split2".hex() * 16)[:64]
        db.commit()

        # Store face-tracks + face-store (no cast!) to test _track_person_map fallback
        r_sh, _ = results.record(
            db,
            src1,
            "shots",
            results.Provenance(role="shot-boundaries", model="test"),
            inputs=[src1.sha256],
            payload={"shots": [{"start": "0", "end": "8"}]},
        )
        r_tr, _ = results.record(
            db,
            src1,
            "face-tracks",
            results.Provenance(role="face-tracks", model="test"),
            inputs=[src1.sha256],
            parameters={"shots": r_sh.cache_key},
            file="derived/none",
        )
        results.record(
            db,
            src1,
            "face-store",
            results.Provenance(role="face-store", model="test"),
            inputs=[src1.sha256],
            parameters={"tracks": r_tr.cache_key},
            payload={"tag": "tape:1", "faces": {"1": [101]}},
        )
        db.commit()

        people.forget()
        monkeypatch.setattr(people, "decisions", lambda faces, tag: {101: (77, "confirmed")})
        assert visionmixer._track_person_map(db, src1) == {1: 77}  # pyright: ignore[reportPrivateUsage]
        people.forget()
        monkeypatch.setattr(people, "decisions", lambda faces, tag: (_ for _ in ()).throw(RuntimeError("offline")))
        assert visionmixer._track_person_map(db, src1) == {}  # pyright: ignore[reportPrivateUsage]

        # Empty window & no overlapping video shots
        vm_f = {"id": "vm1", "kind": "visionmixer", "at": "0", "length": "5", "params": {}}
        empty_plan = visionmixer.plan_vision_mix(
            db, {"shots": [], "filters": [vm_f]}, vm_f, lo=Fraction(6), hi=Fraction(5)
        )
        assert empty_plan.segments == []
        no_vid_plan = visionmixer.plan_vision_mix(db, {"shots": [], "filters": [vm_f]}, vm_f)
        assert no_vid_plan.segments == []

        # Fingerprint dedup: two split sources sharing src1.fingerprint never appear simultaneously
        monkeypatch.setattr(
            visionmixer,
            "detect_beats",
            lambda path, *, start=0.0, duration=0.0: (120.0, [round(i * 0.5, 4) for i in range(13)]),
        )
        monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])
        doc = {
            "shots": [
                {"id": "s1", "source_id": src1.id, "domain": "video", "lane": 0, "at": "0", "start": "0", "end": "6"},
                {"id": "s2", "source_id": src2.id, "domain": "video", "lane": 1, "at": "0", "start": "0", "end": "6"},
            ],
            "filters": [
                {"id": "vm2", "kind": "visionmixer", "at": "0", "length": "6", "params": {"layout_mode": "split"}}
            ],
        }
        fp_plan = visionmixer.plan_vision_mix(db, doc, doc["filters"][0])
        assert len(fp_plan.segments) >= 1
        assert all(len(seg.tiles) == 1 for seg in fp_plan.segments)


def test_person_keys_crop_visibility_and_per_person_fairness(engine: Engine, tmp_path: Path, monkeypatch: Any) -> None:
    """Person-level fairness balances screentime per person across multiple clips, raises min participation via group
    shots, and credits screentime only to faces actually visible inside the computed crop."""
    # 1. _assign_person_keys matches an unnamed embedding to a named person's key and clusters unnamed embeddings
    emb_alice = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    emb_bob = np.array([0.0, 1.0, 0.0], dtype=np.float32)
    samples_map = {
        1: [
            visionmixer._FaceSample(1.0, (0.2, 0.2, 0.4, 0.5), 0.9, 1, 10, emb_alice),  # pyright: ignore[reportPrivateUsage]
            visionmixer._FaceSample(1.0, (0.6, 0.2, 0.8, 0.5), 0.9, 2, None, emb_bob),  # pyright: ignore[reportPrivateUsage]
        ],
        2: [
            visionmixer._FaceSample(1.0, (0.2, 0.2, 0.4, 0.5), 0.9, 3, None, emb_alice),  # pyright: ignore[reportPrivateUsage]
            visionmixer._FaceSample(1.0, (0.5, 0.2, 0.7, 0.5), 0.9, 4, None, emb_bob),  # pyright: ignore[reportPrivateUsage]
            visionmixer._FaceSample(1.0, (0.8, 0.2, 0.9, 0.5), 0.9, 5, None, None),  # pyright: ignore[reportPrivateUsage]
        ],
    }
    pkeys = visionmixer._assign_person_keys(samples_map)  # pyright: ignore[reportPrivateUsage]
    assert pkeys[(1, 1)] == "p:10"
    assert pkeys[(2, 3)] == "p:10"  # unnamed embedding matched named Alice
    assert pkeys[(1, 2)] == pkeys[(2, 4)]  # unnamed Bob clustered across clips
    assert pkeys[(2, 5)] == "t:2:5"  # no embedding falls back to track key

    # 2. _visible_people_in_crop excludes cropped-out faces
    crop = visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=1.0)
    vis = visionmixer._visible_people_in_crop(  # pyright: ignore[reportPrivateUsage]
        crop,
        [
            ((0.1, 0.2, 0.3, 0.5), 1.0, "p:10"),  # inside crop
            ((0.7, 0.2, 0.9, 0.5), 1.0, "p:20"),  # cropped out
        ],
    )
    assert vis == {"p:10"}

    # 3. Per-person fairness across multiple clips + group shot raising min participation
    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (120.0, [i * 0.5 for i in range(49)]),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])

    with Session(engine, expire_on_commit=False) as db:
        proj = projects.create(db, "Fairness")
        srcs: list[Any] = []
        for idx in range(3):
            p = tmp_path / f"clip{idx}.mp4"
            p.write_bytes(f"clip{idx}".encode() * 64)
            s, _ = sources.add(db, str(p), probe=answer(TAPE))
            s.sha256 = (f"{idx:02x}" * 32)[:64]
            s.duration = 24.0
            projects.add_source(db, proj, s)
            srcs.append(s)
        db.commit()

        # Clip 0: Alice alone; Clip 1: Alice alone; Clip 2: Bob alone -> Alice & Bob should get ~equal screentime
        # even though Alice has 2 clips and Bob has 1!
        face_by_src = {
            srcs[0].id: [
                visionmixer._FaceSample(float(t), (0.35, 0.2, 0.55, 0.6), 0.95, 1, 100)  # pyright: ignore[reportPrivateUsage]
                for t in range(25)
            ],
            srcs[1].id: [
                visionmixer._FaceSample(float(t), (0.35, 0.2, 0.55, 0.6), 0.95, 2, 100)  # pyright: ignore[reportPrivateUsage]
                for t in range(25)
            ],
            srcs[2].id: [
                visionmixer._FaceSample(float(t), (0.35, 0.2, 0.55, 0.6), 0.95, 3, 200)  # pyright: ignore[reportPrivateUsage]
                for t in range(25)
            ],
        }
        monkeypatch.setattr(visionmixer, "_face_samples_for_source", lambda _db, src: face_by_src.get(src.id, []))

        vm_f = {
            "id": "vm_fair",
            "kind": "visionmixer",
            "at": "0",
            "length": "24",
            "seed": 1,
            "params": {"layout_mode": "single", "max_simultaneous": 1, "cut_rate": 2.0, "normalize_scores": True},
        }
        doc = {
            "shots": [
                {
                    "id": "s0",
                    "source_id": srcs[0].id,
                    "domain": "video",
                    "lane": 0,
                    "at": "0",
                    "start": "0",
                    "end": "24",
                    "speed": 0.995,
                },
                {
                    "id": "s1",
                    "source_id": srcs[1].id,
                    "domain": "video",
                    "lane": 1,
                    "at": "0",
                    "start": "0",
                    "end": "24",
                },
                {
                    "id": "s2",
                    "source_id": srcs[2].id,
                    "domain": "video",
                    "lane": 2,
                    "at": "0",
                    "start": "0",
                    "end": "24",
                },
            ],
            "filters": [vm_f],
        }
        plan = visionmixer.plan_vision_mix(db, doc, vm_f, compute_motion=False)
        alice_s = sum(seg.end - seg.start for seg in plan.segments if seg.tiles[0].shot_id in ("s0", "s1"))
        bob_s = sum(seg.end - seg.start for seg in plan.segments if seg.tiles[0].shot_id == "s2")
        # Bob (1 clip) should get close to 50% of screen time rather than 33%
        assert bob_s >= 9.0
        assert alice_s >= 9.0
        # Speed on s0 is propagated onto VisionTileOut
        s0_tiles = [t for seg in plan.segments for t in seg.tiles if t.shot_id == "s0"]
        assert s0_tiles
        assert all(abs(t.speed - 0.995) < 1e-6 for t in s0_tiles)

        # Group shot case: Clip 0 = Alice alone, Clip 1 = Alice + Bob -> Clip 1 must be shown substantially
        # so Bob achieves a healthy participation rate even though Alice appears in both clips.
        face_by_src[srcs[1].id] = [
            visionmixer._FaceSample(float(t), (0.2, 0.2, 0.4, 0.6), 0.95, 2, 100)  # pyright: ignore[reportPrivateUsage]
            for t in range(25)
        ] + [
            visionmixer._FaceSample(float(t), (0.6, 0.2, 0.8, 0.6), 0.95, 4, 200)  # pyright: ignore[reportPrivateUsage]
            for t in range(25)
        ]
        doc_grp = {
            "shots": [
                {
                    "id": "s0",
                    "source_id": srcs[0].id,
                    "domain": "video",
                    "lane": 0,
                    "at": "0",
                    "start": "0",
                    "end": "24",
                },
                {
                    "id": "s1",
                    "source_id": srcs[1].id,
                    "domain": "video",
                    "lane": 1,
                    "at": "0",
                    "start": "0",
                    "end": "24",
                },
            ],
            "filters": [vm_f],
        }
        plan_grp = visionmixer.plan_vision_mix(db, doc_grp, vm_f, compute_motion=False)
        group_s = sum(seg.end - seg.start for seg in plan_grp.segments if seg.tiles[0].shot_id == "s1")
        assert group_s >= 14.0

        # Plan-level crop-aware crediting: s0 has Alice (left) and Bob (right) far apart in a narrow split tile
        # alongside s2 (Carol). When compute_crop drops one peripheral face, only the visible person gets credited,
        # so the planner flips which face it keeps across segments to keep both Alice and Bob's participation balanced.
        face_by_src[srcs[0].id] = [
            visionmixer._FaceSample(float(t), (0.05, 0.25, 0.20, 0.55), 0.95, 1, 100)  # pyright: ignore[reportPrivateUsage]
            for t in range(25)
        ] + [
            visionmixer._FaceSample(float(t), (0.80, 0.25, 0.95, 0.55), 0.90, 2, 200)  # pyright: ignore[reportPrivateUsage]
            for t in range(25)
        ]
        face_by_src[srcs[2].id] = [
            visionmixer._FaceSample(float(t), (0.40, 0.25, 0.60, 0.55), 0.95, 3, 300)  # pyright: ignore[reportPrivateUsage]
            for t in range(25)
        ]
        vm_split = {
            "id": "vm_crop_fair",
            "kind": "visionmixer",
            "at": "0",
            "length": "24",
            "seed": 1,
            "params": {"layout_mode": "split", "max_simultaneous": 2, "cut_rate": 2.0, "normalize_scores": True},
        }
        doc_crop = {
            "shots": [
                {
                    "id": "s0",
                    "source_id": srcs[0].id,
                    "domain": "video",
                    "lane": 0,
                    "at": "0",
                    "start": "0",
                    "end": "24",
                },
                {
                    "id": "s2",
                    "source_id": srcs[2].id,
                    "domain": "video",
                    "lane": 1,
                    "at": "0",
                    "start": "0",
                    "end": "24",
                },
            ],
            "filters": [vm_split],
        }
        plan_crop = visionmixer.plan_vision_mix(db, doc_crop, vm_split, compute_motion=False)
        s0_crops = [t.crop for seg in plan_crop.segments for t in seg.tiles if t.shot_id == "s0"]
        assert s0_crops
        kept_alice = sum(
            1
            for c in s0_crops
            if "p:100"
            in visionmixer._visible_people_in_crop(  # pyright: ignore[reportPrivateUsage]
                c, [((0.05, 0.25, 0.20, 0.55), 1.0, "p:100"), ((0.80, 0.25, 0.95, 0.55), 1.0, "p:200")]
            )
        )
        kept_bob = sum(
            1
            for c in s0_crops
            if "p:200"
            in visionmixer._visible_people_in_crop(  # pyright: ignore[reportPrivateUsage]
                c, [((0.05, 0.25, 0.20, 0.55), 1.0, "p:100"), ((0.80, 0.25, 0.95, 0.55), 1.0, "p:200")]
            )
        )
        assert kept_alice >= 1
        assert kept_bob >= 1


def test_render_vision_mix_exact_frame_counts_and_speed(engine: Engine, tmp_path: Path, monkeypatch: Any) -> None:
    """`render_vision_mix` encodes exact integer frame counts (`-frames:v`), uses `eof_action=repeat`, and applies
    `setpts` when `tile.speed != 1.0` so video never drifts out of sync with audio across fractional cuts."""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"clip" * 64)
    with Session(engine, expire_on_commit=False) as db:
        src, _ = sources.add(db, str(clip), probe=answer(TAPE))
        db.commit()
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"mp4")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(media, "tool", lambda name: f"/usr/bin/{name}")

    # 10 fractional segments of 0.37s each = 3.70s total -> 92.5 frames -> round(3.70 * 25) = 92 frames total
    segs = [
        visionmixer.VisionSegmentOut(
            start=round(i * 0.37, 4),
            end=round((i + 1) * 0.37, 4),
            layout="single",
            tiles=[
                visionmixer.VisionTileOut(
                    shot_id="s1",
                    source_id=src.id,
                    lane=0,
                    src_start=round(i * 0.37 * 0.997, 4),
                    src_end=round((i + 1) * 0.37 * 0.997, 4),
                    rect=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                    crop=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                    speed=0.997,
                    area_share=1.0,
                    boost_db=0.0,
                    score=1.0,
                )
            ],
        )
        for i in range(10)
    ]
    out_mp4 = tmp_path / "synced.mp4"
    visionmixer.render_vision_mix(segs, {src.id: src}, str(out_mp4), width=320, height=180, fps=25.0, total_s=3.70)
    assert out_mp4.is_file()
    seg_cmds = [c for c in calls if "-frames:v" in c]
    assert len(seg_cmds) == 10
    total_frames = sum(int(c[c.index("-frames:v") + 1]) for c in seg_cmds)
    assert total_frames == round(3.70 * 25.0)
    assert all("eof_action=repeat" in " ".join(c) for c in seg_cmds)
    assert all("shortest=1" not in " ".join(c) for c in seg_cmds)
    assert all("setpts=(PTS-STARTPTS)/0.997000" in " ".join(c) for c in seg_cmds)
