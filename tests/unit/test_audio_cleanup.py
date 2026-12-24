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
    assert audio_cleanup.build_sfx_filter() == "highpass=f=120:poles=2,lowpass=f=3500:poles=2,volume=-14dB"
    assert (
        audio_cleanup.build_sfx_filter(audio_cleanup.SfxCleanupParams(highpass_hz=0.0, lowpass_hz=0.0, gain_db=0.0))
        == "anull"
    )
    with pytest.raises(ValueError, match="must be below"):
        audio_cleanup.build_sfx_filter(audio_cleanup.SfxCleanupParams(highpass_hz=4000.0, lowpass_hz=3000.0))
    with pytest.raises(ValueError, match="gain_db"):
        audio_cleanup.build_sfx_filter(audio_cleanup.SfxCleanupParams(gain_db=float("nan")))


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
    # Verify default -14 dB gain_db actually attenuates the passband (~0.20x linear amplitude)
    raw_spec = np.abs(np.fft.rfft(sig))
    raw_low_mag = float(np.max(raw_spec[(freqs >= 450) & (freqs <= 550)]))
    attenuation_db = 20.0 * math.log10(max(low_mag, 1e-12) / raw_low_mag)
    assert attenuation_db == pytest.approx(-14.0, abs=1.5)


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


