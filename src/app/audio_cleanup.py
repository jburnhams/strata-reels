"""Archival / VHS audio cleanup and diagnostics for separated stems.

Digitised linear VHS soundtracks share four recurring faults even after neural stem separation (`mossformer2-sep`):
1. **Mains hum** (50 Hz PAL / 60 Hz NTSC) and sub-bass tape transport rumble below ~80 Hz.
2. **CRT / horizontal scanline whine** (15.625 kHz on PAL, 15.734 kHz on NTSC), which leaks through speech separators.
3. **Tape hiss carried by the ambient `sfx` stem**: mixing `sfx` near unity brings back >10 dB of 4-12 kHz hiss,
   while flat `-14 dB` attenuation suppresses expressive vocalisations (children's shrieks, singing, laughter) that
   `mossformer2-sep` routes into `sfx`.
4. **Camcorder AGC squashing & diarizer dropouts**: gentle downward expansion restores natural liveliness, while
   keeping un-diarized residual speech (`extract_unassigned_speech`) prevents quiet speech between diarization turns
   from being muted to dead silence.

Preferred automatic ("auto-clean") archival restoration pipeline (zero manual bypass timestamps):
- **Speech path**: clean per-speaker stems (`clean_speech_stem`) + extract & clean un-diarized residual speech
  (`extract_unassigned_speech` -> `clean_speech_stem`), boost quiet speakers and unassigned speech, then run
  `strata-models` `denoise-audio` with `model="mossformer2-se-48k"`, `atten_lim_db=12.0`, `finish="none"`, `lufs=None`
  on the **speech mix only** (never on `sfx`, and avoid `finish="strata360"` / `speechnorm` here because it over-boosts
  loud speech relative to `sfx`, and avoid generative `resemble-enhance` which distorts/invents archival voices).
- **Ambient `sfx` path**: run `clean_sfx_stem_adaptive` (PAL hum/whine notches + soft-knee downward expander keyed to
  `sfx`'s own noise floor). Steady tape hiss drops ~18 dB while loud expressive vocalisations in `sfx` pass at 0 dB
  unity automatically.
- **Recombine & loudness-match**: mix denoised speech + adaptive `sfx` at unity, then loudness-match to target LUFS.

All filtergraphs are pure strings (`build_speech_filter`, `build_sfx_filter`, `build_adaptive_sfx_filter`) executed
through `strata_python.media`'s `ffmpeg`, writing lossless 24-bit 48 kHz FLACs atomically so cleaned stems drop
straight into `strata_python.render.AudioStem`.
"""

from __future__ import annotations

import array
import dataclasses
import math
import os
import re
import subprocess
import tempfile

import numpy as np
from numpy.typing import NDArray
from strata_python import media

SAMPLE_RATE = 48_000
CLEAN_TIMEOUT_S = 120.0
MEASURE_TIMEOUT_S = 60.0
# Preferred speech denoiser for archival VHS speech-only mixes (preserves real voice identity;
# 12 dB cap prevents hard-gating quiet voices or melodic speech).
DEFAULT_DENOISE_MODEL = "mossformer2-se-48k"
DEFAULT_DENOISE_ATTEN_LIM_DB = 12.0

_INTEGRATED_RE = re.compile(r"\bI:\s*(-?\d+(?:\.\d+)?)\s*LUFS\b")
_LRA_RE = re.compile(r"\bLRA:\s*(\d+(?:\.\d+)?)\s*LU\b")
_PEAK_RE = re.compile(r"\bPeak:\s*(-?\d+(?:\.\d+)?)\s*dBFS\b")


@dataclasses.dataclass(frozen=True)
class AudioCleanupParams:
    """DSP settings for cleaning a separated VHS/archival speech or per-speaker stem."""

    highpass_hz: float = 80.0
    lowpass_hz: float = 12_000.0
    notch_hz: tuple[float, ...] = (50.0, 15_625.0)
    presence_hz: float = 3_200.0
    presence_db: float = 2.0
    presence_q: float = 1.2
    expand_dynamics: bool = True
    expand_intensity: float = 1.2


