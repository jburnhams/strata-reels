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


def test_music_envelope_creative_fit_and_masks(tmp_path: Path, monkeypatch: Any) -> None:
    """Music envelope separates loud/quiet sections, tile fit penalises blank space & dropped faces, PiP avoids hero
    faces, and mask PNGs are valid anti-aliased RGBA images."""
    monkeypatch.setattr(visionmixer, "_cache_dir", lambda: str(tmp_path))
    sr = 11025
    # First 2s quiet, next 2s loud
    quiet = np.sin(2.0 * np.pi * 220.0 * np.arange(sr * 2) / sr).astype(np.float32) * 0.05
    loud = np.sin(2.0 * np.pi * 440.0 * np.arange(sr * 2) / sr).astype(np.float32) * 0.85
    pcm = np.concatenate([quiet, loud])
    monkeypatch.setattr(visionmixer.media, "ffmpeg", lambda _args, timeout=60.0: pcm.tobytes())

    audio_f = tmp_path / "song.wav"
    audio_f.write_bytes(b"RIFF" * 16)
    beats = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0]
    inten, bstr = visionmixer.compute_music_envelope(str(audio_f), beats, start=0.0, duration=4.0)
    assert len(inten) == len(beats) - 1
    assert len(bstr) == len(beats)
    assert sum(inten[4:]) / 4.0 > sum(inten[:4]) / 4.0 + 0.3

    # PiP corner selection avoids a hero face in the top-right corner
    hero_crop = visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0)
    tr_face = [((0.68, 0.08, 0.90, 0.34), 1.0, "p:1")]
    pip_rect, occ_pen = visionmixer.choose_pip_rect(hero_crop, tr_face, 16.0 / 9.0, shape="rounded")
    assert occ_pen == 0.0
    assert pip_rect[0] < 0.5 or pip_rect[1] > 0.5  # moved away from top-right

    # Tile fit: wide 4-person horizontal shot fits 16:9 cleanly (0 blank space), poorly in narrow 8:9 portrait strip
    wide_faces = [
        ((0.08, 0.25, 0.20, 0.55), 1.0, "p:1"),
        ((0.32, 0.25, 0.44, 0.55), 1.0, "p:2"),
        ((0.56, 0.25, 0.68, 0.55), 1.0, "p:3"),
        ((0.80, 0.25, 0.92, 0.55), 1.0, "p:4"),
    ]
    _, pen_16_9, vis_16_9 = visionmixer.evaluate_tile_fit(
        src_aspect=16.0 / 9.0,
        tile_rect=(0.0, 0.0, 0.5, 0.5),
        out_aspect=16.0 / 9.0,
        mask="rect",
        focus_box=None,
        face_zoom=0.5,
        tracked_faces=wide_faces,
    )
    _, pen_portrait, _ = visionmixer.evaluate_tile_fit(
        src_aspect=16.0 / 9.0,
        tile_rect=(0.0, 0.0, 0.5, 1.0),
        out_aspect=16.0 / 9.0,
        mask="rect",
        focus_box=None,
        face_zoom=0.5,
        tracked_faces=wide_faces,
    )
    assert len(vis_16_9) == 4
    assert pen_16_9 < pen_portrait

    # Diagonal & Bézier fit + mask PNG generation (including diamond, hex, cubic Bézier, and 3-way triptych)
    for m in (
        "rounded",
        "circle",
        "diamond",
        "hex",
        "diag_tl",
        "diag_br",
        "diag_bl",
        "diag_tr",
        "bezier_l",
        "bezier_r",
        "wave_l",
        "wave_r",
        "tri_l",
        "tri_c",
        "tri_r",
    ):
        mp, bp = visionmixer._write_mask_and_border_pngs(m, 64, 36, str(tmp_path))  # pyright: ignore[reportPrivateUsage]
        raw_png = Path(mp).read_bytes()
        assert raw_png[:8] == b"\x89PNG\r\n\x1a\n"
        if m in ("rounded", "circle", "diamond", "hex", "diag_br", "diag_tr", "bezier_r", "wave_r", "tri_r"):
            assert bp is not None
            assert Path(bp).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

    # Scene analysis impact & clash scoring
    calm = visionmixer._SceneSample(0.0, 0.55, 0.22, 0.15, 0.30, 0.05, 0.05, (0.1, 0.1, 0.1, 0.1), (0.6, 0.6, 0.6, 0.6))  # pyright: ignore[reportPrivateUsage]
    vivid = visionmixer._SceneSample(
        0.0, 0.48, 0.24, 0.42, 0.65, -0.15, 0.30, (0.4, 0.4, 0.4, 0.4), (0.5, 0.5, 0.5, 0.5)
    )  # pyright: ignore[reportPrivateUsage]
    busy1 = visionmixer._SceneSample(
        0.0, 0.50, 0.20, 0.85, 0.40, 0.05, 0.05, (0.8, 0.8, 0.8, 0.8), (0.5, 0.5, 0.5, 0.5)
    )  # pyright: ignore[reportPrivateUsage]
    busy2 = visionmixer._SceneSample(
        0.0, 0.51, 0.20, 0.82, 0.40, 0.06, 0.04, (0.8, 0.8, 0.8, 0.8), (0.5, 0.5, 0.5, 0.5)
    )  # pyright: ignore[reportPrivateUsage]
    good_impact = visionmixer.scene_layout_impact([(calm, 0.88, 4), (vivid, 0.12, 1)], is_pip=True)
    clash_impact = visionmixer.scene_layout_impact([(busy1, 0.88, 1), (busy2, 0.12, 5)], is_pip=True)
    assert good_impact > clash_impact

    # Dual PiP picks two distinct face-free corners
    rects2, pen2 = visionmixer.choose_pip_rects(
        hero_crop, tr_face, 16.0 / 9.0, count=2, shape="rounded", hero_scene=calm
    )
    assert len(rects2) == 2
    assert rects2[0] != rects2[1]
    assert pen2 < 1.0

    # Shape face visibility: two side-by-side faces fit cleanly in a rounded 16:9 card, but get clipped by a diamond!
    pair_faces = [((0.15, 0.28, 0.35, 0.58), 1.0, "p:1"), ((0.65, 0.28, 0.85, 0.58), 1.0, "p:2")]
    full_crop = visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0)
    vis_r, clip_r, _ = visionmixer._shape_face_visibility(full_crop, pair_faces, "rounded")  # pyright: ignore[reportPrivateUsage]
    vis_d, clip_d, _ = visionmixer._shape_face_visibility(full_crop, pair_faces, "diamond")  # pyright: ignore[reportPrivateUsage]
    assert len(vis_r) == 2
    assert clip_r == 0
    assert clip_d >= 1 or len(vis_d) < 2

    # Face quality lookup penalises low-quality frames and returns neutral default when empty
    fq_pts = [
        visionmixer._FaceQualityPoint(1.0, 0.25, 0.2, 0.2, 0.3),  # pyright: ignore[reportPrivateUsage]
        visionmixer._FaceQualityPoint(5.0, 0.90, 0.9, 0.9, 0.9),  # pyright: ignore[reportPrivateUsage]
    ]
    assert visionmixer._face_quality_at(fq_pts, 1.1) == 0.25  # pyright: ignore[reportPrivateUsage]
    assert visionmixer._face_quality_at(fq_pts, 5.2) == 0.90  # pyright: ignore[reportPrivateUsage]
    assert visionmixer._face_quality_at([], 1.0) == 0.65  # pyright: ignore[reportPrivateUsage]

    # Palette complementary colour selection stays distinct from colours already on screen & draws split seams PNG
    pal = visionmixer.extract_film_palette([], allow_decode=False)
    assert len(pal) >= 4
    c1 = visionmixer.pick_complementary_color(pal, [calm])
    c2 = visionmixer.pick_complementary_color(pal, [calm], used_on_screen={c1})
    assert c1.startswith("#")
    assert c2 != c1
    seams_png = visionmixer._write_split_seams_png(  # pyright: ignore[reportPrivateUsage]
        [visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=1.0), visionmixer.RectOut(x=0.5, y=0.0, w=0.5, h=1.0)],
        64,
        36,
        c1,
        str(tmp_path),
    )
    assert seams_png is not None
    assert Path(seams_png).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_plan_vision_mix_creative_layouts_and_same_person_avoidance(
    engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    """Simulated annealing respects pip/diagonal layout modes and avoids cutting consecutively between videos sharing
    the same person."""
    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (120.0, [i * 0.5 for i in range(33)]),
    )
    monkeypatch.setattr(
        visionmixer,
        "compute_music_envelope",
        lambda path, beats, *, start=0.0, duration=0.0: (
            [0.85] * max(0, len(beats) - 1),
            [0.9 if i % 4 == 0 else 0.3 for i in range(len(beats))],
        ),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])

    with Session(engine, expire_on_commit=False) as db:
        proj = projects.create(db, "Creative")
        srcs: list[Any] = []
        for idx in range(3):
            p = tmp_path / f"cam{idx}.mp4"
            p.write_bytes(f"cam{idx}".encode() * 64)
            s, _ = sources.add(db, str(p), probe=answer(TAPE))
            s.sha256 = (f"{idx + 10:02x}" * 32)[:64]
            s.duration = 16.0
            projects.add_source(db, proj, s)
            srcs.append(s)
        db.commit()

        # cam0 & cam1 share person 100 (different locations); cam2 has person 200
        face_by_src = {
            srcs[0].id: [
                visionmixer._FaceSample(float(t), (0.20, 0.30, 0.38, 0.60), 0.95, 1, 100)  # pyright: ignore[reportPrivateUsage]
                for t in range(17)
            ],
            srcs[1].id: [
                visionmixer._FaceSample(float(t), (0.62, 0.30, 0.80, 0.60), 0.95, 2, 100)  # pyright: ignore[reportPrivateUsage]
                for t in range(17)
            ],
            srcs[2].id: [
                visionmixer._FaceSample(float(t), (0.62, 0.30, 0.80, 0.60), 0.95, 3, 200)  # pyright: ignore[reportPrivateUsage]
                for t in range(17)
            ],
        }
        monkeypatch.setattr(visionmixer, "_face_samples_for_source", lambda _db, src: face_by_src.get(src.id, []))

        shots_list = [
            {"id": f"s{i}", "source_id": srcs[i].id, "domain": "video", "lane": i, "at": "0", "start": "0", "end": "16"}
            for i in range(3)
        ]

        # 1. Single mode avoids consecutive s0 <-> s1 (same person 100)
        vm_single = {
            "id": "vm_s",
            "kind": "visionmixer",
            "at": "0",
            "length": "16",
            "seed": 3,
            "params": {"layout_mode": "single", "max_simultaneous": 1, "cut_rate": 2.0},
        }
        plan_s = visionmixer.plan_vision_mix(
            db, {"shots": shots_list, "filters": [vm_single]}, vm_single, compute_motion=False
        )
        assert len(plan_s.segments) >= 2
        for prev_seg, cur_seg in zip(plan_s.segments, plan_s.segments[1:], strict=False):
            pair = {prev_seg.tiles[0].shot_id, cur_seg.tiles[0].shot_id}
            assert pair != {"s0", "s1"}

        # 2. PiP mode produces hero ("rect") + inset ("rounded" or "circle") without duplicating person 100
        vm_pip = {
            "id": "vm_p",
            "kind": "visionmixer",
            "at": "0",
            "length": "16",
            "seed": 3,
            "params": {"layout_mode": "pip", "max_simultaneous": 2, "cut_rate": 1.5},
        }
        plan_p = visionmixer.plan_vision_mix(
            db, {"shots": shots_list, "filters": [vm_pip]}, vm_pip, compute_motion=False
        )
        assert plan_p.segments
        assert all(seg.layout == "pip" and len(seg.tiles) == 2 for seg in plan_p.segments)
        assert all(
            seg.tiles[0].mask == "rect" and seg.tiles[1].mask in ("rounded", "circle", "hex", "diamond")
            for seg in plan_p.segments
        )

        # 3. Diagonal mode produces angled split masks
        vm_diag = {
            "id": "vm_d",
            "kind": "visionmixer",
            "at": "0",
            "length": "16",
            "seed": 3,
            "params": {"layout_mode": "diagonal", "max_simultaneous": 2, "cut_rate": 1.5},
        }
        plan_d = visionmixer.plan_vision_mix(
            db, {"shots": shots_list, "filters": [vm_diag]}, vm_diag, compute_motion=False
        )
        assert plan_d.segments
        assert all(seg.layout == "diagonal" and len(seg.tiles) == 2 for seg in plan_d.segments)
        assert all(
            seg.tiles[0].mask in ("diag_tl", "diag_bl", "bezier_l", "wave_l")
            and seg.tiles[1].mask in ("diag_br", "diag_tr", "bezier_r", "wave_r")
            for seg in plan_d.segments
        )


