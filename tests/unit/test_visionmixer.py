"""Unit tests for the `visionmixer` multi-cam timeline filter (`src/app/visionmixer.py`)."""

from __future__ import annotations

import math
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

from app import filter_kinds, jobs, projects, ratings, results, sources, timelines, visionmixer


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
    assert defaults["max_simultaneous"] == 4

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
        visionmixer.validate_params({"max_simultaneous": 9})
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
        for n in (1, 2, 3, 4):
            rects = visionmixer.layout_rects(n, mode)
            assert len(rects) == (1 if mode == "single" else n)
            area = sum(r[2] * r[3] for r in rects)
            assert area == pytest.approx(1.0, abs=1e-3)
    w3 = visionmixer.layout_rects(3, "weighted")
    assert w3[0][2] * w3[0][3] > w3[1][2] * w3[1][3]

    # Face focus on right half, small tile (area_share=0.25) with face_zoom=0.8 -> zooms tighter on face
    full_crop = visionmixer.compute_crop(
        src_aspect=16 / 9,
        tile_aspect=16 / 9,
        area_share=1.0,
        focus_box=(0.65, 0.25, 0.77, 0.45),
        face_zoom=0.8,
    )
    small_crop = visionmixer.compute_crop(
        src_aspect=16 / 9,
        tile_aspect=16 / 9,
        area_share=0.25,
        focus_box=(0.65, 0.25, 0.77, 0.45),
        face_zoom=0.8,
    )
    assert small_crop.w < full_crop.w
    assert 0.0 <= small_crop.x <= 1.0 - small_crop.w + 1e-6
    assert 0.0 <= small_crop.y <= 1.0 - small_crop.h + 1e-6
    # Face center (0.71, 0.35) should lie inside the small tile's crop
    assert small_crop.x <= 0.71 <= small_crop.x + small_crop.w
    assert small_crop.y <= 0.35 <= small_crop.y + small_crop.h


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


def test_render_vision_mix_real_ffmpeg(tmp_path: Path, engine: Engine) -> None:
    exe = media.tool("ffmpeg")
    clip_a = tmp_path / "a.mp4"
    clip_b = tmp_path / "b.mp4"
    for path, color in ((clip_a, "red"), (clip_b, "blue")):
        subprocess.run(
            [
                exe,
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-t",
                "1.5",
                "-i",
                f"color=c={color}:s=160x90:r=25",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            check=True,
        )

    with Session(engine, expire_on_commit=False) as db:
        src_a, _ = sources.add(db, str(clip_a), probe=media.probe)
        src_b, _ = sources.add(db, str(clip_b), probe=media.probe)
        db.commit()

    with pytest.raises(ValueError, match="no segments"):
        visionmixer.render_vision_mix([], {src_a.id: src_a}, str(tmp_path / "empty.mp4"), width=320, height=180)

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
    pr = media.probe(str(out_mp4))
    assert pr.video is not None
    assert pr.video.width == 320
    assert pr.video.height == 180
    assert (pr.duration or 0.0) >= 1.0


def test_detect_beats_and_motion_grid_real_media_and_cache(tmp_path: Path) -> None:
    exe = media.tool("ffmpeg")
    clip = tmp_path / "moving.mp4"
    subprocess.run(
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-t",
            "2.0",
            "-i",
            "testsrc=size=160x90:rate=10",
            "-f",
            "lavfi",
            "-t",
            "2.0",
            "-i",
            "sine=frequency=440:sample_rate=11025",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(clip),
        ],
        check=True,
    )
    # First call decodes and caches; second call hits disk cache
    bpm1, beats1 = visionmixer.detect_beats(str(clip), start=0.0, duration=2.0)
    bpm2, beats2 = visionmixer.detect_beats(str(clip), start=0.0, duration=2.0)
    assert bpm1 == bpm2
    assert beats1 == beats2
    assert len(beats1) >= 1
    assert visionmixer.detect_beats(str(clip), start=0.0, duration=0.0) == (120.0, [0.0])

    m1 = visionmixer._motion_grid_for_source(str(clip), start=0.0, duration=2.0, fps=2.0)  # pyright: ignore[reportPrivateUsage]
    m2 = visionmixer._motion_grid_for_source(str(clip), start=0.0, duration=2.0, fps=2.0)  # pyright: ignore[reportPrivateUsage]
    assert m1 == m2
    assert len(m1) >= 2
    assert visionmixer._motion_grid_for_source(str(tmp_path / "missing.mp4"), start=0.0, duration=2.0) == []  # pyright: ignore[reportPrivateUsage]
