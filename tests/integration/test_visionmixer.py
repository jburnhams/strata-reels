"""Real-ffmpeg integration tests for `visionmixer` dynamic audio boost and gap-padded multi-cam rendering."""

from __future__ import annotations

import math
import subprocess

import numpy as np
import pytest
from strata_python import media

from app import visionmixer


def test_audio_boost_expr_real_ffmpeg_volume_filter() -> None:
    """Verify the ffmpeg `volume='...':eval=frame` expression boosts only the active tile window by ~6 dB."""
    exe = media.tool("ffmpeg")
    seg = visionmixer.VisionSegmentOut(
        start=2.0,
        end=3.0,
        layout="single",
        tiles=[
            visionmixer.VisionTileOut(
                shot_id="s1",
                source_id=1,
                lane=0,
                src_start=1.0,
                src_end=2.0,
                rect=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                crop=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                area_share=1.0,
                boost_db=6.0,
                score=1.0,
            )
        ],
    )
    # Track starts at timeline_at=1.0 (origin_s=0.0) -> boost window in track-local time is [1.0, 2.0)
    expr = visionmixer.audio_boost_expr("s1", -6.0, [seg], 0.0, track_timeline_at_s=1.0, speed=1.0)
    assert "between(t,1.000,2.000)" in expr

    sr = 16000
    raw = subprocess.run(
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-t",
            "3.0",
            "-i",
            f"sine=frequency=440:sample_rate={sr}",
            "-af",
            f"volume='{expr}':eval=frame",
            "-f",
            "f32le",
            "-ac",
            "1",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
    ).stdout
    samples = np.frombuffer(raw, dtype=np.float32)
    assert len(samples) >= sr * 2.8

    # Measure RMS in unboosted [0.2..0.8s] vs boosted [1.2..1.8s] vs unboosted [2.2..2.8s]
    def rms_db(a_s: float, b_s: float) -> float:
        sl = samples[int(a_s * sr) : int(b_s * sr)]
        return 20.0 * math.log10(float(np.sqrt(np.mean(sl * sl))) + 1e-12)

    pre = rms_db(0.2, 0.8)
    mid = rms_db(1.2, 1.8)
    post = rms_db(2.2, 2.8)
    assert mid - pre == pytest.approx(6.0, abs=0.6)
    assert mid - post == pytest.approx(6.0, abs=0.6)


def test_render_vision_mix_real_ffmpeg_zero_cumulative_drift(tmp_path: pytest.TempPathFactory) -> None:
    """Verify real-ffmpeg multi-segment concat stays frame-accurate (zero cumulative A/V sync drift)."""
    from pathlib import Path

    from app.models import Source

    exe = media.tool("ffmpeg")
    work = Path(str(tmp_path))
    src_mp4 = work / "src.mp4"
    # Generate a 6-second 30fps test clip (different fps from output 25fps to stress resampling)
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
            "6.0",
            "-i",
            "testsrc2=size=320x180:rate=30",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(src_mp4),
        ],
        check=True,
    )
    src = Source(
        name="src.mp4",
        path=str(src_mp4),
        fingerprint="fp-int",
        size=src_mp4.stat().st_size,
        duration=6.0,
        probe="{}",
    )
    # 12 fractional-duration segments of 0.37s each = 4.44s total (111 frames at 25fps),
    # including a speed=0.5 segment to exercise real-ffmpeg setpts speed resampling.
    segs = [
        visionmixer.VisionSegmentOut(
            start=round(i * 0.37, 4),
            end=round((i + 1) * 0.37, 4),
            layout="single",
            tiles=[
                visionmixer.VisionTileOut(
                    shot_id="s1",
                    source_id=1,
                    lane=0,
                    src_start=round(i * 0.37, 4),
                    src_end=round((i + 1) * 0.37, 4),
                    rect=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                    crop=visionmixer.RectOut(x=0, y=0, w=1, h=1),
                    speed=0.5 if i == 0 else 1.0,
                    area_share=1.0,
                    boost_db=0.0,
                    score=1.0,
                )
            ],
        )
        for i in range(12)
    ]
    out_mp4 = work / "mixed.mp4"
    visionmixer.render_vision_mix(
        segs,
        {1: src},
        str(out_mp4),
        width=320,
        height=180,
        fps=25.0,
        preset="ultrafast",
        origin_s=0.0,
        total_s=4.44,
    )
    pr = media.probe(str(out_mp4))
    assert pr.video is not None
    assert pr.duration == pytest.approx(4.44, abs=0.01)
    ffprobe = media.tool("ffprobe")
    nb_frames_raw = subprocess.check_output(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "default=nokey=1:noprint_wrappers=1",
            str(out_mp4),
        ],
        text=True,
    ).strip()
    assert int(nb_frames_raw) == 111