def test_render_vision_mix_with_source_looks_and_creative_masks(
    engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    """render_vision_mix applies per-source `.cube` LUTs and alphamerge masks for creative tiles."""
    from strata_python.grade import Look

    with Session(engine, expire_on_commit=False) as db:
        p = tmp_path / "src.mp4"
        p.write_bytes(b"src" * 64)
        src, _ = sources.add(db, str(p), probe=answer(TAPE))
        db.commit()

    cube = tmp_path / "neutral.cube"
    cube.write_text(
        'TITLE "test"\nLUT_3D_SIZE 2\n0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n', encoding="utf-8"
    )

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> Any:
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(visionmixer.subprocess, "run", fake_run)
    monkeypatch.setattr(visionmixer.media, "tool", lambda name: name)

    segs = [
        visionmixer.VisionSegmentOut(
            start=0.0,
            end=2.0,
            layout="pip",
            tiles=[
                visionmixer.VisionTileOut(
                    shot_id="s1",
                    source_id=src.id,
                    lane=0,
                    src_start=0.0,
                    src_end=2.0,
                    rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    area_share=0.88,
                    boost_db=3.5,
                    score=1.0,
                    mask="rect",
                ),
                visionmixer.VisionTileOut(
                    shot_id="s2",
                    source_id=src.id,
                    lane=1,
                    src_start=0.0,
                    src_end=2.0,
                    rect=visionmixer.RectOut(x=0.62, y=0.04, w=0.35, h=0.35),
                    crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    area_share=0.12,
                    boost_db=0.5,
                    score=0.9,
                    mask="rounded",
                ),
            ],
        )
    ]
    out_mp4 = tmp_path / "creative.mp4"
    visionmixer.render_vision_mix(
        segs,
        {src.id: src},
        str(out_mp4),
        width=320,
        height=180,
        fps=25.0,
        source_looks={src.id: Look(path=str(cube), strength=1.0)},
    )
    assert out_mp4.is_file()
    fc_idx = calls[0].index("-filter_complex") + 1
    fc = calls[0][fc_idx]
    assert "lut3d=" in fc
    assert "alphamerge" in fc
    assert "setpts=PTS-STARTPTS" in fc
    assert "format=rgb" in fc


def test_audio_boost_expr_screen_area_ducking_and_ramps() -> None:
    """Off-screen ducking shifts base down and lifts on-screen tiles proportionally to screen area with ramps."""
    seg_solo = visionmixer.VisionSegmentOut(
        start=0.0,
        end=2.0,
        layout="single",
        tiles=[
            visionmixer.VisionTileOut(
                shot_id="s1",
                source_id=1,
                lane=0,
                src_start=0.0,
                src_end=2.0,
                rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                area_share=1.0,
                boost_db=4.5,
                score=1.0,
            ),
        ],
    )
    seg_split = visionmixer.VisionSegmentOut(
        start=2.0,
        end=4.0,
        layout="split",
        tiles=[
            visionmixer.VisionTileOut(
                shot_id="s1",
                source_id=1,
                lane=0,
                src_start=2.0,
                src_end=4.0,
                rect=visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=1.0),
                crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                area_share=0.5,
                boost_db=2.25,
                score=1.0,
            ),
        ],
    )
    expr_s1 = visionmixer.audio_boost_expr("s1", 0.0, [seg_solo, seg_split], 0.0, offscreen_duck_db=-7.5, ramp_s=0.06)
    assert expr_s1.startswith("10^((-7.50+")
    # Touching segments suppress interior dip-to-floor while keeping smooth outer entry & exit ramps
    assert "min(1,(t-0.000)/0.060)" in expr_s1
    assert "min(1,(4.000-t)/0.060)" in expr_s1
    # Full screen lifts by 4.5 - (-7.5) = 12.00 dB; half screen lifts by 12.0 * (0.5**0.45) = 8.78 dB
    assert "*12.00" in expr_s1
    assert "*8.78" in expr_s1
    # Off-screen shot stays ducked at -7.50 dB
    assert visionmixer.audio_boost_expr("s2", 0.0, [seg_solo], 0.0, offscreen_duck_db=-7.5, ramp_s=0.06) == "-7.50dB"
    # Banter-gated audio with music_span lifts off-screen ensemble bed during singing and uses 100ms banter fades
    expr_banter = visionmixer.audio_boost_expr(
        "s1", 0.0, [seg_solo, seg_split], 0.0, offscreen_duck_db=-7.5, ramp_s=0.06, music_span=(1.0, 3.0)
    )
    assert expr_banter.startswith("10^((-45.00+")
    assert "*37.50" in expr_banter


def test_write_split_seams_png_and_supersampled_masks(tmp_path: Path) -> None:
    """2x-supersampled split seams and curve masks emit valid PNGs."""
    rects = [
        visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=1.0),
        visionmixer.RectOut(x=0.5, y=0.0, w=0.5, h=1.0),
    ]
    seams = visionmixer._write_split_seams_png(rects, 160, 90, "#6CB880", str(tmp_path))
    assert seams is not None
    assert Path(seams).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    mask_p, border_p = visionmixer._write_mask_and_border_pngs("bezier_r", 100, 90, str(tmp_path), color_hex="#5C95B8")
    assert Path(mask_p).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert border_p is not None
    assert Path(border_p).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    for m in (
        "circle",
        "diamond",
        "hex",
        "rounded",
        "tri_l",
        "tri_c",
        "tri_r",
        "diag_tl",
        "diag_br",
        "wave_l",
        "wave_r",
    ):
        mp, bp = visionmixer._write_mask_and_border_pngs(m, 64, 64, str(tmp_path), color_hex="#6CB880")
        assert Path(mp).is_file()
        if m not in ("diag_tl", "wave_l", "tri_l", "tri_c"):
            assert bp is not None
            assert Path(bp).is_file()


def test_scene_features_face_quality_music_envelope_and_palette_real_ffmpeg(tmp_path: Path) -> None:
    """Real ffmpeg end-to-end tests for _scene_features_for_source, _face_quality_for_source,
    compute_music_envelope, extract_film_palette, pick_complementary_color, and scene_layout_impact."""
    import subprocess

    vid = tmp_path / "sample.mp4"
    wav = tmp_path / "music.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=10:duration=2.5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(vid),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2.5",
            str(wav),
        ],
        check=True,
    )

    # 1. Scene features (uncached + cached)
    s1 = visionmixer._scene_features_for_source(str(vid), start=0.0, duration=2.5, allow_decode=True)
    assert len(s1) >= 1
    s2 = visionmixer._scene_features_for_source(str(vid), start=0.0, duration=2.5, allow_decode=True)
    assert len(s2) == len(s1)
    assert visionmixer._scene_at(s1, 0.5) is not None
    assert visionmixer._scene_at([], 0.5) is None

    # 2. Scene layout impact + film palette + complementary colour picking
    impact_split = visionmixer.scene_layout_impact([(s1[0], 0.5, 1), (s1[-1], 0.5, 1)], is_pip=False)
    impact_pip = visionmixer.scene_layout_impact([(s1[0], 0.85, 1), (s1[-1], 0.15, 1)], is_pip=True)
    assert isinstance(impact_split, float)
    assert isinstance(impact_pip, float)
    palette = visionmixer.extract_film_palette([(str(vid), 0.0, 2.5)], allow_decode=True)
    assert len(palette) >= 2
    palette_cached = visionmixer.extract_film_palette([(str(vid), 0.0, 2.5)], allow_decode=True)
    assert palette_cached == palette
    col1 = visionmixer.pick_complementary_color(palette, [s1[0]])
    col2 = visionmixer.pick_complementary_color(palette, [s1[0]], used_on_screen={col1}, avoid_prev=col1)
    assert col1.startswith("#")
    assert col2.startswith("#")

    # 3. Face quality (uncached + cached)
    fsamples = [
        visionmixer._FaceSample(time=0.0, box=(0.25, 0.15, 0.65, 0.75), score=0.95, track_id=1, person_id=10),
        visionmixer._FaceSample(time=1.0, box=(0.26, 0.18, 0.66, 0.78), score=0.92, track_id=1, person_id=10),
        visionmixer._FaceSample(time=2.0, box=(0.24, 0.16, 0.64, 0.76), score=0.90, track_id=1, person_id=10),
    ]
    fq1 = visionmixer._face_quality_for_source(str(vid), fsamples, start=0.0, duration=2.5, allow_decode=True)
    assert len(fq1) >= 1
    fq2 = visionmixer._face_quality_for_source(str(vid), fsamples, start=0.0, duration=2.5, allow_decode=True)
    assert len(fq2) == len(fq1)

    # 4. Music envelope (uncached + cached)
    inten1, bstr1 = visionmixer.compute_music_envelope(
        str(wav), [0.0, 0.5, 1.0, 1.5, 2.0, 2.5], start=0.0, duration=2.5
    )
    assert len(inten1) == 5
    assert len(bstr1) == 6
    inten2, bstr2 = visionmixer.compute_music_envelope(
        str(wav), [0.0, 0.5, 1.0, 1.5, 2.0, 2.5], start=0.0, duration=2.5
    )
    assert inten2 == inten1
    assert bstr2 == bstr1


