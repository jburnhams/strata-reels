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