def test_splice_bypass_spans_edge_middle_and_validation(tmp_path: Path) -> None:
    sr = audio_cleanup.SAMPLE_RATE
    n = sr  # 1.0 s
    # Constant DC-like levels make exact envelope checking deterministic:
    # cleaned = 0.0, raw = 0.5 -> mixed equals 0.5 * weight.
    raw = _write_test_flac(tmp_path / "raw.flac", np.full(n, 0.5, dtype=np.float32), sample_rate=sr)
    cleaned = _write_test_flac(tmp_path / "cleaned.flac", np.zeros(n, dtype=np.float32), sample_rate=sr)

    # Edge span starting at t=0 (0.0 -> 0.25s) plus middle span (0.55 -> 0.80s) with 0.10s crossfade.
    dst = tmp_path / "spliced.flac"
    out = audio_cleanup.splice_bypass_spans(
        raw,
        cleaned,
        dst,
        [(0.0, 0.25), (0.55, 0.80)],
        crossfade_s=0.10,
        raw_gain_db=0.0,
        sample_rate=sr,
    )
    assert out == str(dst)
    mixed = np.asarray(stems._read_f32_mono(str(dst), sample_rate=sr), dtype=np.float64)

    # At t=0.01s (inside leading span), no fade-in attenuation -> full raw amplitude ~0.5
    assert mixed[int(0.01 * sr)] == pytest.approx(0.5, abs=0.01)
    # At t=0.40s (between spans), pure cleaned -> ~0.0
    assert mixed[int(0.40 * sr)] == pytest.approx(0.0, abs=0.01)
    # At t=0.55s (midpoint of fade-in), raised-cosine hits 0.5 -> 0.25 amplitude, with no step jump
    mid_in = int(0.55 * sr)
    assert mixed[mid_in] == pytest.approx(0.25, abs=0.02)
    assert abs(mixed[mid_in + 1] - mixed[mid_in]) < 0.01
    # At t=0.675s (centre of middle span), full raw amplitude ~0.5
    assert mixed[int(0.675 * sr)] == pytest.approx(0.5, abs=0.01)
    # At t=0.95s (after middle span), pure cleaned -> ~0.0
    assert mixed[int(0.95 * sr)] == pytest.approx(0.0, abs=0.01)

    # Short span where fade-in and fade-out overlap + out-of-range span ignored
    short_dst = tmp_path / "short_splice.flac"
    audio_cleanup.splice_bypass_spans(
        raw, cleaned, short_dst, [(0.45, 0.49), (2.0, 3.0)], crossfade_s=0.20, sample_rate=sr
    )
    short_mixed = np.asarray(stems._read_f32_mono(str(short_dst), sample_rate=sr), dtype=np.float64)
    # Outside the fade window ([0.35s..0.59s]), pure cleaned (~0.0)
    assert short_mixed[int(0.20 * sr)] == pytest.approx(0.0, abs=0.01)
    assert short_mixed[int(0.80 * sr)] == pytest.approx(0.0, abs=0.01)
    # At the midpoint (0.47s), symmetric overlapping raised-cosine halves peak cleanly without any step jump
    assert short_mixed[int(0.47 * sr)] > 0.15
    assert float(np.max(np.abs(np.diff(short_mixed)))) < 0.01

    # Mismatched track lengths raise a clear ValueError rather than silently truncating
    shorter = _write_test_flac(tmp_path / "shorter.flac", np.zeros(n // 2, dtype=np.float32), sample_rate=sr)
    with pytest.raises(ValueError, match="must match in length"):
        audio_cleanup.splice_bypass_spans(raw, shorter, dst, [(0.0, 0.1)], sample_rate=sr)

    # Validation errors
    with pytest.raises(ValueError, match="crossfade_s"):
        audio_cleanup.splice_bypass_spans(raw, cleaned, dst, [(0.0, 0.1)], crossfade_s=-0.1)
    with pytest.raises(ValueError, match="raw_gain_db"):
        audio_cleanup.splice_bypass_spans(raw, cleaned, dst, [(0.0, 0.1)], raw_gain_db=float("nan"))
    with pytest.raises(ValueError, match="sample_rate"):
        audio_cleanup.splice_bypass_spans(raw, cleaned, dst, [(0.0, 0.1)], sample_rate=0)
    with pytest.raises(ValueError, match="bypass span"):
        audio_cleanup.splice_bypass_spans(raw, cleaned, dst, [(0.5, 0.2)])


def test_build_adaptive_sfx_filter_clamping_disabled_and_validation() -> None:
    # Very quiet floor (-60 dB) clamps gate_hi to gate_min_db (-42 dB)
    low = audio_cleanup.build_adaptive_sfx_filter(-60.0)
    assert "bandreject=f=50:t=q:w=10" in low
    assert "bandreject=f=15625:t=q:w=20" in low
    assert "points=-80/-98|-51/-69|-42/-42|0/0" in low

    # Loud floor (-20 dB) clamps gate_hi to gate_max_db (-34 dB)
    high = audio_cleanup.build_adaptive_sfx_filter(-20.0)
    assert "points=-80/-98|-43/-61|-34/-34|0/0" in high

    # Mid floor (-48 dB) lands at -38 dB between bounds
    mid = audio_cleanup.build_adaptive_sfx_filter(-48.0)
    assert "points=-80/-98|-47/-65|-38/-38|0/0" in mid

    # Very low custom gate keeps compand input points strictly increasing (< gate_lo < gate_hi < 0)
    very_low = audio_cleanup.build_adaptive_sfx_filter(
        -100.0, audio_cleanup.AdaptiveSfxParams(gate_min_db=-90.0, gate_max_db=-85.0)
    )
    assert "points=-109/-127|-99/-117|-90/-90|0/0" in very_low

    # Disabled everything -> anull
    noop = audio_cleanup.build_adaptive_sfx_filter(
        -50.0,
        audio_cleanup.AdaptiveSfxParams(highpass_hz=0.0, lowpass_hz=0.0, notch_hz=(), hiss_attenuation_db=0.0),
    )
    assert noop == "anull"

    with pytest.raises(ValueError, match="noise_floor_db"):
        audio_cleanup.build_adaptive_sfx_filter(float("nan"))
    with pytest.raises(ValueError, match="must be below"):
        audio_cleanup.build_adaptive_sfx_filter(
            -50.0, audio_cleanup.AdaptiveSfxParams(highpass_hz=5000, lowpass_hz=3000)
        )
    with pytest.raises(ValueError, match="knee_above_floor_db"):
        audio_cleanup.build_adaptive_sfx_filter(-50.0, audio_cleanup.AdaptiveSfxParams(knee_above_floor_db=-1.0))
    with pytest.raises(ValueError, match="gate_min_db"):
        audio_cleanup.build_adaptive_sfx_filter(
            -50.0, audio_cleanup.AdaptiveSfxParams(gate_min_db=-30.0, gate_max_db=-40.0)
        )
    with pytest.raises(ValueError, match="transition_width_db"):
        audio_cleanup.build_adaptive_sfx_filter(-50.0, audio_cleanup.AdaptiveSfxParams(transition_width_db=0.0))
    with pytest.raises(ValueError, match="hiss_attenuation_db"):
        audio_cleanup.build_adaptive_sfx_filter(-50.0, audio_cleanup.AdaptiveSfxParams(hiss_attenuation_db=-2.0))


def test_clean_sfx_stem_adaptive_suppresses_hiss_but_keeps_loud_vocals(tmp_path: Path) -> None:
    sr = audio_cleanup.SAMPLE_RATE
    # 1.5 s quiet hiss (-60 dB, well below the -51 dB knee) followed by 1.0 s loud expressive tone (-14 dB).
    # Measure the last 0.5 s of the quiet segment so ffmpeg compand's 0.2 s decay follower has fully settled.
    t_q = np.arange(int(sr * 1.5), dtype=np.float64) / sr
    quiet = (0.0014 * np.sin(2.0 * math.pi * 2_000.0 * t_q)).astype(np.float32)
    t_l = np.arange(sr, dtype=np.float64) / sr
    loud = (0.25 * np.sin(2.0 * math.pi * 700.0 * t_l)).astype(np.float32)
    sig = np.concatenate([quiet, loud])
    src = _write_test_flac(tmp_path / "sfx_raw.flac", sig, sample_rate=sr)
    dst = tmp_path / "sfx_adapt.flac"

    out = audio_cleanup.clean_sfx_stem_adaptive(src, dst, sample_rate=sr)
    assert out == str(dst)
    cleaned = np.asarray(stems._read_f32_mono(str(dst), sample_rate=sr), dtype=np.float64)

    # Settled quiet hiss segment (t=0.9s..1.4s) is attenuated by >5 dB while loud vocal stays near unity
    q0, q1 = int(0.9 * sr), int(1.4 * sr)
    raw_q_db = 20.0 * math.log10(float(np.sqrt(np.mean(quiet[q0:q1] ** 2))) + 1e-12)
    cln_q_db = 20.0 * math.log10(float(np.sqrt(np.mean(cleaned[q0:q1] ** 2))) + 1e-12)
    assert cln_q_db < raw_q_db - 5.0

    # Loud expressive vocal segment passes near 0 dB unity (within 2 dB)
    l0, l1 = int(1.75 * sr), int(2.25 * sr)
    raw_l_db = 20.0 * math.log10(float(np.sqrt(np.mean(loud[sr // 4 : 3 * sr // 4] ** 2))) + 1e-12)
    cln_l_db = 20.0 * math.log10(float(np.sqrt(np.mean(cleaned[l0:l1] ** 2))) + 1e-12)
    assert abs(cln_l_db - raw_l_db) < 2.0

    # Short (<100 ms) clip returns -120 dB floor safely; missing file and bad sample_rate raise cleanly
    tiny = _write_test_flac(tmp_path / "tiny.flac", np.zeros(1_000, dtype=np.float32), sample_rate=sr)
    assert audio_cleanup._measure_noise_floor_db_streaming(str(tiny), sample_rate=sr) == -120.0
    with pytest.raises(RuntimeError, match="measuring noise floor"):
        audio_cleanup._measure_noise_floor_db_streaming(str(tmp_path / "missing.flac"), sample_rate=sr)
    with pytest.raises(ValueError, match="sample_rate"):
        audio_cleanup.clean_sfx_stem_adaptive(src, dst, sample_rate=0)


def test_extract_unassigned_speech_recovers_undiarized_turns(tmp_path: Path) -> None:
    sr = audio_cleanup.SAMPLE_RATE
    n = sr
    # Speech stem has speaker 1 in first half (0.3), quiet undiarized speech in middle (0.15), speaker 2 at end (0.2)
    speech = np.zeros(n, dtype=np.float32)
    spk1 = np.zeros(n, dtype=np.float32)
    spk2 = np.zeros(n, dtype=np.float32)
    spk1[: n // 3] = 0.3
    spk2[2 * n // 3 :] = 0.2
    speech[:] = spk1 + spk2
    speech[n // 3 : 2 * n // 3] = 0.15

    sp_p = _write_test_flac(tmp_path / "speech.flac", speech, sample_rate=sr)
    s1_p = _write_test_flac(tmp_path / "s1.flac", spk1, sample_rate=sr)
    s2_p = _write_test_flac(tmp_path / "s2.flac", spk2, sample_rate=sr)
    dst = tmp_path / "unassigned.flac"

    out = audio_cleanup.extract_unassigned_speech(sp_p, [s1_p, s2_p], dst, sample_rate=sr)
    assert out == str(dst)
    res = np.asarray(stems._read_f32_mono(str(dst), sample_rate=sr), dtype=np.float64)
    assert res[n // 6] == pytest.approx(0.0, abs=0.01)
    assert res[n // 2] == pytest.approx(0.15, abs=0.01)
    assert res[5 * n // 6] == pytest.approx(0.0, abs=0.01)

    shorter = _write_test_flac(tmp_path / "short.flac", np.zeros(n // 2, dtype=np.float32), sample_rate=sr)
    with pytest.raises(ValueError, match="does not match speech stem"):
        audio_cleanup.extract_unassigned_speech(sp_p, [shorter], dst, sample_rate=sr)
    with pytest.raises(ValueError, match="sample_rate"):
        audio_cleanup.extract_unassigned_speech(sp_p, [], dst, sample_rate=0)