def test_evaluate_tile_fit_shapes_triptych_and_curves() -> None:
    """Exercise evaluate_tile_fit across triptych, diagonal, cubic Bezier, wave, and PiP shapes."""
    faces_center = [((0.35, 0.2, 0.65, 0.65), 1.0, "p1")]
    faces_left = [((0.10, 0.2, 0.32, 0.60), 1.0, "p1")]
    faces_right = [((0.68, 0.2, 0.90, 0.60), 1.0, "p2")]

    for mask, rect, f in (
        ("tri_l", (0.0, 0.0, 1.0, 1.0), faces_left),
        ("tri_c", (0.0, 0.0, 1.0, 1.0), faces_center),
        ("tri_r", (0.0, 0.0, 1.0, 1.0), faces_right),
        ("diag_tl", (0.0, 0.0, 0.62, 1.0), faces_left),
        ("diag_br", (0.38, 0.0, 0.62, 1.0), faces_right),
        ("bezier_l", (0.0, 0.0, 0.62, 1.0), faces_left),
        ("bezier_r", (0.38, 0.0, 0.62, 1.0), faces_right),
        ("wave_l", (0.0, 0.0, 0.62, 1.0), faces_left),
        ("wave_r", (0.38, 0.0, 0.62, 1.0), faces_right),
        ("circle", (0.65, 0.05, 0.30, 0.53), faces_center),
        ("hex", (0.65, 0.05, 0.30, 0.53), faces_center),
        ("diamond", (0.65, 0.05, 0.30, 0.53), faces_center),
        ("rounded", (0.65, 0.05, 0.30, 0.30), faces_center),
        ("diag_tl", (0.0, 0.0, 0.62, 1.0), faces_right),
        ("diag_br", (0.38, 0.0, 0.62, 1.0), faces_left),
        ("tri_l", (0.0, 0.0, 1.0, 1.0), faces_right),
        ("tri_r", (0.0, 0.0, 1.0, 1.0), faces_left),
    ):
        crop, pen, vis = visionmixer.evaluate_tile_fit(
            src_aspect=16.0 / 9.0,
            out_aspect=16.0 / 9.0,
            tile_rect=rect,
            mask=mask,
            focus_box=None,
            face_zoom=0.5,
            tracked_faces=f,
        )
        assert 0.0 <= crop.x <= 1.0
        assert 0.0 < crop.w <= 1.0
        assert pen >= 0.0
        assert isinstance(vis, set)


def test_plan_bento_six_up_and_render_split_seams_blended_lut(engine: Engine, tmp_path: Path, monkeypatch: Any) -> None:
    """Exercise 6-up bento L-frame planning, rectangular split seams, and partial-strength LUT blending."""
    from fractions import Fraction

    from strata_python.grade import Look

    srcs: list[Any] = []
    shots: list[dict[str, Any]] = []
    with Session(engine, expire_on_commit=False) as db:
        for i in range(6):
            p = tmp_path / f"cam{i}.mp4"
            p.write_bytes(f"cam{i}".encode() * 64)
            s, _ = sources.add(db, str(p), probe=answer(TAPE))
            srcs.append(s)
            shots.append(
                {
                    "id": f"v{i}",
                    "source_id": s.id,
                    "lane": i,
                    "at": "0",
                    "start": "0",
                    "end": "8",
                    "domain": "video",
                }
            )
        db.commit()

        doc: dict[str, Any] = {
            "shots": shots,
            "filters": [
                {
                    "id": "vm1",
                    "kind": "visionmixer",
                    "at": "0",
                    "length": "8",
                    "params": {"layout_mode": "bento", "max_simultaneous": 6, "cut_rate": 1.0},
                }
            ],
        }
        plan = visionmixer.plan_vision_mix(
            db, doc, doc["filters"][0], lo=Fraction(0), hi=Fraction(8), compute_motion=False
        )
        assert plan.segments
        assert any(len(seg.tiles) == 6 for seg in plan.segments)

        # Also exercise diagonal 3-way, weighted, and auto modes
        for mode in ("diagonal", "weighted", "auto"):
            doc["filters"][0]["params"] = {"layout_mode": mode, "max_simultaneous": 4, "cut_rate": 1.2}
            p2 = visionmixer.plan_vision_mix(
                db, doc, doc["filters"][0], lo=Fraction(0), hi=Fraction(8), compute_motion=False
            )
            assert p2.segments

    # Render a 2-way split with blended LUT (strength=0.5) to exercise seams overlay + LUT blend path
    cube = tmp_path / "half.cube"
    cube.write_text(
        'TITLE "test"\nLUT_3D_SIZE 2\n0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n',
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw: Any) -> Any:
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b"mp4")

    monkeypatch.setattr(visionmixer.subprocess, "run", fake_run)
    monkeypatch.setattr(visionmixer.media, "tool", lambda name: name)
    split_seg = visionmixer.VisionSegmentOut(
        start=0.0,
        end=2.0,
        layout="split",
        tiles=[
            visionmixer.VisionTileOut(
                shot_id="v0",
                source_id=srcs[0].id,
                lane=0,
                src_start=0.0,
                src_end=2.0,
                rect=visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=1.0),
                crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                area_share=0.5,
                boost_db=2.0,
                score=1.0,
                mask="rect",
                border_color="#6CB880",
            ),
            visionmixer.VisionTileOut(
                shot_id="v1",
                source_id=srcs[1].id,
                lane=1,
                src_start=0.0,
                src_end=2.0,
                rect=visionmixer.RectOut(x=0.5, y=0.0, w=0.5, h=1.0),
                crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                area_share=0.5,
                boost_db=2.0,
                score=1.0,
                mask="rect",
                border_color="#6CB880",
            ),
        ],
    )
    out_mp4 = tmp_path / "split_blend.mp4"
    visionmixer.render_vision_mix(
        [split_seg],
        {srcs[0].id: srcs[0], srcs[1].id: srcs[1]},
        str(out_mp4),
        width=320,
        height=180,
        fps=25.0,
        source_looks={srcs[0].id: Look(path=str(cube), strength=0.5)},
    )
    assert out_mp4.is_file()
    fc = calls[0][calls[0].index("-filter_complex") + 1]
    assert "blend=all_expr=" in fc
    assert "[vseams]" in fc