@dataclasses.dataclass(frozen=True)
class SfxCleanupParams:
    """DSP settings for fixed band-limiting and attenuation of an ambient `sfx` stem."""

    highpass_hz: float = 120.0
    lowpass_hz: float = 3_500.0
    gain_db: float = -14.0


@dataclasses.dataclass(frozen=True)
class AdaptiveSfxParams:
    """DSP settings for adaptive downward expansion of an ambient `sfx` stem (preferred auto-clean route).

    Why: `mossformer2-sep` routes expressive vocalisations (children's shrieks, singing, laughter) into `sfx`.
    Steady VHS tape hiss sits near the noise floor (<-50 dB) while expressive vocalisations sit 15-30 dB higher.
    A soft-knee downward expander keyed to `sfx`'s measured noise floor pushes steady hiss down by `hiss_attenuation_db`
    while passing expressive moments at 0 dB unity automatically — no manual bypass spans required.
    """

    highpass_hz: float = 80.0
    lowpass_hz: float = 12_000.0
    notch_hz: tuple[float, ...] = (50.0, 15_625.0)
    knee_above_floor_db: float = 10.0
    gate_min_db: float = -42.0
    gate_max_db: float = -34.0
    transition_width_db: float = 9.0
    hiss_attenuation_db: float = 18.0


@dataclasses.dataclass(frozen=True)
class AudioDiagnostics:
    """Measured loudness, dynamics, noise floor, and PAL/VHS tonal artifact prominence of an audio clip."""

    lufs: float | None
    lra_lu: float | None
    true_peak_dbfs: float | None
    noise_floor_db: float
    snr_db: float
    hum_50hz_db: float
    whine_15625hz_db: float


def _validate_freq(name: str, value: float) -> None:
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(f"{name} must be a non-negative finite frequency in Hz, got {value!r}")


def build_speech_filter(params: AudioCleanupParams = AudioCleanupParams()) -> str:
    """Build the ffmpeg `-af` filtergraph for cleaning a VHS speech or per-speaker stem."""
    _validate_freq("highpass_hz", params.highpass_hz)
    _validate_freq("lowpass_hz", params.lowpass_hz)
    _validate_freq("presence_hz", params.presence_hz)
    if params.highpass_hz > 0 and params.lowpass_hz > 0 and params.highpass_hz >= params.lowpass_hz:
        raise ValueError(f"highpass_hz ({params.highpass_hz}) must be below lowpass_hz ({params.lowpass_hz})")
    if not math.isfinite(params.presence_q) or params.presence_q <= 0.0:
        raise ValueError(f"presence_q must be positive, got {params.presence_q!r}")
    if not math.isfinite(params.presence_db):
        raise ValueError(f"presence_db must be finite, got {params.presence_db!r}")
    if not math.isfinite(params.expand_intensity) or params.expand_intensity < 0.0 or params.expand_intensity > 10.0:
        raise ValueError(f"expand_intensity must be in [0, 10], got {params.expand_intensity!r}")

    chain: list[str] = []
    if params.highpass_hz > 0.0:
        chain.append(f"highpass=f={params.highpass_hz:g}:poles=2")
    for hz in params.notch_hz:
        _validate_freq("notch_hz", hz)
        if hz > 0.0:
            q = 20 if hz >= 1_000.0 else 10
            chain.append(f"bandreject=f={hz:g}:t=q:w={q}")
    if params.lowpass_hz > 0.0:
        chain.append(f"lowpass=f={params.lowpass_hz:g}:poles=2")
    if params.presence_db != 0.0 and params.presence_hz > 0.0:
        chain.append(f"equalizer=f={params.presence_hz:g}:t=q:w={params.presence_q:g}:g={params.presence_db:g}")
    if params.expand_dynamics:
        # Gentle downward expansion below -48 dB pushes residual pause floor down by ~8 dB without chopping speech.
        chain.append("compand=attacks=0.015:decays=0.18:soft-knee=6:points=-80/-90|-48/-56|-36/-36|0/0")
        if params.expand_intensity > 0.0:
            chain.append(f"crystalizer=i={params.expand_intensity:g}:c=true")
    return ",".join(chain) if chain else "anull"


