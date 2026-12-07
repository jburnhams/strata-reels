"""Integration tests for `app/stems.py` against real ffmpeg and ffprobe (installed by integration.yml)."""

from __future__ import annotations

import array
import math
import os
import subprocess

import pytest
from strata_python import media

from app import stems

pytestmark = pytest.mark.integration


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


def test_stem_peaks_read_the_file_and_place_the_sound(tmp_path):
    """A stem's peaks come from ffmpeg reading the real FLAC: a tone for the first second and silence for the next,
    so the peaks are loud in the first second, flat after it, and the duration is the file's."""
    sr = stems.SAMPLE_RATE
    samples = array.array("f", [0.5 * math.sin(2 * math.pi * 440 * i / sr) for i in range(sr)] + [0.0] * sr)
    path = str(tmp_path / "speaker.flac")
    stems._write_flac_mono(samples, path)  # pyright: ignore[reportPrivateUsage]

    out = stems.stem_peaks(path, buckets=40)

    assert len(out.min) == len(out.max) == 40
    assert out.seconds == pytest.approx(2.0, abs=0.05)
    assert max(out.max[:15]) > 0.3  # the first second, in the first half of the buckets
    assert max(abs(v) for v in out.max[25:] + out.min[25:]) < 0.01  # the silent second


def test_turn_levels_are_a_share_of_the_voice_loudest_sample(tmp_path):
    """A turn's level is its loudest sample over the voice's loudest sample on the whole file: a loud turn is 1, a turn
    of a tenth of that level is about 0.1, and a voice with no file gets None (its turns are kept, not measured)."""
    sr = stems.SAMPLE_RATE
    loud = [0.5 * math.sin(2 * math.pi * 440 * i / sr) for i in range(sr)]  # 1 s at 0.5
    quiet = [0.05 * math.sin(2 * math.pi * 440 * i / sr) for i in range(sr)]  # 1 s at 0.05
    path = str(tmp_path / "speaker.flac")
    stems._write_flac_mono(array.array("f", loud + quiet), path)  # pyright: ignore[reportPrivateUsage]

    levels = stems.turn_levels(
        [(0.0, 1.0, "S1"), (1.0, 2.0, "S1"), (0.0, 1.0, "S9")],
        {"S1": path},
    )

    assert levels[0] == pytest.approx(1.0, abs=0.02)
    assert levels[1] == pytest.approx(0.1, abs=0.02)
    assert levels[2] is None


def test_turn_levels_ignore_the_neighbouring_turn_across_a_fractional_boundary(tmp_path):
    """Two turns meet at 1.015 s, inside a 20 ms slice: the loud turn's sound must not lift the quiet turn after it."""
    sr = stems.SAMPLE_RATE
    loud = [0.5 * math.sin(2 * math.pi * 440 * i / sr) for i in range(int(1.015 * sr))]
    quiet = [0.05 * math.sin(2 * math.pi * 440 * i / sr) for i in range(sr)]
    path = str(tmp_path / "speaker.flac")
    stems._write_flac_mono(array.array("f", loud + quiet), path)  # pyright: ignore[reportPrivateUsage]

    levels = stems.turn_levels([(0.0, 1.015, "S1"), (1.015, 2.015, "S1")], {"S1": path})

    assert levels[0] == pytest.approx(1.0, abs=0.02)
    assert levels[1] is not None  # measured, not left out
    assert levels[1] < 0.2  # the quiet turn stays quiet