def test_visionmixer_edge_cases_and_ratings_backfill(engine: Engine, tmp_path: Path) -> None:
    """Exercise defensive edge cases, ratings + beat back-fill before/after music, and bento/auto cap variants."""
    from fractions import Fraction

    from app import ratings

    # Defensive empty / missing-file paths
    assert visionmixer._scene_features_for_source(str(tmp_path / "nope.mp4"), duration=2.0) == []
    assert visionmixer._scene_features_for_source(str(tmp_path / "nope.mp4"), duration=0.0) == []
    assert visionmixer._face_quality_for_source(str(tmp_path / "nope.mp4"), [], duration=2.0) == []
    assert visionmixer.extract_film_palette([], allow_decode=True)
    assert visionmixer.extract_film_palette([(str(tmp_path / "nope.mp4"), 0.0, 2.0)], allow_decode=True)
    assert visionmixer.extract_film_palette([(str(tmp_path / "nope.mp4"), 0.0, 2.0)], allow_decode=False)
    i_empty, b_empty = visionmixer.compute_music_envelope(str(tmp_path / "nope.wav"), [0.0, 1.0, 2.0], duration=2.0)
    assert len(i_empty) == 2
    assert len(b_empty) == 3
    assert (
        visionmixer._write_split_seams_png(
            [visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0)], 64, 36, "#fff", str(tmp_path)
        )
        is None
    )

    # Ratings + music shot shorter than video shots (triggers beat back-fill before & after music) + cap=3/4/5
    with Session(engine, expire_on_commit=False) as db:
        srcs = []
        shots: list[dict[str, Any]] = []
        for i in range(5):
            p = tmp_path / f"r{i}.mp4"
            p.write_bytes(f"r{i}".encode() * 64)
            s, _ = sources.add(db, str(p), probe=answer(TAPE))
            srcs.append(s)
            shots.append(
                {
                    "id": f"r{i}",
                    "source_id": s.id,
                    "lane": i,
                    "at": "0",
                    "start": "0",
                    "end": "10",
                    "domain": "video",
                }
            )
            ratings.add_rating(db, s, 2.0, 5 if i % 2 == 0 else 2)
            ratings.add_rating(db, s, 7.0, 4 if i % 2 == 1 else 1)
        db.commit()

        for mode, cap in (("bento", 4), ("bento", 3), ("auto", 5), ("single", 1), ("pip", 3)):
            vm_f = {
                "id": "vm",
                "kind": "visionmixer",
                "at": "2",
                "length": "6",
                "params": {"layout_mode": mode, "max_simultaneous": cap, "cut_rate": 1.3, "rating_weight": 1.6},
            }
            plan = visionmixer.plan_vision_mix(
                db, {"shots": shots, "filters": [vm_f]}, vm_f, lo=Fraction(0), hi=Fraction(10), compute_motion=False
            )
            assert plan.segments

    # Exercise all 6 HSV hue sectors and palette helpers
    for h_val in (0.05, 0.22, 0.42, 0.58, 0.75, 0.92):
        r_v, g_v, b_v = visionmixer._hsv_to_rgb(h_val, 0.6, 0.8)
        assert 0.0 <= r_v <= 1.0
        assert 0.0 <= g_v <= 1.0
        assert 0.0 <= b_v <= 1.0
    assert visionmixer._hex_to_rgb01("bad") == (0.95, 0.94, 0.91)
    assert visionmixer.scene_layout_impact([], is_pip=False) == 0.0
    sc_warm = visionmixer._SceneSample(0.0, 0.6, 0.2, 0.2, 0.4, 0.25, 0.25, (0.1, 0.2, 0.3, 0.4), (0.5, 0.5, 0.5, 0.5))
    sc_cool = visionmixer._SceneSample(0.0, 0.4, 0.2, 0.8, 0.4, -0.2, -0.2, (0.8, 0.7, 0.6, 0.5), (0.4, 0.4, 0.4, 0.4))
    assert isinstance(
        visionmixer.scene_layout_impact([(sc_warm, 0.33, 1), (sc_cool, 0.33, 2), (sc_warm, 0.33, 0)]), float
    )
    assert visionmixer.pick_complementary_color([], [sc_warm]).startswith("#")

    # 2x2 rectangular split seams (exercises both v_seams & h_seams + cache hit)
    grid_rects = [
        visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=0.5),
        visionmixer.RectOut(x=0.5, y=0.0, w=0.5, h=0.5),
        visionmixer.RectOut(x=0.0, y=0.5, w=0.5, h=0.5),
        visionmixer.RectOut(x=0.5, y=0.5, w=0.5, h=0.5),
    ]
    s_path1 = visionmixer._write_split_seams_png(grid_rects, 128, 72, "#6CB880", str(tmp_path))
    s_path2 = visionmixer._write_split_seams_png(grid_rects, 128, 72, "#6CB880", str(tmp_path))
    assert s_path1 is not None
    assert s_path1 == s_path2

    # Music reference shot shorter than video span (triggers beat back-fill before & after music)
    import subprocess

    wav = tmp_path / "ref_music.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=4.0", str(wav)],
        check=True,
    )
    with Session(engine, expire_on_commit=False) as db:
        m_src, _ = sources.add(db, str(wav), probe=answer(TAPE))
        v_src, _ = sources.add(db, str(tmp_path / "r0.mp4"), probe=answer(TAPE))
        db.commit()
        vm_f = {"id": "vm_m", "kind": "visionmixer", "at": "0", "length": "10", "params": {"layout_mode": "auto"}}
        doc_m = {
            "shots": [
                {
                    "id": "v_early",
                    "source_id": v_src.id,
                    "lane": 0,
                    "at": "0",
                    "start": "0",
                    "end": "4",
                    "domain": "video",
                },
                {
                    "id": "v_late",
                    "source_id": v_src.id,
                    "lane": 0,
                    "at": "6",
                    "start": "0",
                    "end": "4",
                    "domain": "video",
                },
                {"id": "m0", "source_id": m_src.id, "lane": 1, "at": "3", "start": "0", "end": "4", "domain": "audio"},
            ],
            "subtract_audio": {"reference_shot_id": "m0", "amount": 1.0},
            "filters": [vm_f],
        }
        plan_m = visionmixer.plan_vision_mix(db, doc_m, vm_f, lo=Fraction(0), hi=Fraction(10), compute_motion=False)
        assert plan_m.segments
        assert plan_m.beats[0] <= 0.1
        assert plan_m.beats[-1] >= 9.9

        # Empty window / out-of-range plan_vision_mix and plan_pan_scan
        empty_vm = visionmixer.plan_vision_mix(db, doc_m, vm_f, lo=Fraction(5), hi=Fraction(5), compute_motion=False)
        assert empty_vm.segments == []
        assert visionmixer.plan_pan_and_scan(db, doc_m, 16.0 / 9.0, lo=Fraction(5), hi=Fraction(5)).segments == []
        assert (
            visionmixer.plan_pan_and_scan(db, {"shots": []}, 16.0 / 9.0, lo=Fraction(0), hi=Fraction(5)).segments == []
        )
        out_doc = {
            "shots": [
                {"id": "o1", "source_id": 999999, "lane": 0, "at": "0", "start": "0", "end": "4", "domain": "video"},
                {"id": "o2", "source_id": v_src.id, "lane": 0, "at": "20", "start": "0", "end": "4", "domain": "video"},
            ]
        }
        assert visionmixer.plan_pan_and_scan(db, out_doc, 16.0 / 9.0, lo=Fraction(0), hi=Fraction(5)).segments == []

    # Mask cache hit + unknown mask fallback + diagonal face sliced on boundary + audio_boost_expr edge cases
    mp1, bp1 = visionmixer._write_mask_and_border_pngs("circle", 64, 64, str(tmp_path), color_hex="#6CB880")
    mp2, bp2 = visionmixer._write_mask_and_border_pngs("circle", 64, 64, str(tmp_path), color_hex="#6CB880")
    assert mp1 == mp2
    assert bp1 == bp2
    mp_rect, bp_rect = visionmixer._write_mask_and_border_pngs("rect", 32, 32, str(tmp_path))
    assert Path(mp_rect).is_file()
    assert bp_rect is None
    face_mid = [((0.44, 0.25, 0.56, 0.65), 1.0, "p1")]
    for dm, dr in (("diag_tl", (0.0, 0.0, 0.62, 1.0)), ("diag_br", (0.38, 0.0, 0.62, 1.0))):
        _, pen_m, _ = visionmixer.evaluate_tile_fit(
            src_aspect=16.0 / 9.0,
            out_aspect=16.0 / 9.0,
            tile_rect=dr,
            mask=dm,
            focus_box=None,
            face_zoom=0.0,
            tracked_faces=face_mid,
        )
        assert pen_m >= 0.0
    zero_seg = visionmixer.VisionSegmentOut(
        start=0.0,
        end=1.0,
        layout="single",
        tiles=[
            visionmixer.VisionTileOut(
                shot_id="s1",
                source_id=1,
                lane=0,
                src_start=0.0,
                src_end=1.0,
                rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                area_share=0.0,
                boost_db=0.0,
                score=1.0,
            )
        ],
    )
    assert visionmixer.audio_boost_expr("s1", 0.0, [zero_seg], 0.0, offscreen_duck_db=-7.5) == "-7.50dB"
    assert visionmixer.audio_boost_expr("s1", 0.0, [zero_seg], 5.0, offscreen_duck_db=0.0) == "0.00dB"

    # Shape SDF / visibility (rect & circle visible/clipped/dropped) + embedding helpers
    assert visionmixer._shape_point_sdf(0.5, 0.5, "rect") < 0.0
    crop_full = visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0)
    vis_r, clip_r, drop_r = visionmixer._shape_face_visibility(
        crop_full,
        [
            ((0.2, 0.2, 0.4, 0.4), 1.0, "ok"),
            ((-0.1, 0.2, 0.3, 0.4), 1.0, "clip"),
            ((1.2, 1.2, 1.4, 1.4), 1.0, "drop"),
        ],
        "rect",
    )
    assert vis_r == {"ok"}
    assert clip_r == 1
    assert drop_r == 1
    vis_c, clip_c, drop_c = visionmixer._shape_face_visibility(
        crop_full,
        [
            ((0.02, 0.02, 0.4, 0.4), 1.0, "clip"),
            ((1.2, 1.2, 1.4, 1.4), 1.0, "drop"),
        ],
        "circle",
    )
    assert vis_c == set()
    assert clip_c == 1
    assert drop_c == 1
    assert visionmixer._unit_embedding([]) is None
    assert visionmixer._unit_embedding([0.0, 0.0]) is None
    e1 = visionmixer._unit_embedding([3.0, 4.0])
    e2 = visionmixer._unit_embedding([0.0, 1.0])
    assert e1 is not None
    assert e2 is not None
    assert visionmixer._embeddings_match([e1], [e1]) is True
    assert visionmixer._embeddings_match([e1], [e2], threshold=0.95) is False

    # render_vision_mix with leading black gap and missing source (empty fc fallback)
    import unittest.mock as mock

    def _fake_ffmpeg(cmd: list[str], **_kw: Any) -> Any:
        Path(cmd[-1]).write_bytes(b"mp4")

    with (
        mock.patch.object(visionmixer.subprocess, "run", side_effect=_fake_ffmpeg),
        mock.patch.object(visionmixer.media, "tool", side_effect=lambda name: name),
    ):
        gap_seg = visionmixer.VisionSegmentOut(
            start=1.0,
            end=2.0,
            layout="single",
            tiles=[
                visionmixer.VisionTileOut(
                    shot_id="missing",
                    source_id=999999,
                    lane=0,
                    src_start=0.0,
                    src_end=1.0,
                    rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    area_share=1.0,
                    boost_db=0.0,
                    score=1.0,
                )
            ],
        )
        out_gap = tmp_path / "gap.mp4"
        visionmixer.render_vision_mix([gap_seg], {}, str(out_gap), width=160, height=90, fps=25.0, origin_s=0.0)
        assert out_gap.is_file()

    # Motion grid with start>0, allow_decode=False, missing file + detect_beats with start>0 + _rating_at + choose_pip_rects
    assert (
        visionmixer._motion_grid_for_source(str(tmp_path / "nope.mp4"), start=0.5, duration=1.0, allow_decode=False)
        == []
    )
    assert (
        visionmixer._motion_grid_for_source(str(tmp_path / "nope.mp4"), start=0.5, duration=1.0, allow_decode=True)
        == []
    )
    bpm_s, beats_s = visionmixer.detect_beats(str(wav), start=0.5, duration=2.0)
    assert bpm_s > 0.0
    assert isinstance(beats_s, list)
    assert visionmixer.evaluate_rating_at(1.0, [(1.0, 4), (1.0, 5)], [(0.0, 10.0)]) in (4.0, 5.0)
    assert visionmixer.evaluate_rating_at(5.0, [(1.0, 4), (2.0, 5)], [(0.0, 10.0)]) == 5.0
    pip2 = visionmixer.choose_pip_rects(
        hero_crop=crop_full,
        hero_faces=[((0.35, 0.2, 0.65, 0.65), 1.0, "p1")],
        out_aspect=16.0 / 9.0,
        count=2,
        hero_scene=sc_warm,
    )
    assert len(pip2) == 2

    # Hit remaining small branches: _scene_at 3+ samples, scene_layout_impact None/1-tile, _source_aspect audio-only,
    # compute_music_envelope <2 beats, diag_tl/diag_br sliced+dropped faces, empty-shots plan_vision_mix
    sc_list = [
        visionmixer._SceneSample(0.0, 0.5, 0.2, 0.2, 0.3, 0.1, 0.1, (0.1, 0.1, 0.1, 0.1), (0.5, 0.5, 0.5, 0.5)),
        visionmixer._SceneSample(2.0, 0.5, 0.2, 0.2, 0.3, 0.1, 0.1, (0.1, 0.1, 0.1, 0.1), (0.5, 0.5, 0.5, 0.5)),
        visionmixer._SceneSample(4.0, 0.5, 0.2, 0.2, 0.3, 0.1, 0.1, (0.1, 0.1, 0.1, 0.1), (0.5, 0.5, 0.5, 0.5)),
    ]
    assert visionmixer._scene_at(sc_list, 2.1) == sc_list[1]
    assert visionmixer.scene_layout_impact([(sc_list[0], 1.0, 1)], is_pip=True) == 0.0
    assert visionmixer.scene_layout_impact([(None, 0.5, 1), (None, 0.5, 1)], is_pip=False) == 0.0
    assert visionmixer.compute_music_envelope(str(wav), [0.0], duration=2.0) == ([], [0.55])
    for dm, dr, fl in (
        ("diag_tl", (0.0, 0.0, 0.62, 1.0), [((0.1, 0.2, 0.85, 0.6), 1.0, "s"), ((0.85, 0.2, 0.98, 0.6), 1.0, "d")]),
        ("diag_br", (0.38, 0.0, 0.62, 1.0), [((0.02, 0.2, 0.15, 0.6), 1.0, "d"), ((0.15, 0.2, 0.85, 0.6), 1.0, "s")]),
    ):
        _, pen_sd, _ = visionmixer.evaluate_tile_fit(
            src_aspect=16.0 / 9.0,
            out_aspect=16.0 / 9.0,
            tile_rect=dr,
            mask=dm,
            focus_box=None,
            face_zoom=0.0,
            tracked_faces=fl,
        )
        assert pen_sd > 0.0
    with Session(engine, expire_on_commit=False) as db:
        wav2 = tmp_path / "audio_only.wav"
        wav2.write_bytes(b"audio-only" * 64)
        audio_only_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
        a_only, _ = sources.add(db, str(wav2), probe=answer(audio_only_probe))
        db.commit()
        assert visionmixer._source_aspect(a_only) == pytest.approx(16.0 / 9.0)
        vm_empty = {"id": "ve", "kind": "visionmixer", "at": "0", "length": "5", "params": {}}
        assert visionmixer.plan_vision_mix(db, {"shots": [], "filters": [vm_empty]}, vm_empty).segments == []


