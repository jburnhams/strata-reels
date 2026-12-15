"""Unit tests for pre-upscale aspect cropping, monotonic `video-refine` frame alignment, and 4K scaling."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
from strata_python import media

from app import refine_align


def test_plan_aspect_crop_horizontal_and_vertical_with_remap() -> None:
    # 16:9 1024x576 -> 4:3 target (2956x2160) centered around subject at cx=0.43.
    plan = refine_align.plan_aspect_crop(1024, 576, 2956, 2160, center_x=0.43)
    assert plan.width == 788
    assert plan.height == 576
    assert plan.x == 46
    assert plan.y == 0
    assert plan.ffmpeg_filter == "crop=788:576:46:0"
    assert plan.remap_cx(0.43) == pytest.approx(0.5, abs=0.002)
    assert plan.remap_cy(0.6) == pytest.approx(0.6, abs=0.001)
    assert plan.remap_cx(0.0) == 0.0
    assert plan.remap_cx(1.0) == 1.0

    # Vertical crop case: 4:3 768x576 -> 16:9 1920x1080 centered near bottom.
    vplan = refine_align.plan_aspect_crop(768, 576, 1920, 1080, center_y=0.9)
    assert vplan.width == 768
    assert vplan.height == 432
    assert vplan.x == 0
    assert vplan.y == 144  # clamped to bottom edge (576 - 432)
    assert vplan.remap_cy(1.0) == 1.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"src_w": 0, "src_h": 576, "target_w": 4, "target_h": 3},
        {"src_w": 1, "src_h": 576, "target_w": 4, "target_h": 3},
        {"src_w": 1024, "src_h": 1, "target_w": 4, "target_h": 3},
        {"src_w": 1024, "src_h": 576, "target_w": 4, "target_h": 0},
        {"src_w": 1024, "src_h": 576, "target_w": 4, "target_h": 3, "center_x": -0.1},
        {"src_w": 1024, "src_h": 576, "target_w": 4, "target_h": 3, "center_y": 1.1},
    ],
)
def test_plan_aspect_crop_validation(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="must be"):
        refine_align.plan_aspect_crop(**kwargs)  # type: ignore[arg-type]


def test_align_frame_indices_handles_drift_and_repeats() -> None:
    # 8 distinct synthetic luma frames; VSR starts 2 frames in, drops frame 4, and repeats frame 6.
    raw = np.stack([np.full((4, 4), float(k * 25), dtype=np.float32) for k in range(8)], axis=0)
    vsr = np.stack([raw[2], raw[3], raw[5], raw[6], raw[6], raw[7]], axis=0)
    mapping = refine_align.align_frame_indices(vsr, raw)
    assert mapping == [2, 3, 5, 6, 6, 7]

    with pytest.raises(ValueError, match="non-empty"):
        refine_align.align_frame_indices(np.zeros((0, 4, 4), dtype=np.float32), raw)
    with pytest.raises(ValueError, match="max_step"):
        refine_align.align_frame_indices(vsr, raw, max_step=0)


def _write_solid_frames_mp4(path: Path, levels: list[int], *, width: int = 32, height: int = 24, fps: int = 25) -> Path:
    exe = media.tool("ffmpeg")
    payload = b"".join(bytes([lvl] * (width * height * 3)) for lvl in levels)
    subprocess.run(
        [
            exe,
            "-y",
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-c:v",
            "libx264",
            "-qp",
            "0",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        input=payload,
        check=True,
    )
    return path


def test_build_aligned_tape_real_ffmpeg(tmp_path: Path) -> None:
    raw = _write_solid_frames_mp4(tmp_path / "raw.mp4", [20, 60, 100, 140, 180, 220])
    # VSR stream skips the first raw frame and drops the 4th (140), leaving 4 frames.
    vsr = _write_solid_frames_mp4(tmp_path / "vsr.mp4", [60, 100, 180, 220])
    dst = tmp_path / "aligned.mp4"

    out_path, mapping = refine_align.build_aligned_tape(
        raw,
        vsr,
        dst,
        raw_vf="null",
        width=32,
        height=24,
        fps=25,
    )
    assert out_path == str(dst)
    assert dst.is_file()
    assert mapping == [1, 2, 4, 5]
    info = media.probe(str(dst))
    v = info.streams[0]
    assert v.width == 32
    assert v.height == 24
    assert v.frames == 4

    with pytest.raises(ValueError, match="positive"):
        refine_align.build_aligned_tape(raw, vsr, dst, width=0)

    # Odd dimensions fail yuv420p encode and exercise atomic temp-file cleanup.
    bad_dst = tmp_path / "odd.mp4"
    with pytest.raises(RuntimeError, match="ffmpeg encode of aligned tape failed"):
        refine_align.build_aligned_tape(raw, vsr, bad_dst, raw_vf="null", width=31, height=23, fps=25)
    assert not bad_dst.exists()


def test_resolution_scaling_helpers() -> None:
    assert refine_align.scale_focus_sigma(26.0, 2160, ref_height=576) == 97.5
    assert refine_align.scale_focus_sigma(26.0, 576, ref_height=576) == 26.0
    assert refine_align.scale_grain_size(2160) == 1.6
    assert refine_align.scale_grain_size(1080) == 0.8

    with pytest.raises(ValueError, match="ref_sigma"):
        refine_align.scale_focus_sigma(0.0, 2160)
    with pytest.raises(ValueError, match="positive"):
        refine_align.scale_focus_sigma(26.0, 0)
    with pytest.raises(ValueError, match="ref_size"):
        refine_align.scale_grain_size(2160, ref_size=-0.5)
    with pytest.raises(ValueError, match="positive"):
        refine_align.scale_grain_size(0)