def build_sfx_filter(params: SfxCleanupParams = SfxCleanupParams()) -> str:
    """Build the ffmpeg `-af` filtergraph for band-limiting and attenuating a VHS `sfx` stem."""
    _validate_freq("highpass_hz", params.highpass_hz)
    _validate_freq("lowpass_hz", params.lowpass_hz)
    if params.highpass_hz > 0 and params.lowpass_hz > 0 and params.highpass_hz >= params.lowpass_hz:
        raise ValueError(f"highpass_hz ({params.highpass_hz}) must be below lowpass_hz ({params.lowpass_hz})")
    if not math.isfinite(params.gain_db):
        raise ValueError(f"gain_db must be finite, got {params.gain_db!r}")
    chain: list[str] = []
    if params.highpass_hz > 0.0:
        chain.append(f"highpass=f={params.highpass_hz:g}:poles=2")
    if params.lowpass_hz > 0.0:
        chain.append(f"lowpass=f={params.lowpass_hz:g}:poles=2")
    if params.gain_db != 0.0:
        chain.append(f"volume={params.gain_db:g}dB")
    return ",".join(chain) if chain else "anull"


def clean_audio_file(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    af: str,
    sample_rate: int = SAMPLE_RATE,
) -> str:
    """Apply ffmpeg audio filtergraph `af` to `src` and write a lossless 24-bit FLAC atomically to `dst`."""
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate!r}")
    src_path = os.fspath(src)
    dst_path = os.fspath(dst)
    parent = os.path.dirname(os.path.abspath(dst_path))
    os.makedirs(parent, exist_ok=True)
    exe = media.tool("ffmpeg")
    fd, tmp = tempfile.mkstemp(prefix=".clean-", suffix=".flac", dir=parent)
    os.close(fd)
    try:
        cmd = [
            exe,
            "-y",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            src_path,
            "-vn",
            "-af",
            af,
            "-ar",
            str(sample_rate),
            "-c:a",
            "flac",
            "-sample_fmt",
            "s32",
            "-bits_per_raw_sample",
            "24",
            tmp,
        ]
        subprocess.run(cmd, check=True, timeout=CLEAN_TIMEOUT_S)  # noqa: S603 - fixed ffmpeg argv
        os.replace(tmp, dst_path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return dst_path


def clean_speech_stem(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    params: AudioCleanupParams = AudioCleanupParams(),
    sample_rate: int = SAMPLE_RATE,
) -> str:
    """Clean a separated speech or per-speaker stem using `AudioCleanupParams`."""
    return clean_audio_file(src, dst, af=build_speech_filter(params), sample_rate=sample_rate)


def clean_sfx_stem(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    params: SfxCleanupParams = SfxCleanupParams(),
    sample_rate: int = SAMPLE_RATE,
) -> str:
    """Band-limit an ambient `sfx` stem using `SfxCleanupParams`."""
    return clean_audio_file(src, dst, af=build_sfx_filter(params), sample_rate=sample_rate)


def _decode_f32_mono(path: str, *, sample_rate: int = SAMPLE_RATE) -> NDArray[np.float32]:
    exe = media.tool("ffmpeg")
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=MEASURE_TIMEOUT_S, check=True)  # noqa: S603 - fixed argv
    buf = array.array("f")
    buf.frombytes(proc.stdout)
    return np.asarray(buf, dtype=np.float32)