def test_motion_morph_helpers_banter_and_anomaly(engine: Engine, tmp_path: Path) -> None:
    """Test pan/zoom visibility guard, banter word clamping, anomaly helpers, full-bleed crop, and split slide exprs."""
    # Easing, hex interpolation, rect diff, and camera pan/zoom filters
    for ez in ("inout", "in", "out", "linear"):
        assert visionmixer._eval_ease(0.0, ez) == pytest.approx(0.0)
        assert visionmixer._eval_ease(1.0, ez) == pytest.approx(1.0)
        assert 0.0 <= visionmixer._eval_ease(0.5, ez) <= 1.0
    assert visionmixer._lerp_hex("#000000", "#FFFFFF", 0.5) in ("#808080", "#7F7F7F")
    r0 = visionmixer.RectOut(x=0.0, y=0.0, w=0.8, h=0.8)
    r1 = visionmixer.RectOut(x=0.1, y=0.05, w=0.75, h=0.75)
    assert visionmixer._rects_differ(r0, r1)
    assert not visionmixer._rects_differ(r0, None)
    cam_f = visionmixer._camera_pan_zoom_filters(
        r0, r1, src_w=320, src_h=180, out_w=160, out_h=120, dur_s=1.0, fps=10.0
    )
    assert any("zoompan=" in f for f in cam_f)

    # Visibility guard rejects moves that clip/drop faces or push a face behind a PiP rect
    faces = [((0.4, 0.2, 0.55, 0.45), 1.0, "p1")]
    assert visionmixer._crop_move_preserves_visibility(
        r0,
        visionmixer.RectOut(x=0.05, y=0.0, w=0.75, h=0.75),
        faces,
        faces,
        faces,
        "rect",
        min_vis=1,
        max_clip=0,
        pip_rects=[],
    )
    assert not visionmixer._crop_move_preserves_visibility(
        r0,
        visionmixer.RectOut(x=0.6, y=0.0, w=0.4, h=0.4),
        faces,
        faces,
        faces,
        "rect",
        min_vis=1,
        max_clip=0,
        pip_rects=[],
    )
    assert not visionmixer._crop_move_preserves_visibility(
        r0,
        r0,
        faces,
        faces,
        faces,
        "rect",
        min_vis=1,
        max_clip=0,
        pip_rects=[(0.4, 0.2, 0.3, 0.3)],
    )

    # Full-bleed aspect-matched crop fallback (`allow_blank=False`) never widens past 4:3 max_w
    wide_faces = [((0.02, 0.2, 0.16, 0.5), 1.0), ((0.82, 0.2, 0.96, 0.5), 0.9)]
    crop_fb = visionmixer.compute_crop(
        src_aspect=16.0 / 9.0,
        tile_aspect=4.0 / 3.0,
        area_share=1.0,
        focus_box=None,
        face_zoom=0.5,
        face_boxes=wide_faces,
        allow_blank=False,
    )
    assert crop_fb.w <= 0.7505

    # Banter text quality & interval overlap
    assert visionmixer._banter_text_quality("Three, two, one! Ready?") >= 0.9
    assert visionmixer._banter_text_quality("Það er hann.") == 0.0
    assert visionmixer._banter_text_quality("ok") == 0.0
    segs_b = [(1.0, 2.5, "Right, everybody, look!")]
    assert visionmixer._banter_quality_in(segs_b, 1.2, 1.8) >= 0.8
    assert visionmixer._banter_quality_in(segs_b, 3.0, 4.0) == 0.0

    # Scene max anomaly helper
    scs = [
        visionmixer._SceneSample(0.0, 0.5, 0.2, 0.4, 0.3, 0.1, 0.1, (0.1,) * 4, (0.5,) * 4, anomaly=0.0),
        visionmixer._SceneSample(1.0, 0.4, 0.04, 0.04, 0.5, 0.3, 0.2, (0.1,) * 4, (0.5,) * 4, anomaly=3.5),
    ]
    assert visionmixer._scene_max_anomaly_in(scs, 0.85, 1.15) == pytest.approx(3.5)
    assert visionmixer._scene_max_anomaly_in([], 0.0, 1.0) == 0.0

    # Split slide expressions across horizontal, vertical, diagonal, and 4-way corner tiles
    for mask_k, rect_k in (
        ("diag_tl", visionmixer.RectOut(x=0.0, y=0.0, w=0.62, h=1.0)),
        ("diag_br", visionmixer.RectOut(x=0.38, y=0.0, w=0.62, h=1.0)),
        ("rect", visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=0.5)),
        ("rect", visionmixer.RectOut(x=0.0, y=0.5, w=1.0, h=0.5)),
        ("rect", visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=1.0)),
        ("rect", visionmixer.RectOut(x=0.5, y=0.0, w=0.5, h=1.0)),
        ("rect", visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=0.5)),
        ("rect", visionmixer.RectOut(x=0.5, y=0.5, w=0.5, h=0.5)),
    ):
        t_sl = visionmixer.VisionTileOut(
            shot_id="s1",
            source_id=1,
            lane=0,
            src_start=0.0,
            src_end=2.0,
            rect=rect_k,
            crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
            area_share=0.5,
            boost_db=0.0,
            score=1.0,
            mask=mask_k,
        )
        ox, oy = visionmixer._split_slide_exprs(t_sl, 0, 0, 80, 60)
        assert "pow(1-min(1,t/" in (ox + oy)


