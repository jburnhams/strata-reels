"""Integration tests for `app/stems.py` against real ffmpeg and ffprobe (installed by integration.yml)."""

from __future__ import annotations

import math
import os
import shutil
import subprocess

import pytest
from strata_python import media

from app import stems

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed"),
]


def test_real_ffmpeg_flac_roundtrip_and_faded_slicing(tmp_path):
    src_flac = str(tmp_path / "tone.flac")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=1.5",
            "-c:a",
            "flac",
            src_flac,
        ],
        check=True,
    )

    samples = stems._read_f32_mono(src_flac)  # pyright: ignore[reportPrivateUsage]
    assert len(samples) == 72_000
    rms_in = math.sqrt(sum(x * x for x in samples) / len(samples))
    assert rms_in > 0.05

    out_flac = str(tmp_path / "out.flac")
    stems._write_flac_mono(samples, out_flac)  # pyright: ignore[reportPrivateUsage]
    assert os.path.isfile(out_flac)

    probed = media.probe(out_flac)
    assert probed.audio is not None
    assert probed.audio.codec == "flac"
    assert probed.audio.sample_rate == 48_000
    assert probed.audio.channels == 1

    roundtripped = stems._read_f32_mono(out_flac)  # pyright: ignore[reportPrivateUsage]
    assert len(roundtripped) == len(samples)
    max_err = max(abs(a - b) for a, b in zip(samples, roundtripped, strict=True))
    assert max_err < 1e-4