def _band_db(psd: NDArray[np.float64], freqs: NDArray[np.float64], f_lo: float, f_hi: float) -> float:
    selected = psd[(freqs >= f_lo) & (freqs <= f_hi)]
    if selected.size == 0:
        return -180.0
    return 10.0 * math.log10(float(np.mean(selected)) + 1e-18)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    pos = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def measure_diagnostics(
    path: str | os.PathLike[str],
    *,
    start: float = 0.0,
    duration: float | None = None,
) -> AudioDiagnostics:
    """Measure loudness (LUFS/LRA/TruePeak), 100 ms noise floor/SNR, and 50 Hz / 15.625 kHz artifact prominence."""
    src_path = os.fspath(path)
    exe = media.tool("ffmpeg")
    cmd: list[str] = [exe, "-nostdin", "-hide_banner", "-v", "info"]
    if start > 0.0:
        cmd += ["-ss", f"{start:.4f}"]
    if duration is not None and duration > 0.0:
        cmd += ["-t", f"{duration:.4f}"]
    cmd += ["-i", src_path, "-vn", "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"]
    proc = subprocess.run(  # noqa: S603 - fixed ffmpeg argv
        cmd,
        capture_output=True,
        text=True,
        timeout=MEASURE_TIMEOUT_S,
        check=False,
    )
    stderr = proc.stderr or ""
    i_matches = _INTEGRATED_RE.findall(stderr)
    lra_matches = _LRA_RE.findall(stderr)
    tp_matches = _PEAK_RE.findall(stderr)

    lufs: float | None = None
    if i_matches:
        val = float(i_matches[-1])
        if math.isfinite(val) and val > -69.5:
            lufs = round(val, 2)
    lra = round(float(lra_matches[-1]), 2) if lra_matches else None
    tp = round(float(tp_matches[-1]), 2) if tp_matches else None

    raw = _decode_f32_mono(src_path, sample_rate=SAMPLE_RATE)
    i0 = max(0, round(start * SAMPLE_RATE))
    i1 = len(raw) if duration is None else min(len(raw), i0 + round(duration * SAMPLE_RATE))
    x = raw[i0:i1]
    if len(x) < 4_800:
        return AudioDiagnostics(
            lufs=lufs,
            lra_lu=lra,
            true_peak_dbfs=tp,
            noise_floor_db=-120.0,
            snr_db=0.0,
            hum_50hz_db=0.0,
            whine_15625hz_db=0.0,
        )

    frame = SAMPLE_RATE // 10  # 100 ms frames
    trimmed = x[: (len(x) // frame) * frame].reshape(-1, frame).astype(np.float64)
    frame_rms = np.sqrt(np.mean(trimmed * trimmed, axis=1) + 1e-12)
    sorted_db = sorted(float(v) for v in (20.0 * np.log10(frame_rms)))
    p10 = _percentile(sorted_db, 10.0)
    p90 = _percentile(sorted_db, 90.0)

    nfft = 16_384
    if len(x) >= nfft:
        win = np.hanning(nfft)
        psd = np.zeros(nfft // 2 + 1, dtype=np.float64)
        step = nfft // 2
        count = 0
        for off in range(0, len(x) - nfft + 1, step):
            spec = np.abs(np.fft.rfft(x[off : off + nfft] * win)) ** 2
            psd += spec
            count += 1
        psd /= max(1, count)
        freqs = np.fft.rfftfreq(nfft, 1.0 / SAMPLE_RATE)
        hum50 = round(_band_db(psd, freqs, 47.0, 53.0) - _band_db(psd, freqs, 65.0, 85.0), 1)
        whine = round(_band_db(psd, freqs, 15_550.0, 15_700.0) - _band_db(psd, freqs, 14_500.0, 15_300.0), 1)
    else:
        hum50 = 0.0
        whine = 0.0

    return AudioDiagnostics(
        lufs=lufs,
        lra_lu=lra,
        true_peak_dbfs=tp,
        noise_floor_db=round(p10, 1),
        snr_db=round(max(0.0, p90 - p10), 1),
        hum_50hz_db=hum50,
        whine_15625hz_db=whine,
    )


def _write_flac_mono_f32(samples: NDArray[np.float32], dst: str, *, sample_rate: int = SAMPLE_RATE) -> str:
    parent = os.path.dirname(os.path.abspath(dst))
    os.makedirs(parent, exist_ok=True)
    exe = media.tool("ffmpeg")
    fd, tmp = tempfile.mkstemp(prefix=".splice-", suffix=".flac", dir=parent)
    os.close(fd)
    try:
        cmd = [
            exe,
            "-y",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "f32le",
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-c:a",
            "flac",
            "-sample_fmt",
            "s32",
            "-bits_per_raw_sample",
            "24",
            tmp,
        ]
        subprocess.run(cmd, input=samples.astype(np.float32, copy=False).tobytes(), check=True, timeout=CLEAN_TIMEOUT_S)  # noqa: S603 - fixed argv
        os.replace(tmp, dst)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return dst


def splice_bypass_spans(
    raw_path: str | os.PathLike[str],
    cleaned_path: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    bypass_spans: list[tuple[float, float]],
    *,
    crossfade_s: float = 0.30,
    raw_gain_db: float = 0.0,
    sample_rate: int = SAMPLE_RATE,
) -> str:
    """Splice `raw_path` back into `cleaned_path` over `bypass_spans` `[(start_s, end_s), ...]` with cosine crossfades.

    Gotchas & why this exists:
    - Neural speech separators (`mossformer2-sep`) classify non-speech vocalisations — children's shrieks, laughter,
      singing, cheering — into the `sfx` stem. When `sfx` is attenuated by -12 to -14 dB to suppress VHS tape hiss,
      those expressive moments disappear along with the hiss.
    - Passing a lightly notched raw track (e.g. hum + PAL whine notches only, no stem attenuation) as `raw_path` and
      splicing it back over just the affected timestamps restores those moments while keeping the cleaned + diarized
      voice-boosted mix everywhere else.
    - Edge spans (`start_s == 0.0` or `end_s >= duration`) intentionally skip the fade-in / fade-out ramp on the
      clamped edge so a sound right at `t = 0` is not dimmed.
    - Each span builds its own raised-cosine `[0, 1]` envelope before taking `np.maximum` across spans, so both
      isolated and overlapping bypass spans transition smoothly without step discontinuities or clicks.
    """
    if crossfade_s < 0.0 or not math.isfinite(crossfade_s):
        raise ValueError(f"crossfade_s must be non-negative and finite, got {crossfade_s!r}")
    if not math.isfinite(raw_gain_db):
        raise ValueError(f"raw_gain_db must be finite, got {raw_gain_db!r}")
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate!r}")
    for start_s, end_s in bypass_spans:
        if end_s <= start_s or start_s < 0.0:
            raise ValueError(f"bypass span must satisfy 0 <= start < end, got ({start_s}, {end_s})")

    raw_buf = _decode_f32_mono(os.fspath(raw_path), sample_rate=sample_rate)
    clean_buf = _decode_f32_mono(os.fspath(cleaned_path), sample_rate=sample_rate)
    if abs(len(raw_buf) - len(clean_buf)) > 1:
        raise ValueError(
            f"raw and cleaned audio tracks must match in length (got {len(raw_buf)} vs {len(clean_buf)} samples)"
        )
    n = min(len(raw_buf), len(clean_buf))
    if n == 0:
        raise ValueError("cannot splice empty audio track")

    raw_scale = float(10.0 ** (raw_gain_db / 20.0))
    # Weight array `w` in [0, 1]: 0.0 = cleaned track, 1.0 = raw bypass track.
    weights = np.zeros(n, dtype=np.float32)
    half_xf = round((crossfade_s / 2.0) * sample_rate)
    for start_s, end_s in bypass_spans:
        i0 = max(0, min(n, round(start_s * sample_rate)))
        i1 = max(i0, min(n, round(end_s * sample_rate)))
        if i1 <= i0:
            continue

        # Allocate only the local window `[win0, win1]` touched by this span (O(span_len), not O(track_len)),
        # so multi-hour archival tapes with dozens of bypass spans never churn gigabytes of temporaries.
        win0 = max(0, i0 - half_xf) if (half_xf > 0 and i0 > 0) else i0
        win1 = min(n, i1 + half_xf) if (half_xf > 0 and i1 < n) else i1
        span_w = np.zeros(win1 - win0, dtype=np.float32)
        in_end = i0 - win0
        out_start = i1 - win0
        if half_xf > 0:
            # Fade in straddling `i0` (skip when span starts right at t = 0).
            if i0 > 0:
                f0 = max(0, i0 - half_xf) - win0
                f1 = min(i1, i0 + half_xf) - win0
                if f1 > f0:
                    t = np.linspace(0.0, 1.0, f1 - f0, dtype=np.float32)
                    span_w[f0:f1] = 0.5 * (1.0 - np.cos(np.pi * t))
                    in_end = f1
            # Fade out straddling `i1` (skip when span runs all the way to the end).
            if i1 < n:
                f0 = max(i0, i1 - half_xf) - win0
                f1 = min(n, i1 + half_xf) - win0
                if f1 > f0:
                    t = np.linspace(0.0, 1.0, f1 - f0, dtype=np.float32)
                    ramp = 0.5 * (1.0 + np.cos(np.pi * t))
                    # When a short span's fade-in and fade-out overlap, multiply the two halves cleanly.
                    existing = span_w[f0:f1]
                    combined = ramp.copy()
                    mask = existing > 0.0
                    combined[mask] = existing[mask] * ramp[mask]
                    span_w[f0:f1] = combined
                    out_start = f0
        if out_start > in_end:
            span_w[in_end:out_start] = 1.0
        np.maximum(weights[win0:win1], span_w, out=weights[win0:win1])

    mixed = ((1.0 - weights) * clean_buf[:n] + weights * (raw_buf[:n] * raw_scale)).astype(np.float32)
    return _write_flac_mono_f32(mixed, os.fspath(dst), sample_rate=sample_rate)


def build_adaptive_sfx_filter(noise_floor_db: float, params: AdaptiveSfxParams = AdaptiveSfxParams()) -> str:
    """Build the ffmpeg `-af` filtergraph for adaptive downward expansion of a VHS `sfx` stem.

    Notches PAL hum/scanline whine and applies a soft-knee downward expander whose unity threshold sits
    `knee_above_floor_db` above `noise_floor_db` (clamped to `[gate_min_db, gate_max_db]`), pushing steady
    tape hiss down by `hiss_attenuation_db` while letting loud expressive events pass at 0 dB unity.
    """
    if not math.isfinite(noise_floor_db):
        raise ValueError(f"noise_floor_db must be finite, got {noise_floor_db!r}")
    _validate_freq("highpass_hz", params.highpass_hz)
    _validate_freq("lowpass_hz", params.lowpass_hz)
    if params.highpass_hz > 0 and params.lowpass_hz > 0 and params.highpass_hz >= params.lowpass_hz:
        raise ValueError(f"highpass_hz ({params.highpass_hz}) must be below lowpass_hz ({params.lowpass_hz})")
    if not math.isfinite(params.knee_above_floor_db) or params.knee_above_floor_db < 0.0:
        raise ValueError(f"knee_above_floor_db must be non-negative, got {params.knee_above_floor_db!r}")
    if (
        not math.isfinite(params.gate_min_db)
        or not math.isfinite(params.gate_max_db)
        or params.gate_min_db > params.gate_max_db
        or params.gate_max_db >= 0.0
    ):
        raise ValueError(f"gate_min_db ({params.gate_min_db!r}) must be <= gate_max_db ({params.gate_max_db!r}) < 0")
    if not math.isfinite(params.transition_width_db) or params.transition_width_db <= 0.0:
        raise ValueError(f"transition_width_db must be positive, got {params.transition_width_db!r}")
    if not math.isfinite(params.hiss_attenuation_db) or params.hiss_attenuation_db < 0.0:
        raise ValueError(f"hiss_attenuation_db must be non-negative, got {params.hiss_attenuation_db!r}")

    gate_hi = max(params.gate_min_db, min(params.gate_max_db, round(noise_floor_db + params.knee_above_floor_db, 1)))
    gate_lo = round(gate_hi - params.transition_width_db, 1)
    att_lo = round(gate_lo - params.hiss_attenuation_db, 1)
    # Keep compand input coordinates strictly increasing (`floor_in < gate_lo < gate_hi < 0`) even for very low gates.
    floor_in = min(-80.0, round(gate_lo - 10.0, 1))
    floor_out = round(floor_in - params.hiss_attenuation_db, 1)

    chain: list[str] = []
    if params.highpass_hz > 0.0:
        chain.append(f"highpass=f={params.highpass_hz:g}:poles=2")
    for hz in params.notch_hz:
        _validate_freq("notch_hz", hz)
        if hz > 0.0:
            q = 20 if hz >= 1_000.0 else 10
            chain.append(f"bandreject=f={hz:g}:t=q:w={q}")
    if params.lowpass_hz > 0.0:
        chain.append(f"lowpass=f={params.lowpass_hz:g}:poles=2")
    if params.hiss_attenuation_db > 0.0:
        chain.append(
            f"compand=attacks=0.01:decays=0.20:soft-knee=6:"
            f"points={floor_in:g}/{floor_out:g}|{gate_lo:g}/{att_lo:g}|{gate_hi:g}/{gate_hi:g}|0/0"
        )
    return ",".join(chain) if chain else "anull"


def _measure_noise_floor_db_streaming(path: str, *, sample_rate: int = SAMPLE_RATE) -> float:
    """Stream 100 ms mono f32 chunks from ffmpeg to measure the p10 RMS noise floor in O(1) memory."""
    exe = media.tool("ffmpeg")
    frame = max(1, sample_rate // 10)  # 100 ms frames
    chunk_bytes = frame * 4  # f32le = 4 bytes/sample
    proc = subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            path,
            "-vn",
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-f",
            "f32le",
            "pipe:1",
        ],
        stdout=subprocess.PIPE,
    )
    frame_dbs: list[float] = []
    try:
        out = proc.stdout
        if out is None:  # pragma: no cover - PIPE always attached
            raise RuntimeError("failed to attach ffmpeg stdout pipe")
        while True:
            buf = out.read(chunk_bytes)
            if len(buf) < chunk_bytes:
                break
            arr = array.array("f")
            arr.frombytes(buf)
            samples = np.asarray(arr, dtype=np.float64)
            rms = float(np.sqrt(np.mean(samples * samples) + 1e-12))
            frame_dbs.append(20.0 * math.log10(rms))
        out.close()
        if proc.wait(timeout=MEASURE_TIMEOUT_S) != 0:
            raise RuntimeError(f"ffmpeg failed while measuring noise floor of {path}")
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        raise
    if not frame_dbs:
        return -120.0
    frame_dbs.sort()
    return round(_percentile(frame_dbs, 10.0), 1)


def clean_sfx_stem_adaptive(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    params: AdaptiveSfxParams = AdaptiveSfxParams(),
    sample_rate: int = SAMPLE_RATE,
) -> str:
    """Stream-measure `src`'s noise floor in O(1) memory and clean it with `build_adaptive_sfx_filter`."""
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate!r}")
    noise_floor_db = _measure_noise_floor_db_streaming(os.fspath(src), sample_rate=sample_rate)
    return clean_audio_file(
        src,
        dst,
        af=build_adaptive_sfx_filter(noise_floor_db, params),
        sample_rate=sample_rate,
    )