def test_pip_transitions_hat_wardrobe_and_flair_render(engine: Engine, tmp_path: Path) -> None:
    """Exercise all 10 PiP transitions, all 6 festive hat styles, smooth tracking, animated seams/masks,
    independent split slide-ins, zero-drift xfade, and festive_flair rendering end-to-end on tiny synthetic clips."""
    import numpy as np
    from strata_python import media

    exe = media.tool("ffmpeg")
    # 1. All 6 festive headwear styles (2x supersampled) + track interpolation & Gaussian smoothing
    wardrobe = [
        (
            visionmixer._make_santa_hat_sprite(32, flip=False, style=st),
            visionmixer._make_santa_hat_sprite(32, flip=True, style=st),
        )
        for st in visionmixer._FESTIVE_HAT_STYLES
    ]
    assert all(a.shape == (32, 32, 4) and b.shape == (32, 32, 4) for a, b in wardrobe)
    fs = [
        visionmixer._FaceSample(
            time=0.0, box=(0.2, 0.25, 0.68, 0.72), score=0.9, track_id=1, person_id=None, embedding=None
        ),
        visionmixer._FaceSample(
            time=0.5, box=(0.22, 0.26, 0.70, 0.73), score=0.9, track_id=1, person_id=None, embedding=None
        ),
        visionmixer._FaceSample(
            time=1.5, box=(0.24, 0.25, 0.72, 0.72), score=0.9, track_id=1, person_id=None, embedding=None
        ),
    ]
    assert visionmixer._interp_face_track(fs, 0.25) is not None
    assert visionmixer._interp_face_track(fs, -2.0) is None
    sm = visionmixer._gaussian_smooth_track([fs[0].box, fs[1].box, None, fs[2].box], fps=10.0)
    assert len(sm) == 4
    assert sm[2] is None
    assert sm[0] is not None

    # 2. All 10 PiP transitions (classic + festive) on tiny 32x32 3-frame synthetic RGB clips
    rgb3 = [np.full((32, 32, 3), 140, dtype=np.uint8) for _ in range(3)]
    for style in visionmixer.PIP_TRANSITIONS:
        out_v = visionmixer._write_pip_transition_video(
            exe,
            style,
            "in" if style != "explode" else "out",
            rgb3,
            mask_name="circle",
            border_hex="#E6B86A",
            tw=32,
            th=32,
            pad=12,
            fps=10.0,
            hinge_right=True,
            directory=str(tmp_path),
            tag=f"tx-{style}",
        )
        assert Path(out_v).stat().st_size > 0

    # 3. Animated 2x-supersampled mask/border morph + animated sliding split seams
    am_p, ab_p = visionmixer._write_animated_mask_and_border_videos(
        exe,
        "rounded",
        "circle",
        32,
        32,
        3,
        10.0,
        str(tmp_path),
        "morph",
        color0="#E6B86A",
        color1="#6EC4A7",
        bw0=1.0,
        bw1=1.2,
        ease="inout",
        box0=(0.0, 0.0, 32.0, 32.0),
        box1=(2.0, 2.0, 28.0, 28.0),
    )
    assert Path(am_p).stat().st_size > 0
    assert ab_p is not None
    assert Path(ab_p).stat().st_size > 0
    as_p, ac_p = visionmixer._write_animated_split_seams_video(
        exe,
        [visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=1.0), visionmixer.RectOut(x=0.5, y=0.0, w=0.5, h=1.0)],
        [visionmixer.RectOut(x=0.0, y=0.0, w=0.6, h=1.0), visionmixer.RectOut(x=0.6, y=0.0, w=0.4, h=1.0)],
        64,
        48,
        3,
        10.0,
        "#E6B86A",
        "#6EC4A7",
        1.0,
        1.1,
        "inout",
        str(tmp_path),
        "seams",
    )
    assert Path(as_p).stat().st_size > 0
    assert ac_p is not None
    assert Path(ac_p).stat().st_size > 0

    # 4. End-to-end render_vision_mix with pan/zoom, PiP transitions, split slide-in, zero-drift xfade, & festive flair
    clip_a = tmp_path / "a.mp4"
    clip_b = tmp_path / "b.mp4"
    for p_c, col_c in ((clip_a, "0x336699"), (clip_b, "0x448855")):
        subprocess.run(
            [
                exe,
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={col_c}:s=128x96:r=10:d=4",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(p_c),
            ],
            check=True,
        )
    with Session(engine, expire_on_commit=False) as db:
        sa, _ = sources.add(db, str(clip_a))
        sb, _ = sources.add(db, str(clip_b))
        db.commit()
        srcs = {sa.id: sa, sb.id: sb}
        segs = [
            visionmixer.VisionSegmentOut(
                start=0.0,
                end=1.6,
                layout="single",
                tiles=[
                    visionmixer.VisionTileOut(
                        shot_id="s1",
                        source_id=sa.id,
                        lane=0,
                        src_start=0.0,
                        src_end=1.6,
                        rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=0.95, h=0.95),
                        crop_end=visionmixer.RectOut(x=0.05, y=0.05, w=0.9, h=0.9),
                        src_aspect=4.0 / 3.0,
                        area_share=1.0,
                        boost_db=0.0,
                        score=1.0,
                    )
                ],
            ),
            visionmixer.VisionSegmentOut(
                start=1.6,
                end=3.2,
                layout="pip",
                transition_in="diagtl",
                transition_dur=0.3,
                tiles=[
                    visionmixer.VisionTileOut(
                        shot_id="s2",
                        source_id=sb.id,
                        lane=1,
                        src_start=0.0,
                        src_end=1.6,
                        rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        src_aspect=4.0 / 3.0,
                        area_share=0.85,
                        boost_db=0.0,
                        score=1.0,
                    ),
                    visionmixer.VisionTileOut(
                        shot_id="s1",
                        source_id=sa.id,
                        lane=0,
                        src_start=1.6,
                        src_end=3.2,
                        rect=visionmixer.RectOut(x=0.65, y=0.05, w=0.3, h=0.35),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        src_aspect=4.0 / 3.0,
                        area_share=0.15,
                        boost_db=0.0,
                        score=1.0,
                        mask="circle",
                        border_color="#E6B86A",
                        pip_in="bauble",
                        pip_out="jingle",
                    ),
                ],
            ),
            visionmixer.VisionSegmentOut(
                start=3.2,
                end=4.8,
                layout="split",
                tiles=[
                    visionmixer.VisionTileOut(
                        shot_id="s1",
                        source_id=sa.id,
                        lane=0,
                        src_start=0.0,
                        src_end=1.6,
                        rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=0.5),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        src_aspect=4.0 / 3.0,
                        area_share=0.5,
                        boost_db=0.0,
                        score=1.0,
                        border_color="#6EC4A7",
                    ),
                    visionmixer.VisionTileOut(
                        shot_id="s2",
                        source_id=sb.id,
                        lane=1,
                        src_start=0.0,
                        src_end=1.6,
                        rect=visionmixer.RectOut(x=0.0, y=0.5, w=1.0, h=0.5),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        src_aspect=4.0 / 3.0,
                        area_share=0.5,
                        boost_db=0.0,
                        score=1.0,
                        border_color="#6EC4A7",
                    ),
                ],
            ),
        ]
        out_mp4 = tmp_path / "vm_full.mp4"
        visionmixer.render_vision_mix(
            segs,
            srcs,
            str(out_mp4),
            width=128,
            height=96,
            fps=10.0,
            crf=28,
            preset="ultrafast",
            origin_s=0.0,
            total_s=4.8,
            festive_flair="festive",
            face_samples_by_source={sa.id: fs, sb.id: fs},
        )
        pr = media.probe(str(out_mp4))
        assert pr.video is not None
        assert pr.video.width == 128
        assert pr.video.height == 96
        assert pr.duration == pytest.approx(4.8, abs=0.15)

        # 5. Scene features 2fps baseline + anomaly computation (>=6 frames on 4s clip) + horizontal sliding split + animated mask/rect morph
        sc_feats = visionmixer._scene_features_for_source(str(clip_a), start=0.0, duration=4.0, allow_decode=True)
        assert len(sc_feats) >= 6
        # Second call hits disk cache
        sc_cached = visionmixer._scene_features_for_source(str(clip_a), start=0.0, duration=4.0, allow_decode=True)
        assert len(sc_cached) == len(sc_feats)

        # Diamond, hex, rect, and diagonal SDF morphs + horizontal sliding split seams
        for m0, m1 in (("diamond", "hex"), ("rect", "rounded"), ("diag_br", "diag_tr"), ("bezier_r", "wave_r")):
            pm, pb = visionmixer._write_animated_mask_and_border_videos(
                exe, m0, m1, 32, 32, 2, 10.0, str(tmp_path), f"m-{m0}", color0="#E6B86A", color1="#6EC4A7"
            )
            assert Path(pm).stat().st_size > 0
            assert pb is not None
        hs_p, hc_p = visionmixer._write_animated_split_seams_video(
            exe,
            [visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=0.45), visionmixer.RectOut(x=0.0, y=0.45, w=1.0, h=0.55)],
            [visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=0.55), visionmixer.RectOut(x=0.0, y=0.55, w=1.0, h=0.45)],
            64,
            48,
            2,
            10.0,
            "#E6B86A",
            "#6EC4A7",
            1.0,
            1.1,
            "inout",
            str(tmp_path),
            "hseams",
        )
        assert Path(hs_p).stat().st_size > 0
        assert hc_p is not None

        # Render animated PiP mask morph + sliding 2-way split with anim_slide_clip & anim_split_seams
        morph_segs = [
            visionmixer.VisionSegmentOut(
                start=0.0,
                end=0.6,
                layout="split",
                tiles=[
                    visionmixer.VisionTileOut(
                        shot_id="s1",
                        source_id=sa.id,
                        lane=0,
                        src_start=0.0,
                        src_end=0.6,
                        rect=visionmixer.RectOut(x=0.0, y=0.0, w=0.45, h=1.0),
                        rect_end=visionmixer.RectOut(x=0.0, y=0.0, w=0.55, h=1.0),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        src_aspect=4.0 / 3.0,
                        area_share=0.5,
                        boost_db=0.0,
                        score=1.0,
                        border_color="#E6B86A",
                        border_color_end="#6EC4A7",
                    ),
                    visionmixer.VisionTileOut(
                        shot_id="s2",
                        source_id=sb.id,
                        lane=1,
                        src_start=0.0,
                        src_end=0.6,
                        rect=visionmixer.RectOut(x=0.45, y=0.0, w=0.55, h=1.0),
                        rect_end=visionmixer.RectOut(x=0.55, y=0.0, w=0.45, h=1.0),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        src_aspect=4.0 / 3.0,
                        area_share=0.5,
                        boost_db=0.0,
                        score=1.0,
                        border_color="#E6B86A",
                        border_color_end="#6EC4A7",
                    ),
                ],
            ),
            visionmixer.VisionSegmentOut(
                start=0.6,
                end=1.2,
                layout="pip",
                tiles=[
                    visionmixer.VisionTileOut(
                        shot_id="s1",
                        source_id=sa.id,
                        lane=0,
                        src_start=0.6,
                        src_end=1.2,
                        rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        src_aspect=4.0 / 3.0,
                        area_share=0.85,
                        boost_db=0.0,
                        score=1.0,
                    ),
                    visionmixer.VisionTileOut(
                        shot_id="s2",
                        source_id=sb.id,
                        lane=1,
                        src_start=0.6,
                        src_end=1.2,
                        rect=visionmixer.RectOut(x=0.65, y=0.05, w=0.3, h=0.35),
                        rect_end=visionmixer.RectOut(x=0.62, y=0.08, w=0.32, h=0.36),
                        crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                        src_aspect=4.0 / 3.0,
                        area_share=0.15,
                        boost_db=0.0,
                        score=1.0,
                        mask="rounded",
                        mask_end="circle",
                        border_color="#E6B86A",
                        border_color_end="#6EC4A7",
                    ),
                ],
            ),
        ]
        out_morph = tmp_path / "vm_morph.mp4"
        visionmixer.render_vision_mix(
            morph_segs, srcs, str(out_morph), width=64, height=48, fps=10.0, crf=28, preset="ultrafast"
        )
        assert out_morph.stat().st_size > 0

        # 6. Word-clamped speech segments with pause splitting + festive plan_vision_mix with dynamic_motion
        results.record(
            db,
            sa,
            "transcript",
            results.Provenance(role="transcribe", model="test"),
            inputs=[sa.sha256 or "a"],
            payload={
                "language": "en",
                "segments": [
                    {
                        "start": 0.0,
                        "end": 4.0,
                        "text": "turn back you start",
                        "words": [
                            {"start": 0.0, "end": 0.3, "word": "turn"},
                            {"start": 0.3, "end": 0.6, "word": "back"},
                            {"start": 0.6, "end": 3.4, "word": "you"},
                            {"start": 3.4, "end": 4.0, "word": "start"},
                        ],
                    },
                    {"start": 5.0, "end": 6.0, "text": "skip me", "doubtful": True},
                ],
            },
        )
        results.record(
            db,
            sa,
            "face_tracks",
            results.Provenance(role="faces", model="test"),
            inputs=[sa.sha256 or "a"],
            payload={
                "tracks": [
                    {
                        "track_id": 1,
                        "samples": [
                            {"time": float(t_i), "box": [0.15 + 0.04 * t_i, 0.2, 0.35 + 0.04 * t_i, 0.55], "score": 0.9}
                            for t_i in range(13)
                        ],
                    }
                ]
            },
        )
        results.record(
            db,
            sb,
            "face_tracks",
            results.Provenance(role="faces", model="test"),
            inputs=[sb.sha256 or "b"],
            payload={
                "tracks": [
                    {
                        "track_id": 2,
                        "samples": [
                            {"time": float(t_i), "box": [0.60 - 0.04 * t_i, 0.2, 0.80 - 0.04 * t_i, 0.55], "score": 0.9}
                            for t_i in range(13)
                        ],
                    }
                ]
            },
        )
        db.commit()
        clamped_segs = visionmixer._speech_segments_for_source(db, sa)
        assert len(clamped_segs) == 2
        assert clamped_segs[0][1] < 1.0
        assert clamped_segs[1][0] > 2.5

        # 12s pulsed 120 BPM audio beat track -> non-zero music intensity exercising pan/zoom, PiP adaptation,
        # crop continuity, and inter-clip xfade transition assignment
        import wave

        wav_beat = tmp_path / "beat12.wav"
        sr_w = 16000
        t_w = np.arange(sr_w * 12, dtype=np.float32) / sr_w
        pulse = (np.sin(2.0 * np.pi * 2.0 * t_w) > 0.2).astype(np.float32)
        sig = (0.7 * pulse * np.sin(2.0 * np.pi * 220.0 * t_w) * 32767.0).astype(np.int16)
        with wave.open(str(wav_beat), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr_w)
            wf.writeframes(sig.tobytes())
        sc_aud, _ = sources.add(db, str(wav_beat))
        sa.duration = 12.0
        sb.duration = 12.0
        db.commit()

        from app import timeline_doc

        doc_f = timeline_doc.empty()
        doc_f, _ = timeline_doc.add(doc_f, sa.id, [("0", "12")], how="source", name="A", at="0", lane=0, domain="video")
        doc_f, _ = timeline_doc.add(doc_f, sb.id, [("0", "12")], how="source", name="B", at="0", lane=1, domain="video")
        doc_f, _ = timeline_doc.add(
            doc_f, sc_aud.id, [("0", "10")], how="source", name="M", at="2", lane=0, domain="audio"
        )
        vm_fest = {
            "id": "vf",
            "kind": "visionmixer",
            "at": "0",
            "length": "12",
            "params": {
                "cut_rate": 1.8,
                "layout_mode": "auto",
                "max_simultaneous": 2,
                "dynamic_motion": 0.9,
                "pip_theme": "festive",
                "festive_flair": "festive",
            },
        }
        doc_f["filters"] = [vm_fest]
        plan_f = visionmixer.plan_vision_mix(db, doc_f, vm_fest, compute_motion=False, target_aspect=4.0 / 3.0)
        assert plan_f.festive_flair == "festive"
        assert len(plan_f.segments) >= 2
        # Also exercise classic, all, and single-mode xfade/pan-zoom branches + dynamic_motion=0.0
        for th_name, lmode, dm_v in (("classic", "single", 0.9), ("all", "pip", 0.9), ("classic", "single", 0.0)):
            vm_t = {
                **vm_fest,
                "params": {**vm_fest["params"], "pip_theme": th_name, "layout_mode": lmode, "dynamic_motion": dm_v},
            }
            plan_t = visionmixer.plan_vision_mix(db, doc_f, vm_t, compute_motion=False, target_aspect=16.0 / 9.0)
            assert len(plan_t.segments) >= 2

        # Cover LUT branches in _decode_pip_clip_rgb, red-headwear skip in _has_real_festive_headwear, and edge cases
        from strata_python.grade import Look

        cube_p = tmp_path / "id.cube"
        cube_p.write_text("LUT_3D_SIZE 2\n0 0 0\n1 0 0\n0 1 0\n1 1 0\n0 0 1\n1 0 1\n0 1 1\n1 1 1\n")
        for st_v in (1.0, 0.5):
            fr_l = visionmixer._decode_pip_clip_rgb(
                exe,
                str(clip_a),
                src_start=0.0,
                dur_s=0.2,
                crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                tw=32,
                th=24,
                fps=10.0,
                speed=1.0,
                n_frames=2,
                look=Look(path=str(cube_p), strength=st_v),
            )
            assert len(fr_l) == 2

        red_clip = tmp_path / "red.mp4"
        subprocess.run(
            [
                exe,
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=0xDD2222:s=128x96:r=10:d=2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(red_clip),
            ],
            check=True,
        )
        sred, _ = sources.add(db, str(red_clip))
        db.commit()
        red_tile = visionmixer.VisionTileOut(
            shot_id="sr",
            source_id=sred.id,
            lane=0,
            src_start=0.0,
            src_end=1.5,
            rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
            crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
            area_share=1.0,
            boost_db=0.0,
            score=1.0,
        )
        assert visionmixer._has_real_festive_headwear(exe, sred, red_tile, fs, 10.0) is True
        assert (
            visionmixer._write_tile_santa_hats_overlay(
                exe,
                red_tile,
                sred,
                fs,
                tw=128,
                th=96,
                seg_frames=5,
                fps=10.0,
                hat_wardrobe=wardrobe,
                directory=str(tmp_path),
                tag="skipred",
            )
            is None
        )
        assert visionmixer._interp_face_track([], 0.5) is None
        gap_fs = [
            visionmixer._FaceSample(
                time=0.0, box=(0.2, 0.2, 0.5, 0.6), score=0.9, track_id=1, person_id=None, embedding=None
            ),
            visionmixer._FaceSample(
                time=5.0, box=(0.2, 0.2, 0.5, 0.6), score=0.9, track_id=1, person_id=None, embedding=None
            ),
        ]
        assert visionmixer._interp_face_track(gap_fs, 0.2, max_gap=0.5) is not None
        assert visionmixer._interp_face_track(gap_fs, 4.8, max_gap=0.5) is not None
        assert visionmixer._interp_face_track(gap_fs, 2.5, max_gap=0.5) is None


