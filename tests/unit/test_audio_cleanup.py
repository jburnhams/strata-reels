"""Unit tests for archival/VHS audio cleanup and diagnostics (`app.audio_cleanup`)."""

from __future__ import annotations

import array
import math
import subprocess
from pathlib import Path

import numpy as np
import pytest

from app import audio_cleanup, stems


def _write_test_flac(path: Path, samples: np.ndarray, sample_rate: int = audio_cleanup.SAMPLE_RATE) -> Path:
    buf = array.array("f", samples.astype(np.float32).tolist())
    stems._write_flac_mono(buf, str(path), sample_rate=sample_rate)
    return path


def test_build_speech_filter_defaults_and_disabled() -> None:
    default = audio_cleanup.build_speech_filter()
    assert "highpass=f=80:poles=2" in default
    assert "bandreject=f=50:t=q:w=10" in default
    assert "bandreject=f=15625:t=q:w=20" in default
    assert "lowpass=f=12000:poles=2" in default
    assert "equalizer=f=3200:t=q:w=1.2:g=2" in default
    assert "compand=" in default
    assert "crystalizer=i=1.2:c=true" in default

    noop = audio_cleanup.build_speech_filter(
        audio_cleanup.AudioCleanupParams(
            highpass_hz=0.0,
            lowpass_hz=0.0,
            notch_hz=(),
            presence_db=0.0,
            expand_dynamics=False,
        )
    )
    assert noop == "anull"

    no_cryst = audio_cleanup.build_speech_filter(
        audio_cleanup.AudioCleanupParams(
            highpass_hz=0.0,
            lowpass_hz=0.0,
            notch_hz=(0.0,),
            presence_db=0.0,
            expand_dynamics=True,
            expand_intensity=0.0,
        )
    )
    assert "compand=" in no_cryst
    assert "crystalizer=" not in no_cryst


@pytest.mark.parametrize(
    "params",
    [
        audio_cleanup.AudioCleanupParams(highpass_hz=-1.0),
        audio_cleanup.AudioCleanupParams(lowpass_hz=float("nan")),
        audio_cleanup.AudioCleanupParams(highpass_hz=5000.0, lowpass_hz=4000.0),
        audio_cleanup.AudioCleanupParams(presence_q=0.0),
        audio_cleanup.AudioCleanupParams(presence_db=float("inf")),
        audio_cleanup.AudioCleanupParams(expand_intensity=-0.1),
        audio_cleanup.AudioCleanupParams(expand_intensity=11.0),
        audio_cleanup.AudioCleanupParams(notch_hz=(-50.0,)),
    ],
)
def test_build_speech_filter_validation(params: audio_cleanup.AudioCleanupParams) -> None:
    with pytest.raises(ValueError, match="must be"):
        audio_cleanup.build_speech_filter(params)


def test_build_sfx_filter_defaults_disabled_and_invalid() -> None:
    assert audio_cleanup.build_sfx_filter() == "highpass=f=120:poles=2,lowpass=f=3500:poles=2"
    assert audio_cleanup.build_sfx_filter(audio_cleanup.SfxCleanupParams(highpass_hz=0.0, lowpass_hz=0.0)) == "anull"
    with pytest.raises(ValueError, match="must be below"):
        audio_cleanup.build_sfx_filter(audio_cleanup.SfxCleanupParams(highpass_hz=4000.0, lowpass_hz=3000.0))


def test_clean_speech_removes_pal_hum_and_scanline_whine(tmp_path: Path) -> None:
    sr = audio_cleanup.SAMPLE_RATE
    t = np.arange(int(sr * 1.5), dtype=np.float64) / sr
    rng = np.random.default_rng(42)
    # Speech-band signal + 50 Hz mains hum + 15.625 kHz PAL scanline whine + gentle noise floor
    sig = (
        0.15 * np.sin(2.0 * math.pi * 600.0 * t)
        + 0.08 * np.sin(2.0 * math.pi * 50.0 * t)
        + 0.05 * np.sin(2.0 * math.pi * 15_625.0 * t)
        + 0.004 * rng.standard_normal(len(t))
    )
    src = _write_test_flac(tmp_path / "raw.flac", sig)
    dst = tmp_path / "clean.flac"

    before = audio_cleanup.measure_diagnostics(src)
    assert before.hum_50hz_db > 15.0
    assert before.whine_15625hz_db > 15.0
    assert before.lufs is not None

    out = audio_cleanup.clean_speech_stem(src, dst)
    assert out == str(dst)
    assert dst.is_file()

    after = audio_cleanup.measure_diagnostics(dst)
    assert after.hum_50hz_db < before.hum_50hz_db - 10.0
    assert after.whine_15625hz_db < before.whine_15625hz_db - 10.0


def test_clean_sfx_band_limits_high_frequency_hiss(tmp_path: Path) -> None:
    sr = audio_cleanup.SAMPLE_RATE
    t = np.arange(int(sr * 1.0), dtype=np.float64) / sr
    # Combine warm room tone (500 Hz) + high-frequency tape hiss tone (8 kHz)
    sig = 0.1 * np.sin(2.0 * math.pi * 500.0 * t) + 0.1 * np.sin(2.0 * math.pi * 8000.0 * t)
    src = _write_test_flac(tmp_path / "sfx.flac", sig)
    dst = tmp_path / "sfx_clean.flac"

    audio_cleanup.clean_sfx_stem(src, dst)
    cleaned = np.asarray(stems._read_f32_mono(str(dst), sample_rate=sr), dtype=np.float64)
    spec = np.abs(np.fft.rfft(cleaned))
    freqs = np.fft.rfftfreq(len(cleaned), 1.0 / sr)
    low_mag = float(np.max(spec[(freqs >= 450) & (freqs <= 550)]))
    high_mag = float(np.max(spec[(freqs >= 7800) & (freqs <= 8200)]))
    assert high_mag < low_mag * 0.25


def test_clean_audio_file_errors_and_cleanup(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="sample_rate"):
        audio_cleanup.clean_audio_file(tmp_path / "in.flac", tmp_path / "out.flac", af="anull", sample_rate=0)

    with pytest.raises(subprocess.CalledProcessError):
        audio_cleanup.clean_audio_file(tmp_path / "missing.flac", tmp_path / "out.flac", af="anull")
    assert list(tmp_path.glob(".clean-*.flac")) == []


def test_measure_diagnostics_short_and_windowed(tmp_path: Path) -> None:
    # Very short (< 100 ms) clip returns zeroed artifact metrics without failing
    short = _write_test_flac(tmp_path / "short.flac", np.zeros(1_000, dtype=np.float32))
    diag_short = audio_cleanup.measure_diagnostics(short)
    assert diag_short.lufs is None
    assert diag_short.noise_floor_db == -120.0
    assert diag_short.hum_50hz_db == 0.0

    # Medium (< 16384 samples, >= 4800 samples) clip exercises frame RMS without full nfft
    med = _write_test_flac(tmp_path / "med.flac", 0.1 * np.ones(8_000, dtype=np.float32))
    diag_med = audio_cleanup.measure_diagnostics(med, start=0.01, duration=0.12)
    assert diag_med.hum_50hz_db == 0.0
    assert diag_med.whine_15625hz_db == 0.0

    # Empty frequency band helper returns floor
    assert audio_cleanup._band_db(np.ones(4), np.array([0.0, 10.0, 20.0, 30.0]), 100.0, 200.0) == -180.0