def extract_unassigned_speech(
    speech_path: str | os.PathLike[str],
    speaker_paths: list[str | os.PathLike[str]],
    dst: str | os.PathLike[str],
    *,
    sample_rate: int = SAMPLE_RATE,
) -> str:
    """Write `speech_path - sum(speaker_paths)` as a 24-bit FLAC so quiet speech missed by diarization is never muted.

    Gotcha: per-speaker stems (`S1`, `S2`, ...) are masked to diarized turns; any quiet speech between turns is
    dropped to -inf dB silence unless this residual stem is extracted, cleaned, and mixed back in (typically with
    the quietest speaker's boost, since quietness is usually why the diarizer missed the turn).
    """
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate!r}")
    speech_buf = _decode_f32_mono(os.fspath(speech_path), sample_rate=sample_rate).copy()
    n = len(speech_buf)
    if n == 0:
        raise ValueError("cannot extract unassigned speech from empty speech stem")
    for sp_path in speaker_paths:
        spk_buf = _decode_f32_mono(os.fspath(sp_path), sample_rate=sample_rate)
        if abs(len(spk_buf) - n) > 1:
            raise ValueError(
                f"speaker stem {os.fspath(sp_path)!r} length ({len(spk_buf)}) does not match speech stem ({n})"
            )
        m = min(n, len(spk_buf))
        speech_buf[:m] -= spk_buf[:m]
    return _write_flac_mono_f32(speech_buf, os.fspath(dst), sample_rate=sample_rate)