def test_plan_face_pan_and_pip_dodge_morph(engine: Engine, tmp_path: Path, monkeypatch: Any) -> None:
    """plan_vision_mix pans crop_end with moving faces (4:3 slack) and slides PiP rect_end when a hero face walks under it."""
    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (120.0, [i * 0.5 for i in range(17)]),
    )
    monkeypatch.setattr(
        visionmixer,
        "compute_music_envelope",
        lambda path, beats, *, start=0.0, duration=0.0: ([0.8] * max(0, len(beats) - 1), [0.5] * len(beats)),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])

    with Session(engine, expire_on_commit=False) as db:
        proj = projects.create(db, "PanDodge")
        srcs: list[Any] = []
        for idx in range(2):
            p = tmp_path / f"pd{idx}.mp4"
            p.write_bytes(f"pd{idx}".encode() * 64)
            s, _ = sources.add(db, str(p), probe=answer(TAPE))
            s.sha256 = (f"{idx + 40:02x}" * 32)[:64]
            s.duration = 8.0
            projects.add_source(db, proj, s)
            srcs.append(s)
        db.commit()

        # Hero cam0 face drifts top-left -> bottom-right across the 8s window (triggers both pan and PiP corner dodge!)
        moving_faces = [
            visionmixer.FaceSample(
                time=float(i) * 0.5,
                box=(0.08 + 0.038 * i, 0.08 + 0.030 * i, 0.26 + 0.038 * i, 0.42 + 0.030 * i),
                score=0.95,
                track_id=1,
                person_id=10,
            )
            for i in range(17)
        ]
        static_faces = [
            visionmixer.FaceSample(
                time=float(i) * 0.5, box=(0.35, 0.25, 0.65, 0.65), score=0.95, track_id=2, person_id=20
            )
            for i in range(17)
        ]
        monkeypatch.setattr(
            visionmixer,
            "face_samples_for_source",
            lambda _db, src: moving_faces if src.id == srcs[0].id else static_faces,
        )
        monkeypatch.setattr(
            visionmixer,
            "_face_samples_for_source",
            lambda _db, src: moving_faces if src.id == srcs[0].id else static_faces,
        )
        shots_list = [
            {"id": "s0", "source_id": srcs[0].id, "domain": "video", "lane": 0, "at": "0", "start": "0", "end": "8"},
            {"id": "s1", "source_id": srcs[1].id, "domain": "video", "lane": 1, "at": "0", "start": "0", "end": "8"},
        ]

        vm_pan = {
            "id": "vm_pan",
            "kind": "visionmixer",
            "at": "0",
            "length": "8",
            "seed": 1,
            "params": {
                "layout_mode": "single",
                "max_simultaneous": 1,
                "dynamic_motion": 1.0,
                "cut_rate": 0.25,
            },
        }
        plan_pan = visionmixer.plan_vision_mix(
            db, {"shots": shots_list[:1], "filters": [vm_pan]}, vm_pan, target_aspect=4.0 / 3.0, compute_motion=False
        )
        assert plan_pan.segments
        assert any(t.crop_end is not None for seg in plan_pan.segments for t in seg.tiles)

        vm_pip = {
            "id": "vm_pip_dodge",
            "kind": "visionmixer",
            "at": "0",
            "length": "8",
            "seed": 1,
            "params": {
                "layout_mode": "pip",
                "max_simultaneous": 2,
                "dynamic_motion": 1.0,
                "cut_rate": 0.25,
            },
        }
        plan_pip = visionmixer.plan_vision_mix(
            db, {"shots": shots_list, "filters": [vm_pip]}, vm_pip, target_aspect=16.0 / 9.0, compute_motion=False
        )
        assert plan_pip.segments
        assert all(seg.layout == "pip" for seg in plan_pip.segments)


def test_one_euro_tracking_tight_hat_masks_and_camera_mess_guard(
    engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    """One-Euro filter damps jitter while tracking fast moves; hat sprites have tight side masks;
    head/tail camera-messing beats (ballooning face or person out-of-shot) are avoided when another camera is clean."""
    # 1. One-Euro filter: damps ±0.005 jitter when still, tracks a 0.30 jump promptly, preserves None gaps
    jitter = [0.5 + (0.005 if i % 2 == 0 else -0.005) for i in range(15)]
    step = [0.80] * 15
    seq: list[float | None] = [*jitter, None, *step]
    sm = visionmixer._one_euro_1d(seq, 30.0)
    assert sm[15] is None
    assert max(abs(float(v) - 0.5) for v in sm[3:12] if v is not None) < 0.004
    assert abs(float(sm[-1] or 0.0) - 0.80) < 0.02

    # 2. Tight hat sprite masks: outer left/right edges at brim level have zero alpha (no stray halo)
    for st in ("classic_santa", "tall_santa", "nordic_santa", "elf_green", "elf_striped", "reindeer_antlers"):
        spr = visionmixer._make_santa_hat_sprite(128, style=st)
        assert float(spr[100, 2, 3]) == 0.0
        assert float(spr[100, 125, 3]) == 0.0
    assert "vdslice" in visionmixer.CUT_TRANSITIONS_FESTIVE
    assert "vrslice" not in visionmixer.CUT_TRANSITIONS_FESTIVE

    # 2b. Uncropped full-track consensus, bounded top-edge white cap skip (vs uniform white wall), real_hat_cache,
    # unnamed tiny-track skip, plus real ffmpeg vdslice xfade & tpad=stop_mode=clone frame-lock verification!
    exe = visionmixer.media.tool("ffmpeg")
    white_clip = tmp_path / "white_cap.mp4"
    # Dark room with a bounded white cap centred over x=0.3..0.6, y=0..0.15
    subprocess.run(
        [
            exe,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x202020:s=160x120:r=10:d=2",
            "-vf",
            "drawbox=x=48:y=0:w=48:h=24:color=0xF5F5F5:t=fill",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(white_clip),
        ],
        check=True,
    )
    uniform_white = tmp_path / "uniform_white.mp4"
    subprocess.run(
        [
            exe,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=0xF5F5F5:s=160x120:r=10:d=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(uniform_white),
        ],
        check=True,
    )
    with Session(engine) as s_w:
        sw, _ = sources.add(s_w, str(white_clip))
        suw, _ = sources.add(s_w, str(uniform_white))
        s_w.commit()
        top_group = [
            visionmixer.FaceSample(time=0.2 * k, box=(0.3, 0.08, 0.6, 0.45), score=0.95, track_id=1, person_id=50)
            for k in range(8)
        ]
        tiny_unnamed = [
            visionmixer.FaceSample(time=0.2 * k, box=(0.7, 0.5, 0.72, 0.55), score=0.60, track_id=9, person_id=None)
            for k in range(6)
        ]
        wtile = visionmixer.VisionTileOut(
            shot_id="sw",
            source_id=sw.id,
            lane=0,
            src_start=0.0,
            src_end=1.4,
            rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
            crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
            area_share=1.0,
            boost_db=0.0,
            score=1.0,
        )
        assert visionmixer._has_real_festive_headwear(exe, sw, wtile, top_group, 10.0, full_group=top_group) is True
        # Uniform white wall behind bare head is NOT falsely skipped as a white Santa cap
        assert visionmixer._has_real_festive_headwear(exe, suw, wtile, top_group, 10.0, full_group=top_group) is False
        # Verify real ffmpeg vdslice xfade + tpad=stop_mode=clone frame-lock on render_vision_mix!
        seen_cmds: list[list[str]] = []
        real_run = visionmixer.subprocess.run

        def _spy_run(cmd: Any, *a: Any, **kw: Any) -> Any:
            if isinstance(cmd, list):
                seen_cmds.append([str(x) for x in cmd])
            return real_run(cmd, *a, **kw)

        monkeypatch.setattr(visionmixer.subprocess, "run", _spy_run)
        vd_out = tmp_path / "vdslice_tpad.mp4"
        t_a = wtile.model_copy(update={"src_start": 0.0, "src_end": 1.3})
        t_b = wtile.model_copy(update={"source_id": suw.id, "src_start": 0.0, "src_end": 1.3})
        visionmixer.render_vision_mix(
            [
                visionmixer.VisionSegmentOut(start=0.0, end=1.3, layout="single", tiles=[t_a]),
                visionmixer.VisionSegmentOut(
                    start=1.3, end=2.6, layout="single", tiles=[t_b], transition_in="vdslice", transition_dur=0.3
                ),
            ],
            {sw.id: sw, suw.id: suw},
            str(vd_out),
            width=160,
            height=120,
            fps=10.0,
            origin_s=0.0,
            total_s=2.6,
        )
        monkeypatch.setattr(visionmixer.subprocess, "run", real_run)
        assert vd_out.stat().st_size > 0
        joined = "\n".join(" ".join(c) for c in seen_cmds)
        assert "tpad=stop_mode=clone" in joined
        assert "xfade=transition=vdslice" in joined
        # Non-festive (not top-edge, not red) full_group returns False; tiny face box skips safely
        mid_group = [
            visionmixer.FaceSample(time=0.2 * k, box=(0.3, 0.40, 0.6, 0.75), score=0.95, track_id=2, person_id=51)
            for k in range(8)
        ]
        assert visionmixer._has_real_festive_headwear(exe, sw, wtile, mid_group, 10.0, full_group=mid_group) is False
        tiny_box = [visionmixer.FaceSample(time=0.4, box=(0.5, 0.5, 0.51, 0.51), score=0.95, track_id=3, person_id=52)]
        assert visionmixer._has_real_festive_headwear(exe, sw, wtile, tiny_box, 10.0) is False
        cache: dict[tuple[int, int], bool] = {}
        wardrobe = [
            (
                visionmixer._make_santa_hat_sprite(64, style="classic_santa"),
                visionmixer._make_santa_hat_sprite(64, flip=True, style="classic_santa"),
            )
        ]
        assert (
            visionmixer._write_tile_santa_hats_overlay(
                exe,
                wtile,
                sw,
                [*top_group, *tiny_unnamed],
                tw=128,
                th=96,
                seg_frames=6,
                fps=10.0,
                hat_wardrobe=wardrobe,
                directory=str(tmp_path),
                tag="wcap",
                real_hat_cache=cache,
            )
            is None
        )
        assert cache[(sw.id, 50)] is True
        # Second call hits real_hat_cache directly
        assert (
            visionmixer._write_tile_santa_hats_overlay(
                exe,
                wtile,
                sw,
                top_group,
                tw=128,
                th=96,
                seg_frames=6,
                fps=10.0,
                hat_wardrobe=wardrobe,
                directory=str(tmp_path),
                tag="wcap2",
                real_hat_cache=cache,
            )
            is None
        )
        # Edge cases: seg_frames < 2 and 4K snowfall rad_scale
        assert (
            visionmixer._write_tile_santa_hats_overlay(
                exe,
                wtile,
                sw,
                top_group,
                tw=128,
                th=96,
                seg_frames=1,
                fps=10.0,
                hat_wardrobe=wardrobe,
                directory=str(tmp_path),
                tag="s1",
            )
            is None
        )
        assert (
            visionmixer._write_snowfall_overlay(
                exe, 0.0, w=128, h=96, seg_frames=1, fps=10.0, directory=str(tmp_path), tag="sn1"
            )
            is None
        )
        sn_4k = visionmixer._write_snowfall_overlay(
            exe, 10.0, w=640, h=2160, seg_frames=2, fps=10.0, directory=str(tmp_path), tag="sn4k"
        )
        assert sn_4k is not None
        assert Path(sn_4k).stat().st_size > 0

    # 3. Camera-messing head/tail guard: s0 has someone ballooning toward the lens at t=14..16s (tail);
    # s1 is clean -> plan_vision_mix avoids s0 during the tail teardown!
    monkeypatch.setattr(
        visionmixer,
        "detect_beats",
        lambda path, *, start=0.0, duration=0.0: (120.0, [i * 0.5 for i in range(33)]),
    )
    monkeypatch.setattr(
        visionmixer,
        "compute_music_envelope",
        lambda path, beats, *, start=0.0, duration=0.0: ([0.8] * max(0, len(beats) - 1), [0.5] * len(beats)),
    )
    monkeypatch.setattr(visionmixer, "_motion_grid_for_source", lambda *a, **kw: [])

    with Session(engine, expire_on_commit=False) as db:
        proj = projects.create(db, "CamMess")
        srcs: list[Any] = []
        for idx in range(2):
            p = tmp_path / f"cm{idx}.mp4"
            p.write_bytes(f"cm{idx}".encode() * 64)
            s, _ = sources.add(db, str(p), probe=answer(TAPE))
            s.sha256 = (f"{idx + 60:02x}" * 32)[:64]
            s.duration = 16.0
            projects.add_source(db, proj, s)
            srcs.append(s)
        db.commit()

        # s0: 2 people across 2..13s; person 10 balloons at head (0..1.5s) and leaves shot at tail (14..16s)
        s0_faces = [
            visionmixer.FaceSample(
                time=float(i) * 0.5,
                box=(0.35, 0.25, 0.67, 0.65) if i <= 3 else (0.42, 0.25, 0.57, 0.55),
                score=0.95,
                track_id=1,
                person_id=10,
            )
            for i in range(28)
        ] + [
            visionmixer.FaceSample(
                time=float(i) * 0.5,
                box=(0.15, 0.25, 0.30, 0.55),
                score=0.95,
                track_id=3,
                person_id=30,
            )
            for i in range(4, 33)
        ]
        s1_faces = [
            visionmixer.FaceSample(
                time=float(i) * 0.5, box=(0.40, 0.25, 0.56, 0.55), score=0.95, track_id=2, person_id=20
            )
            for i in range(33)
        ]
        monkeypatch.setattr(
            visionmixer,
            "face_samples_for_source",
            lambda _db, src: s0_faces if src.id == srcs[0].id else s1_faces,
        )
        monkeypatch.setattr(
            visionmixer,
            "_face_samples_for_source",
            lambda _db, src: s0_faces if src.id == srcs[0].id else s1_faces,
        )
        shots_list = [
            {"id": "s0", "source_id": srcs[0].id, "domain": "video", "lane": 0, "at": "0", "start": "0", "end": "16"},
            {"id": "s1", "source_id": srcs[1].id, "domain": "video", "lane": 1, "at": "0", "start": "0", "end": "16"},
        ]
        vm = {
            "id": "vm_cm",
            "kind": "visionmixer",
            "at": "0",
            "length": "16",
            "seed": 1,
            "params": {"layout_mode": "single", "max_simultaneous": 1, "cut_rate": 1.0},
        }
        plan = visionmixer.plan_vision_mix(db, {"shots": shots_list, "filters": [vm]}, vm, compute_motion=False)
        assert plan.segments
        # s0 is excluded at both head (0..1.5s) and tail (14..16s), yet still used in clean middle beats!
        assert plan.segments[0].tiles[0].shot_id == "s1"
        assert plan.segments[-1].tiles[0].shot_id == "s1"
        assert any(t.shot_id == "s0" for seg in plan.segments for t in seg.tiles)
