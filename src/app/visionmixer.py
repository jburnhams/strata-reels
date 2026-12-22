"""Multi-camera beat-synced vision mixer timeline filter (`visionmixer`).

Sits above all aligned video lanes on a timeline and chooses which camera(s) to show at each moment — full-screen,
equal split-screen, or weighted hero + smaller tiles — cutting on musical beats (BPM-scaled by `cut_rate`) while
avoiding mid-word speech cuts, prioritising per-source 1-5 moment ratings, detected faces, and frame motion, cropping
each tile around its faces/motion (zooming tighter on smaller tiles), and boosting each on-screen video's audio
proportionally to its on-screen area share.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import logging
import math
import os
import random
import struct
import subprocess
import tempfile
import zlib
from collections.abc import Sequence
from fractions import Fraction
from typing import Any, TypeAlias, cast

import numpy as np
from numpy.typing import NDArray
from pydantic import Field
from sqlalchemy.orm import Session
from strata_python import media, mediatime
from strata_python.contracts import ApiModel
from strata_python.effects import camera as cam_fx
from strata_python.grade import Look
from strata_python.search import anneal_state

from app import people, ratings, settings, shots, speech, timeline_doc
from app.models import Source

NAME = "visionmixer"
log = logging.getLogger(__name__)
_np: Any = np  # numpy 2.x overloads have partially-unknown stub signatures under pyright strict

_TileSpec: TypeAlias = tuple[int, tuple[float, float, float, float], str, "RectOut", float]
_LayoutEval: TypeAlias = tuple[float, frozenset[str], list[_TileSpec]]
_Seg: TypeAlias = tuple[int, int, str, tuple[int, ...]]

_DEFAULTS: dict[str, Any] = {
    "cut_rate": 1.0,
    "normalize_scores": True,
    "layout_mode": "auto",
    "max_simultaneous": 16,
    "audio_boost_db": 4.0,
    "face_zoom": 0.7,
    "speech_guard": 0.8,
    "rating_weight": 1.0,
    "motion_weight": 0.5,
    "dynamic_motion": 0.65,
    "pip_theme": "classic",
    "festive_flair": "none",
}

SCHEMA: list[dict[str, object]] = [
    {
        "name": "cut_rate",
        "label": "Cut frequency",
        "kind": "float",
        "default": 1.0,
        "min": 0.25,
        "max": 3.0,
        "step": 0.05,
        "unit": "x",
        "choices": [],
        "help": "Scales cut cadence relative to the music BPM — faster music still cuts faster.",
        "group": "Timing",
    },
    {
        "name": "speech_guard",
        "label": "Avoid cutting mid-word",
        "kind": "float",
        "default": 0.8,
        "min": 0.0,
        "max": 1.0,
        "step": 0.05,
        "unit": "",
        "choices": [],
        "help": "Penalises cuts that land inside an active transcribed word.",
        "group": "Timing",
    },
    {
        "name": "normalize_scores",
        "label": "Normalise scores per video",
        "kind": "bool",
        "default": True,
        "min": None,
        "max": None,
        "step": None,
        "unit": "",
        "choices": [],
        "help": "Balances screentime per person across clips (after cropping) so everyone gets a similar minimum share.",
        "group": "Selection",
    },
    {
        "name": "rating_weight",
        "label": "Rating priority",
        "kind": "float",
        "default": 1.0,
        "min": 0.0,
        "max": 2.0,
        "step": 0.1,
        "unit": "",
        "choices": [],
        "help": "Weight of per-source 1-5 moment ratings when selecting cameras.",
        "group": "Selection",
    },
    {
        "name": "motion_weight",
        "label": "Motion priority",
        "kind": "float",
        "default": 0.5,
        "min": 0.0,
        "max": 2.0,
        "step": 0.1,
        "unit": "",
        "choices": [],
        "help": "Weight of detected frame motion alongside faces and ratings.",
        "group": "Selection",
    },
    {
        "name": "layout_mode",
        "label": "Layout mode",
        "kind": "choice",
        "default": "auto",
        "min": None,
        "max": None,
        "step": None,
        "unit": "",
        "choices": ["auto", "single", "split", "weighted", "pip", "diagonal", "bento"],
        "help": "Full screen (single), equal grid (split), hero + side tiles (weighted), picture-in-picture (pip), diagonal split (diagonal), L-frame bento (bento), or automatic mix.",
        "group": "Layout",
    },
    {
        "name": "max_simultaneous",
        "label": "Max videos on screen",
        "kind": "int",
        "default": 16,
        "min": 1,
        "max": 16,
        "step": 1,
        "unit": "",
        "choices": [],
        "help": "Maximum number of cameras shown simultaneously (up to all stacked videos).",
        "group": "Layout",
    },
    {
        "name": "face_zoom",
        "label": "Face & motion crop",
        "kind": "float",
        "default": 0.7,
        "min": 0.0,
        "max": 1.0,
        "step": 0.05,
        "unit": "",
        "choices": [],
        "help": "How tightly to crop onto faces and active motion, zooming closer on smaller tiles.",
        "group": "Framing",
    },
    {
        "name": "audio_boost_db",
        "label": "On-screen audio boost",
        "kind": "float",
        "default": 4.0,
        "min": 0.0,
        "max": 12.0,
        "step": 0.5,
        "unit": "dB",
        "choices": [],
        "help": "Audio boost for a full-screen video, scaled proportionally by on-screen area when multiple show.",
        "group": "Audio",
    },
    {
        "name": "dynamic_motion",
        "label": "Pan, zoom & shape morph",
        "kind": "float",
        "default": 0.65,
        "min": 0.0,
        "max": 1.0,
        "step": 0.05,
        "unit": "",
        "choices": [],
        "help": "0 keeps static crops and shapes; higher values add face-safe Ken Burns pan/zoom, morphing PiP shapes/curves, sliding split seams, and breathing borders.",
        "group": "Layout",
    },
    {
        "name": "pip_theme",
        "label": "PiP transition theme",
        "kind": "choice",
        "default": "classic",
        "min": None,
        "max": None,
        "step": None,
        "unit": "",
        "choices": ["classic", "festive", "all"],
        "help": "3D & geometric PiP entry/exit style: classic (pop, 3D flip/swing, unfold, shard explode), festive (snowflake, bauble, starburst, gift-unwrap, jingle chime), or all.",
        "group": "Layout",
    },
    {
        "name": "festive_flair",
        "label": "In-clip festive flair",
        "kind": "choice",
        "default": "none",
        "min": None,
        "max": None,
        "step": None,
        "unit": "",
        "choices": ["none", "snow", "festive"],
        "help": "Optional in-clip festive overlays: none, gentle parallax falling snow, or festive (falling snow + face-tracked Santa hats on people not already wearing one).",
        "group": "Layout",
    },
]

_SCHEMA_BY_NAME: dict[str, dict[str, object]] = {str(s["name"]): s for s in SCHEMA}


def validate_params(params: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize `visionmixer` filter params, filling defaults."""
    unknown = sorted(set(params) - set(_DEFAULTS))
    if unknown:
        raise ValueError(f"visionmixer has no setting {unknown[0]!r}")
    out: dict[str, Any] = dict(_DEFAULTS)
    for k, raw in params.items():
        spec = _SCHEMA_BY_NAME[k]
        kind = spec["kind"]
        if kind == "bool":
            if not isinstance(raw, bool):
                raise ValueError(f"visionmixer.{k} must be a boolean")
            out[k] = raw
        elif kind == "choice":
            choices = cast(list[str], spec["choices"])
            if not isinstance(raw, str) or raw not in choices:
                raise ValueError(f"visionmixer.{k} must be one of {', '.join(choices)}")
            out[k] = raw
        elif kind == "int":
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError(f"visionmixer.{k} must be an integer")
            lo, hi = spec["min"], spec["max"]
            if (isinstance(lo, (int, float)) and raw < lo) or (isinstance(hi, (int, float)) and raw > hi):
                raise ValueError(f"visionmixer.{k} must be between {lo} and {hi}")
            out[k] = raw
        else:
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
                raise ValueError(f"visionmixer.{k} must be a finite number")
            val = float(raw)
            lo, hi = spec["min"], spec["max"]
            if (isinstance(lo, (int, float)) and val < lo) or (isinstance(hi, (int, float)) and val > hi):
                raise ValueError(f"visionmixer.{k} must be between {lo} and {hi}")
            out[k] = round(val, 4)
    return out


# --- API models ------------------------------------------------------------------------------------------------------


class RectOut(ApiModel):
    """Normalised `[0, 1]` rectangle `(x, y, w, h)`."""

    x: float
    y: float
    w: float
    h: float


class VisionTileOut(ApiModel):
    """One camera tile shown during a vision-mix segment."""

    shot_id: str
    source_id: int
    lane: int
    src_start: float
    src_end: float
    rect: RectOut  # output canvas placement in [0, 1]
    crop: RectOut  # normalised source crop rectangle in [0, 1]
    src_aspect: float = 16.0 / 9.0  # source display aspect ratio (for letterbox/pillarbox face protection)
    speed: float = 1.0  # playback speed multiplier (matches audio atempo)
    area_share: float
    boost_db: float
    score: float
    mask: str = "rect"  # "rect" | "rounded" | "circle" | "diamond" | "hex" | "diag_tl" | "diag_br" | "diag_bl" | "diag_tr" | "bezier_l" | "bezier_r" | "wave_l" | "wave_r" | "tri_l" | "tri_c" | "tri_r"
    border_color: str = ""  # hex "#RRGGBB" from film-sampled palette for multi-cam dividers & shape borders
    crop_end: RectOut | None = None  # optional end-of-segment source crop for face-safe pan & zoom
    rect_end: RectOut | None = None  # optional end-of-segment canvas rect for gliding/sizing tiles & sliding splits
    mask_end: str = ""  # optional end-of-segment shape mask for smooth 2x-supersampled SDF morphing
    border_color_end: str = ""  # optional end-of-segment border/divider hex colour for smooth colour drift
    border_width_scale: float = 1.0  # start-of-segment stroke thickness multiplier
    border_width_scale_end: float = 1.0  # end-of-segment stroke thickness multiplier
    motion_ease: str = "inout"  # easing curve: "inout" | "in" | "out" | "linear"
    pip_in: str = ""  # optional PiP entry transition: "" | "pop" | "flip3d" | "swing3d" | "unfold" | "explode"
    pip_out: str = ""  # optional PiP exit transition: "" | "pop" | "flip3d" | "swing3d" | "unfold" | "explode"


PIP_TRANSITIONS_CLASSIC: tuple[str, ...] = ("pop", "flip3d", "swing3d", "unfold", "explode")
PIP_TRANSITIONS_FESTIVE: tuple[str, ...] = ("snowflake", "bauble", "starburst", "giftwrap", "jingle")
PIP_TRANSITIONS: tuple[str, ...] = PIP_TRANSITIONS_CLASSIC + PIP_TRANSITIONS_FESTIVE

CUT_TRANSITIONS_CLASSIC: tuple[str, ...] = (
    "wipeleft",
    "wiperight",
    "diagtl",
    "diagtr",
    "diagbl",
    "diagbr",
    "smoothleft",
    "smoothright",
    "circleopen",
    "radial",
    "zoomin",
)
CUT_TRANSITIONS_FESTIVE: tuple[str, ...] = (
    "diagtl",
    "diagtr",
    "circleopen",
    "circleclose",
    "radial",
    "hrslice",
    "vdslice",
    "fadewhite",
    "smoothleft",
    "smoothright",
    "zoomin",
)


class VisionSegmentOut(ApiModel):
    """One layout interval `[start, end)` on the timeline."""

    start: float
    end: float
    layout: str  # "single" | "split" | "weighted" | "pip" | "diagonal" | "bento"
    tiles: list[VisionTileOut]
    transition_in: str = ""  # optional FFmpeg xfade transition into this segment (zero-drift handle overlap)
    transition_dur: float = 0.0  # transition duration in seconds (0 = hard cut)


class VisionMixPlanOut(ApiModel):
    """Complete beat-synced vision-mix plan for a timeline."""

    filter_id: str
    bpm: float
    beats: list[float] = Field(default_factory=list[float])
    output_aspect: float
    segments: list[VisionSegmentOut] = Field(default_factory=list[VisionSegmentOut])
    festive_flair: str = "none"


# --- Beat / BPM detection --------------------------------------------------------------------------------------------


def _cache_dir() -> str:
    d = os.path.join(settings.SETTINGS.home(), "derived", "visionmixer")
    os.makedirs(d, exist_ok=True)
    return d


def _file_cache_key(kind: str, path: str, start: float, duration: float) -> str | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    payload = {
        "v": 1,
        "kind": kind,
        "path": os.path.abspath(path),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "start": round(start, 3),
        "duration": round(duration, 3),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:24]
    return os.path.join(_cache_dir(), f"{kind}-{digest}.json")


def detect_beats_from_pcm(samples: np.ndarray, sr: int = 11025) -> tuple[float, list[float]]:
    """Estimate BPM (in `[60, 180]`) and beat timestamps (seconds) from mono float32 PCM samples."""
    dur = len(samples) / float(sr) if sr > 0 else 0.0
    if dur < 1.0 or samples.size < 1024:
        return 120.0, [round(i * 0.5, 4) for i in range(max(1, int(dur / 0.5) + 1))]

    # Frame-wise spectral flux onset strength (hop = 256 samples ≈ 23.2 ms at 11025 Hz)
    hop = 256
    win = 512
    n_frames = max(0, (len(samples) - win) // hop + 1)
    if n_frames < 8:
        return 120.0, [round(i * 0.5, 4) for i in range(max(1, int(dur / 0.5) + 1))]

    window = np.hanning(win).astype(np.float32)
    idx = np.arange(win)[None, :] + (np.arange(n_frames) * hop)[:, None]
    frames = samples[idx] * window[None, :]
    spec = np.abs(np.fft.rfft(frames, axis=1))
    log_spec = np.log1p(spec * 10.0)
    flux = np.zeros(n_frames, dtype=np.float64)
    flux[1:] = np.maximum(0.0, log_spec[1:] - log_spec[:-1]).mean(axis=1)
    if float(np.max(flux)) <= 1e-6:
        return 120.0, [round(i * 0.5, 4) for i in range(max(1, int(dur / 0.5) + 1))]
    flux = flux / float(np.std(flux) + 1e-6)

    fps = sr / float(hop)
    min_lag = max(1, round(fps * 60.0 / 180.0))
    max_lag = min(len(flux) - 1, round(fps * 60.0 / 60.0))
    if max_lag <= min_lag:
        return 120.0, [round(i * 0.5, 4) for i in range(max(1, int(dur / 0.5) + 1))]

    # Autocorrelation with gentle Gaussian tempo prior centred at 115 BPM
    centered = flux - float(np.mean(flux))
    ac = np.correlate(centered, centered, mode="full")[len(centered) - 1 :]
    best_lag = min_lag
    best_score = -1e18
    for lag in range(min_lag, max_lag + 1):
        bpm_cand = 60.0 * fps / lag
        prior = math.exp(-0.5 * ((math.log2(bpm_cand / 115.0)) / 0.65) ** 2)
        score = float(ac[lag]) * prior
        if score > best_score:
            best_score = score
            best_lag = lag

    period = float(best_lag)
    bpm = round(60.0 * fps / period, 1)
    bpm = max(60.0, min(180.0, bpm))

    # Ellis-style DP beat tracker
    n = len(flux)
    cum = np.zeros(n, dtype=np.float64)
    back = np.full(n, -1, dtype=np.int32)
    tightness = 100.0
    lo_off = max(1, round(period * 0.5))
    hi_off = max(lo_off + 1, round(period * 1.5))
    for i in range(n):
        best_prev = -1
        best_val = 0.0
        j_start = max(0, i - hi_off)
        j_end = i - lo_off
        if j_end >= j_start:
            js = np.arange(j_start, j_end + 1)
            penalties = -tightness * (np.log((i - js) / period) ** 2)
            vals = cum[js] + penalties
            k = int(vals.argmax(axis=0))
            if float(vals[k]) > 0.0:
                best_val = float(vals[k])
                best_prev = int(js[k])
        cum[i] = float(flux[i]) + best_val
        back[i] = best_prev

    tail_start = max(0, n - round(period * 1.5))
    cur = tail_start + int(cum[tail_start:].argmax(axis=0))
    beat_frames: list[int] = []
    while cur >= 0:
        beat_frames.append(cur)
        cur = int(back[cur])
    beat_frames.reverse()
    beats = [round(f / fps, 4) for f in beat_frames]
    if not beats or beats[0] > 0.05:
        beats.insert(0, 0.0)
    return bpm, beats


def detect_beats(path: str, *, start: float = 0.0, duration: float = 0.0) -> tuple[float, list[float]]:
    """Decode mono 11025 Hz audio from `path` (cached on disk) and return `(bpm, beat_times_s)`."""
    if duration <= 0.0:
        return 120.0, [0.0]
    cache = _file_cache_key("beats", path, start, duration)
    if cache and os.path.isfile(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                data = json.load(f)
            return float(data["bpm"]), [float(b) for b in data["beats"]]
        except (OSError, ValueError, KeyError):
            pass

    sr = 11025
    args: list[str] = []
    if start > 0.0:
        args += ["-ss", f"{start:.4f}"]
    args += ["-t", f"{duration:.4f}", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1"]
    try:
        raw = media.ffmpeg(args, timeout=60.0)
    except media.MediaError as exc:
        log.warning("beat detection failed for %s: %s", path, exc)
        return 120.0, [round(i * 0.5, 4) for i in range(max(1, int(duration / 0.5) + 1))]
    samples: NDArray[np.float32] = (
        cast(NDArray[np.float32], cast(Any, np).frombuffer(raw, dtype=np.float32))
        if raw
        else np.zeros(0, dtype=np.float32)
    )
    bpm, beats = detect_beats_from_pcm(samples, sr=sr)
    if cache:
        try:
            with open(cache, "w", encoding="utf-8") as f:
                json.dump({"bpm": bpm, "beats": beats}, f)
        except OSError:
            pass
    return bpm, beats


def compute_music_envelope(
    path: str,
    beats: Sequence[float],
    *,
    start: float = 0.0,
    duration: float = 0.0,
) -> tuple[list[float], list[float]]:
    """Return `(intensity, beat_strength)` aligned to `beats` (relative to `start`): per-interval intensity in `[0, 1]`
    (smoothed RMS + spectral flux) and per-beat boundary onset/downbeat strength in `[0, 1]`. Falls back cleanly if
    audio cannot be decoded."""
    n_beats = len(beats)
    n_int = max(0, n_beats - 1)
    default_int = [0.5] * n_int
    default_str = [0.55 if (i % 4 == 0) else (0.25 if (i % 2 == 0) else 0.1) for i in range(n_beats)]
    if n_int == 0 or duration <= 0.0:
        return default_int, default_str

    cache = _file_cache_key(f"env-{n_beats}", path, start, duration)
    if cache and os.path.isfile(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                data = json.load(f)
            inten = [float(v) for v in data["intensity"]]
            bstr = [float(v) for v in data["beat_strength"]]
            if len(inten) == n_int and len(bstr) == n_beats:
                return inten, bstr
        except (OSError, ValueError, KeyError):
            pass

    sr = 11025
    args: list[str] = []
    if start > 0.0:
        args += ["-ss", f"{start:.4f}"]
    args += ["-t", f"{duration:.4f}", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1"]
    try:
        raw = media.ffmpeg(args, timeout=60.0)
    except media.MediaError:
        return default_int, default_str
    if not raw:
        return default_int, default_str
    pcm: NDArray[np.float32] = cast(NDArray[np.float32], cast(Any, np).frombuffer(raw, dtype=np.float32))
    if pcm.size == 0:
        return default_int, default_str

    rms_arr = np.zeros(n_int, dtype=np.float64)
    flux_arr = np.zeros(n_int, dtype=np.float64)
    for k in range(n_int):
        a = max(0, int(beats[k] * sr))
        b = min(pcm.size, int(beats[k + 1] * sr))
        seg = pcm[a:b]
        if seg.size > 0:
            rms_arr[k] = float(np.sqrt(np.mean(seg.astype(np.float64) ** 2)) + 1e-9)
            if seg.size > 1:
                diff: NDArray[np.float64] = _np.diff(seg.astype(np.float64))
                flux_arr[k] = float(_np.sqrt(_np.mean(diff**2)) + 1e-9)

    raw_int = 0.70 * (20.0 * np.log10(rms_arr + 1e-9)) + 0.30 * (20.0 * np.log10(flux_arr + 1e-9))
    if raw_int.size >= 3:
        kernel = np.array([0.25, 0.5, 0.25], dtype=np.float64)
        smooth_int = _np.convolve(_np.pad(raw_int, 1, mode="edge"), kernel, mode="valid")
    else:
        smooth_int = raw_int

    p10 = float(_np.percentile(smooth_int, 10))
    p90 = float(_np.percentile(smooth_int, 90))
    if p90 - p10 < 1e-4:
        intensity = [0.5] * n_int
    else:
        intensity = [round(float(_np.clip((v - p10) / (p90 - p10), 0.0, 1.0)), 4) for v in smooth_int]

    beat_strength: list[float] = []
    for i in range(n_beats):
        t_s = beats[i]
        pre_a = max(0, int((t_s - 0.08) * sr))
        pre_b = max(pre_a + 1, int(t_s * sr))
        post_a = pre_b
        post_b = min(pcm.size, int((t_s + 0.10) * sr))
        e_pre = (
            float(np.sqrt(np.mean(pcm[pre_a:pre_b].astype(np.float64) ** 2)) + 1e-9)
            if pre_b > pre_a and pre_b <= pcm.size
            else 1e-6
        )
        e_post = float(np.sqrt(np.mean(pcm[post_a:post_b].astype(np.float64) ** 2)) + 1e-9) if post_b > post_a else 1e-6
        onset = max(0.0, math.log((e_post + 1e-5) / (e_pre + 1e-5)))
        bar_bonus = 0.55 if (i % 4 == 0) else (0.25 if (i % 2 == 0) else 0.0)
        beat_strength.append(round(min(1.0, bar_bonus + min(0.45, onset * 0.45)), 4))

    if cache:
        try:
            with open(cache, "w", encoding="utf-8") as f:
                json.dump({"intensity": intensity, "beat_strength": beat_strength}, f)
        except OSError:
            pass
    return intensity, beat_strength


# --- Per-source signals (ratings, faces, motion, speech) -------------------------------------------------------------


def _cuts_from_shots(db: Session, source: Source, duration: float) -> list[tuple[float, float]]:
    """Contiguous cut intervals tiling `[0, duration]` from `shots.current`, matching `strata-react` `cutsOf`."""
    found = shots.current(db, source)
    raw: list[tuple[float, float]] = []
    if found is not None and isinstance(found.payload, dict):
        payload: dict[str, Any] = cast(dict[str, Any], cast(Any, found).payload)
        raw_shots = cast(list[dict[str, Any]], payload.get("shots") or [])
        for sh in raw_shots:
            a = float(mediatime.rational(sh["start"]))
            b = float(mediatime.rational(sh["end"]))
            if b > a:
                raw.append((a, b))
    raw.sort(key=lambda x: x[0])
    if not raw:
        return [(0.0, duration)] if duration > 0 else []
    tiled: list[tuple[float, float]] = []
    cursor = 0.0
    for a, b in raw:
        a = max(0.0, a)
        b = min(b, duration) if duration > 0 else b
        if b <= cursor:
            continue
        if a > cursor:
            tiled.append((cursor, a))
        tiled.append((max(a, cursor), b))
        cursor = b
    if duration > cursor:
        tiled.append((cursor, duration))
    return tiled


def evaluate_rating_at(
    t: float,
    points: Sequence[tuple[float, int]],
    cuts: Sequence[tuple[float, float]],
) -> float | None:
    """Cut-aware 1-5 rating at `t` (interpolated between nearest two points in the same cut, flat to cut edges)."""
    if not cuts or not points:
        return None
    cut_idx = -1
    for i, (ca, cb) in enumerate(cuts):
        is_last = i == len(cuts) - 1
        if t >= ca and (t <= cb if is_last else t < cb):
            cut_idx = i
            break
    if cut_idx < 0:
        return None
    ca, cb = cuts[cut_idx]
    is_last = cut_idx == len(cuts) - 1
    inside = sorted((p for p in points if p[0] >= ca and (p[0] <= cb if is_last else p[0] < cb)), key=lambda p: p[0])
    if not inside:
        return None
    if t <= inside[0][0]:
        return float(inside[0][1])
    if t >= inside[-1][0]:
        return float(inside[-1][1])
    for i in range(len(inside) - 1):
        t0, r0 = inside[i]
        t1, r1 = inside[i + 1]
        if t0 <= t <= t1:
            if t1 == t0:
                return float(r1)
            return r0 + (r1 - r0) * ((t - t0) / (t1 - t0))
    return float(inside[-1][1])


@dataclasses.dataclass(frozen=True)
class _FaceSample:
    """One timestamped face detection from a stored face track, optionally linked to an identified person."""

    time: float
    box: tuple[float, float, float, float]
    score: float
    track_id: int
    person_id: int | None
    embedding: NDArray[np.float32] | None = None


def _unit_embedding(raw: Sequence[float]) -> NDArray[np.float32] | None:
    if not raw:
        return None
    vec = np.asarray(raw, dtype=np.float32)
    norm = math.sqrt(float((vec * vec).sum()))
    if norm <= 1e-6:
        return None
    return (vec / np.float32(norm)).astype(np.float32)


def _embeddings_match(
    a: Sequence[NDArray[np.float32]], b: Sequence[NDArray[np.float32]], *, threshold: float = 0.45
) -> bool:
    """True when any face embedding in `a` matches any embedding in `b` above cosine similarity `threshold`."""
    for ea in a:
        for eb in b:
            if ea.shape == eb.shape and float((ea * eb).sum()) >= threshold:
                return True
    return False


def _track_person_map(db: Session, source: Source) -> dict[int, int]:
    """Return `{track_id: person_identity_id}` for `source` from stored cast parameters or face-store decisions."""
    cast_res = people.current_cast(db, source)
    if cast_res is not None:
        pairs = cast_res.parameters.get("people")
        if isinstance(pairs, list):
            out: dict[int, int] = {}
            for pair in cast(list[Any], pairs):
                if isinstance(pair, (list, tuple)):
                    seq = cast(Sequence[Any], pair)
                    if len(seq) == 2:
                        try:
                            out[int(seq[0])] = int(seq[1])
                        except (TypeError, ValueError):
                            continue
            if out:
                return out
    # Fallback when cast has not been recomputed yet: read current_store + cached face-store decisions
    kept = people.current_store(db, source)
    if kept is not None and isinstance(kept.payload, dict):
        payload: dict[str, Any] = cast(dict[str, Any], cast(Any, kept).payload)
        faces_raw = payload.get("faces")
        tag = payload.get("tag")
        if isinstance(faces_raw, dict) and isinstance(tag, str):
            try:
                faces_map = cast(dict[str, list[int]], faces_raw)
                said = cast(
                    dict[int, tuple[int | None, str | None]],
                    people._reuse(db, "said", kept.id, lambda: people.decisions(faces_map, tag)),  # pyright: ignore[reportPrivateUsage]
                )
                dec = people.decide(faces_map, said, people.skipped(db, source, kept))
                return {int(tk): int(pid) for tk, pid in dec.person.items()}
            except (OSError, KeyError, ValueError, RuntimeError) as exc:
                log.warning("face-store fallback failed for source %s: %s", source.id, exc)
                return {}
    return {}


def _face_samples_for_source(db: Session, source: Source) -> list[_FaceSample]:
    """Return timestamped face samples (with `track_id`, `person_id`, and unit `embedding`) from stored face tracks."""
    r = people.current_tracks(db, source)
    if r is None:
        return []
    try:
        ft = people.tracks_of(r)
    except (OSError, KeyError, ValueError, TypeError):
        return []
    person_by_track = _track_person_map(db, source)
    w = float(ft.width or 1)
    h = float(ft.height or 1)
    out: list[_FaceSample] = []
    for tr in ft.tracks:
        tid = int(tr.id)
        pid = person_by_track.get(tid)
        emb = _unit_embedding(tr.embedding)
        if tr.boxes:
            for b in tr.boxes:
                if len(b) >= 5:
                    t_b = float(b[0])
                    x1 = max(0.0, min(1.0, float(b[1]) / w))
                    y1 = max(0.0, min(1.0, float(b[2]) / h))
                    x2 = max(0.0, min(1.0, float(b[3]) / w))
                    y2 = max(0.0, min(1.0, float(b[4]) / h))
                    score = float(b[5]) if len(b) >= 6 else 1.0
                    if x2 > x1 and y2 > y1:
                        out.append(_FaceSample(t_b, (x1, y1, x2, y2), score, tid, pid, emb))
        else:
            for st in tr.stills:
                if len(st.bbox) == 4:
                    x1, y1, x2, y2 = (
                        max(0.0, min(1.0, float(st.bbox[0]) / w)),
                        max(0.0, min(1.0, float(st.bbox[1]) / h)),
                        max(0.0, min(1.0, float(st.bbox[2]) / w)),
                        max(0.0, min(1.0, float(st.bbox[3]) / h)),
                    )
                    if x2 > x1 and y2 > y1:
                        out.append(
                            _FaceSample(float(st.time), (x1, y1, x2, y2), float(st.det_score or 1.0), tid, pid, emb)
                        )
    out.sort(key=lambda item: item.time)
    return out


def _assign_person_keys(
    face_samples_by_source: dict[int, list[_FaceSample]],
    *,
    emb_threshold: float = 0.45,
) -> dict[tuple[int, int], str]:
    """Map every `(source_id, track_id)` to a unified cross-clip person key (`p:<pid>`, `e:<cluster>`, or `t:<sid>:<tid>`)."""
    key_map: dict[tuple[int, int], str] = {}
    # 1. Collect representative embedding per (source_id, track_id) and anchor all named tracks first
    named_embs: list[tuple[str, NDArray[np.float32]]] = []
    unnamed: list[tuple[tuple[int, int], NDArray[np.float32] | None]] = []
    seen: set[tuple[int, int]] = set()
    for sid in sorted(face_samples_by_source):
        for s in face_samples_by_source[sid]:
            tk = (sid, s.track_id)
            if tk in seen:
                continue
            seen.add(tk)
            if s.person_id is not None:
                pkey = f"p:{s.person_id}"
                key_map[tk] = pkey
                if s.embedding is not None:
                    named_embs.append((pkey, s.embedding))
            else:
                unnamed.append((tk, s.embedding))

    # 2. Match unnamed tracks to named tracks by embedding, else cluster unnamed tracks together
    clusters: list[tuple[str, NDArray[np.float32]]] = list(named_embs)
    next_cluster = 0
    for tk, emb in unnamed:
        if emb is None:
            key_map[tk] = f"t:{tk[0]}:{tk[1]}"
            continue
        best_key: str | None = None
        best_sim = emb_threshold
        for ckey, cemb in clusters:
            if cemb.shape == emb.shape:
                sim = float((cemb * emb).sum())
                if sim >= best_sim:
                    best_sim = sim
                    best_key = ckey
        if best_key is not None:
            key_map[tk] = best_key
        else:
            ckey = f"e:{next_cluster}"
            next_cluster += 1
            key_map[tk] = ckey
            clusters.append((ckey, emb))
    return key_map


def _face_tracks_in(
    samples: Sequence[_FaceSample],
    t0: float,
    t1: float,
) -> tuple[
    list[tuple[tuple[float, float, float, float], float, int]],
    float,
    frozenset[int],
    list[NDArray[np.float32]],
]:
    """Return `(per_track_boxes_with_track_id, prominence_score 0..1, person_ids, track_embeddings)` near `[t0, t1]`."""
    if not samples:
        return [], 0.0, frozenset(), []
    pad = 1.0
    near = [s for s in samples if t0 - pad <= s.time <= t1 + pad]
    if not near:
        return [], 0.0, frozenset(), []
    by_track: dict[int, list[_FaceSample]] = {}
    person_ids: set[int] = set()
    for s in near:
        by_track.setdefault(s.track_id, []).append(s)
        if s.person_id is not None:
            person_ids.add(s.person_id)
    per_track: list[tuple[tuple[float, float, float, float], float, int]] = []
    embeddings: list[NDArray[np.float32]] = []
    for tid, group in by_track.items():
        x1 = min(s.box[0] for s in group)
        y1 = min(s.box[1] for s in group)
        x2 = max(s.box[2] for s in group)
        y2 = max(s.box[3] for s in group)
        area = max(0.0, (x2 - x1) * (y2 - y1))
        det = max(s.score for s in group)
        per_track.append(((x1, y1, x2, y2), area * det, tid))
        emb = group[0].embedding
        if emb is not None:
            embeddings.append(emb)
    per_track.sort(key=lambda item: item[1], reverse=True)
    ux1 = min(b[0] for b, _, _ in per_track)
    uy1 = min(b[1] for b, _, _ in per_track)
    ux2 = max(b[2] for b, _, _ in per_track)
    uy2 = max(b[3] for b, _, _ in per_track)
    u_area = max(0.0, (ux2 - ux1) * (uy2 - uy1))
    prominence = min(1.0, 0.4 + min(0.6, math.sqrt(u_area) * 1.5))
    return per_track, prominence, frozenset(person_ids), embeddings


def _visible_people_in_crop(
    crop: RectOut,
    tracked_faces: Sequence[tuple[tuple[float, float, float, float], float, str]],
) -> set[str]:
    """Return the person keys whose face box remains at least 50% inside `crop`."""
    cx1, cy1, cx2, cy2 = crop.x, crop.y, crop.x + crop.w, crop.y + crop.h
    visible: set[str] = set()
    for (fx1, fy1, fx2, fy2), _, pkey in tracked_faces:
        f_area = max(1e-9, (fx2 - fx1) * (fy2 - fy1))
        ix1, iy1 = max(cx1, fx1), max(cy1, fy1)
        ix2, iy2 = min(cx2, fx2), min(cy2, fy2)
        if ix2 > ix1 and iy2 > iy1:
            inter = (ix2 - ix1) * (iy2 - iy1)
            if inter >= 0.5 * f_area:
                visible.add(pkey)
    return visible


def _speech_words_for_source(db: Session, source: Source) -> list[tuple[float, float]]:
    """Sorted `(start_s, end_s)` transcribed word intervals in source time."""
    r = speech.current(db, source)
    if r is None or not isinstance(r.payload, dict):
        return []
    payload: dict[str, Any] = cast(dict[str, Any], cast(Any, r).payload)
    segs = cast(list[dict[str, Any]], payload.get("segments") or [])
    words: list[tuple[float, float]] = []
    for seg in segs:
        if seg.get("doubtful"):
            continue
        seg_words = cast(list[dict[str, Any]], seg.get("words") or [])
        if seg_words:
            for w in seg_words:
                ws, we = float(w["start"]), float(w["end"])
                if we > ws:
                    words.append((ws, we))
        else:
            ss, se = float(seg["start"]), float(seg["end"])
            if se > ss:
                words.append((ss, se))
    words.sort(key=lambda x: x[0])
    return words


def _speech_segments_for_source(db: Session, source: Source) -> list[tuple[float, float, str]]:
    """Sorted `(start_s, end_s, text)` transcribed speech segments in source time (skipping doubtful segments).
    When word timestamps are present, splits across long silent pauses and trims Whisper's stretched leading
    silence on individual words so non-dialogue gaps aren't mistaken for active speech."""
    r = speech.current(db, source)
    if r is None or not isinstance(r.payload, dict):
        return []
    payload: dict[str, Any] = cast(dict[str, Any], cast(Any, r).payload)
    segs = cast(list[dict[str, Any]], payload.get("segments") or [])
    out: list[tuple[float, float, str]] = []
    for seg in segs:
        if seg.get("doubtful"):
            continue
        ss, se = float(seg["start"]), float(seg["end"])
        txt = str(seg.get("text") or "").strip()
        if se <= ss or not txt:
            continue
        raw_words = seg.get("words")
        if isinstance(raw_words, list) and raw_words:
            # Clamp Whisper-stretched word lead-ins (silence absorbed into word start) and split on >0.55s gaps
            clamped: list[tuple[float, float, str]] = []
            for raw_w in cast(list[Any], raw_words):
                if not isinstance(raw_w, dict):
                    continue
                w = cast(dict[str, Any], raw_w)
                ws = float(w.get("start", ss))
                we = float(w.get("end", ws))
                wt = str(w.get("word") or w.get("text") or "").strip()
                if we <= ws or not wt:
                    continue
                max_dur = max(0.45, 0.08 * len(wt))
                if we - ws > max_dur:
                    ws = we - max_dur
                clamped.append((ws, we, wt))
            if clamped:
                clamped.sort(key=lambda x: x[0])
                cur_s, cur_e, cur_w = clamped[0][0], clamped[0][1], [clamped[0][2]]
                for ws, we, wt in clamped[1:]:
                    if ws - cur_e > 0.55:
                        out.append((cur_s, cur_e, " ".join(cur_w)))
                        cur_s, cur_e, cur_w = ws, we, [wt]
                    else:
                        cur_e = max(cur_e, we)
                        cur_w.append(wt)
                out.append((cur_s, cur_e, " ".join(cur_w)))
                continue
        out.append((ss, se, txt))
    out.sort(key=lambda x: x[0])
    return out


def _banter_text_quality(text: str) -> float:
    """Score spoken banter transcript text in `[0, 1]` (penalising Whisper non-ASCII hallucinations & filler,
    rewarding clear multi-word banter, countdowns, greetings, and expressive lines)."""
    t = text.strip()
    if len(t) < 3:
        return 0.0
    # Filter obvious Whisper non-Latin/foreign-hallucination artifacts on background noise
    ascii_letters = sum(1 for ch in t if ("a" <= ch.lower() <= "z"))
    letters = sum(1 for ch in t if ch.isalpha())
    if letters < 3 or ascii_letters / max(1, letters) < 0.8:
        return 0.0
    words = [w for w in t.split() if any(ch.isalpha() for ch in w)]
    if not words:
        return 0.0
    low = t.lower()
    # Base clarity score scales with word count up to ~5 words
    q = min(0.75, 0.30 + 0.12 * len(words))
    # Expressive banter cues (countdowns, greetings, excitement, questions)
    if "!" in t or "?" in t:
        q += 0.15
    if any(
        cue in low
        for cue in (
            "merry christmas",
            "three, two, one",
            "three two one",
            "one, two, three",
            "one two three",
            "ready",
            "recording",
            "everybody",
            "well done",
            "happy",
        )
    ):
        q += 0.20
    return min(1.0, q)


def _banter_quality_in(segs: Sequence[tuple[float, float, str]], t0: float, t1: float) -> float:
    """Return best banter quality in `[0, 1]` overlapping `[t0, t1]`."""
    best = 0.0
    for ss, se, txt in segs:
        if ss >= t1:
            break
        if se <= t0:
            continue
        ov = min(se, t1) - max(ss, t0)
        if ov > 0.05:
            q = _banter_text_quality(txt)
            if q > best:
                best = q
    return best


def _is_mid_word(t: float, words: Sequence[tuple[float, float]], margin: float = 0.04) -> bool:
    """True when `t` falls strictly inside a spoken word (more than `margin` from both edges)."""
    for ws, we in words:
        if ws > t:
            break
        if ws + margin < t < we - margin:
            return True
    return False


def _motion_grid_for_source(
    path: str, *, start: float, duration: float, fps: float = 2.0, allow_decode: bool = True
) -> list[tuple[float, float, tuple[float, float, float, float] | None]]:
    """Sample low-res 64x36 grayscale frame differences (disk-cached) -> `(t, energy 0..1, focus_box)`."""
    if duration <= 0.0 or not os.path.isfile(path):
        return []
    cache = _file_cache_key("motion", path, start, duration)
    if cache and os.path.isfile(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                raw_list = json.load(f)
            return [
                (
                    float(item["t"]),
                    float(item["e"]),
                    None
                    if item["b"] is None
                    else (float(item["b"][0]), float(item["b"][1]), float(item["b"][2]), float(item["b"][3])),
                )
                for item in raw_list
            ]
        except (OSError, ValueError, KeyError):
            pass
    if not allow_decode:
        return []

    w, h = 64, 36
    args: list[str] = []
    if start > 0.0:
        args += ["-ss", f"{start:.4f}"]
    args += [
        "-t",
        f"{duration:.4f}",
        "-i",
        path,
        "-an",
        "-vf",
        f"fps={fps},scale={w}:{h}",
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    try:
        raw = media.ffmpeg(args, timeout=60.0)
    except media.MediaError:
        return []
    frame_bytes = w * h
    n_frames = len(raw) // frame_bytes
    if n_frames < 2:
        return []
    raw_arr = cast(NDArray[np.uint8], cast(Any, np).frombuffer(raw[: n_frames * frame_bytes], dtype=np.uint8))
    arr: NDArray[np.float32] = raw_arr.reshape(n_frames, h, w).astype(np.float32)
    diffs = (np.abs(arr[1:] - arr[:-1]) / np.float32(255.0)).astype(np.float32)
    xs = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]

    out: list[tuple[float, float, tuple[float, float, float, float] | None]] = []
    for i in range(diffs.shape[0]):
        d = diffs[i]
        energy = float(d.mean())
        norm_e = min(1.0, energy * 6.0)
        box: tuple[float, float, float, float] | None = None
        total = float(d.sum())
        if total > 1e-3 and norm_e > 0.05:
            cx = float((d * xs).sum() / total)
            cy = float((d * ys).sum() / total)
            sx = math.sqrt(max(0.01, float((d * (xs - cx) ** 2).sum() / total)))
            sy = math.sqrt(max(0.01, float((d * (ys - cy) ** 2).sum() / total)))
            box = (
                max(0.0, cx - sx * 1.4),
                max(0.0, cy - sy * 1.4),
                min(1.0, cx + sx * 1.4),
                min(1.0, cy + sy * 1.4),
            )
        out.append((round(start + (i + 0.5) / fps, 3), round(norm_e, 4), box))

    if cache:
        try:
            with open(cache, "w", encoding="utf-8") as f:
                json.dump([{"t": t, "e": e, "b": list(b) if b else None} for t, e, b in out], f)
        except OSError:
            pass
    return out


# --- Layout & crop geometry ------------------------------------------------------------------------------------------


def layout_rects(count: int, mode: str) -> list[tuple[float, float, float, float]]:
    """Return `count` normalised `(x, y, w, h)` canvas rectangles for `single`, `split`, or `weighted` layouts."""
    n = max(1, count)
    if n == 1 or mode == "single":
        return [(0.0, 0.0, 1.0, 1.0)]
    if mode == "weighted":
        if n == 2:
            return [(0.0, 0.0, 0.68, 1.0), (0.68, 0.0, 0.32, 1.0)]
        if n == 3:
            return [(0.0, 0.0, 0.66, 1.0), (0.66, 0.0, 0.34, 0.5), (0.66, 0.5, 0.34, 0.5)]
        if n == 4:
            return [
                (0.0, 0.0, 0.66, 1.0),
                (0.66, 0.0, 0.34, 1.0 / 3.0),
                (0.66, 1.0 / 3.0, 0.34, 1.0 / 3.0),
                (0.66, 2.0 / 3.0, 0.34, 1.0 / 3.0),
            ]
        # 5+ cameras: large hero top-left, secondary column on right, remaining tiles along bottom strip
        hero_w, hero_h = 0.62, 0.66
        side_n = min(3, max(2, (n - 1) // 2))
        bot_n = n - 1 - side_n
        rects: list[tuple[float, float, float, float]] = [(0.0, 0.0, hero_w, hero_h)]
        side_h = hero_h / side_n
        for i in range(side_n):
            rects.append((hero_w, i * side_h, 1.0 - hero_w, side_h))
        bot_w = 1.0 / bot_n
        for i in range(bot_n):
            rects.append((i * bot_w, hero_h, bot_w, 1.0 - hero_h))
        return rects
    # Equal split-screen layouts (arbitrary count)
    if n == 2:
        return [(0.0, 0.0, 0.5, 1.0), (0.5, 0.0, 0.5, 1.0)]
    if n == 3:
        return [(0.0, 0.0, 0.5, 0.5), (0.5, 0.0, 0.5, 0.5), (0.0, 0.5, 1.0, 0.5)]
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    row_h = 1.0 / rows
    grid: list[tuple[float, float, float, float]] = []
    for r in range(rows):
        in_row = cols if r < rows - 1 else (n - r * cols)
        col_w = 1.0 / in_row
        for c in range(in_row):
            grid.append((c * col_w, r * row_h, col_w, row_h))
    return grid


def _pad_face(b: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """Expand a raw face bbox slightly for natural head & shoulders margin."""
    x1, y1, x2, y2 = b
    bw, bh = x2 - x1, y2 - y1
    return (
        max(0.0, x1 - bw * 0.25),
        max(0.0, y1 - bh * 0.30),
        min(1.0, x2 + bw * 0.25),
        min(1.0, y2 + bh * 0.40),
    )


def _union_boxes(boxes: Sequence[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _clips_any_face(
    x: float, y: float, cw: float, ch: float, raw_faces: Sequence[tuple[float, float, float, float]]
) -> bool:
    """True if any face in `raw_faces` is partially sliced by `(x, y, cw, ch)` (neither fully inside nor fully outside)."""
    eps = 1e-3
    rx2, ry2 = x + cw, y + ch
    for fx1, fy1, fx2, fy2 in raw_faces:
        # Completely outside?
        if fx2 <= x + eps or fx1 >= rx2 - eps or fy2 <= y + eps or fy1 >= ry2 - eps:
            continue
        # Completely inside?
        if fx1 >= x - eps and fx2 <= rx2 + eps and fy1 >= y - eps and fy2 <= ry2 + eps:
            continue
        return True
    return False


def _place_crop_avoiding_clips(
    cw: float,
    ch: float,
    keep_union: tuple[float, float, float, float],
    raw_faces: Sequence[tuple[float, float, float, float]],
) -> tuple[float, float] | None:
    """Find `(x, y)` for a `(cw, ch)` crop containing `keep_union` without partially slicing any face in `raw_faces`."""
    kx1, ky1, kx2, ky2 = keep_union
    # Valid [x_lo, x_hi] and [y_lo, y_hi] ranges that keep `keep_union` fully inside and within [0, 1]
    x_lo = max(0.0, kx2 - cw)
    x_hi = min(1.0 - cw, kx1)
    y_lo = max(0.0, ky2 - ch)
    y_hi = min(1.0 - ch, ky1)
    if x_lo > x_hi + 1e-5 or y_lo > y_hi + 1e-5:
        return None
    cx = 0.5 * (kx1 + kx2)
    cy = 0.5 * (ky1 + ky2)
    cand_xs = [max(x_lo, min(x_hi, cx - cw * 0.5)), x_lo, x_hi]
    cand_ys = [max(y_lo, min(y_hi, cy - ch * 0.5)), y_lo, y_hi]
    for cy_pos in cand_ys:
        for cx_pos in cand_xs:
            if not _clips_any_face(cx_pos, cy_pos, cw, ch, raw_faces):
                return cx_pos, cy_pos
    return None


def compute_crop(
    *,
    src_aspect: float,
    tile_aspect: float,
    area_share: float,
    focus_box: tuple[float, float, float, float] | None,
    face_zoom: float,
    face_boxes: Sequence[tuple[tuple[float, float, float, float], float]] = (),
    allow_blank: bool = True,
) -> RectOut:
    """Compute a normalised `(x, y, w, h)` source crop prioritising `face_boxes` / `focus_box` without slicing faces.

    1. Tries to frame all visible faces at `tile_aspect`, zooming tighter on smaller tiles proportionally to `face_zoom`.
    2. If all faces cannot fit at `tile_aspect`, tries cleanly excluding whole peripheral people (zero partial face clips).
    3. If no aspect-matched crop avoids partially slicing a face, preserves all faces intact by returning a wider/taller
       crop so the renderer/preview letterboxes or pillarboxes cleanly rather than cutting anyone off.
    """
    src_ar = max(0.2, src_aspect)
    tile_ar = max(0.2, tile_aspect)
    ratio = tile_ar / src_ar
    if ratio >= 1.0:
        max_w = 1.0
        max_h = 1.0 / ratio
    else:
        max_w = ratio
        max_h = 1.0

    tile_boost = 1.0 + (1.0 - max(0.0, min(1.0, area_share))) * 0.85
    raw_faces = [b for b, _ in face_boxes]

    if raw_faces:
        # Try keeping all faces first, then cleanly dropping lowest-prominence whole people if needed
        for k in range(len(raw_faces), 0, -1):
            kept_padded = [_pad_face(b) for b in raw_faces[:k]]
            ux1, uy1, ux2, uy2 = _union_boxes(kept_padded)
            uw = max(0.08, ux2 - ux1)
            uh = max(0.08, uy2 - uy1)
            if uw <= max_w + 1e-4 and uh <= max_h + 1e-4:
                if face_zoom > 0.0:
                    target_zoom = 1.0 + face_zoom * 0.75 * tile_boost
                    fit_zoom = min(max_w / uw, max_h / uh)
                    zoom = max(1.0, min(target_zoom, max(1.0, fit_zoom), 2.5))
                else:
                    zoom = 1.0
                cw = min(1.0, max_w / zoom)
                ch = min(1.0, max_h / zoom)
                placed = _place_crop_avoiding_clips(cw, ch, (ux1, uy1, ux2, uy2), raw_faces)
                if placed is not None:
                    px, py = placed
                    return RectOut(x=round(px, 4), y=round(py, 4), w=round(cw, 4), h=round(ch, 4))

        if not allow_blank:
            # Full-bleed aspect-matched fallback (zero black bars): slide the largest `max_w x max_h` window across
            # face-centred candidates and pick the placement that preserves the most face prominence cleanly.
            cand_xs = [0.0, max(0.0, 1.0 - max_w), 0.5 * (1.0 - max_w)]
            cand_ys = [0.0, max(0.0, 1.0 - max_h), 0.5 * (1.0 - max_h)]
            for b, _ in face_boxes:
                pb = _pad_face(b)
                cx_f, cy_f = 0.5 * (pb[0] + pb[2]), 0.5 * (pb[1] + pb[3])
                cand_xs.append(max(0.0, min(1.0 - max_w, cx_f - max_w * 0.5)))
                cand_ys.append(max(0.0, min(1.0 - max_h, cy_f - max_h * 0.5)))
            best_pos = (cand_xs[2], cand_ys[2])
            best_sc = -1e9
            for px in cand_xs:
                for py in cand_ys:
                    sc_p = 0.0
                    for b, w_f in face_boxes:
                        pb = _pad_face(b)
                        ba = max(1e-6, (pb[2] - pb[0]) * (pb[3] - pb[1]))
                        ix = max(0.0, min(px + max_w, pb[2]) - max(px, pb[0]))
                        iy = max(0.0, min(py + max_h, pb[3]) - max(py, pb[1]))
                        cov = (ix * iy) / ba
                        if cov >= 0.96:
                            sc_p += w_f * 2.0
                        elif cov > 0.05:
                            sc_p += w_f * (cov - 0.5)
                    if sc_p > best_sc:
                        best_sc = sc_p
                        best_pos = (px, py)
            return RectOut(x=round(best_pos[0], 4), y=round(best_pos[1], 4), w=round(max_w, 4), h=round(max_h, 4))

        # No aspect-matched crop can avoid partially slicing a face -> protect ALL faces (allow blank space)
        all_padded = [_pad_face(b) for b in raw_faces]
        ux1, uy1, ux2, uy2 = _union_boxes(all_padded)
        uw = min(1.0, max(0.1, ux2 - ux1))
        uh = min(1.0, max(0.1, uy2 - uy1))
        # Expand the narrower axis toward tile_aspect (clamped to [0, 1]) to minimise blank space
        cur_ar = (uw * src_ar) / max(1e-4, uh)
        if cur_ar > tile_ar:
            uh = min(1.0, (uw * src_ar) / tile_ar)
        else:
            uw = min(1.0, (uh * tile_ar) / src_ar)
        cx, cy = 0.5 * (ux1 + ux2), 0.5 * (uy1 + uy2)
        px = max(0.0, min(1.0 - uw, cx - uw * 0.5))
        py = max(0.0, min(1.0 - uh, cy - uh * 0.5))
        return RectOut(x=round(px, 4), y=round(py, 4), w=round(uw, 4), h=round(uh, 4))

    # No detected faces: aspect-matched crop centred on motion focus_box (if any)
    zoom = 1.0
    cx, cy = 0.5, 0.5
    if focus_box is not None and face_zoom > 0.0:
        fx1, fy1, fx2, fy2 = focus_box
        cx = 0.5 * (fx1 + fx2)
        cy = max(0.0, min(1.0, 0.5 * (fy1 + fy2) - 0.04 * (fy2 - fy1)))
        fw = max(0.08, (fx2 - fx1) * 1.9)
        fh = max(0.08, (fy2 - fy1) * 2.1)
        target_zoom = 1.0 + face_zoom * 0.75 * tile_boost
        fit_zoom = min(max_w / fw, max_h / fh)
        zoom = max(1.0, min(target_zoom, max(1.0, fit_zoom), 2.5))

    cw = min(1.0, max_w / zoom)
    ch = min(1.0, max_h / zoom)
    x = max(0.0, min(1.0 - cw, cx - cw * 0.5))
    y = max(0.0, min(1.0 - ch, cy - ch * 0.5))
    return RectOut(x=round(x, 4), y=round(y, 4), w=round(cw, 4), h=round(ch, 4))


# --- Creative layout fit, scene analysis & mask rendering ------------------------------------------------------------

_DIAG_X0 = 0.60  # angled diagonal split x at y=0 (for diag_tl/diag_br); mirrored (0.40 -> 0.60) for diag_bl/diag_tr
_DIAG_X1 = 0.40
_SPLIT_HALF_W = 0.62  # width of each diagonal/bezier half rect so subjects centre cleanly inside their half!
_TRI_X1_TOP = 0.37  # 3-way angled triptych dividers
_TRI_X1_BOT = 0.29
_TRI_X2_TOP = 0.71
_TRI_X2_BOT = 0.63


# Default tasteful fallback palette when footage isn't decoded (e.g. mocked unit tests)
_DEFAULT_PALETTE: tuple[str, ...] = ("#F2E9DC", "#D95D52", "#E6B84C", "#4E9A7A", "#5B8EC4", "#C97A9A")


def _hex_to_rgb01(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return (0.95, 0.94, 0.91)
    try:
        return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)
    except ValueError:
        return (0.95, 0.94, 0.91)


def _rgb01_to_hex(r: float, g: float, b: float) -> str:
    ri = max(0, min(255, round(r * 255.0)))
    gi = max(0, min(255, round(g * 255.0)))
    bi = max(0, min(255, round(b * 255.0)))
    return f"#{ri:02X}{gi:02X}{bi:02X}"


def _rgb_to_hsv(r: float, g: float, b: float) -> tuple[float, float, float]:
    mx = max(r, g, b)
    mn = min(r, g, b)
    d = mx - mn
    s = 0.0 if mx <= 1e-6 else d / mx
    if d <= 1e-6:
        h = 0.0
    elif mx == r:
        h = ((g - b) / d) % 6.0
    elif mx == g:
        h = (b - r) / d + 2.0
    else:
        h = (r - g) / d + 4.0
    return (h / 6.0) % 1.0, s, mx


def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[float, float, float]:
    i = int(h * 6.0) % 6
    f = h * 6.0 - math.floor(h * 6.0)
    p = v * (1.0 - s)
    q = v * (1.0 - f * s)
    t = v * (1.0 - (1.0 - f) * s)
    if i == 0:
        return (v, t, p)
    if i == 1:
        return (q, v, p)
    if i == 2:
        return (p, v, t)
    if i == 3:
        return (p, q, v)
    if i == 4:
        return (t, p, v)
    return (v, p, q)


def extract_film_palette(
    source_paths: Sequence[tuple[str, float, float]],
    *,
    allow_decode: bool = True,
    max_colors: int = 6,
) -> list[str]:
    """Sample representative frames from the project's footage and distil a harmonious editorial palette of accent
    colours (hue-separated, lifted to clean border lightness/saturation) plus a warm ivory neutral."""
    if not allow_decode or not source_paths:
        return list(_DEFAULT_PALETTE[:max_colors])

    # Disk cache keyed on sorted paths + sizes
    key_parts: list[str] = []
    for p, st, dur in sorted(source_paths):
        if os.path.isfile(p):
            try:
                sz = os.path.getsize(p)
            except OSError:
                sz = 0
            key_parts.append(f"{p}:{sz}:{round(st, 1)}:{round(dur, 1)}")
    if not key_parts:
        return list(_DEFAULT_PALETTE[:max_colors])
    cache_id = hashlib.sha256("|".join(key_parts).encode()).hexdigest()[:24]
    cache_path = os.path.join(_cache_dir(), f"palette-v1-{cache_id}.json")
    if os.path.isfile(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                cached: Any = json.load(f)
            if isinstance(cached, list) and len(cast(list[Any], cached)) >= 3:
                return [str(c) for c in cast(list[Any], cached)[:max_colors]]
        except (OSError, ValueError):
            pass

    # Sample 2 compact 64x36 frames per clip and bin saturated pixels into 12 hue sectors
    hue_bins: list[list[tuple[float, float, float]]] = [[] for _ in range(12)]
    for path, start_s, dur_s in source_paths[:10]:
        if not os.path.isfile(path) or dur_s <= 0.0:
            continue
        for frac in (0.30, 0.65):
            t_s = start_s + dur_s * frac
            try:
                raw = media.ffmpeg(
                    [
                        "-ss",
                        f"{t_s:.2f}",
                        "-i",
                        path,
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=64:36:flags=area",
                        "-f",
                        "rawvideo",
                        "-pix_fmt",
                        "rgb24",
                        "pipe:1",
                    ],
                    timeout=20.0,
                )
            except media.MediaError:
                continue
            if len(raw) < 64 * 36 * 3:
                continue
            arr = cast(NDArray[np.uint8], _np.frombuffer(raw[: 64 * 36 * 3], dtype=np.uint8)).reshape((-1, 3))
            rgb = arr.astype(np.float32) / 255.0
            for px in rgb[::3]:
                r_v, g_v, b_v = float(px[0]), float(px[1]), float(px[2])
                h_v, s_v, v_v = _rgb_to_hsv(r_v, g_v, b_v)
                if s_v >= 0.28 and 0.22 <= v_v <= 0.95:
                    b_idx = int(h_v * 12.0) % 12
                    hue_bins[b_idx].append((h_v, s_v, v_v))

    # Rank hue bins by population, picking well-separated hues (>= 2 sectors apart) refined to clean border tones
    ranked_bins = sorted(range(12), key=lambda i: len(hue_bins[i]), reverse=True)
    picked_bins: list[int] = []
    palette: list[str] = ["#F2ECE1"]  # clean warm ivory neutral always available
    for bi in ranked_bins:
        if len(palette) >= max_colors:
            break
        if len(hue_bins[bi]) < 15:
            continue
        if any(min(abs(bi - pb), 12 - abs(bi - pb)) < 2 for pb in picked_bins):
            continue
        picked_bins.append(bi)
        pts = hue_bins[bi]
        # Circular mean hue in this bin, plus tasteful editorial saturation & brightness for crisp border readability
        h_med = sum(p[0] for p in pts) / len(pts)
        s_med = max(0.38, min(0.68, sum(p[1] for p in pts) / len(pts)))
        v_med = max(0.72, min(0.92, sum(p[2] for p in pts) / len(pts) + 0.12))
        r_o, g_o, b_o = _hsv_to_rgb(h_med, s_med, v_med)
        palette.append(_rgb01_to_hex(r_o, g_o, b_o))

    for fallback in _DEFAULT_PALETTE:
        if len(palette) >= max_colors:
            break
        if fallback not in palette:
            palette.append(fallback)

    try:
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(palette, f)
    except OSError:
        pass
    return palette


def pick_complementary_color(
    palette: Sequence[str],
    surrounding_scenes: Sequence[_SceneSample | None],
    *,
    used_on_screen: set[str] | None = None,
    avoid_prev: str = "",
) -> str:
    """Pick the palette colour most complementary to `surrounding_scenes` (maximising opponent-colour contrast +
    luma legibility) while staying distinct from any colour in `used_on_screen`."""
    if not palette:
        return "#F2ECE1"
    used = used_on_screen or set()
    valid_sc = [sc for sc in surrounding_scenes if sc is not None]
    if valid_sc:
        avg_rg = sum(sc.rg_diff for sc in valid_sc) / len(valid_sc)
        avg_yb = sum(sc.yb_diff for sc in valid_sc) / len(valid_sc)
        avg_luma = sum(sc.luma for sc in valid_sc) / len(valid_sc)
    else:
        avg_rg, avg_yb, avg_luma = 0.0, 0.0, 0.5

    best_col = palette[0]
    best_sc = -1e9
    for col in palette:
        r_v, g_v, b_v = _hex_to_rgb01(col)
        c_rg = r_v - g_v
        c_yb = 0.5 * (r_v + g_v) - b_v
        c_luma = 0.2126 * r_v + 0.7152 * g_v + 0.0722 * b_v
        # Complementary colour contrast in opponent space + luma legibility
        comp_dist = math.hypot(c_rg - (-avg_rg), c_yb - (-avg_yb))
        opp_contrast = math.hypot(c_rg - avg_rg, c_yb - avg_yb)
        luma_sep = abs(c_luma - avg_luma)
        score = opp_contrast * 1.4 - comp_dist * 0.35 + luma_sep * 0.9
        if col in used:
            score -= 10.0  # strongly keep simultaneous lines/shapes distinct
        if avoid_prev and col == avoid_prev:
            score -= 0.45  # gentle variety across consecutive multi-cam cuts
        if score > best_sc:
            best_sc = score
            best_col = col
    return best_col


def _curve_x_at(y: float, mask: str) -> float:
    """Canvas normalised x(y) of a diagonal or cubic Bézier divider for `y in [0, 1]`."""
    t = max(0.0, min(1.0, y))
    u = 1.0 - t
    if mask in ("diag_tl", "diag_br"):
        return _DIAG_X0 + (_DIAG_X1 - _DIAG_X0) * t
    if mask in ("diag_bl", "diag_tr"):
        return _DIAG_X1 + (_DIAG_X0 - _DIAG_X1) * t
    if mask in ("bezier_l", "bezier_r"):
        # Smooth cubic Bézier S-curve: P0=0.58, P1=0.38, P2=0.62, P3=0.42
        return (u**3) * 0.58 + 3.0 * (u**2) * t * 0.38 + 3.0 * u * (t**2) * 0.62 + (t**3) * 0.42
    # "wave_l" / "wave_r": graceful sweeping C-arc: P0=0.46, P1=0.59, P2=0.59, P3=0.46
    return (u**3) * 0.46 + 3.0 * (u**2) * t * 0.59 + 3.0 * u * (t**2) * 0.59 + (t**3) * 0.46


@dataclasses.dataclass(frozen=True)
class _SceneSample:
    """Compact per-timestamp visual signature for scene impact and clash scoring."""

    t: float
    luma: float  # mean luma in [0, 1]
    contrast: float  # luma std in [0, 0.5]
    busyness: float  # normalised edge/gradient energy in [0, 1]
    sat: float  # mean chroma/saturation in [0, 1]
    rg_diff: float  # red-green opponent axis in [-1, 1]
    yb_diff: float  # yellow-blue opponent axis in [-1, 1]
    # Per-corner (TR, TL, BR, BL) busyness & luma so PiP prefers calm, high-contrast corners
    corner_busy: tuple[float, float, float, float]
    corner_luma: tuple[float, float, float, float]
    # Per-frame visual anomaly score in [0, 3.5] relative to this track's own robust colour/luma/blur baseline
    # (automatically flags hand-over-lens, camera-away, extreme colour/exposure shifts, or occluded frames).
    anomaly: float = 0.0


def _scene_features_for_source(
    path: str,
    *,
    start: float = 0.0,
    duration: float = 0.0,
    allow_decode: bool = True,
) -> list[_SceneSample]:
    """Decode tiny 64x36 RGB frames at 2.0 fps (disk-cached) to measure visual clutter, colour, luma, corner
    calmness, and per-frame visual anomalies (hand-over-lens / camera-away / sudden colour or blur shifts)
    relative to the clip's own robust baseline."""
    if not allow_decode or duration <= 0.0 or not os.path.isfile(path):
        return []
    cache = _file_cache_key("scene-v2", path, start, duration)
    if cache and os.path.isfile(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                raw_list = json.load(f)
            return [
                _SceneSample(
                    t=float(r[0]),
                    luma=float(r[1]),
                    contrast=float(r[2]),
                    busyness=float(r[3]),
                    sat=float(r[4]),
                    rg_diff=float(r[5]),
                    yb_diff=float(r[6]),
                    corner_busy=(float(r[7][0]), float(r[7][1]), float(r[7][2]), float(r[7][3])),
                    corner_luma=(float(r[8][0]), float(r[8][1]), float(r[8][2]), float(r[8][3])),
                    anomaly=float(r[9]) if len(r) > 9 else 0.0,
                )
                for r in raw_list
            ]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass

    w, h = 64, 36
    fps_sample = 2.0
    args: list[str] = []
    if start > 0.0:
        args += ["-ss", f"{start:.4f}"]
    args += [
        "-t",
        f"{min(duration, 600.0):.4f}",
        "-i",
        path,
        "-vf",
        f"fps={fps_sample},scale={w}:{h}:flags=area",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    try:
        raw = media.ffmpeg(args, timeout=120.0)
    except media.MediaError:
        return []
    frame_bytes = w * h * 3
    n_frames = len(raw) // frame_bytes
    if n_frames == 0:
        return []

    buf: NDArray[np.uint8] = cast(
        NDArray[np.uint8], _np.frombuffer(raw[: n_frames * frame_bytes], dtype=np.uint8)
    ).reshape((n_frames, h, w, 3))
    raw_rows: list[
        tuple[
            float,
            float,
            float,
            float,
            float,
            float,
            float,
            tuple[float, float, float, float],
            tuple[float, float, float, float],
        ]
    ] = []
    ch_h, ch_w = h // 2, w // 2
    for i in range(n_frames):
        rgb = buf[i].astype(np.float32) / 255.0
        r_c, g_c, b_c = rgb[..., 0], rgb[..., 1], rgb[..., 2]
        y = 0.2126 * r_c + 0.7152 * g_c + 0.0722 * b_c
        luma = float(_np.mean(y))
        contrast = float(_np.std(y))
        gx = _np.abs(y[:, 1:] - y[:, :-1])
        gy = _np.abs(y[1:, :] - y[:-1, :])
        grad = 0.5 * (gx[:-1, :] + gy[:, :-1])
        busy = min(1.0, float(_np.mean(grad)) * 9.0)
        cmax = _np.maximum(_np.maximum(r_c, g_c), b_c)
        cmin = _np.minimum(_np.minimum(r_c, g_c), b_c)
        sat = float(_np.mean(_np.where(cmax > 1e-4, (cmax - cmin) / _np.maximum(cmax, 1e-4), 0.0)))
        rg = float(_np.mean(r_c - g_c))
        yb = float(_np.mean(0.5 * (r_c + g_c) - b_c))
        # Corners in order: TR, TL, BR, BL (matches choose_pip_rect candidate order)
        corners_y = [y[:ch_h, ch_w:], y[:ch_h, :ch_w], y[ch_h:, ch_w:], y[ch_h:, :ch_w]]
        corners_g = [
            grad[: ch_h - 1, ch_w:],
            grad[: ch_h - 1, :ch_w],
            grad[ch_h:, ch_w:],
            grad[ch_h:, :ch_w],
        ]
        c_busy = tuple(round(min(1.0, float(_np.mean(cg)) * 9.0), 3) for cg in corners_g)
        c_luma = tuple(round(float(_np.mean(cy)), 3) for cy in corners_y)
        t_s = round(i / fps_sample, 2)
        cb4 = (c_busy[0], c_busy[1], c_busy[2], c_busy[3])
        cl4 = (c_luma[0], c_luma[1], c_luma[2], c_luma[3])
        raw_rows.append((t_s, luma, contrast, busy, sat, rg, yb, cb4, cl4))

    # Compute robust per-track baselines (median + MAD) to flag big colour/luma/blur variances automatically
    def _med_mad(vals: list[float], floor: float) -> tuple[float, float]:
        arr = _np.asarray(vals, dtype=np.float64)
        med = float(_np.median(arr))
        mad = float(_np.median(_np.abs(arr - med))) * 1.4826
        return med, max(floor, mad)

    if len(raw_rows) >= 6:
        ml, sl = _med_mad([r[1] for r in raw_rows], 0.04)
        mc, sc = _med_mad([r[2] for r in raw_rows], 0.025)
        mb, sb = _med_mad([r[3] for r in raw_rows], 0.03)
        msat, ssat = _med_mad([r[4] for r in raw_rows], 0.04)
        mrg, srg = _med_mad([r[5] for r in raw_rows], 0.03)
        myb, syb = _med_mad([r[6] for r in raw_rows], 0.04)
    else:
        ml = mc = mb = msat = mrg = myb = 0.0
        sl = sc = sb = ssat = srg = syb = 1.0

    samples: list[_SceneSample] = []
    serial: list[list[Any]] = []
    for t_s, luma, contrast, busy, sat, rg, yb, cb4, cl4 in raw_rows:
        anom = 0.0
        if len(raw_rows) >= 6:
            col_z = math.sqrt(
                ((luma - ml) / sl) ** 2 + ((rg - mrg) / srg) ** 2 + ((yb - myb) / syb) ** 2 + ((sat - msat) / ssat) ** 2
            )
            blur_z = max(0.0, (mb - busy) / sb) + max(0.0, (mc - contrast) / sc)
            anom = max(0.0, col_z - 3.8) * 0.40 + max(0.0, blur_z - 3.5) * 0.50
        if contrast < 0.065 and busy < 0.09:
            anom = max(anom, 2.5)
        anom = round(min(3.5, anom), 3)
        samples.append(
            _SceneSample(
                t_s,
                round(luma, 3),
                round(contrast, 3),
                round(busy, 3),
                round(sat, 3),
                round(rg, 3),
                round(yb, 3),
                cb4,
                cl4,
                anom,
            )
        )
        serial.append(
            [
                t_s,
                round(luma, 3),
                round(contrast, 3),
                round(busy, 3),
                round(sat, 3),
                round(rg, 3),
                round(yb, 3),
                list(cb4),
                list(cl4),
                anom,
            ]
        )

    if cache:
        try:
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(serial, f)
        except OSError:
            pass
    return samples


def _scene_max_anomaly_in(samples: Sequence[_SceneSample], t0: float, t1: float, pad: float = 0.2) -> float:
    """Return the maximum per-frame visual anomaly score overlapping `[t0 - pad, t1 + pad]`."""
    if not samples:
        return 0.0
    best = 0.0
    lo_t, hi_t = t0 - pad, t1 + pad
    for s in samples:
        if s.t > hi_t:
            break
        if s.t >= lo_t and s.anomaly > best:
            best = s.anomaly
    return best


def _scene_at(samples: Sequence[_SceneSample], t: float) -> _SceneSample | None:
    if not samples:
        return None
    best = samples[0]
    best_d = abs(best.t - t)
    for s in samples[1:]:
        d = abs(s.t - t)
        if d < best_d:
            best = s
            best_d = d
    return best


def scene_layout_impact(
    tile_scenes: Sequence[tuple[_SceneSample | None, float, int]],
    *,
    is_pip: bool = False,
) -> float:
    """Compute a net visual impact/clash score for simultaneous tiles `[(scene, area_share, face_count), ...]`.

    Positive = high visual impact (clean scale-to-tile matching, harmonious colour contrast, calm framing).
    Negative = visual clashes (two cluttered scenes fighting side by side, wide group crammed into a tiny tile, or
    muddy low-separation overlays).
    """
    if len(tile_scenes) <= 1:
        return 0.0
    impact = 0.0
    valid_s: list[tuple[_SceneSample, float, int]] = [(sc, area, fc) for sc, area, fc in tile_scenes if sc is not None]

    # 1. Subject-scale-to-tile-size matching: put wide multi-person groups in large hero slots, close-ups (1-2 faces)
    #    in smaller PiP / L-frame mini-tiles so faces stay big and expressive!
    for _, area, fc in tile_scenes:
        if area < 0.22 and fc >= 4:
            impact -= 0.75 * (fc - 3)
        elif area < 0.22 and 1 <= fc <= 2:
            impact += 0.35
        elif area >= 0.40 and fc >= 3:
            impact += 0.30

    if len(valid_s) < 2:
        return impact

    # 2. Pairwise busyness clash & colour/luma contrast
    pair_count = 0
    for i in range(len(valid_s)):
        sc_a, area_a, _ = valid_s[i]
        for j in range(i + 1, len(valid_s)):
            sc_b, area_b, _ = valid_s[j]
            pair_count += 1
            # Clutter clash: two busy scenes fighting next to each other
            if sc_a.busyness > 0.45 and sc_b.busyness > 0.45:
                impact -= (sc_a.busyness + sc_b.busyness - 0.9) * 1.4
            # Calm + vivid contrast creates strong visual impact
            elif abs(sc_a.busyness - sc_b.busyness) > 0.18:
                impact += 0.22
            # Colour separation in opponent space (rg, yb)
            cdist = math.hypot(sc_a.rg_diff - sc_b.rg_diff, sc_a.yb_diff - sc_b.yb_diff)
            ldiff = abs(sc_a.luma - sc_b.luma)
            if is_pip and i == 0:
                # PiP inset should pop cleanly from the hero (reward figure-ground contrast, penalise blending in)
                sep = cdist + ldiff
                if sep > 0.20:
                    impact += min(0.45, sep * 0.9)
                else:
                    impact -= (0.20 - sep) * 1.5
            else:
                # Equal/split layouts: moderate colour contrast is lively; extreme brightness mismatch clashes
                if 0.10 <= cdist <= 0.45:
                    impact += 0.20
                if ldiff > 0.28:
                    impact -= (ldiff - 0.28) * 1.6
            # Slightly favour hero having stronger contrast than supporting tiles
            if area_a > area_b + 0.15 and sc_a.contrast >= sc_b.contrast:
                impact += 0.12

    return impact / max(1.0, math.sqrt(pair_count))


@dataclasses.dataclass(frozen=True)
class _FaceQualityPoint:
    """Per-timestamp visual face quality/pose/expression summary (0..1, penalising eyes closed, unsmiling, looking down)."""

    t: float
    quality: float  # combined 0..1 score
    eyes_open: float  # 0..1 (per-track normalised eye-band contrast)
    expression: float  # 0..1 (per-track normalised mouth smile/singing expressiveness)
    pose_upright: float  # 0..1 (penalises looking down / vertical head drop / weak det)


def _face_quality_for_source(
    path: str,
    samples: Sequence[_FaceSample],
    *,
    start: float = 0.0,
    duration: float = 0.0,
    allow_decode: bool = True,
) -> list[_FaceQualityPoint]:
    """Decode compact 480x270 frames at 1 fps (disk-cached) and score each visible face crop for eye openness,
    smiling/singing expressiveness, upright head pose (penalising looking down), and sharpness."""
    if not allow_decode or not samples or duration <= 0.0 or not os.path.isfile(path):
        return []
    cache = _file_cache_key(f"fqual-v1-{len(samples)}", path, start, duration)
    if cache and os.path.isfile(cache):
        try:
            with open(cache, encoding="utf-8") as f:
                raw_list = json.load(f)
            return [
                _FaceQualityPoint(float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in raw_list
            ]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            pass

    w, h = 480, 270
    fps_sample = 1.0
    args: list[str] = []
    if start > 0.0:
        args += ["-ss", f"{start:.4f}"]
    args += [
        "-t",
        f"{min(duration, 600.0):.4f}",
        "-i",
        path,
        "-vf",
        f"fps={fps_sample},scale={w}:{h}:flags=area",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    try:
        raw = media.ffmpeg(args, timeout=90.0)
    except media.MediaError:
        return []
    frame_bytes = w * h * 3
    n_frames = len(raw) // frame_bytes
    if n_frames == 0:
        return []

    buf: NDArray[np.uint8] = cast(
        NDArray[np.uint8], _np.frombuffer(raw[: n_frames * frame_bytes], dtype=np.uint8)
    ).reshape((n_frames, h, w, 3))

    # Per-track baseline vertical centre so we can detect looking-down head dips
    track_ys: dict[int, list[float]] = {}
    for fs in samples:
        track_ys.setdefault(fs.track_id, []).append(0.5 * (fs.box[1] + fs.box[3]))
    track_med_y: dict[int, float] = {tid: float(_np.median(ys)) for tid, ys in track_ys.items()}

    # Bucket samples by integer second for O(1) lookup per decoded frame
    by_sec: dict[int, list[_FaceSample]] = {}
    for fs in samples:
        by_sec.setdefault(round(fs.time), []).append(fs)

    # First pass: collect raw eye contrast, mouth expressiveness, pose, and sharpness per (sec, track_id)
    raw_metrics: list[tuple[int, int, float, float, float, float]] = []
    track_eye_vals: dict[int, list[float]] = {}
    track_mouth_vals: dict[int, list[float]] = {}
    track_sharp_vals: dict[int, list[float]] = {}

    for sec in range(n_frames):
        frame_samples = by_sec.get(sec) or by_sec.get(sec - 1) or by_sec.get(sec + 1)
        if not frame_samples:
            continue
        rgb = buf[sec].astype(np.float32) / 255.0
        luma = 0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]
        # Deduplicate to one sample per track at this second (highest det score)
        best_by_tid: dict[int, _FaceSample] = {}
        for fs in frame_samples:
            prev = best_by_tid.get(fs.track_id)
            if prev is None or fs.score > prev.score:
                best_by_tid[fs.track_id] = fs

        for tid, fs in best_by_tid.items():
            x1 = max(0, min(w - 2, int(fs.box[0] * w)))
            y1 = max(0, min(h - 2, int(fs.box[1] * h)))
            x2 = max(x1 + 2, min(w, int(fs.box[2] * w)))
            y2 = max(y1 + 2, min(h, int(fs.box[3] * h)))
            patch = luma[y1:y2, x1:x2]
            ph, pw = patch.shape
            if ph < 8 or pw < 8:
                continue

            # 1. Eye band (y 26%..48%, x 18%..82%): open eyes have strong vertical/local pupil-sclera contrast
            ey0, ey1 = int(ph * 0.26), max(int(ph * 0.26) + 2, int(ph * 0.48))
            ex0, ex1 = int(pw * 0.18), max(int(pw * 0.18) + 2, int(pw * 0.82))
            eye_p = patch[ey0:ey1, ex0:ex1]
            eye_gy = float(_np.mean(_np.abs(eye_p[1:, :] - eye_p[:-1, :]))) if eye_p.shape[0] > 1 else 0.0
            eye_std = float(_np.std(eye_p))
            eye_raw = 0.6 * eye_gy + 0.4 * eye_std

            # 2. Mouth band (y 62%..88%, x 20%..80%): smiles / joyful open-mouth singing show stronger local contrast & edge energy
            my0, my1 = int(ph * 0.62), max(int(ph * 0.62) + 2, int(ph * 0.88))
            mx0, mx1 = int(pw * 0.20), max(int(pw * 0.20) + 2, int(pw * 0.80))
            mouth_p = patch[my0:my1, mx0:mx1]
            mouth_gy = float(_np.mean(_np.abs(mouth_p[1:, :] - mouth_p[:-1, :]))) if mouth_p.shape[0] > 1 else 0.0
            mouth_gx = float(_np.mean(_np.abs(mouth_p[:, 1:] - mouth_p[:, :-1]))) if mouth_p.shape[1] > 1 else 0.0
            mouth_std = float(_np.std(mouth_p))
            mouth_raw = 0.45 * mouth_gy + 0.25 * mouth_gx + 0.30 * mouth_std

            # 3. Upright pose vs looking down:
            #    - Looking down shifts dark hair/forehead into the upper band (bright lower/upper ratio shifts)
            #    - Head dips below track median y_mid, and detector confidence drops when pitched downward
            top_p = patch[: max(2, int(ph * 0.30)), :]
            mid_p = patch[int(ph * 0.35) : max(int(ph * 0.35) + 2, int(ph * 0.65)), :]
            top_dark_pen = max(0.0, (float(_np.mean(mid_p)) - float(_np.mean(top_p))) - 0.18) * 1.4
            bh = max(0.02, fs.box[3] - fs.box[1])
            y_mid = 0.5 * (fs.box[1] + fs.box[3])
            dip = max(0.0, (y_mid - track_med_y.get(tid, y_mid)) / bh)
            dip_pen = max(0.0, dip - 0.18) * 0.9
            det_factor = max(0.0, min(1.0, (fs.score - 0.35) / 0.50))
            pose_raw = max(0.0, min(1.0, det_factor - dip_pen - top_dark_pen))

            # 4. Sharpness (mean gradient magnitude across face)
            gx = float(_np.mean(_np.abs(patch[:, 1:] - patch[:, :-1])))
            gy = float(_np.mean(_np.abs(patch[1:, :] - patch[:-1, :])))
            sharp_raw = 0.5 * (gx + gy)

            raw_metrics.append((sec, tid, eye_raw, mouth_raw, pose_raw, sharp_raw))
            track_eye_vals.setdefault(tid, []).append(eye_raw)
            track_mouth_vals.setdefault(tid, []).append(mouth_raw)
            track_sharp_vals.setdefault(tid, []).append(sharp_raw)

    if not raw_metrics:
        return []

    # Per-track normalisation (p10..p90) cancels out lighting/glasses differences across cameras!
    eye_ref = {tid: (float(_np.percentile(v, 10)), float(_np.percentile(v, 90))) for tid, v in track_eye_vals.items()}
    mouth_ref = {
        tid: (float(_np.percentile(v, 10)), float(_np.percentile(v, 90))) for tid, v in track_mouth_vals.items()
    }
    sharp_ref = {
        tid: (float(_np.percentile(v, 10)), float(_np.percentile(v, 90))) for tid, v in track_sharp_vals.items()
    }

    def _norm(val: float, bounds: tuple[float, float]) -> float:
        lo_v, hi_v = bounds
        if hi_v - lo_v < 1e-4:
            return 0.65
        return max(0.0, min(1.0, (val - lo_v) / (hi_v - lo_v)))

    # Aggregate per second (mean across faces present at that second)
    sec_agg: dict[int, list[tuple[float, float, float, float]]] = {}
    for sec, tid, eye_r, mouth_r, pose_r, sharp_r in raw_metrics:
        e_n = _norm(eye_r, eye_ref[tid])
        m_n = _norm(mouth_r, mouth_ref[tid])
        s_n = _norm(sharp_r, sharp_ref[tid])
        # Penalise eyes closed, unsmiling, or looking down
        q = 0.28 * e_n + 0.24 * m_n + 0.30 * pose_r + 0.18 * s_n
        sec_agg.setdefault(sec, []).append((q, e_n, m_n, pose_r))

    out: list[_FaceQualityPoint] = []
    serial: list[list[float]] = []
    for sec in sorted(sec_agg):
        rows = sec_agg[sec]
        n_r = float(len(rows))
        qm = round(sum(r[0] for r in rows) / n_r, 3)
        em = round(sum(r[1] for r in rows) / n_r, 3)
        mm = round(sum(r[2] for r in rows) / n_r, 3)
        pm = round(sum(r[3] for r in rows) / n_r, 3)
        out.append(_FaceQualityPoint(float(sec), qm, em, mm, pm))
        serial.append([float(sec), qm, em, mm, pm])

    if cache:
        try:
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(serial, f)
        except OSError:
            pass
    return out


def _face_quality_at(points: Sequence[_FaceQualityPoint], t: float) -> float:
    """Return face quality/pose/expression score in `[0, 1]` near `t` (0.65 neutral default when unavailable)."""
    if not points:
        return 0.65
    best = points[0]
    best_d = abs(best.t - t)
    for p in points[1:]:
        d = abs(p.t - t)
        if d < best_d:
            best = p
            best_d = d
    return best.quality if best_d <= 2.5 else 0.65


def _shape_point_sdf(u: float, v: float, mask: str) -> float:
    """Signed distance in normalised tile coords `[0, 1]^2` (negative = inside shape, positive = outside)."""
    px = abs(u - 0.5)
    py = abs(v - 0.5)
    if mask == "circle":
        return math.hypot(px, py) - 0.48
    if mask == "diamond":
        return (px + py - 0.47) * 0.70710678
    if mask == "hex":
        return max(px * 0.8660254 + py * 0.5, py) - 0.47 * 0.8660254
    if mask == "rounded":
        r = 0.07
        qx = px - (0.48 - r)
        qy = py - (0.48 - r)
        return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r
    return max(px, py) - 0.5


def _shape_face_visibility(
    crop: RectOut,
    tracked_faces: Sequence[tuple[tuple[float, float, float, float], float, str]],
    mask: str,
) -> tuple[set[str], int, int]:
    """Check each face's core region (eyes + nose + mouth; forgiving of a slight chin graze on a circle/hex) against
    the shape mask SDF, returning `(fully_visible_pkeys, clipped_count, dropped_count)`."""
    visible: set[str] = set()
    clipped = 0
    dropped = 0
    cw = max(1e-4, crop.w)
    ch = max(1e-4, crop.h)
    for raw_b, _, pk in tracked_faces:
        # Use raw face box trimmed slightly at the chin (bottom 12%) so a minor chin graze in a circle/hex isn't treated
        # as a fatal clip, while slicing through eyes/forehead/cheeks is still caught.
        fx1, fy1, fx2, fy2 = raw_b
        bh = fy2 - fy1
        u1 = (fx1 - crop.x) / cw
        v1 = (fy1 - crop.y) / ch
        u2 = (fx2 - crop.x) / cw
        v2 = (fy2 - 0.12 * bh - crop.y) / ch
        uc = 0.5 * (u1 + u2)
        vc = 0.5 * (v1 + v2)
        corners = ((u1, v1), (u2, v1), (u1, v2), (u2, v2))
        in_rect = u1 >= -0.02 and u2 <= 1.02 and v1 >= -0.02 and v2 <= 1.02
        if mask == "rect":
            if in_rect:
                visible.add(pk)
            elif 0.0 <= uc <= 1.0 and 0.0 <= vc <= 1.0:
                clipped += 1
            else:
                dropped += 1
        else:
            center_in = _shape_point_sdf(uc, vc, mask) <= 0.02
            all_corners_in = in_rect and all(_shape_point_sdf(cu, cv, mask) <= 0.04 for cu, cv in corners)
            if all_corners_in:
                visible.add(pk)
            elif center_in:
                clipped += 1
            else:
                dropped += 1
    return visible, clipped, dropped


def _tri_bounds_at(y: float, panel: str) -> tuple[float, float]:
    x1 = _TRI_X1_TOP + (_TRI_X1_BOT - _TRI_X1_TOP) * y
    x2 = _TRI_X2_TOP + (_TRI_X2_BOT - _TRI_X2_TOP) * y
    if panel == "tri_l":
        return 0.0, x1
    if panel == "tri_c":
        return x1, x2
    return x2, 1.0


def _rect_overlap_frac(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """Fraction of box `b` (x1, y1, x2, y2) overlapped by box `a` (x1, y1, x2, y2)."""
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    b_area = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return ((ix2 - ix1) * (iy2 - iy1)) / b_area


def _pip_candidates(out_aspect: float, shape: str) -> list[tuple[float, float, float, float]]:
    if shape in ("circle", "diamond", "hex"):
        ph = 0.36
        pw = min(0.42, ph / max(0.5, out_aspect))
    else:
        # Exact canvas aspect ratio (e.g. 16:9) -> zero blank space and zero forced crop on a 16:9 inset source!
        pw, ph = 0.34, 0.34
    margin_x = 0.025
    margin_y = 0.035
    return [
        (1.0 - pw - margin_x, margin_y, pw, ph),  # 0: top-right
        (margin_x, margin_y, pw, ph),  # 1: top-left
        (1.0 - pw - margin_x, 1.0 - ph - margin_y, pw, ph),  # 2: bottom-right
        (margin_x, 1.0 - ph - margin_y, pw, ph),  # 3: bottom-left
    ]


def _score_pip_corners(
    hero_crop: RectOut,
    hero_faces: Sequence[tuple[tuple[float, float, float, float], float, str]],
    out_aspect: float,
    *,
    shape: str = "rounded",
    hero_scene: _SceneSample | None = None,
    inset_scene: _SceneSample | None = None,
) -> list[tuple[float, tuple[float, float, float, float]]]:
    candidates = _pip_candidates(out_aspect, shape)
    cw = max(1e-4, hero_crop.w)
    ch = max(1e-4, hero_crop.h)
    canvas_faces: list[tuple[float, float, float, float]] = []
    for raw_b, _, _ in hero_faces:
        fx1, fy1, fx2, fy2 = _pad_face(raw_b)
        cx1 = max(0.0, min(1.0, (fx1 - hero_crop.x) / cw))
        cy1 = max(0.0, min(1.0, (fy1 - hero_crop.y) / ch))
        cx2 = max(0.0, min(1.0, (fx2 - hero_crop.x) / cw))
        cy2 = max(0.0, min(1.0, (fy2 - hero_crop.y) / ch))
        if cx2 > cx1 + 1e-3 and cy2 > cy1 + 1e-3:
            canvas_faces.append((cx1, cy1, cx2, cy2))

    ranked: list[tuple[float, tuple[float, float, float, float]]] = []
    for ci, (rx, ry, rw, rh) in enumerate(candidates):
        pip_box = (rx, ry, rx + rw, ry + rh)
        occ = sum(_rect_overlap_frac(pip_box, fb) for fb in canvas_faces)
        pen = occ * 14.0
        if hero_scene is not None:
            # Prefer calm, low-clutter corners on the hero background
            pen += hero_scene.corner_busy[ci] * 0.65
            if inset_scene is not None:
                # Reward luma separation between the corner and the inset so the PiP pops cleanly
                lsep = abs(hero_scene.corner_luma[ci] - inset_scene.luma)
                pen += max(0.0, 0.14 - lsep) * 0.8
        ranked.append((pen, (rx, ry, rw, rh)))
    ranked.sort(key=lambda item: item[0])
    return ranked


def choose_pip_rect(
    hero_crop: RectOut,
    hero_faces: Sequence[tuple[tuple[float, float, float, float], float, str]],
    out_aspect: float,
    *,
    shape: str = "rounded",
    hero_scene: _SceneSample | None = None,
    inset_scene: _SceneSample | None = None,
) -> tuple[tuple[float, float, float, float], float]:
    """Choose the cleanest corner `(x, y, w, h)` for a PiP inset avoiding hero faces & cluttered corners."""
    ranked = _score_pip_corners(
        hero_crop, hero_faces, out_aspect, shape=shape, hero_scene=hero_scene, inset_scene=inset_scene
    )
    return ranked[0][1], ranked[0][0]


def choose_pip_rects(
    hero_crop: RectOut,
    hero_faces: Sequence[tuple[tuple[float, float, float, float], float, str]],
    out_aspect: float,
    *,
    count: int = 2,
    shape: str = "rounded",
    hero_scene: _SceneSample | None = None,
) -> tuple[list[tuple[float, float, float, float]], float]:
    """Choose `count` non-overlapping face-free corners for multi-PiP insets, returning `(rects, total_penalty)`."""
    ranked = _score_pip_corners(hero_crop, hero_faces, out_aspect, shape=shape, hero_scene=hero_scene)
    picked = ranked[:count]
    return [r for _, r in picked], sum(p for p, _ in picked)


def evaluate_tile_fit(
    *,
    src_aspect: float,
    tile_rect: tuple[float, float, float, float],
    out_aspect: float,
    mask: str,
    focus_box: tuple[float, float, float, float] | None,
    face_zoom: float,
    tracked_faces: Sequence[tuple[tuple[float, float, float, float], float, str]],
) -> tuple[RectOut, float, set[str]]:
    """Compute a tile's crop, geometric fit penalty (0 = no blank space, no bad/face-clipping crop), and visible people."""
    _, _, rw, rh = tile_rect
    area_share = max(0.01, min(1.0, rw * rh))
    if mask in ("tri_l", "tri_c", "tri_r"):
        # 3-way angled triptych panel: full height, ~1/3 width angled band; shift subject cleanly into its band.
        crop = compute_crop(
            src_aspect=src_aspect,
            tile_aspect=out_aspect,
            area_share=1.0 / 3.0,
            focus_box=focus_box,
            face_zoom=0.0,
            face_boxes=[(b, w) for b, w, _ in tracked_faces],
            allow_blank=False,
        )
        if tracked_faces:
            xs = [0.5 * (b[0] + b[2]) for b, _, _ in tracked_faces]
            mean_x = sum(xs) / len(xs)
            target_cx = 0.17 if mask == "tri_l" else (0.50 if mask == "tri_c" else 0.83)
            new_x = max(0.0, min(1.0 - crop.w, mean_x - target_cx * crop.w))
            crop = RectOut(x=round(new_x, 4), y=crop.y, w=crop.w, h=crop.h)
            visible_p: set[str] = set()
            sliced = 0
            dropped = 0
            cw_f = max(1e-4, crop.w)
            ch_f = max(1e-4, crop.h)
            for b, _, pk in tracked_faces:
                fx1 = (b[0] - crop.x) / cw_f
                fx2 = (b[2] - crop.x) / cw_f
                fy_mid = max(0.0, min(1.0, (0.5 * (b[1] + b[3]) - crop.y) / ch_f))
                lo_x, hi_x = _tri_bounds_at(fy_mid, mask)
                if fx1 >= lo_x + 0.01 and fx2 <= hi_x - 0.01:
                    visible_p.add(pk)
                elif fx2 <= lo_x - 0.01 or fx1 >= hi_x + 0.01:
                    dropped += 1
                else:
                    sliced += 1
            total_p = len({pk for _, _, pk in tracked_faces})
            pen = sliced * 5.0 + (dropped / max(1, total_p)) * 6.5
            return crop, pen, visible_p
        return crop, 0.2, set()

    if mask in ("diag_tl", "diag_br", "diag_bl", "diag_tr", "bezier_l", "bezier_r", "wave_l", "wave_r"):
        # Each diagonal/Bézier half occupies a 0.62-wide canvas rect (`[0, 0.62]` or `[0.38, 1.0]`) so `compute_crop`
        # frames the subject cleanly inside its half with ZERO blank space and ZERO sliced faces!
        is_left = mask in ("diag_tl", "diag_bl", "bezier_l", "wave_l")
        rx, _, rw_h, rh_h = tile_rect
        tile_ar = (rw_h * out_aspect) / max(1e-4, rh_h)
        crop = compute_crop(
            src_aspect=src_aspect,
            tile_aspect=tile_ar,
            area_share=0.5,
            focus_box=focus_box,
            face_zoom=face_zoom * 0.65,
            face_boxes=[(b, w) for b, w, _ in tracked_faces],
            allow_blank=False,
        )
        crop_ar = (crop.w * src_aspect) / max(1e-4, crop.h)
        blank_frac = max(0.0, 1.0 - min(crop_ar / max(1e-4, tile_ar), tile_ar / max(1e-4, crop_ar)))
        if tracked_faces:
            visible_p: set[str] = set()
            sliced = 0
            dropped = 0
            cw_f = max(1e-4, crop.w)
            ch_f = max(1e-4, crop.h)
            for b, _, pk in tracked_faces:
                # Map face box from source coords -> tile coords -> canvas coords
                cx1 = rx + ((b[0] - crop.x) / cw_f) * rw_h
                cx2 = rx + ((b[2] - crop.x) / cw_f) * rw_h
                cy_mid = max(0.0, min(1.0, (0.5 * (b[1] + b[3]) - crop.y) / ch_f))
                split_x = _curve_x_at(cy_mid, mask)
                if is_left:
                    if cx2 <= split_x + 0.015:
                        visible_p.add(pk)
                    elif cx1 >= split_x + 0.03:
                        dropped += 1
                    else:
                        sliced += 1
                else:
                    if cx1 >= split_x - 0.015:
                        visible_p.add(pk)
                    elif cx2 <= split_x - 0.03:
                        dropped += 1
                    else:
                        sliced += 1
            total_p = len({pk for _, _, pk in tracked_faces})
            pen = blank_frac * 18.0 + sliced * 2.5 + (dropped / max(1, total_p)) * 4.5
            return crop, pen, visible_p
        return crop, blank_frac * 18.0 + 0.15, set()

    tile_ar = (rw * out_aspect) / max(1e-4, rh)
    crop = compute_crop(
        src_aspect=src_aspect,
        tile_aspect=tile_ar,
        area_share=area_share,
        focus_box=focus_box,
        face_zoom=face_zoom,
        face_boxes=[(b, w) for b, w, _ in tracked_faces],
        allow_blank=False,
    )
    crop_ar = (crop.w * src_aspect) / max(1e-4, crop.h)
    ar_match = min(crop_ar / max(1e-4, tile_ar), tile_ar / max(1e-4, crop_ar))
    blank_frac = max(0.0, 1.0 - ar_match)
    all_p = {pk for _, _, pk in tracked_faces}
    if tracked_faces:
        # Evaluate core-face SDF containment (forgiving of a minor chin graze so high-rated multi-cam isn't blocked)
        visible_p, shape_clipped, _shape_dropped = _shape_face_visibility(crop, tracked_faces, mask)
        dropped_frac = (len(all_p) - len(visible_p)) / max(1, len(all_p)) if all_p else 0.0
        raw_faces = [b for b, _, _ in tracked_faces]
        rect_clipped = _clips_any_face(crop.x, crop.y, crop.w, crop.h, raw_faces)
    else:
        visible_p = set()
        shape_clipped = 0
        dropped_frac = 0.0
        rect_clipped = False
    # Discarding > 35% of the source frame (e.g. squeezing 16:9 into a tall narrow strip) degrades framing quality.
    crop_loss = max(0.0, (1.0 - crop.w * crop.h) - 0.35)
    # Keep blank space strictly penalised, favour full-face shapes, but allow minor chin/edge grazes when needed to
    # rescue simultaneous high-rated footage!
    pen = (
        blank_frac * 18.0 + dropped_frac * 5.5 + shape_clipped * 2.2 + (3.0 if rect_clipped else 0.0) + crop_loss * 2.0
    )
    return crop, pen, visible_p


def _encode_png_rgba(rgba: NDArray[np.uint8]) -> bytes:
    """Write a small `(H, W, 4)` uint8 array to PNG bytes using only stdlib `zlib` + `struct`."""
    h, w, _ = rgba.shape
    raw_rows = b"".join(b"\x00" + rgba[y].tobytes() for y in range(h))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows, level=6))
        + _chunk(b"IEND", b"")
    )


def _smoothstep(edge0: float, edge1: float, x: NDArray[np.float32]) -> NDArray[np.float32]:
    """Hermite smoothstep in [0, 1] for silky anti-aliased edges without linear-tent creases."""
    t = _np.clip((x - edge0) / max(edge1 - edge0, 1e-6), 0.0, 1.0)
    return (t * t * (3.0 - 2.0 * t)).astype(np.float32)


def _downsample_2x_gray(arr: NDArray[np.float32]) -> NDArray[np.float32]:
    """Box-filter 2x supersampled (2h, 2w) float32 array down to (h, w)."""
    sh, sw = arr.shape
    return arr.reshape(sh // 2, 2, sw // 2, 2).mean(axis=(1, 3)).astype(np.float32)


def _compose_line_over_shadow(
    line_a: NDArray[np.float32],
    shadow_a: NDArray[np.float32],
    color_hex: str,
    *,
    downsample_2x: bool = False,
) -> NDArray[np.uint8]:
    """Composite a coloured anti-aliased line `(r, g, b, line_a)` over a soft black drop shadow `(0, 0, 0, shadow_a)`.
    When `downsample_2x` is True, box-averages the 2x supersampled result in premultiplied RGBA before un-premultiplying."""
    r_c, g_c, b_c = _hex_to_rgb01(color_hex)
    out_a = (line_a + shadow_a * (1.0 - line_a)).astype(np.float32)
    # Shadow RGB is (0, 0, 0), so premultiplied RGB is simply `color * line_a`
    pm_r = (r_c * line_a).astype(np.float32)
    pm_g = (g_c * line_a).astype(np.float32)
    pm_b = (b_c * line_a).astype(np.float32)
    if downsample_2x:
        out_a = _downsample_2x_gray(out_a)
        pm_r = _downsample_2x_gray(pm_r)
        pm_g = _downsample_2x_gray(pm_g)
        pm_b = _downsample_2x_gray(pm_b)
    safe_a = np.maximum(out_a, 1e-5)
    out_r = _np.where(out_a > 1e-4, pm_r / safe_a, 0.0)
    out_g = _np.where(out_a > 1e-4, pm_g / safe_a, 0.0)
    out_b = _np.where(out_a > 1e-4, pm_b / safe_a, 0.0)
    return _np.stack(
        [
            _np.clip(np.rint(out_r * 255.0), 0, 255).astype(np.uint8),
            _np.clip(np.rint(out_g * 255.0), 0, 255).astype(np.uint8),
            _np.clip(np.rint(out_b * 255.0), 0, 255).astype(np.uint8),
            _np.clip(np.rint(out_a * 255.0), 0, 255).astype(np.uint8),
        ],
        axis=-1,
    )


def _stroke_alpha(
    signed_dist: NDArray[np.float32], half_w: float, aa_px: float, opacity: float = 0.96
) -> NDArray[np.float32]:
    """Smooth flat-top anti-aliased stroke centered at `signed_dist == 0`."""
    ad = np.abs(signed_dist).astype(np.float32)
    inner = max(0.0, half_w - aa_px * 0.5)
    outer = half_w + aa_px * 0.5
    return ((1.0 - _smoothstep(inner, outer, ad)) * opacity).astype(np.float32)


def _write_mask_and_border_pngs(
    mask: str,
    w: int,
    h: int,
    directory: str,
    *,
    color_hex: str = "#F2ECE1",
) -> tuple[str, str | None]:
    """Generate (and cache inside `directory`) a 2x-supersampled anti-aliased alpha mask PNG and coloured hairline
    border + soft drop-shadow PNG."""
    ctag = color_hex.lstrip("#").lower() or "f2ece1"
    mask_path = os.path.join(directory, f"mask-{mask}-{w}x{h}.png")
    border_path = os.path.join(directory, f"border-{mask}-{w}x{h}-{ctag}.png")
    if os.path.isfile(mask_path) and (
        os.path.isfile(border_path) or mask in ("diag_tl", "diag_bl", "bezier_l", "wave_l", "tri_l", "tri_c")
    ):
        return mask_path, (border_path if os.path.isfile(border_path) else None)

    ss = 2
    sw, sh_px = w * ss, h * ss
    ys = (np.arange(sh_px, dtype=np.float32) + 0.5)[:, None]
    xs = (np.arange(sw, dtype=np.float32) + 0.5)[None, :]
    aa = 1.6 * ss  # smooth anti-aliasing feather in supersampled pixels
    border_a: NDArray[np.float32] | None = None
    shadow_a: NDArray[np.float32] | None = None
    # Soft drop shadow offset & blur radius for shapes (in supersampled pixels)
    sh_dx, sh_dy = 3.0 * ss, 4.5 * ss
    sh_blur = max(5.5, min(w, h) * 0.020) * ss
    shape_pad = max(8.0, min(w, h) * 0.028) * ss

    if mask == "circle":
        cx, cy = sw * 0.5, sh_px * 0.5
        rad = min(sw, sh_px) * 0.5 - shape_pad
        dist = (np.sqrt((xs - cx) ** 2 + (ys - cy) ** 2) - rad).astype(np.float32)
        dist_sh = (np.sqrt((xs - cx - sh_dx) ** 2 + (ys - cy - sh_dy) ** 2) - rad).astype(np.float32)
        alpha = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, dist)).astype(np.float32)
        border_w = max(2.6, min(w, h) * 0.009) * ss
        border_a = _stroke_alpha((dist + border_w * 0.45).astype(np.float32), border_w * 0.5, aa)
        shadow_a = ((1.0 - alpha) * np.exp(-((np.maximum(dist_sh, 0.0) / sh_blur) ** 2)) * 0.44).astype(np.float32)
    elif mask == "diamond":
        cx, cy = sw * 0.5, sh_px * 0.5
        rad = min(sw, sh_px) * 0.5 - shape_pad
        dist = ((np.abs(xs - cx) + np.abs(ys - cy) - rad) * 0.70710678).astype(np.float32)
        dist_sh = ((np.abs(xs - cx - sh_dx) + np.abs(ys - cy - sh_dy) - rad) * 0.70710678).astype(np.float32)
        alpha = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, dist)).astype(np.float32)
        border_w = max(2.6, min(w, h) * 0.009) * ss
        border_a = _stroke_alpha((dist + border_w * 0.45).astype(np.float32), border_w * 0.5, aa)
        shadow_a = ((1.0 - alpha) * np.exp(-((np.maximum(dist_sh, 0.0) / sh_blur) ** 2)) * 0.44).astype(np.float32)
    elif mask == "hex":
        cx, cy = sw * 0.5, sh_px * 0.5
        rad = min(sw, sh_px) * 0.5 - shape_pad
        px = np.abs(xs - cx)
        py = np.abs(ys - cy)
        dist = (np.maximum(px * 0.8660254 + py * 0.5, py) - rad * 0.8660254).astype(np.float32)
        px_s = np.abs(xs - cx - sh_dx)
        py_s = np.abs(ys - cy - sh_dy)
        dist_sh = (np.maximum(px_s * 0.8660254 + py_s * 0.5, py_s) - rad * 0.8660254).astype(np.float32)
        alpha = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, dist)).astype(np.float32)
        border_w = max(2.6, min(w, h) * 0.009) * ss
        border_a = _stroke_alpha((dist + border_w * 0.45).astype(np.float32), border_w * 0.5, aa)
        shadow_a = ((1.0 - alpha) * np.exp(-((np.maximum(dist_sh, 0.0) / sh_blur) ** 2)) * 0.44).astype(np.float32)
    elif mask == "rounded":
        r = max(8.0, min(w, h) * 0.07) * ss
        qx = np.abs(xs - sw * 0.5) - (sw * 0.5 - r - shape_pad)
        qy = np.abs(ys - sh_px * 0.5) - (sh_px * 0.5 - r - shape_pad)
        dist = (
            np.sqrt(np.maximum(qx, 0.0) ** 2 + np.maximum(qy, 0.0) ** 2) + np.minimum(np.maximum(qx, qy), 0.0) - r
        ).astype(np.float32)
        qx_s = np.abs(xs - sw * 0.5 - sh_dx) - (sw * 0.5 - r - shape_pad)
        qy_s = np.abs(ys - sh_px * 0.5 - sh_dy) - (sh_px * 0.5 - r - shape_pad)
        dist_sh = (
            np.sqrt(np.maximum(qx_s, 0.0) ** 2 + np.maximum(qy_s, 0.0) ** 2)
            + np.minimum(np.maximum(qx_s, qy_s), 0.0)
            - r
        ).astype(np.float32)
        alpha = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, dist)).astype(np.float32)
        border_w = max(2.6, min(w, h) * 0.0085) * ss
        border_a = _stroke_alpha((dist + border_w * 0.45).astype(np.float32), border_w * 0.5, aa)
        shadow_a = ((1.0 - alpha) * np.exp(-((np.maximum(dist_sh, 0.0) / sh_blur) ** 2)) * 0.44).astype(np.float32)
    elif mask in ("tri_l", "tri_c", "tri_r"):

        def _line_sd(x_top: float, x_bot: float) -> NDArray[np.float32]:
            x0, x1 = x_top * sw, x_bot * sw
            nx_l = float(sh_px)
            ny_l = float(x0 - x1)
            nrm = math.hypot(nx_l, ny_l)
            return ((xs - x0) * (nx_l / nrm) + ys * (ny_l / nrm)).astype(np.float32)

        sd1 = _line_sd(_TRI_X1_TOP, _TRI_X1_BOT)
        sd2 = _line_sd(_TRI_X2_TOP, _TRI_X2_BOT)
        if mask == "tri_l":
            dist = sd1
        elif mask == "tri_c":
            dist = np.maximum(-sd1, sd2).astype(np.float32)
        else:
            dist = (-sd2).astype(np.float32)
            line_half = max(2.0, w * 0.0020) * ss
            b1 = _stroke_alpha(sd1, line_half, aa)
            b2 = _stroke_alpha(sd2, line_half, aa)
            border_a = np.maximum(b1, b2).astype(np.float32)
            sh_sig = 7.0 * ss
            s1 = np.exp(-(((sd1 - 2.2 * ss) / sh_sig) ** 2)) * 0.40
            s2 = np.exp(-(((sd2 - 2.2 * ss) / sh_sig) ** 2)) * 0.40
            shadow_a = np.maximum(s1, s2).astype(np.float32)
        alpha = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, dist)).astype(np.float32)
    elif mask in ("diag_tl", "diag_br", "diag_bl", "diag_tr", "bezier_l", "bezier_r", "wave_l", "wave_r"):
        is_left = mask in ("diag_tl", "diag_bl", "bezier_l", "wave_l")
        rx_start = 0.0 if is_left else (1.0 - _SPLIT_HALF_W)
        yn = (np.arange(sh_px, dtype=np.float32) + 0.5) / float(sh_px)
        u = 1.0 - yn
        if mask in ("diag_tl", "diag_br"):
            xc = _DIAG_X0 + (_DIAG_X1 - _DIAG_X0) * yn
            dx_dy = np.full_like(yn, _DIAG_X1 - _DIAG_X0)
        elif mask in ("diag_bl", "diag_tr"):
            xc = _DIAG_X1 + (_DIAG_X0 - _DIAG_X1) * yn
            dx_dy = np.full_like(yn, _DIAG_X0 - _DIAG_X1)
        elif mask in ("bezier_l", "bezier_r"):
            xc = (u**3) * 0.58 + 3.0 * (u**2) * yn * 0.38 + 3.0 * u * (yn**2) * 0.62 + (yn**3) * 0.42
            dx_dy = 3.0 * (u**2) * (0.38 - 0.58) + 6.0 * u * yn * (0.62 - 0.38) + 3.0 * (yn**2) * (0.42 - 0.62)
        else:
            xc = (u**3) * 0.46 + 3.0 * (u**2) * yn * 0.59 + 3.0 * u * (yn**2) * 0.59 + (yn**3) * 0.46
            dx_dy = 3.0 * (u**2) * (0.59 - 0.46) + 3.0 * (yn**2) * (0.46 - 0.59)
        x_curve_px = ((xc - rx_start) / _SPLIT_HALF_W) * float(sw)
        slope_px = dx_dy * (float(sw) / _SPLIT_HALF_W) / float(sh_px)
        perp_scale = 1.0 / np.sqrt(1.0 + slope_px * slope_px)
        signed = ((xs - x_curve_px[:, None]) * perp_scale[:, None]).astype(np.float32)
        dist = signed if is_left else (-signed).astype(np.float32)
        alpha = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, dist)).astype(np.float32)
        if not is_left:
            # Match full-canvas stroke thickness (`0.0020 * W_canvas`, where `w = _SPLIT_HALF_W * W_canvas`)
            line_half = max(2.0, (w / _SPLIT_HALF_W) * 0.0020) * ss
            border_a = _stroke_alpha(signed, line_half, aa)
            sh_sig = 7.0 * ss
            shadow_a = (np.exp(-(((signed - 2.2 * ss) / sh_sig) ** 2)) * 0.40).astype(np.float32)
    else:
        alpha = np.ones((sh_px, sw), dtype=np.float32)

    if not os.path.isfile(mask_path):
        alpha_ds = _downsample_2x_gray(alpha)
        m_u8: NDArray[np.uint8] = _np.clip(np.rint(alpha_ds * 255.0), 0, 255).astype(np.uint8)
        m_rgba: NDArray[np.uint8] = _np.stack([m_u8, m_u8, m_u8, np.full((h, w), 255, dtype=np.uint8)], axis=-1)
        with open(mask_path, "wb") as f:
            f.write(_encode_png_rgba(m_rgba))

    if border_a is not None:
        sh_arr = shadow_a if shadow_a is not None else np.zeros((sh_px, sw), dtype=np.float32)
        b_rgba = _compose_line_over_shadow(border_a, sh_arr, color_hex, downsample_2x=True)
        with open(border_path, "wb") as f:
            f.write(_encode_png_rgba(b_rgba))
        return mask_path, border_path
    return mask_path, None


def _write_split_seams_png(
    rects: Sequence[RectOut],
    w: int,
    h: int,
    color_hex: str,
    directory: str,
) -> str | None:
    """Generate a 2x-supersampled full-canvas RGBA PNG drawing consistent coloured hairline dividers + soft drop shadow
    along every internal seam of a rectangular split layout (`split`, `hsplit`, `weighted`, `bento`)."""
    # Collect internal vertical & horizontal seam segments: (x_px, y0_px, y1_px) and (y_px, x0_px, x1_px)
    v_seams: list[tuple[float, float, float]] = []
    h_seams: list[tuple[float, float, float]] = []
    ss = 2
    sw, sh_px = w * ss, h * ss
    for r in rects:
        x0, y0, x1, y1 = r.x * sw, r.y * sh_px, (r.x + r.w) * sw, (r.y + r.h) * sh_px
        if r.x > 0.005:
            v_seams.append((x0, y0, y1))
        if r.x + r.w < 0.995:
            v_seams.append((x1, y0, y1))
        if r.y > 0.005:
            h_seams.append((y0, x0, x1))
        if r.y + r.h < 0.995:
            h_seams.append((y1, x0, x1))
    if not v_seams and not h_seams:
        return None

    sig = hashlib.sha256(
        f"{w}x{h}:{color_hex}:{[(round(r.x, 3), round(r.y, 3), round(r.w, 3), round(r.h, 3)) for r in rects]}".encode()
    ).hexdigest()[:16]
    out_path = os.path.join(directory, f"seams-{sig}.png")
    if os.path.isfile(out_path):
        return out_path

    ys = (np.arange(sh_px, dtype=np.float32) + 0.5)[:, None]
    xs = (np.arange(sw, dtype=np.float32) + 0.5)[None, :]
    aa = 1.6 * ss
    line_half = max(2.0, w * 0.0020) * ss
    sh_sig = 7.0 * ss
    line_a = np.zeros((sh_px, sw), dtype=np.float32)
    shadow_a = np.zeros((sh_px, sw), dtype=np.float32)

    for sx, y0, y1 in v_seams:
        in_y = (ys >= y0 - line_half) & (ys <= y1 + line_half)
        dx = (xs - sx).astype(np.float32)
        la = _np.where(in_y, _stroke_alpha(dx, line_half, aa), 0.0)
        sa = _np.where(in_y, np.exp(-(((dx - 2.2 * ss) / sh_sig) ** 2)) * 0.40, 0.0)
        line_a = np.maximum(line_a, la).astype(np.float32)
        shadow_a = np.maximum(shadow_a, sa).astype(np.float32)

    for sy, x0, x1 in h_seams:
        in_x = (xs >= x0 - line_half) & (xs <= x1 + line_half)
        dy = (ys - sy).astype(np.float32)
        la = _np.where(in_x, _stroke_alpha(dy, line_half, aa), 0.0)
        sa = _np.where(in_x, np.exp(-(((dy - 2.2 * ss) / sh_sig) ** 2)) * 0.40, 0.0)
        line_a = np.maximum(line_a, la).astype(np.float32)
        shadow_a = np.maximum(shadow_a, sa).astype(np.float32)

    rgba = _compose_line_over_shadow(line_a, shadow_a, color_hex, downsample_2x=True)
    with open(out_path, "wb") as f:
        f.write(_encode_png_rgba(rgba))
    return out_path


# --- Core optimiser --------------------------------------------------------------------------------------------------


def _source_aspect(source: Source) -> float:
    probe = media.Probe.from_json(source.path, source.probe)
    if probe.video is not None and probe.video.width and probe.video.height:
        return float(probe.video.width) / float(probe.video.height)
    return 16.0 / 9.0


def active_visionmixer_filter(doc: dict[str, Any]) -> dict[str, Any] | None:
    """Return the top-most (highest lane) `visionmixer` filter on `doc`, or `None` if there is none."""
    found = [f for f in (doc.get("filters") or ()) if f.get("kind") == NAME]
    if not found:
        return None
    found.sort(key=lambda f: (int(f.get("lane") or 0), mediatime.rational(f["at"]), f["id"]))
    return found[-1]


_PIP_MORPH_NEXT: dict[str, str] = {
    "rounded": "circle",
    "circle": "hex",
    "hex": "rounded",
    "diamond": "circle",
}

_CURVE_MORPH_PAIR: dict[tuple[str, str], tuple[str, str]] = {
    ("diag_tl", "diag_br"): ("bezier_l", "bezier_r"),
    ("diag_bl", "diag_tr"): ("wave_l", "wave_r"),
    ("bezier_l", "bezier_r"): ("wave_l", "wave_r"),
    ("wave_l", "wave_r"): ("bezier_l", "bezier_r"),
}


def _zoom_rect_safe(
    base: RectOut,
    zoom_factor: float,
    *,
    focus_xy: tuple[float, float] | None = None,
    faces: Sequence[tuple[tuple[float, float, float, float], float, str]] = (),
) -> RectOut:
    """Zoom `base` by `zoom_factor` (>1 zooms in, <1 zooms out) around `focus_xy` while keeping all visible `faces`
    inside the resulting crop and clamping strictly to `[0, 1] x [0, 1]`."""
    zf = max(0.75, min(1.35, zoom_factor))
    nw = max(0.15, min(1.0, base.w / zf))
    nh = max(0.15, min(1.0, base.h / zf))
    # Preserve base aspect ratio if clamped at 1.0
    if nw >= 1.0 and base.w > 0:
        nh = min(1.0, base.h * (1.0 / base.w))
    elif nh >= 1.0 and base.h > 0:
        nw = min(1.0, base.w * (1.0 / base.h))
    cx = focus_xy[0] if focus_xy is not None else (base.x + base.w * 0.5)
    cy = focus_xy[1] if focus_xy is not None else (base.y + base.h * 0.5)
    nx = max(0.0, min(1.0 - nw, cx - nw * 0.5))
    ny = max(0.0, min(1.0 - nh, cy - nh * 0.5))
    # Ensure every face visible in `base` remains comfortably inside `(nx, ny, nw, nh)`
    if faces:
        vis_boxes = [
            b
            for b, _, _ in faces
            if b[0] >= base.x - 0.02
            and b[2] <= base.x + base.w + 0.02
            and b[1] >= base.y - 0.02
            and b[3] <= base.y + base.h + 0.02
        ]
        if vis_boxes:
            fx1 = max(0.0, min(b[0] for b in vis_boxes) - 0.02)
            fy1 = max(0.0, min(b[1] for b in vis_boxes) - 0.02)
            fx2 = min(1.0, max(b[2] for b in vis_boxes) + 0.02)
            fy2 = min(1.0, max(b[3] for b in vis_boxes) + 0.02)
            if (fx2 - fx1) > nw or (fy2 - fy1) > nh:
                return base
            nx = min(max(nx, fx2 - nw), fx1)
            ny = min(max(ny, fy2 - nh), fy1)
            nx = max(0.0, min(1.0 - nw, nx))
            ny = max(0.0, min(1.0 - nh, ny))
    return RectOut(x=round(nx, 4), y=round(ny, 4), w=round(nw, 4), h=round(nh, 4))


def _rects_differ(a: RectOut, b: RectOut | None, eps: float = 0.004) -> bool:
    if b is None:
        return False
    return abs(a.x - b.x) > eps or abs(a.y - b.y) > eps or abs(a.w - b.w) > eps or abs(a.h - b.h) > eps


def _eval_ease(p: float, ease: str = "inout") -> float:
    t = max(0.0, min(1.0, p))
    if ease == "linear":
        return t
    if ease == "in":
        return t * t * t
    if ease == "out":
        u = 1.0 - t
        return 1.0 - u * u * u
    # Smooth cubic ease-in-out
    return t * t * (3.0 - 2.0 * t)


def _crop_move_preserves_visibility(
    crop_s: RectOut,
    crop_e: RectOut,
    faces_a: Sequence[tuple[tuple[float, float, float, float], float, str]],
    faces_mid: Sequence[tuple[tuple[float, float, float, float], float, str]],
    faces_b: Sequence[tuple[tuple[float, float, float, float], float, str]],
    mask_name: str,
    *,
    min_vis: int,
    max_clip: int,
    pip_rects: Sequence[tuple[float, float, float, float]] = (),
) -> bool:
    """True when a pan/zoom move from `crop_s` to `crop_e` preserves face visibility (no extra clips/drops and zero
    hero-face overlap behind any PiP inset) at start, midpoint, and end of the segment."""
    mid_c = RectOut(
        x=0.5 * (crop_s.x + crop_e.x),
        y=0.5 * (crop_s.y + crop_e.y),
        w=0.5 * (crop_s.w + crop_e.w),
        h=0.5 * (crop_s.h + crop_e.h),
    )
    for ck_c, ck_f in ((crop_s, faces_a), (mid_c, faces_mid), (crop_e, faces_b)):
        vis_k, clip_k, _ = _shape_face_visibility(ck_c, ck_f, mask_name)
        if clip_k > max_clip or len(vis_k) < min_vis:
            return False
        if pip_rects:
            cw_k = max(1e-4, ck_c.w)
            ch_k = max(1e-4, ck_c.h)
            for prx, pry, prw, prh in pip_rects:
                for fb, _, _ in ck_f:
                    fx1, fy1, fx2, fy2 = _pad_face(fb)
                    cx1 = (fx1 - ck_c.x) / cw_k
                    cy1 = (fy1 - ck_c.y) / ch_k
                    cx2 = (fx2 - ck_c.x) / cw_k
                    cy2 = (fy2 - ck_c.y) / ch_k
                    if min(prx + prw, cx2) > max(prx, cx1) + 1e-3 and min(pry + prh, cy2) > max(pry, cy1) + 1e-3:
                        return False
    return True


def _lerp_hex(c0: str, c1: str, t: float) -> str:
    r0, g0, b0 = _hex_to_rgb01(c0)
    r1, g1, b1 = _hex_to_rgb01(c1)
    u = max(0.0, min(1.0, t))
    r = round((r0 + (r1 - r0) * u) * 255.0)
    g = round((g0 + (g1 - g0) * u) * 255.0)
    b = round((b0 + (b1 - b0) * u) * 255.0)
    return f"#{max(0, min(255, r)):02X}{max(0, min(255, g)):02X}{max(0, min(255, b)):02X}"


def plan_vision_mix(
    db: Session,
    doc: dict[str, Any],
    vm_filter: dict[str, Any],
    *,
    lo: Fraction | None = None,
    hi: Fraction | None = None,
    compute_motion: bool = True,
    target_aspect: float | None = None,
) -> VisionMixPlanOut:
    """Optimise a beat-synced, speech-aware, face/motion-cropped multi-cam layout for `vm_filter`."""
    params = validate_params(vm_filter.get("params") or {})
    seed = int(vm_filter.get("seed") or 0)
    rng = random.Random(seed)  # noqa: S311

    f_start = mediatime.rational(vm_filter["at"])
    f_end = f_start + mediatime.rational(vm_filter["length"])
    win_lo = float(max(f_start, lo) if lo is not None else f_start)
    win_hi = float(min(f_end, hi) if hi is not None else f_end)
    default_ar = target_aspect if target_aspect is not None else 16.0 / 9.0
    if win_hi <= win_lo:
        return VisionMixPlanOut(filter_id=str(vm_filter["id"]), bpm=120.0, beats=[], output_aspect=round(default_ar, 4))

    # Gather all enabled video shots overlapping [win_lo, win_hi)
    video_shots: list[dict[str, Any]] = []
    audio_ref: dict[str, Any] | None = None
    for s in doc.get("shots") or ():
        dom = timeline_doc.shot_domain(s)
        if dom == "audio" and not s.get("mute") and audio_ref is None:
            audio_ref = s
        if dom != "video" or s.get("video_mute"):
            continue
        sa = float(mediatime.rational(s["at"]))
        raw_spd = s.get("speed")
        spd = float(raw_spd) if isinstance(raw_spd, (int, float)) and raw_spd > 0.0 else 1.0
        sb = sa + float(mediatime.rational(s["end"]) - mediatime.rational(s["start"])) / spd
        if sb > win_lo and sa < win_hi:
            video_shots.append(s)

    if not video_shots:
        return VisionMixPlanOut(filter_id=str(vm_filter["id"]), bpm=120.0, beats=[], output_aspect=round(default_ar, 4))

    # Clamp planning span to the actual available video footage (never emit trailing black past the last clip)
    vid_lo = min(float(mediatime.rational(s["at"])) for s in video_shots)
    vid_hi = max(
        float(mediatime.rational(s["at"]))
        + float(mediatime.rational(s["end"]) - mediatime.rational(s["start"]))
        / (float(s["speed"]) if isinstance(s.get("speed"), (int, float)) and float(s["speed"]) > 0.0 else 1.0)
        for s in video_shots
    )
    win_lo = max(win_lo, vid_lo)
    win_hi = min(win_hi, vid_hi)
    if win_hi <= win_lo:
        return VisionMixPlanOut(filter_id=str(vm_filter["id"]), bpm=120.0, beats=[], output_aspect=round(default_ar, 4))

    video_shots.sort(key=lambda s: (timeline_doc.shot_lane(s), float(mediatime.rational(s["at"])), s["id"]))

    # Load DB sources & per-source signals
    sources_by_id: dict[int, Source] = {}
    for s in video_shots + ([audio_ref] if audio_ref else []):
        sid = int(s["source_id"])
        if sid not in sources_by_id:
            src = db.get(Source, sid)
            if src is not None:
                sources_by_id[sid] = src

    first_src = sources_by_id.get(int(video_shots[0]["source_id"]))
    out_aspect = (
        target_aspect
        if target_aspect is not None
        else (_source_aspect(first_src) if first_src is not None else 16.0 / 9.0)
    )

    # Detect BPM & beat grid from aligned reference audio (preferred) or first video shot
    beat_shot = audio_ref if audio_ref is not None else video_shots[0]
    beat_src = sources_by_id.get(int(beat_shot["source_id"]))
    if beat_src is not None:
        bs_at = float(mediatime.rational(beat_shot["at"]))
        bs_start = float(mediatime.rational(beat_shot["start"]))
        bs_end = float(mediatime.rational(beat_shot["end"]))
        bs_raw_spd = beat_shot.get("speed")
        bs_spd = float(bs_raw_spd) if isinstance(bs_raw_spd, (int, float)) and bs_raw_spd > 0.0 else 1.0
        clip_off = float(beat_src.clip_start or 0.0)
        rel_lo_src = max(0.0, win_lo - bs_at) * bs_spd
        rel_dur_src = max(0.1, min(bs_end - bs_start - rel_lo_src, (win_hi - max(win_lo, bs_at)) * bs_spd))
        raw_bpm, raw_beats = detect_beats(beat_src.path, start=clip_off + bs_start + rel_lo_src, duration=rel_dur_src)
        bpm = round(raw_bpm * bs_spd, 2)
        beat_origin = max(win_lo, bs_at)
        beats = [round(beat_origin + b / bs_spd, 4) for b in raw_beats if win_lo <= beat_origin + b / bs_spd <= win_hi]
    else:
        bpm, beats = 120.0, []

    step_s = 60.0 / max(60.0, bpm)
    if not beats:
        beats = [round(win_lo, 4)]
    # Back-fill regular BPM beats before the reference audio starts (e.g. intro footage before music)
    while beats[0] - step_s > win_lo + 0.1:
        beats.insert(0, round(beats[0] - step_s, 4))
    if beats[0] > win_lo + 0.05:
        beats.insert(0, round(win_lo, 4))
    while beats[-1] + step_s < win_hi - 0.1:
        beats.append(round(beats[-1] + step_s, 4))
    if beats[-1] < win_hi - 0.05:
        beats.append(round(win_hi, 4))

    # Music intensity & beat/downbeat strength aligned to `beats` (quiet 0.0 before/after music track)
    if beat_src is not None:
        bs_at = float(mediatime.rational(beat_shot["at"]))
        bs_start = float(mediatime.rational(beat_shot["start"]))
        bs_end = float(mediatime.rational(beat_shot["end"]))
        bs_raw_spd = beat_shot.get("speed")
        bs_spd = float(bs_raw_spd) if isinstance(bs_raw_spd, (int, float)) and bs_raw_spd > 0.0 else 1.0
        clip_off = float(beat_src.clip_start or 0.0)
        rel_lo_src = max(0.0, win_lo - bs_at) * bs_spd
        rel_dur_src = max(0.1, min(bs_end - bs_start - rel_lo_src, (win_hi - max(win_lo, bs_at)) * bs_spd))
        beat_origin = max(win_lo, bs_at)
        music_end = bs_at + (bs_end - bs_start) / bs_spd
        rel_beats = [max(0.0, (b - beat_origin) * bs_spd) for b in beats]
        env_int, env_bstr = compute_music_envelope(
            beat_src.path, rel_beats, start=clip_off + bs_start + rel_lo_src, duration=rel_dur_src
        )
        # Intervals strictly before music starts or after music ends have quiet intensity (0.0)
        for bi in range(len(env_int)):
            if beats[bi + 1] <= bs_at + 0.05 or beats[bi] >= music_end - 0.05:
                env_int[bi] = 0.0
    else:
        env_int = [0.5] * max(0, len(beats) - 1)
        env_bstr = [0.55 if (i % 4 == 0) else (0.25 if (i % 2 == 0) else 0.1) for i in range(len(beats))]

    # Preload per-source ratings, cuts, face boxes, speech words, motion grids, and scene visual signatures
    rating_pts: dict[int, list[tuple[float, int]]] = {}
    rating_cuts: dict[int, list[tuple[float, float]]] = {}
    face_samples: dict[int, list[_FaceSample]] = {}
    speech_words: dict[int, list[tuple[float, float]]] = {}
    speech_segs: dict[int, list[tuple[float, float, str]]] = {}
    motion_grids: dict[int, list[tuple[float, float, tuple[float, float, float, float] | None]]] = {}
    scene_features: dict[int, list[_SceneSample]] = {}
    face_qualities: dict[int, list[_FaceQualityPoint]] = {}
    src_aspects: dict[int, float] = {}

    for sid, src in sources_by_id.items():
        if not any(int(s["source_id"]) == sid for s in video_shots):
            continue
        dur = float(src.duration or 0.0)
        rating_pts[sid] = [(r.at, r.rating) for r in ratings.list_ratings(db, src)]
        rating_cuts[sid] = _cuts_from_shots(db, src, dur)
        face_samples[sid] = _face_samples_for_source(db, src)
        speech_words[sid] = _speech_words_for_source(db, src)
        speech_segs[sid] = _speech_segments_for_source(db, src)
        src_aspects[sid] = _source_aspect(src)
        motion_grids[sid] = _motion_grid_for_source(
            src.path, start=float(src.clip_start or 0.0), duration=min(dur, 600.0), allow_decode=compute_motion
        )
        scene_features[sid] = _scene_features_for_source(
            src.path, start=float(src.clip_start or 0.0), duration=min(dur, 600.0), allow_decode=compute_motion
        )
        face_qualities[sid] = _face_quality_for_source(
            src.path,
            face_samples[sid],
            start=float(src.clip_start or 0.0),
            duration=min(dur, 600.0),
            allow_decode=compute_motion,
        )

    def shot_speed(s: dict[str, Any]) -> float:
        raw = s.get("speed")
        if isinstance(raw, (int, float)) and raw > 0.0:
            return float(raw)
        return 1.0

    def shot_span(s: dict[str, Any]) -> tuple[float, float, float, float]:
        sa = float(mediatime.rational(s["at"]))
        ss = float(mediatime.rational(s["start"]))
        se = float(mediatime.rational(s["end"]))
        spd = shot_speed(s)
        return sa, sa + (se - ss) / spd, ss, se

    def to_src_time(s: dict[str, Any], tl_t: float) -> float:
        sa, _, ss, _ = shot_span(s)
        return ss + (tl_t - sa) * shot_speed(s)

    person_keys = _assign_person_keys(face_samples)
    n_shots = len(video_shots)
    n_int = max(0, len(beats) - 1)
    if n_int == 0:
        return VisionMixPlanOut(
            filter_id=str(vm_filter["id"]), bpm=bpm, beats=beats, output_aspect=round(out_aspect, 4), segments=[]
        )

    def raw_score_and_focus(
        s: dict[str, Any], t0: float, t1: float
    ) -> tuple[
        float,
        float,
        list[tuple[tuple[float, float, float, float], float, str]],
        tuple[float, float, float, float] | None,
        frozenset[int],
        list[NDArray[np.float32]],
    ]:
        sid = int(s["source_id"])
        st0 = to_src_time(s, t0)
        st1 = to_src_time(s, t1)
        mid = 0.5 * (st0 + st1)

        r_val = evaluate_rating_at(mid, rating_pts.get(sid, ()), rating_cuts.get(sid, ()))
        r_raw = 3.0 if r_val is None else float(r_val)
        r_norm = (r_raw - 1.0) / 4.0

        f_tracks, f_score, person_ids, embeddings = _face_tracks_in(face_samples.get(sid, ()), st0, st1)
        tracked_faces = [(box, wt, person_keys.get((sid, tid), f"t:{sid}:{tid}")) for box, wt, tid in f_tracks]

        m_list = [m for m in motion_grids.get(sid, ()) if st0 - 0.5 <= m[0] <= st1 + 0.5]
        m_score = float(np.mean([m[1] for m in m_list])) if m_list else 0.0
        m_boxes = [m[2] for m in m_list if m[2] is not None]
        m_box: tuple[float, float, float, float] | None = None
        if m_boxes:
            m_box = (
                min(b[0] for b in m_boxes),
                min(b[1] for b in m_boxes),
                max(b[2] for b in m_boxes),
                max(b[3] for b in m_boxes),
            )

        fq = _face_quality_at(face_qualities.get(sid, ()), mid)
        # Penalise eyes closed, unsmiling, or looking down via `fq` (centred at 0.55)
        face_q_term = (fq - 0.55) * 0.85 if tracked_faces else 0.0
        score = (
            float(params["rating_weight"]) * r_norm
            + 0.6 * f_score
            + face_q_term
            + float(params["motion_weight"]) * m_score
        )
        return score, r_raw, tracked_faces, m_box, person_ids, embeddings

    # Precompute per-beat signals for O(1) segment evaluation during simulated annealing
    beat_dt = np.array([beats[i + 1] - beats[i] for i in range(n_int)], dtype=np.float64)
    intensity_arr = np.array(env_int[:n_int], dtype=np.float64)
    bstr_arr = np.array(env_bstr[: n_int + 1], dtype=np.float64)

    valid = np.zeros((n_shots, n_int), dtype=bool)
    raw_mat = np.zeros((n_shots, n_int), dtype=np.float64)
    peak_mat = np.zeros((n_shots, n_int), dtype=np.float64)
    hr_mat = np.zeros((n_shots, n_int), dtype=np.float64)  # high-rated footage weight (4-star=1.0, 5-star=2.2)
    banter_mat = np.zeros((n_shots, n_int), dtype=np.float64)  # clear spoken banter weight outside music span
    occl_mat = np.zeros((n_shots, n_int), dtype=np.float64)  # hand-over-lens / faceless drop penalty per beat
    speech_cut_pen = np.zeros((n_shots, n_int + 1), dtype=np.float64)
    speech_utt_cut_pen = np.zeros((n_shots, n_int + 1), dtype=np.float64)

    beat_faces: list[list[list[tuple[tuple[float, float, float, float], float, str]]]] = [
        [[] for _ in range(n_int)] for _ in range(n_shots)
    ]
    beat_motion: list[list[tuple[float, float, float, float] | None]] = [
        [None for _ in range(n_int)] for _ in range(n_shots)
    ]
    beat_scene: list[list[_SceneSample | None]] = [[None for _ in range(n_int)] for _ in range(n_shots)]
    shot_pids: list[set[int]] = [set() for _ in range(n_shots)]
    shot_pkeys_all: list[set[str]] = [set() for _ in range(n_shots)]
    shot_embs: list[list[NDArray[np.float32]]] = [[] for _ in range(n_shots)]
    shot_fps: list[str] = []
    for s in video_shots:
        src_obj = sources_by_id.get(int(s["source_id"]))
        shot_fps.append(src_obj.fingerprint if src_obj is not None else "")

    person_avail_s: dict[str, float] = {}
    for bi in range(n_int):
        b0, b1 = beats[bi], beats[bi + 1]
        dt = float(beat_dt[bi])
        present_in_beat: set[str] = set()
        for si, s in enumerate(video_shots):
            sa, sb, _, _ = shot_span(s)
            if sa <= b0 + 0.05 and sb >= b1 - 0.05:
                valid[si, bi] = True
                sc, r_raw, tracked_faces, m_box, pids, embs = raw_score_and_focus(s, b0, b1)
                # Outside the singing/music span, reward cameras actively speaking clear transcribed banter
                if beat_src is not None and float(intensity_arr[bi]) <= 0.01:
                    bq = _banter_quality_in(
                        speech_segs.get(int(s["source_id"]), ()), to_src_time(s, b0), to_src_time(s, b1)
                    )
                    banter_mat[si, bi] = bq
                    sc += 0.85 * bq
                raw_mat[si, bi] = sc
                peak_mat[si, bi] = (
                    max(0.0, r_raw - 3.2) * 0.30 * float(params["rating_weight"]) + 0.35 * banter_mat[si, bi]
                )
                if r_raw >= 4.5:
                    hr_mat[si, bi] = 2.2
                elif r_raw >= 3.8:
                    hr_mat[si, bi] = 1.0
                elif r_raw >= 3.4:
                    hr_mat[si, bi] = 0.25
                beat_faces[si][bi] = tracked_faces
                beat_motion[si][bi] = m_box
                st0_s, st1_s = to_src_time(s, b0), to_src_time(s, b1)
                sc_list = scene_features.get(int(s["source_id"]), ())
                sc_now = _scene_at(sc_list, 0.5 * (st0_s + st1_s))
                beat_scene[si][bi] = sc_now
                # Detect hand-over-lens / camera-away / extreme colour or blur anomalies from per-frame
                # track-baseline variance, plus tight-window faceless drops on cameras that normally show faces.
                anom = _scene_max_anomaly_in(sc_list, st0_s, st1_s, pad=0.2)
                fs_list = face_samples.get(int(s["source_id"]), ())
                if fs_list:
                    strict_face = any(st0_s - 0.25 <= f.time <= st1_s + 0.25 for f in fs_list)
                    if not strict_face:
                        _, _, ss_clip, se_clip = shot_span(s)
                        near_edge = (st0_s - ss_clip < 1.5) or (se_clip - st1_s < 1.5)
                        anom = max(anom, 1.5 if near_edge else 0.8)
                occl_mat[si, bi] = anom
                shot_pids[si].update(pids)
                if embs and len(shot_embs[si]) < 8:
                    shot_embs[si].extend(embs[:2])
                if tracked_faces:
                    for _, _, pk in tracked_faces:
                        present_in_beat.add(pk)
                        shot_pkeys_all[si].add(pk)
                else:
                    sk = f"s:{s['id']}"
                    present_in_beat.add(sk)
                    shot_pkeys_all[si].add(sk)
        for pk in present_in_beat:
            person_avail_s[pk] = person_avail_s.get(pk, 0.0) + dt

    # Automatic head-setup & tail-teardown guard: detect when someone walks back from pressing Record (head)
    # or gets up / leaves shot / leans into the lens to press Stop (tail), and mark those beats occluded (>= 2.5)
    # so the mixer cuts away cleanly instead of showing people messing with the camera.
    for si, s in enumerate(video_shots):
        fs_all = [f for f in face_samples.get(int(s["source_id"]), ()) if f.score >= 0.45 and f.person_id is not None]
        if len(fs_all) < 10:
            continue
        _, _, ss_clip, se_clip = shot_span(s)
        clip_dur = se_clip - ss_clip
        if clip_dur < 12.0:
            continue
        mid_lo = ss_clip + 0.20 * clip_dur
        mid_hi = ss_clip + 0.80 * clip_dur
        fw_by_pid: dict[int, list[float]] = {}
        for f in fs_all:
            if mid_lo <= f.time <= mid_hi and f.person_id is not None:
                fw_by_pid.setdefault(f.person_id, []).append(f.box[2] - f.box[0])
        if not fw_by_pid:
            continue
        med_fw = {pid: sorted(ws)[len(ws) // 2] for pid, ws in fw_by_pid.items() if len(ws) >= 3}
        if not med_fw:
            continue
        # Typical cast count in the stable middle 60% of the shot
        mid_counts: list[int] = []
        for bi in range(n_int):
            if not valid[si, bi]:
                continue
            st_mid = to_src_time(s, 0.5 * (beats[bi] + beats[bi + 1]))
            if mid_lo <= st_mid <= mid_hi:
                vis_p = {f.person_id for f in fs_all if abs(f.time - st_mid) <= 0.35}
                mid_counts.append(len(vis_p))
        typical_cast = sorted(mid_counts)[len(mid_counts) // 2] if mid_counts else len(med_fw)

        # Helper to check whether beat `bi` shows someone approaching the lens (instant) or leaving shot
        def _cam_mess_flags(
            bi_k: int,
            *,
            fw_thr: float,
            shot: dict[str, Any] = s,
            samples: list[_FaceSample] = fs_all,
            cast_n: int = typical_cast,
            fw_med: dict[int, float] = med_fw,
        ) -> tuple[bool, bool]:
            st_mid = to_src_time(shot, 0.5 * (beats[bi_k] + beats[bi_k + 1]))
            near = [f for f in samples if abs(f.time - st_mid) <= 0.35]
            vis_pids = {f.person_id for f in near}
            shortfall = (cast_n >= 2 and len(vis_pids) < cast_n) or (cast_n >= 1 and len(vis_pids) == 0)
            balloon = any(
                f.person_id in fw_med
                and fw_med[f.person_id] > 0.01
                and (f.box[2] - f.box[0]) / fw_med[f.person_id] >= fw_thr
                for f in near
            )
            return balloon, shortfall

        # Head setup (first <= 11s, clamped to first 35% of short clips)
        head_hi = min(ss_clip + 0.35 * clip_dur, ss_clip + 11.0)
        head_bis = [
            bi for bi in range(n_int) if valid[si, bi] and to_src_time(s, 0.5 * (beats[bi] + beats[bi + 1])) <= head_hi
        ]
        head_flags = [_cam_mess_flags(bi, fw_thr=1.42) for bi in head_bis]
        for idx_b, bi in enumerate(head_bis):
            bal, shf = head_flags[idx_b]
            st_mid = to_src_time(s, 0.5 * (beats[bi] + beats[bi + 1]))
            persists = shf and (
                (st_mid - ss_clip) <= 1.5
                or (idx_b > 0 and head_flags[idx_b - 1][1])
                or (idx_b + 1 < len(head_bis) and head_flags[idx_b + 1][1])
            )
            if bal or persists:
                occl_mat[si, bi] = max(occl_mat[si, bi], 2.5)

        # Tail teardown (last <= 18s, clamped to last 45% of short clips so middle of 12-18s clips is untouched)
        tail_lo = max(ss_clip + 0.55 * clip_dur, se_clip - 18.0)
        tail_bis = [
            bi for bi in range(n_int) if valid[si, bi] and to_src_time(s, 0.5 * (beats[bi] + beats[bi + 1])) >= tail_lo
        ]
        tail_flags = [_cam_mess_flags(bi, fw_thr=1.38) for bi in tail_bis]
        for idx_b, bi in enumerate(tail_bis):
            bal, shf = tail_flags[idx_b]
            st_mid = to_src_time(s, 0.5 * (beats[bi] + beats[bi + 1]))
            persists = shf and (
                (se_clip - st_mid) <= 1.5
                or (idx_b > 0 and tail_flags[idx_b - 1][1])
                or (idx_b + 1 < len(tail_bis) and tail_flags[idx_b + 1][1])
            )
            if bal or persists:
                occl_mat[si, bi] = max(occl_mat[si, bi], 2.5)

    # Hard-disqualify severely occluded / hand-over-lens / camera-messing beats (anomaly >= 2.0) whenever another
    # clean camera is available at that beat, so SA can never accidentally include a covered-lens or teardown frame.
    for bi in range(n_int):
        has_clean = any(valid[si, bi] and occl_mat[si, bi] < 1.5 for si in range(n_shots))
        if has_clean:
            for si in range(n_shots):
                if valid[si, bi] and occl_mat[si, bi] >= 2.0:
                    valid[si, bi] = False

    # Outside music span, penalise non-dialogue beats when another valid camera is actively speaking banter
    any_banter_beat = [
        bool(
            beat_src is not None
            and float(intensity_arr[bi]) <= 0.01
            and any(banter_mat[si, bi] >= 0.25 for si in range(n_shots))
        )
        for bi in range(n_int)
    ]
    banter_silent_mat = np.zeros((n_shots, n_int), dtype=np.float64)
    for bi in range(n_int):
        if any_banter_beat[bi]:
            for si in range(n_shots):
                if valid[si, bi] and banter_mat[si, bi] < 0.15:
                    banter_silent_mat[si, bi] = 1.0

    for si, s in enumerate(video_shots):
        sid = int(s["source_id"])
        sa, sb, _, _ = shot_span(s)
        words = speech_words.get(sid, ())
        clear_utts = [(ss, se) for ss, se, txt in speech_segs.get(sid, ()) if _banter_text_quality(txt) >= 0.25]
        for bi in range(n_int + 1):
            if sa <= beats[bi] <= sb:
                st = to_src_time(s, beats[bi])
                if _is_mid_word(st, words, margin=0.04):
                    speech_cut_pen[si, bi] = 1.0
                if any(ss + 0.12 < st < se - 0.12 for ss, se in clear_utts):
                    speech_utt_cut_pen[si, bi] = 1.0

    # Same-person / same-fingerprint conflict matrix (used both to forbid simultaneous dupes AND penalise consecutive cuts)
    shares_person = np.zeros((n_shots, n_shots), dtype=bool)
    for i in range(n_shots):
        for j in range(n_shots):
            if (
                i == j
                or (shot_fps[i] and shot_fps[i] == shot_fps[j])
                or (shot_pids[i] and (shot_pids[i] & shot_pids[j]))
                or (shot_pkeys_all[i] and (shot_pkeys_all[i] & shot_pkeys_all[j]))
                or (shot_embs[i] and shot_embs[j] and _embeddings_match(shot_embs[i], shot_embs[j]))
            ):
                shares_person[i, j] = True

    # Normalise raw scores per shot when `normalize_scores` is on
    score_mat: NDArray[np.float64] = np.zeros_like(raw_mat)
    for si in range(n_shots):
        vals = raw_mat[si, valid[si]]
        if params["normalize_scores"] and vals.size > 0:
            mu = float(_np.mean(vals))
            sd = max(0.15, float(_np.std(vals)))
            score_mat[si] = (raw_mat[si] - mu) / sd
        else:
            score_mat[si] = raw_mat[si]

    person_list = sorted(person_avail_s)
    n_people = len(person_list)
    p_idx = {pk: i for i, pk in enumerate(person_list)}
    person_avail_arr = np.array([person_avail_s[pk] for pk in person_list], dtype=np.float64)
    total_s = float(_np.sum(beat_dt))
    # Fair minimum screen-time target per person (scales naturally with project duration & individual clip availability)
    min_person_s: NDArray[np.float64] = _np.minimum(total_s / max(2.0, n_people * 0.55), 0.25 * person_avail_arr)

    cum_dt: NDArray[np.float64] = _np.concatenate([[0.0], _np.cumsum(beat_dt)])
    cum_int: NDArray[np.float64] = _np.concatenate([[0.0], _np.cumsum(intensity_arr * beat_dt)])
    cum_score: NDArray[np.float64] = _np.concatenate(
        [np.zeros((n_shots, 1)), _np.cumsum(score_mat * beat_dt[None, :], axis=1)], axis=1
    )
    cum_peak: NDArray[np.float64] = _np.concatenate(
        [np.zeros((n_shots, 1)), _np.cumsum(peak_mat * beat_dt[None, :], axis=1)], axis=1
    )
    cum_hr: NDArray[np.float64] = _np.concatenate(
        [np.zeros((n_shots, 1)), _np.cumsum(hr_mat * beat_dt[None, :], axis=1)], axis=1
    )
    cum_occl: NDArray[np.float64] = _np.concatenate(
        [np.zeros((n_shots, 1)), _np.cumsum(occl_mat * beat_dt[None, :], axis=1)], axis=1
    )
    cum_banter_silent: NDArray[np.float64] = _np.concatenate(
        [np.zeros((n_shots, 1)), _np.cumsum(banter_silent_mat * beat_dt[None, :], axis=1)], axis=1
    )
    total_hr_avail = float(_np.sum(hr_mat * beat_dt[None, :]))

    # Distinct contiguous high-rated moments `(shot_idx, start_beat, end_beat, weight)` so the annealer maximises
    # BOTH % of distinct high-rated moments shown AND % of high-rated duration!
    hr_moments: list[tuple[int, int, int, float]] = []
    for si in range(n_shots):
        in_run = False
        run_a = 0
        run_max = 0.0
        for bi in range(n_int):
            w_hr = float(hr_mat[si, bi])
            if valid[si, bi] and w_hr >= 0.9:
                if not in_run:
                    in_run = True
                    run_a = bi
                    run_max = w_hr
                else:
                    run_max = max(run_max, w_hr)
            elif in_run:
                hr_moments.append((si, run_a, bi, run_max))
                in_run = False
        if in_run:
            hr_moments.append((si, run_a, n_int, run_max))
    total_hr_moment_w = sum(m[3] for m in hr_moments)
    # Whether the project has any face detections at all (used to penalise faceless / hand-covered frames)
    has_any_faces = any(bool(face_samples.get(int(s["source_id"]))) for s in video_shots)
    cum_valid: NDArray[np.int32] = _np.concatenate(
        [np.zeros((n_shots, 1), dtype=np.int32), _np.cumsum(valid.astype(np.int32), axis=1)], axis=1
    )

    def is_shot_valid(si: int, a: int, b: int) -> bool:
        return int(cum_valid[si, b] - cum_valid[si, a]) == (b - a)

    def valid_shots_for(a: int, b: int) -> list[int]:
        return [si for si in range(n_shots) if is_shot_valid(si, a, b)]

    def dedup_compatible(cands: Sequence[int]) -> list[int]:
        chosen: list[int] = []
        for si in cands:
            if all(not shares_person[si, prev] for prev in chosen):
                chosen.append(si)
        return chosen

    # Layout catalogue: each layout key maps to (layout_name, slot_count)
    mode = str(params["layout_mode"])
    max_sim = max(1, int(params["max_simultaneous"]))
    face_zoom = float(params["face_zoom"])
    cut_rate = float(params["cut_rate"])
    speech_guard = float(params["speech_guard"])

    base_target = max(2.0, 6.2 / max(0.25, cut_rate))
    min_beats = max(2 if n_int >= 4 else 1, min(n_int, round(base_target * 0.34)))
    max_beats = max(min_beats + 1, min(n_int, round(base_target * 1.55)))

    def target_beats_for_intensity(mean_int: float) -> float:
        # Quiet (0.0) -> longer hold (~1.25x base); loud chorus (1.0) -> brisker beat-synced cuts (~0.42x base)
        return max(float(min_beats), base_target * (1.25 - 0.83 * mean_int))

    # Allowed layout keys for annealing
    def allowed_layouts(n_compat: int) -> list[tuple[str, int]]:
        cap = min(max_sim, n_compat)
        if cap <= 1 or mode == "single":
            return [("single", 1)]
        if mode == "split":
            return [(f"split_{cap}", cap)]
        if mode == "weighted":
            return [(f"weighted_{cap}", cap)]
        if mode == "pip":
            opts_p: list[tuple[str, int]] = [
                ("pip_rounded", 2),
                ("pip_circle", 2),
                ("pip_hex", 2),
                ("pip_diamond", 2),
            ]
            if cap >= 3:
                opts_p.append(("pip_dual", 3))
            return opts_p
        if mode == "diagonal":
            opts_d: list[tuple[str, int]] = [
                ("diag_backslash", 2),
                ("diag_slash", 2),
                ("bezier_s", 2),
                ("bezier_arc", 2),
            ]
            if cap >= 3:
                opts_d.append(("diag_3", 3))
            return opts_d
        if mode == "bento":
            if cap >= 6:
                return [("l_frame_6", 6)]
            if cap >= 4:
                return [("split_4", 4)]
            return [(f"weighted_{cap}", cap)]
        # "auto": combine full-screen with creative zero-blank-space multi-cam shapes & splits
        opts: list[tuple[str, int]] = [("single", 1)]
        if cap >= 2:
            opts.extend(
                [
                    ("pip_rounded", 2),
                    ("pip_circle", 2),
                    ("pip_hex", 2),
                    ("pip_diamond", 2),
                    ("diag_backslash", 2),
                    ("diag_slash", 2),
                    ("bezier_s", 2),
                    ("bezier_arc", 2),
                    ("hsplit_2", 2),
                    ("split_2", 2),
                ]
            )
        if cap >= 3:
            opts.extend([("pip_dual", 3), ("diag_3", 3), ("weighted_3", 3)])
        if cap >= 4:
            opts.append(("split_4", 4))  # 2x2 exact 16:9 grid: zero blank space!
        if cap >= 6:
            opts.append(("l_frame_6", 6))  # 2/3x2/3 hero + five 1/3x1/3 exact 16:9 tiles!
        elif cap > 4:
            opts.append((f"split_{cap}", cap))
        return opts

    # Memoised layout evaluation for `(layout_key, shots_tuple, mid_beat_idx)` -> (fit_pen, visible_pkeys, rects_masks_crops)
    layout_cache: dict[tuple[str, tuple[int, ...], int], _LayoutEval] = {}

    def eval_layout(layout_key: str, shots_t: tuple[int, ...], a: int, b: int) -> _LayoutEval:
        mid_b = min(n_int - 1, (a + b) // 2)
        ckey = (layout_key, shots_t, mid_b)
        cached = layout_cache.get(ckey)
        if cached is not None:
            return cached

        fit_pen = 0.0
        vis_all: set[str] = set()
        tile_specs: list[tuple[int, tuple[float, float, float, float], str, RectOut, float]] = []
        tile_scene_info: list[tuple[_SceneSample | None, float, int]] = []
        is_pip_layout = False

        if layout_key == "single":
            si = shots_t[0]
            sid = int(video_shots[si]["source_id"])
            faces = beat_faces[si][mid_b]
            crop, pen, vis = evaluate_tile_fit(
                src_aspect=src_aspects.get(sid, 16.0 / 9.0),
                tile_rect=(0.0, 0.0, 1.0, 1.0),
                out_aspect=out_aspect,
                mask="rect",
                focus_box=beat_motion[si][mid_b],
                face_zoom=face_zoom * 0.35,  # gentle zoom on full-screen so framing stays natural
                tracked_faces=faces,
            )
            fit_pen += pen
            vis_all |= vis if vis else {f"s:{video_shots[si]['id']}"}
            tile_specs.append((si, (0.0, 0.0, 1.0, 1.0), "rect", crop, 1.0))
            tile_scene_info.append((beat_scene[si][mid_b], 1.0, len(faces)))

        elif layout_key in ("pip_rounded", "pip_circle", "pip_hex", "pip_diamond"):
            is_pip_layout = True
            shape = layout_key.split("_", 1)[1]
            si_hero, si_ins = shots_t[0], shots_t[1]
            sid_h = int(video_shots[si_hero]["source_id"])
            sid_i = int(video_shots[si_ins]["source_id"])
            faces_h = beat_faces[si_hero][mid_b]
            faces_i = beat_faces[si_ins][mid_b]
            hero_crop, pen_h, vis_h = evaluate_tile_fit(
                src_aspect=src_aspects.get(sid_h, 16.0 / 9.0),
                tile_rect=(0.0, 0.0, 1.0, 1.0),
                out_aspect=out_aspect,
                mask="rect",
                focus_box=beat_motion[si_hero][mid_b],
                face_zoom=face_zoom * 0.25,
                tracked_faces=faces_h,
            )
            pip_rect, occ_pen = choose_pip_rect(
                hero_crop,
                faces_h,
                out_aspect,
                shape=shape,
                hero_scene=beat_scene[si_hero][mid_b],
                inset_scene=beat_scene[si_ins][mid_b],
            )
            ins_crop, pen_i, vis_i = evaluate_tile_fit(
                src_aspect=src_aspects.get(sid_i, 16.0 / 9.0),
                tile_rect=pip_rect,
                out_aspect=out_aspect,
                mask=shape,
                focus_box=beat_motion[si_ins][mid_b],
                face_zoom=max(0.5, face_zoom),
                tracked_faces=faces_i,
            )
            ins_area = round(pip_rect[2] * pip_rect[3], 4)
            hero_area = round(max(0.1, 1.0 - ins_area), 4)
            fit_pen += pen_h + pen_i + occ_pen
            vis_all |= vis_h if vis_h else {f"s:{video_shots[si_hero]['id']}"}
            vis_all |= vis_i if vis_i else {f"s:{video_shots[si_ins]['id']}"}
            tile_specs.append((si_hero, (0.0, 0.0, 1.0, 1.0), "rect", hero_crop, hero_area))
            tile_specs.append((si_ins, pip_rect, shape, ins_crop, ins_area))
            tile_scene_info.append((beat_scene[si_hero][mid_b], hero_area, len(faces_h)))
            tile_scene_info.append((beat_scene[si_ins][mid_b], ins_area, len(faces_i)))

        elif layout_key == "pip_dual":
            is_pip_layout = True
            si_hero, si_i1, si_i2 = shots_t[0], shots_t[1], shots_t[2]
            sid_h = int(video_shots[si_hero]["source_id"])
            faces_h = beat_faces[si_hero][mid_b]
            hero_crop, pen_h, vis_h = evaluate_tile_fit(
                src_aspect=src_aspects.get(sid_h, 16.0 / 9.0),
                tile_rect=(0.0, 0.0, 1.0, 1.0),
                out_aspect=out_aspect,
                mask="rect",
                focus_box=beat_motion[si_hero][mid_b],
                face_zoom=face_zoom * 0.2,
                tracked_faces=faces_h,
            )
            pip_rects, occ_pen = choose_pip_rects(
                hero_crop, faces_h, out_aspect, count=2, shape="rounded", hero_scene=beat_scene[si_hero][mid_b]
            )
            total_ins_area = sum(round(r[2] * r[3], 4) for r in pip_rects)
            hero_area = round(max(0.15, 1.0 - total_ins_area), 4)
            fit_pen += pen_h + occ_pen
            vis_all |= vis_h if vis_h else {f"s:{video_shots[si_hero]['id']}"}
            tile_specs.append((si_hero, (0.0, 0.0, 1.0, 1.0), "rect", hero_crop, hero_area))
            tile_scene_info.append((beat_scene[si_hero][mid_b], hero_area, len(faces_h)))
            for si_ins, pr in zip((si_i1, si_i2), pip_rects, strict=True):
                sid_i = int(video_shots[si_ins]["source_id"])
                faces_i = beat_faces[si_ins][mid_b]
                ins_crop, pen_i, vis_i = evaluate_tile_fit(
                    src_aspect=src_aspects.get(sid_i, 16.0 / 9.0),
                    tile_rect=pr,
                    out_aspect=out_aspect,
                    mask="rounded",
                    focus_box=beat_motion[si_ins][mid_b],
                    face_zoom=max(0.5, face_zoom),
                    tracked_faces=faces_i,
                )
                ia = round(pr[2] * pr[3], 4)
                fit_pen += pen_i
                vis_all |= vis_i if vis_i else {f"s:{video_shots[si_ins]['id']}"}
                tile_specs.append((si_ins, pr, "rounded", ins_crop, ia))
                tile_scene_info.append((beat_scene[si_ins][mid_b], ia, len(faces_i)))

        elif layout_key in ("diag_backslash", "diag_slash", "bezier_s", "bezier_arc"):
            if layout_key == "diag_backslash":
                masks = ("diag_tl", "diag_br")
            elif layout_key == "diag_slash":
                masks = ("diag_bl", "diag_tr")
            elif layout_key == "bezier_s":
                masks = ("bezier_l", "bezier_r")
            else:
                masks = ("wave_l", "wave_r")
            half_rects = [(0.0, 0.0, _SPLIT_HALF_W, 1.0), (1.0 - _SPLIT_HALF_W, 0.0, _SPLIT_HALF_W, 1.0)]
            for si, mname, hrect in zip(shots_t[:2], masks, half_rects, strict=True):
                sid = int(video_shots[si]["source_id"])
                faces = beat_faces[si][mid_b]
                crop, pen, vis = evaluate_tile_fit(
                    src_aspect=src_aspects.get(sid, 16.0 / 9.0),
                    tile_rect=hrect,
                    out_aspect=out_aspect,
                    mask=mname,
                    focus_box=beat_motion[si][mid_b],
                    face_zoom=face_zoom,
                    tracked_faces=faces,
                )
                fit_pen += pen
                vis_all |= vis if vis else {f"s:{video_shots[si]['id']}"}
                tile_specs.append((si, hrect, mname, crop, 0.5))
                tile_scene_info.append((beat_scene[si][mid_b], 0.5, len(faces)))

        elif layout_key == "diag_3":
            for si, mname in zip(shots_t[:3], ("tri_l", "tri_c", "tri_r"), strict=True):
                sid = int(video_shots[si]["source_id"])
                faces = beat_faces[si][mid_b]
                crop, pen, vis = evaluate_tile_fit(
                    src_aspect=src_aspects.get(sid, 16.0 / 9.0),
                    tile_rect=(0.0, 0.0, 1.0, 1.0),
                    out_aspect=out_aspect,
                    mask=mname,
                    focus_box=beat_motion[si][mid_b],
                    face_zoom=face_zoom,
                    tracked_faces=faces,
                )
                fit_pen += pen
                vis_all |= vis if vis else {f"s:{video_shots[si]['id']}"}
                tile_specs.append((si, (0.0, 0.0, 1.0, 1.0), mname, crop, 0.3333))
                tile_scene_info.append((beat_scene[si][mid_b], 0.3333, len(faces)))

        elif layout_key == "hsplit_2":
            h_rects = [(0.0, 0.0, 1.0, 0.5), (0.0, 0.5, 1.0, 0.5)]
            for si, rect in zip(shots_t[:2], h_rects, strict=True):
                sid = int(video_shots[si]["source_id"])
                faces = beat_faces[si][mid_b]
                crop, pen, vis = evaluate_tile_fit(
                    src_aspect=src_aspects.get(sid, 16.0 / 9.0),
                    tile_rect=rect,
                    out_aspect=out_aspect,
                    mask="rect",
                    focus_box=beat_motion[si][mid_b],
                    face_zoom=face_zoom,
                    tracked_faces=faces,
                )
                fit_pen += pen
                vis_all |= vis if vis else {f"s:{video_shots[si]['id']}"}
                tile_specs.append((si, rect, "rect", crop, 0.5))
                tile_scene_info.append((beat_scene[si][mid_b], 0.5, len(faces)))

        elif layout_key == "l_frame_6":
            # 3x3 exact-canvas-aspect L-frame: big 2/3x2/3 hero + five 1/3x1/3 tiles -> ZERO blank space!
            t3 = 1.0 / 3.0
            t23 = 2.0 / 3.0
            l_rects = [
                (0.0, 0.0, t23, t23),
                (t23, 0.0, t3, t3),
                (t23, t3, t3, t3),
                (0.0, t23, t3, t3),
                (t3, t23, t3, t3),
                (t23, t23, t3, t3),
            ]
            for si, rect in zip(shots_t[:6], l_rects, strict=True):
                sid = int(video_shots[si]["source_id"])
                faces = beat_faces[si][mid_b]
                crop, pen, vis = evaluate_tile_fit(
                    src_aspect=src_aspects.get(sid, 16.0 / 9.0),
                    tile_rect=rect,
                    out_aspect=out_aspect,
                    mask="rect",
                    focus_box=beat_motion[si][mid_b],
                    face_zoom=face_zoom * 0.4,
                    tracked_faces=faces,
                )
                area = round(rect[2] * rect[3], 4)
                fit_pen += pen
                vis_all |= vis if vis else {f"s:{video_shots[si]['id']}"}
                tile_specs.append((si, rect, "rect", crop, area))
                tile_scene_info.append((beat_scene[si][mid_b], area, len(faces)))

        else:
            # "split_N" or "weighted_N"
            base_mode = "weighted" if layout_key.startswith("weighted") else "split"
            rects = layout_rects(len(shots_t), base_mode)
            for si, rect in zip(shots_t, rects, strict=True):
                sid = int(video_shots[si]["source_id"])
                faces = beat_faces[si][mid_b]
                crop, pen, vis = evaluate_tile_fit(
                    src_aspect=src_aspects.get(sid, 16.0 / 9.0),
                    tile_rect=rect,
                    out_aspect=out_aspect,
                    mask="rect",
                    focus_box=beat_motion[si][mid_b],
                    face_zoom=face_zoom,
                    tracked_faces=faces,
                )
                area = round(rect[2] * rect[3], 4)
                fit_pen += pen
                vis_all |= vis if vis else {f"s:{video_shots[si]['id']}"}
                tile_specs.append((si, rect, "rect", crop, area))
                tile_scene_info.append((beat_scene[si][mid_b], area, len(faces)))

        # Fold scene visual impact & clash analysis into net fit cost (positive impact reduces penalty; clashes raise it)
        net_fit_pen = fit_pen - scene_layout_impact(tile_scene_info, is_pip=is_pip_layout) * 1.35
        # Strongly avoid cuts without people (e.g. hand covering lens or empty frame) when the project has face tracks!
        if has_any_faces:
            for si_t, _, _, _, area_t in tile_specs:
                sc_t = beat_scene[si_t][mid_b]
                n_f = len(beat_faces[si_t][mid_b])
                if n_f == 0:
                    net_fit_pen += 7.5 * (0.5 + 0.5 * area_t)
                if sc_t is not None and (sc_t.contrast < 0.08 or sc_t.luma < 0.12):
                    # Covered lens / dark blank frame penalty
                    net_fit_pen += 12.0
        res: _LayoutEval = (net_fit_pen, frozenset(vis_all), tile_specs)
        layout_cache[ckey] = res
        return res

    def score_state(state: tuple[_Seg, ...]) -> float:
        quality_sum = 0.0
        peak_sum = 0.0
        hr_captured = 0.0
        pacing_pen = 0.0
        beat_sum = 0.0
        fit_pen_total = 0.0
        same_person_pen = 0.0
        pingpong_pen = 0.0
        speech_pen = 0.0
        layout_bonus = 0.0
        person_shown = np.zeros(n_people, dtype=np.float64)
        prev_shots: tuple[int, ...] = ()
        prev_layout = ""
        used_multi_layouts: set[str] = set()

        for idx, (a, b, lkey, shots_t) in enumerate(state):
            dur = float(cum_dt[b] - cum_dt[a])
            nb = b - a
            mean_int = float(cum_int[b] - cum_int[a]) / max(dur, 1e-6)

            fit_pen, vis_p, specs = eval_layout(lkey, shots_t, a, b)
            fit_pen_total += fit_pen * (dur / max(1.0, total_s) * 18.0 + 0.35)

            # Area-weighted quality & high-rating peak capture across active tiles, PLUS unnormalised total high-rated
            # footage utilisation (every cleanly visible tile showing 4-5* footage counts so simultaneous great moments
            # are rescued by clean multi-cam layouts instead of wasted!).
            seg_q = 0.0
            seg_pk = 0.0
            seg_occl = 0.0
            seg_banter_silent = 0.0
            for si, _, _, _, area in specs:
                seg_q += area * float(cum_score[si, b] - cum_score[si, a])
                seg_pk += area * float(cum_peak[si, b] - cum_peak[si, a])
                seg_occl += float(cum_occl[si, b] - cum_occl[si, a])
                seg_banter_silent += float(cum_banter_silent[si, b] - cum_banter_silent[si, a])
                hr_seg = float(cum_hr[si, b] - cum_hr[si, a])
                if hr_seg > 0.0:
                    hr_captured += hr_seg * (0.75 + 0.25 * area)
            quality_sum += seg_q - seg_occl * 14.0 - seg_banter_silent * 5.0
            peak_sum += seg_pk

            # Music intensity -> cut pacing (allow slightly longer holds during spoken banter so speakers
            # aren't chopped mid-sentence and forced onto a silent camera)
            tgt = target_beats_for_intensity(mean_int)
            diff = nb - tgt
            pacing_pen += (diff * diff) * 0.07
            seg_max_beats = max_beats + 2 if (beat_src is not None and mean_int <= 0.01) else max_beats
            if nb < min_beats:
                pacing_pen += 6.0 * (min_beats - nb)
            elif nb > seg_max_beats:
                pacing_pen += 2.5 * (nb - seg_max_beats)

            # Auto mode: quiet sections favour full-screen; high-energy choruses reward clean, varied multi-cam!
            if mode == "auto" and max_sim > 1:
                if lkey == "single":
                    layout_bonus += (1.0 - mean_int) * dur * 0.14
                else:
                    if fit_pen < 1.2:
                        # Reward more simultaneous cameras more strongly on peak chorus intensity
                        cam_boost = 1.0 + 0.18 * min(4, len(shots_t) - 1)
                        layout_bonus += (0.25 + mean_int * 0.85) * dur * 0.34 * cam_boost
                        used_multi_layouts.add(lkey)
                    if lkey == prev_layout:
                        # Encourage visual variety instead of repeating the exact same multi-cam layout back-to-back
                        layout_bonus -= 0.75
                    # During non-singing banter, prefer a single clear speaking camera rather than overlapping chatter
                    if (
                        beat_src is not None
                        and mean_int <= 0.01
                        and any(banter_mat[si, min(n_int - 1, (a + b) // 2)] > 0.1 for si in shots_t)
                    ):
                        layout_bonus -= 1.8

            # During non-singing banter, avoid cutting into any camera on a silent/non-dialogue beat when another
            # camera is actively speaking (prevents dead-air lead-ins before someone starts talking).
            if beat_src is not None and mean_int <= 0.01 and any_banter_beat[a]:
                for si in shots_t:
                    if banter_mat[si, a] < 0.15:
                        quality_sum -= 6.0
                        if a + 1 < b and any_banter_beat[a + 1] and banter_mat[si, a + 1] < 0.15:
                            quality_sum -= 4.0

            # Cut boundary alignment, same-person avoidance, and speech guard
            if idx > 0:
                beat_sum += (float(bstr_arr[a]) - 0.42) * 0.55
                # Heavily penalise cutting between *different* videos sharing the same person (e.g. Adam <-> Rosie
                # or Lydia Part 1 <-> Part 2), while allowing a continuous hero to hold cleanly across a PiP swap!
                prev_set = set(prev_shots)
                cur_set = set(shots_t)
                diff_same_person = any(
                    p_si != c_si and shares_person[p_si, c_si] for p_si in prev_set for c_si in cur_set
                )
                same_exact = prev_set == cur_set
                if diff_same_person or same_exact:
                    same_person_pen += 12.0
                if idx >= 2 and state[idx - 2][3] == shots_t:
                    pingpong_pen += 0.35
                if speech_guard > 0.0:
                    sp_hits = sum(float(speech_cut_pen[si, a]) for si in prev_shots) + sum(
                        float(speech_cut_pen[si, a]) for si in shots_t
                    )
                    utt_hits = sum(float(speech_utt_cut_pen[si, a]) for si in prev_shots) + sum(
                        float(speech_utt_cut_pen[si, a]) for si in shots_t
                    )
                    is_banter_cut = beat_src is not None and (
                        mean_int <= 0.01 or (a > 0 and float(intensity_arr[a - 1]) <= 0.01)
                    )
                    utt_w = 4.5 if is_banter_cut else 0.55
                    speech_pen += (0.18 * sp_hits + utt_w * utt_hits) * speech_guard

            for pk in vis_p:
                pi = p_idx.get(pk)
                if pi is not None:
                    person_shown[pi] += dur
            prev_shots = shots_t
            prev_layout = lkey

        # Per-person minimum screen time & fairness (when normalize_scores is on)
        min_person_pen = 0.0
        fairness_bonus = 0.0
        if params["normalize_scores"] and n_people > 1:
            deficit = np.maximum(0.0, min_person_s - person_shown)
            min_person_pen = float(np.sum(deficit * deficit)) * 0.65 + float(np.sum(deficit)) * 1.1
            # Maximin participation bonus: continuously rewards lifting the least-shown person's share
            rates = person_shown / np.maximum(1.0, person_avail_arr)
            fairness_bonus = float(np.min(rates)) * 14.0
            max_cap = max(0.35 * total_s, total_s / max(1.5, n_people * 0.4))
            excess = np.maximum(0.0, person_shown - max_cap)
            min_person_pen += float(np.sum(excess * excess)) * 0.06

        # In auto mode, reward showcasing a curated variety of clean multi-cam shapes/splits without artificially
        # capping multi-cam when simultaneous high-rated footage justifies showing multiple clips at once!
        if mode == "auto" and max_sim > 1:
            layout_bonus += min(6, len(used_multi_layouts)) * 1.1

        qual_term = (quality_sum / max(1.0, total_s)) * 36.0 + (peak_sum / max(1.0, total_s)) * 28.0
        # High-rated footage utilisation across ALL clips: BOTH % of distinct high-rated moments AND % of duration!
        moment_captured_w = 0.0
        if hr_moments:
            for m_si, m_a, m_b, m_w in hr_moments:
                # Check if `m_si` is shown for at least 1 beat inside `[m_a, m_b)`
                overlap_beats = 0
                for seg_a, seg_b, _, seg_shots in state:
                    if seg_b <= m_a:
                        continue
                    if seg_a >= m_b:
                        break
                    if m_si in seg_shots:
                        overlap_beats += min(seg_b, m_b) - max(seg_a, m_a)
                if overlap_beats >= min(min_beats, m_b - m_a):
                    moment_captured_w += m_w
                elif overlap_beats > 0:
                    moment_captured_w += m_w * 0.45
        hr_dur_term = (
            (hr_captured / total_hr_avail) * 140.0 * float(params["rating_weight"]) if total_hr_avail > 1e-3 else 0.0
        )
        hr_mom_term = (
            (moment_captured_w / total_hr_moment_w) * 140.0 * float(params["rating_weight"])
            if total_hr_moment_w > 1e-3
            else 0.0
        )
        hr_term = hr_dur_term + hr_mom_term
        return (
            qual_term
            + hr_term
            + beat_sum
            + layout_bonus
            + fairness_bonus
            - fit_pen_total
            - pacing_pen
            - same_person_pen
            - min_person_pen
            - pingpong_pen
            - speech_pen
        )

    def pick_shots_for_layout(a: int, b: int, count: int, *, avoid: Sequence[int] = ()) -> tuple[int, ...] | None:
        cands = valid_shots_for(a, b)
        if not cands:
            return None
        # Rank by segment score + slight preference for avoiding previous segment's people
        scored = sorted(
            cands,
            key=lambda si: (
                float(cum_score[si, b] - cum_score[si, a])
                - (1.5 if any(shares_person[si, prev] for prev in avoid) else 0.0)
                + rng.uniform(-0.08, 0.08)
            ),
            reverse=True,
        )
        compat = dedup_compatible(scored)
        if len(compat) < count:
            return None
        return tuple(compat[:count])

    # Build valid initial state covering [0, n_int)
    init_segs: list[_Seg] = []
    cur = 0
    step_init = max(min_beats, min(max_beats, round(base_target * 0.7)))
    while cur < n_int:
        nxt = min(n_int, cur + step_init)
        if n_int - nxt < min_beats and nxt < n_int:
            nxt = n_int
        cands = valid_shots_for(cur, nxt)
        while not cands and nxt > cur + 1:
            nxt -= 1
            cands = valid_shots_for(cur, nxt)
        if not cands:
            cur = nxt
            continue
        compat = dedup_compatible(cands)
        opts = allowed_layouts(len(compat))
        lkey, cnt = opts[0]
        prev_s = init_segs[-1][3] if init_segs else ()
        chosen = pick_shots_for_layout(cur, nxt, cnt, avoid=prev_s)
        if chosen is None:
            lkey, cnt = "single", 1
            chosen = (compat[0],)
        init_segs.append((cur, nxt, lkey, chosen))
        cur = nxt

    if not init_segs:
        return VisionMixPlanOut(
            filter_id=str(vm_filter["id"]), bpm=bpm, beats=beats, output_aspect=round(out_aspect, 4), segments=[]
        )

    start_state = tuple(init_segs)

    def neighbour(state: tuple[_Seg, ...], _step: int, _temp: float) -> tuple[_Seg, ...] | None:
        n = len(state)
        move = rng.random()
        segs = list(state)

        if move < 0.30:
            # Replace one tile's shot in a random segment
            k = rng.randrange(n)
            a, b, lkey, shots_t = segs[k]
            slot = rng.randrange(len(shots_t))
            others = [shots_t[i] for i in range(len(shots_t)) if i != slot]
            cands = [
                si
                for si in valid_shots_for(a, b)
                if si != shots_t[slot] and all(not shares_person[si, o] for o in others)
            ]
            if not cands:
                return None
            new_shots = list(shots_t)
            new_shots[slot] = rng.choice(cands)
            segs[k] = (a, b, lkey, tuple(new_shots))
            return tuple(segs)

        if move < 0.52:
            # Change layout (e.g. single <-> pip <-> diagonal <-> split_4 <-> weighted_3)
            k = rng.randrange(n)
            a, b, old_lkey, old_shots = segs[k]
            compat = dedup_compatible(valid_shots_for(a, b))
            opts = [opt for opt in allowed_layouts(len(compat)) if opt[0] != old_lkey]
            if not opts:
                return None
            new_lkey, new_cnt = rng.choice(opts)
            if new_cnt <= len(old_shots):
                # Keep highest-rated shots when shrinking a layout
                ordered_old = sorted(old_shots, key=lambda si: float(cum_hr[si, b] - cum_hr[si, a]), reverse=True)
                new_shots_t = tuple(ordered_old[:new_cnt])
            else:
                pool = [si for si in valid_shots_for(a, b) if all(not shares_person[si, o] for o in old_shots)]
                # Prioritise adding high-rated shots so expanding a layout immediately rescues simultaneous 4-5* moments!
                pool.sort(
                    key=lambda si: float(cum_hr[si, b] - cum_hr[si, a]) + rng.uniform(0.0, 0.3),
                    reverse=True,
                )
                added = list(old_shots)
                for si in pool:
                    if all(not shares_person[si, o] for o in added):
                        added.append(si)
                    if len(added) == new_cnt:
                        break
                if len(added) < new_cnt:
                    return None
                new_shots_t = tuple(added)
            segs[k] = (a, b, new_lkey, new_shots_t)
            return tuple(segs)

        if move < 0.74 and n >= 2:
            # Slide an internal cut boundary by +/- 1 or +/- 2 beats
            k = rng.randrange(1, n)
            a0, b0, lk0, sh0 = segs[k - 1]
            a1, b1, lk1, sh1 = segs[k]
            if b0 != a1:
                return None
            delta = rng.choice([-2, -1, 1, 2])
            new_cut = b0 + delta
            if new_cut - a0 < min_beats or b1 - new_cut < min_beats:
                return None
            if new_cut - a0 > max_beats or b1 - new_cut > max_beats:
                return None
            if not (
                all(is_shot_valid(si, a0, new_cut) for si in sh0) and all(is_shot_valid(si, new_cut, b1) for si in sh1)
            ):
                return None
            segs[k - 1] = (a0, new_cut, lk0, sh0)
            segs[k] = (new_cut, b1, lk1, sh1)
            return tuple(segs)

        if move < 0.87:
            # Split a segment >= 2 * min_beats
            splittable = [k for k, (a, b, _, _) in enumerate(segs) if b - a >= 2 * min_beats]
            if not splittable:
                return None
            k = rng.choice(splittable)
            a, b, lk, sh = segs[k]
            cut = rng.randint(a + min_beats, b - min_beats)
            compat_r = dedup_compatible(valid_shots_for(cut, b))
            opts_r = allowed_layouts(len(compat_r))
            if not opts_r:
                return None
            r_lk, r_cnt = rng.choice(opts_r)
            r_sh = pick_shots_for_layout(cut, b, r_cnt, avoid=sh)
            if r_sh is None:
                return None
            segs[k : k + 1] = [(a, cut, lk, sh), (cut, b, r_lk, r_sh)]
            return tuple(segs)

        if n >= 2:
            # Merge two contiguous adjacent segments
            mergeable = [
                k for k in range(n - 1) if segs[k][1] == segs[k + 1][0] and segs[k + 1][1] - segs[k][0] <= max_beats
            ]
            if not mergeable:
                return None
            k = rng.choice(mergeable)
            a, _, lk0, sh0 = segs[k]
            _, b, lk1, sh1 = segs[k + 1]
            choices = [(lk, sh) for lk, sh in ((lk0, sh0), (lk1, sh1)) if all(is_shot_valid(si, a, b) for si in sh)]
            if not choices:
                return None
            m_lk, m_sh = rng.choice(choices)
            segs[k : k + 2] = [(a, b, m_lk, m_sh)]
            return tuple(segs)

        return None

    # Scale iterations smoothly with timeline length so short test clips run in milliseconds and full songs converge cleanly
    anneal_iters = max(400, min(8000, n_int * 45))
    best_state, _ = anneal_state(
        start_state,
        neighbour,
        score_state,
        iters=anneal_iters,
        t0=2.2,
        schedule="linear",
        floor=0.005,
        rng=rng,
    )

    # Sample a cohesive colour palette from the project's footage for multi-cam dividers & shape borders
    palette_inputs = [
        (src.path, float(src.clip_start or 0.0), float(src.duration or 0.0))
        for sid, src in sources_by_id.items()
        if any(int(s["source_id"]) == sid for s in video_shots)
    ]
    film_palette = extract_film_palette(palette_inputs, allow_decode=compute_motion)

    # Materialise winning state into VisionSegmentOut objects
    audio_boost = float(params["audio_boost_db"])
    mat_shown: dict[str, float] = dict.fromkeys(person_avail_s, 0.0)
    prev_accent = ""

    def _mat_rate(pk: str) -> float:
        return mat_shown.get(pk, 0.0) / max(1.0, person_avail_s.get(pk, 1.0))

    segments: list[VisionSegmentOut] = []
    last_pip_in = ""
    last_pip_out = ""
    for a, b, lkey, shots_t in best_state:
        t_start, t_end = beats[a], beats[b]
        seg_dur = t_end - t_start
        if seg_dur <= 1e-3:
            continue
        _, _, tile_specs = eval_layout(lkey, shots_t, a, b)
        if lkey == "single":
            pub_layout = "single"
        elif lkey.startswith("pip"):
            pub_layout = "pip"
        elif lkey.startswith(("diag", "bezier")):
            pub_layout = "diagonal"
        elif lkey == "l_frame_6":
            pub_layout = "bento"
        elif lkey.startswith("weighted"):
            pub_layout = "weighted"
        else:
            pub_layout = "split"

        avg_mat_rate = sum(_mat_rate(pk) for pk in person_avail_s) / len(person_avail_s) if person_avail_s else 0.0
        mid_b = min(n_int - 1, (a + b) // 2)
        end_b = max(a, min(n_int - 1, b - 1))
        seg_scenes = [beat_scene[si][mid_b] for si, _, _, _, _ in tile_specs]
        used_seg_colors: set[str] = set()
        # Shared complementary divider colour for full-canvas splits/diagonals/curves; each PiP shape gets its own distinct colour
        shared_divider_col = (
            pick_complementary_color(film_palette, seg_scenes, avoid_prev=prev_accent)
            if len(tile_specs) > 1 and pub_layout != "pip"
            else ""
        )
        if shared_divider_col:
            used_seg_colors.add(shared_divider_col)
            prev_accent = shared_divider_col

        dyn = float(params["dynamic_motion"])
        seg_idx = len(segments)
        int_start = env_int[a] if a < len(env_int) else 0.5
        int_end = env_int[end_b] if end_b < len(env_int) else int_start
        rising_energy = (int_end >= int_start - 0.02) if abs(int_end - int_start) > 0.03 else (seg_idx % 2 == 0)

        # Objective-driven morphs ONLY: never morph shapes, curves, or split seams for novelty — only when doing so
        # strictly improves face visibility / fit penalty as people move over the segment.
        curve_morph_end: tuple[str, str] | None = None
        if (
            dyn >= 0.25
            and seg_dur >= 1.6
            and len(tile_specs) == 2
            and (tile_specs[0][2], tile_specs[1][2]) in _CURVE_MORPH_PAIR
        ):
            m0_cur, m1_cur = tile_specs[0][2], tile_specs[1][2]
            m0_alt, m1_alt = _CURVE_MORPH_PAIR[(m0_cur, m1_cur)]
            si0, r0_c, _, _, _ = tile_specs[0]
            si1, r1_c, _, _, _ = tile_specs[1]
            f0_b = beat_faces[si0][end_b] or beat_faces[si0][mid_b]
            f1_b = beat_faces[si1][end_b] or beat_faces[si1][mid_b]
            ar0_c = src_aspects.get(int(video_shots[si0]["source_id"]), 16.0 / 9.0)
            ar1_c = src_aspects.get(int(video_shots[si1]["source_id"]), 16.0 / 9.0)
            _, p0_cur, v0_cur = evaluate_tile_fit(
                src_aspect=ar0_c,
                tile_rect=r0_c,
                out_aspect=out_aspect,
                mask=m0_cur,
                focus_box=beat_motion[si0][end_b],
                face_zoom=face_zoom * 0.65,
                tracked_faces=f0_b,
            )
            _, p1_cur, v1_cur = evaluate_tile_fit(
                src_aspect=ar1_c,
                tile_rect=r1_c,
                out_aspect=out_aspect,
                mask=m1_cur,
                focus_box=beat_motion[si1][end_b],
                face_zoom=face_zoom * 0.65,
                tracked_faces=f1_b,
            )
            _, p0_alt, v0_alt = evaluate_tile_fit(
                src_aspect=ar0_c,
                tile_rect=r0_c,
                out_aspect=out_aspect,
                mask=m0_alt,
                focus_box=beat_motion[si0][end_b],
                face_zoom=face_zoom * 0.65,
                tracked_faces=f0_b,
            )
            _, p1_alt, v1_alt = evaluate_tile_fit(
                src_aspect=ar1_c,
                tile_rect=r1_c,
                out_aspect=out_aspect,
                mask=m1_alt,
                focus_box=beat_motion[si1][end_b],
                face_zoom=face_zoom * 0.65,
                tracked_faces=f1_b,
            )
            if (
                (p0_alt + p1_alt) + 0.5 < (p0_cur + p1_cur)
                and len(v0_alt) >= len(v0_cur)
                and len(v1_alt) >= len(v1_cur)
            ):
                curve_morph_end = (m0_alt, m1_alt)

        split_rect_ends: list[RectOut | None] = [None] * len(tile_specs)
        if dyn >= 0.25 and seg_dur >= 1.8 and len(tile_specs) == 2 and all(ts[2] == "rect" for ts in tile_specs):
            si0, r0, _, _, _ = tile_specs[0]
            si1, r1, _, _, _ = tile_specs[1]
            is_vsplit = abs(r0[2] + r1[2] - 1.0) < 0.02 and abs(r0[3] - 1.0) < 0.02 and abs(r1[3] - 1.0) < 0.02
            is_hsplit = abs(r0[3] + r1[3] - 1.0) < 0.02 and abs(r0[2] - 1.0) < 0.02 and abs(r1[2] - 1.0) < 0.02
            if is_vsplit or is_hsplit:
                f0_b = beat_faces[si0][end_b] or beat_faces[si0][mid_b]
                f1_b = beat_faces[si1][end_b] or beat_faces[si1][mid_b]
                ar0 = src_aspects.get(int(video_shots[si0]["source_id"]), 16.0 / 9.0)
                ar1 = src_aspects.get(int(video_shots[si1]["source_id"]), 16.0 / 9.0)
                _, bp0, bv0 = evaluate_tile_fit(
                    src_aspect=ar0,
                    tile_rect=r0,
                    out_aspect=out_aspect,
                    mask="rect",
                    focus_box=beat_motion[si0][end_b],
                    face_zoom=face_zoom,
                    tracked_faces=f0_b,
                )
                _, bp1, bv1 = evaluate_tile_fit(
                    src_aspect=ar1,
                    tile_rect=r1,
                    out_aspect=out_aspect,
                    mask="rect",
                    focus_box=beat_motion[si1][end_b],
                    face_zoom=face_zoom,
                    tracked_faces=f1_b,
                )
                best_pen = bp0 + bp1
                for delta in (-0.07 * dyn, 0.07 * dyn):
                    if is_vsplit:
                        nx_s = max(0.38, min(0.62, r0[2] + delta))
                        cr0, cr1 = (0.0, 0.0, nx_s, 1.0), (nx_s, 0.0, 1.0 - nx_s, 1.0)
                    else:
                        ny_s = max(0.38, min(0.62, r0[3] + delta))
                        cr0, cr1 = (0.0, 0.0, 1.0, ny_s), (0.0, ny_s, 1.0, 1.0 - ny_s)
                    _, cp0, cv0 = evaluate_tile_fit(
                        src_aspect=ar0,
                        tile_rect=cr0,
                        out_aspect=out_aspect,
                        mask="rect",
                        focus_box=beat_motion[si0][end_b],
                        face_zoom=face_zoom,
                        tracked_faces=f0_b,
                    )
                    _, cp1, cv1 = evaluate_tile_fit(
                        src_aspect=ar1,
                        tile_rect=cr1,
                        out_aspect=out_aspect,
                        mask="rect",
                        focus_box=beat_motion[si1][end_b],
                        face_zoom=face_zoom,
                        tracked_faces=f1_b,
                    )
                    if (cp0 + cp1) + 0.5 < best_pen and len(cv0) >= len(bv0) and len(cv1) >= len(bv1):
                        best_pen = cp0 + cp1
                        split_rect_ends = [
                            RectOut(x=round(cr0[0], 4), y=round(cr0[1], 4), w=round(cr0[2], 4), h=round(cr0[3], 4)),
                            RectOut(x=round(cr1[0], 4), y=round(cr1[1], 4), w=round(cr1[2], 4), h=round(cr1[3], 4)),
                        ]

        hero_crop_ref: RectOut | None = None
        hero_faces_end_ref: Sequence[tuple[tuple[float, float, float, float], float, str]] = ()
        hero_scene_end_ref: _SceneSample | None = None

        tiles: list[VisionTileOut] = []
        for t_idx, (si, (rx, ry, rw, rh), mask_name, crop, area_share) in enumerate(tile_specs):
            s = video_shots[si]
            sid = int(s["source_id"])
            s_aspect = src_aspects.get(sid, 16.0 / 9.0)
            faces = beat_faces[si][mid_b]
            # If a narrow rectangular split/weighted tile had to drop a peripheral face, prioritise under-shown people
            # across segments (never re-crop a PiP hero after `choose_pip_rect` already placed insets around `hero_crop`!)
            if (
                params["normalize_scores"]
                and mask_name == "rect"
                and pub_layout not in ("single", "pip")
                and len(faces) > 1
                and len(_visible_people_in_crop(crop, faces)) < len({pk for _, _, pk in faces})
            ):
                ordered_faces = sorted(
                    faces,
                    key=lambda item: item[1] * (1.0 + max(0.0, avg_mat_rate - _mat_rate(item[2])) * 2.5),
                    reverse=True,
                )
                tile_ar = (rw * out_aspect) / max(1e-4, rh)
                crop = compute_crop(
                    src_aspect=s_aspect,
                    tile_aspect=tile_ar,
                    area_share=area_share,
                    focus_box=beat_motion[si][mid_b],
                    face_zoom=face_zoom,
                    face_boxes=[(box, wt) for box, wt, _ in ordered_faces],
                    allow_blank=False,
                )
            sa, _, ss, se = shot_span(s)
            spd = shot_speed(s)
            clip_s0 = max(ss, ss + (t_start - sa) * spd)
            clip_s1 = min(se, ss + (t_end - sa) * spd)
            mean_sc = float(cum_score[si, b] - cum_score[si, a]) / max(1e-6, seg_dur)
            boost = round(audio_boost * area_share, 2)
            if pub_layout == "pip" and mask_name != "rect":
                # Pick a colour complementary to both the hero & inset, distinct from any other PiP on screen!
                b_col = pick_complementary_color(
                    film_palette,
                    [seg_scenes[0] if seg_scenes else None, beat_scene[si][mid_b]],
                    used_on_screen=used_seg_colors,
                    avoid_prev=prev_accent,
                )
                used_seg_colors.add(b_col)
                prev_accent = b_col
            else:
                b_col = shared_divider_col

            base_rect = RectOut(x=round(rx, 4), y=round(ry, 4), w=round(rw, 4), h=round(rh, 4))
            crop_start = crop
            crop_end: RectOut | None = None
            rect_end: RectOut | None = split_rect_ends[t_idx]
            mask_end = curve_morph_end[t_idx] if curve_morph_end is not None else ""
            b_col_end = ""
            bw_start = 1.0
            bw_end = 1.0

            faces_a = beat_faces[si][a] or faces
            faces_b = beat_faces[si][end_b] or faces
            if t_idx == 0:
                hero_crop_ref = crop
                hero_faces_end_ref = faces_b
                hero_scene_end_ref = beat_scene[si][end_b]

            if dyn > 0.01 and seg_dur >= 1.4:
                tile_ar = (rw * out_aspect) / max(1e-4, rh)
                vis_base, clip_base, _ = _shape_face_visibility(crop, faces, mask_name)

                # 1a. Objective-driven face-tracking pan when faces shift meaningfully across the segment
                start_xy: tuple[float, float] | None = None
                end_xy: tuple[float, float] | None = None
                if faces_a:
                    wt_a = sum(wt for _, wt, _ in faces_a) or 1.0
                    start_xy = (
                        sum(0.5 * (bx[0] + bx[2]) * wt for bx, wt, _ in faces_a) / wt_a,
                        sum(0.5 * (bx[1] + bx[3]) * wt for bx, wt, _ in faces_a) / wt_a,
                    )
                if faces_b:
                    wt_b = sum(wt for _, wt, _ in faces_b) or 1.0
                    end_xy = (
                        sum(0.5 * (bx[0] + bx[2]) * wt for bx, wt, _ in faces_b) / wt_b,
                        sum(0.5 * (bx[1] + bx[3]) * wt for bx, wt, _ in faces_b) / wt_b,
                    )
                face_moved = (
                    start_xy is not None
                    and end_xy is not None
                    and math.hypot(end_xy[0] - start_xy[0], end_xy[1] - start_xy[1]) >= 0.035
                )
                pip_rects_hero = [ts[1] for ts in tile_specs[1:]] if (pub_layout == "pip" and t_idx == 0) else []
                if face_moved and mask_name == "rect":
                    c_a = compute_crop(
                        src_aspect=s_aspect,
                        tile_aspect=tile_ar,
                        area_share=area_share,
                        focus_box=beat_motion[si][a],
                        face_zoom=face_zoom * (0.35 if lkey == "single" else 1.0),
                        face_boxes=[(bx, wt) for bx, wt, _ in faces_a],
                        allow_blank=False,
                    )
                    c_b = compute_crop(
                        src_aspect=s_aspect,
                        tile_aspect=tile_ar,
                        area_share=area_share,
                        focus_box=beat_motion[si][end_b],
                        face_zoom=face_zoom * (0.35 if lkey == "single" else 1.0),
                        face_boxes=[(bx, wt) for bx, wt, _ in faces_b],
                        allow_blank=False,
                    )
                    if _rects_differ(c_a, c_b, eps=0.01) and _crop_move_preserves_visibility(
                        c_a,
                        c_b,
                        faces_a,
                        faces,
                        faces_b,
                        mask_name,
                        min_vis=len(vis_base),
                        max_clip=clip_base,
                        pip_rects=pip_rects_hero,
                    ):
                        crop_start = c_a
                        crop_end = c_b

                # 1b. Gentle Ken Burns zoom on solo/hero tiles ONLY when it preserves face-visibility fitness
                # at start, midpoint, and end (no clipped/dropped faces, no hero-face overlap behind any PiP inset!)
                if crop_end is None and area_share >= 0.45 and seg_dur >= 2.0 and mask_name == "rect":
                    zoom_step = 0.045 + 0.03 * dyn  # subtle 4.5%..7.5% zoom
                    if rising_energy:
                        cand_s = crop
                        cand_e = _zoom_rect_safe(crop, 1.0 + zoom_step, focus_xy=end_xy, faces=faces_b)
                    else:
                        cand_s = _zoom_rect_safe(crop, 1.0 + zoom_step, focus_xy=start_xy, faces=faces_a)
                        cand_e = crop
                    if _rects_differ(cand_s, cand_e, eps=0.01) and _crop_move_preserves_visibility(
                        cand_s,
                        cand_e,
                        faces_a,
                        faces,
                        faces_b,
                        mask_name,
                        min_vis=len(vis_base),
                        max_clip=0,
                        pip_rects=pip_rects_hero,
                    ):
                        crop_start = cand_s
                        crop_end = cand_e

                # 2. Objective-driven PiP adaptation ONLY when hero face moves under PiP or inset shape clips faces
                if pub_layout == "pip" and t_idx > 0 and mask_name in _PIP_MORPH_NEXT and dyn >= 0.25:
                    if hero_crop_ref is not None and hero_faces_end_ref:
                        cw_h = max(1e-4, hero_crop_ref.w)
                        ch_h = max(1e-4, hero_crop_ref.h)
                        cur_occ = 0.0
                        for hb, _, _ in hero_faces_end_ref:
                            hx1 = (hb[0] - hero_crop_ref.x) / cw_h
                            hy1 = (hb[1] - hero_crop_ref.y) / ch_h
                            hx2 = (hb[2] - hero_crop_ref.x) / cw_h
                            hy2 = (hb[3] - hero_crop_ref.y) / ch_h
                            ox = max(0.0, min(rx + rw, hx2) - max(rx, hx1))
                            oy = max(0.0, min(ry + rh, hy2) - max(ry, hy1))
                            cur_occ += ox * oy
                        if cur_occ > 0.015:
                            alt_rect, alt_pen = choose_pip_rect(
                                hero_crop_ref,
                                hero_faces_end_ref,
                                out_aspect,
                                shape=mask_name,
                                hero_scene=hero_scene_end_ref,
                            )
                            if alt_pen < 0.25:
                                cand_r = RectOut(
                                    x=round(alt_rect[0], 4),
                                    y=round(alt_rect[1], 4),
                                    w=round(alt_rect[2], 4),
                                    h=round(alt_rect[3], 4),
                                )
                                if _rects_differ(base_rect, cand_r, eps=0.02):
                                    rect_end = cand_r
                    # Morph PiP shape ONLY if current shape clips/drops end-of-segment faces and another fits strictly better
                    _, cur_pen, cur_vis = evaluate_tile_fit(
                        src_aspect=s_aspect,
                        tile_rect=(rx, ry, rw, rh),
                        out_aspect=out_aspect,
                        mask=mask_name,
                        focus_box=beat_motion[si][end_b],
                        face_zoom=face_zoom,
                        tracked_faces=faces_b,
                    )
                    if cur_pen > 0.5:
                        best_m_pen = cur_pen
                        for alt_m in ("rounded", "circle", "hex"):
                            if alt_m == mask_name:
                                continue
                            _, alt_pen, alt_vis = evaluate_tile_fit(
                                src_aspect=s_aspect,
                                tile_rect=(rx, ry, rw, rh),
                                out_aspect=out_aspect,
                                mask=alt_m,
                                focus_box=beat_motion[si][end_b],
                                face_zoom=face_zoom,
                                tracked_faces=faces_b,
                            )
                            if alt_pen + 0.5 < best_m_pen and len(alt_vis) >= len(cur_vis):
                                best_m_pen = alt_pen
                                mask_end = alt_m

            pip_in_style = ""
            pip_out_style = ""
            if (
                pub_layout == "pip"
                and len(tiles) > 0
                and float(params["dynamic_motion"]) > 0.0
                and seg_dur >= 1.2
                and mask_name in ("circle", "rounded", "diamond", "hex")
            ):
                p_theme = str(params.get("pip_theme") or "classic")
                pool = (
                    PIP_TRANSITIONS_FESTIVE
                    if p_theme == "festive"
                    else (PIP_TRANSITIONS if p_theme == "all" else PIP_TRANSITIONS_CLASSIC)
                )
                in_choices = [t for t in pool if t != last_pip_in]
                pip_in_style = in_choices[rng.randrange(len(in_choices))]
                out_choices = [t for t in pool if t != last_pip_out and t != pip_in_style]
                pip_out_style = out_choices[rng.randrange(len(out_choices))]
                last_pip_in = pip_in_style
                last_pip_out = pip_out_style

            tiles.append(
                VisionTileOut(
                    shot_id=str(s["id"]),
                    source_id=sid,
                    lane=timeline_doc.shot_lane(s),
                    src_start=round(clip_s0, 4),
                    src_end=round(clip_s1, 4),
                    rect=base_rect,
                    crop=crop_start,
                    src_aspect=round(s_aspect, 4),
                    speed=round(spd, 6),
                    area_share=area_share,
                    boost_db=boost,
                    score=round(mean_sc, 3),
                    mask=mask_name,
                    border_color=b_col,
                    crop_end=crop_end,
                    rect_end=rect_end,
                    mask_end=mask_end,
                    border_color_end=b_col_end,
                    border_width_scale=bw_start,
                    border_width_scale_end=bw_end,
                    motion_ease="inout",
                    pip_in=pip_in_style,
                    pip_out=pip_out_style,
                )
            )
            if faces:
                for pk in _visible_people_in_crop(crop, faces):
                    mat_shown[pk] = mat_shown.get(pk, 0.0) + seg_dur
            else:
                sk = f"s:{s['id']}"
                mat_shown[sk] = mat_shown.get(sk, 0.0) + seg_dur
        segments.append(
            VisionSegmentOut(
                start=round(t_start, 4),
                end=round(t_end, 4),
                layout=pub_layout,
                tiles=tiles,
            )
        )

    # Enforce smooth crop continuity whenever the same camera stays in the same rect across consecutive segments
    # (e.g. single -> pip, pip -> pip holding hero, or single -> single when only one camera remains), replacing
    # abrupt 1-frame framing jerks with a smooth pan/zoom from the previous segment's end crop.
    for seg_i in range(1, len(segments)):
        prev_tiles = segments[seg_i - 1].tiles
        for ct in segments[seg_i].tiles:
            for pt in prev_tiles:
                if pt.source_id != ct.source_id:
                    continue
                # If the exact same PiP camera stays as a PiP inset across consecutive segments, never re-transition it
                if pt.pip_out and ct.pip_in:
                    pt.pip_out = ""
                    ct.pip_in = ""
                pr = pt.rect_end or pt.rect
                if (
                    abs(pr.x - ct.rect.x) <= 1e-3
                    and abs(pr.y - ct.rect.y) <= 1e-3
                    and abs(pr.w - ct.rect.w) <= 1e-3
                    and abs(pr.h - ct.rect.h) <= 1e-3
                ):
                    prev_end = pt.crop_end or pt.crop
                    target_end = ct.crop_end or ct.crop
                    ct.crop = prev_end
                    if _rects_differ(prev_end, target_end, eps=0.003):
                        ct.crop_end = target_end
                    else:
                        ct.crop_end = None
                    # If the same PiP stays in the same corner across consecutive segments, hold it cleanly
                    if pt.pip_out and ct.pip_in:
                        pt.pip_out = ""
                        ct.pip_in = ""
                    break

    # Assign crisp musical xfade transitions between non-continuing full-frame/split/diagonal cuts during music
    # (~45% of eligible cuts so the edit stays punchy and varied while held-camera & spoken banter cuts stay crisp).
    if float(params["dynamic_motion"]) > 0.0:
        p_theme = str(params.get("pip_theme") or "classic")
        cut_pool = (
            CUT_TRANSITIONS_FESTIVE
            if p_theme == "festive"
            else (
                tuple(dict.fromkeys(CUT_TRANSITIONS_CLASSIC + CUT_TRANSITIONS_FESTIVE))
                if p_theme == "all"
                else CUT_TRANSITIONS_CLASSIC
            )
        )
        last_cut_tx = ""
        for seg_i in range(1, len(segments)):
            prev_seg = segments[seg_i - 1]
            cur_seg = segments[seg_i]
            if abs(cur_seg.start - prev_seg.end) > 0.05:
                continue
            if (prev_seg.end - prev_seg.start) < 1.3 or (cur_seg.end - cur_seg.start) < 1.3:
                continue
            # Keep intro/outro spoken banter cuts crisp; animate cuts during music
            bi_cut = min(n_int - 1, max(0, int(_np.searchsorted(beats, cur_seg.start)) - 1))
            if beat_src is not None and float(intensity_arr[bi_cut]) <= 0.01:
                continue
            # Split / diagonal / weighted layouts animate each panel independently from its edge/corner,
            # so reserve full-frame xfade transitions for single & PiP camera changes.
            if cur_seg.layout in ("split", "diagonal", "weighted") and len(cur_seg.tiles) >= 2:
                continue
            # Never xfade when a camera continues seamlessly across the boundary (e.g. single -> pip hero hold)
            prev_sids = {t.source_id for t in prev_seg.tiles}
            cur_sids = {t.source_id for t in cur_seg.tiles}
            if prev_sids & cur_sids:
                continue
            # Animate ~70% of eligible musical camera/layout changes (never two identical styles in a row)
            if rng.random() < 0.72:
                choices = [t for t in cut_pool if t != last_cut_tx]
                tx_name = choices[rng.randrange(len(choices))]
                cur_seg.transition_in = tx_name
                cur_seg.transition_dur = 0.34
                last_cut_tx = tx_name

    return VisionMixPlanOut(
        filter_id=str(vm_filter["id"]),
        bpm=bpm,
        beats=beats,
        output_aspect=round(out_aspect, 4),
        segments=segments,
        festive_flair=str(params.get("festive_flair") or "none"),
    )


PAN_SCAN_FILTER_ID = "aspect-pan-scan"


def plan_pan_and_scan(
    db: Session,
    doc: dict[str, Any],
    target_aspect: float,
    *,
    lo: Fraction | None = None,
    hi: Fraction | None = None,
    step_s: float = 4.0,
) -> VisionMixPlanOut:
    """Build a full-screen face-protective pan-and-scan plan fitting enabled video shots to `target_aspect`.

    Each visible shot slice is subdivided every `step_s` seconds so the crop smoothly tracks faces across the shot,
    using the same face-protective `compute_crop` logic as `visionmixer` (never partially slicing a face; allowing
    blank space if all faces cannot fit at `target_aspect`).
    """
    win_lo = float(lo) if lo is not None else 0.0
    win_hi = float(hi) if hi is not None else float(timeline_doc.end_of(doc))
    if win_hi <= win_lo:
        return VisionMixPlanOut(filter_id=PAN_SCAN_FILTER_ID, bpm=0.0, beats=[], output_aspect=round(target_aspect, 4))

    video_shots = [
        s for s in (doc.get("shots") or ()) if timeline_doc.shot_domain(s) == "video" and not s.get("video_mute")
    ]
    if not video_shots:
        return VisionMixPlanOut(filter_id=PAN_SCAN_FILTER_ID, bpm=0.0, beats=[], output_aspect=round(target_aspect, 4))

    # Build non-overlapping visible intervals (lowest lane index wins on overlap, matching TimelinePreview)
    video_shots.sort(key=lambda s: (timeline_doc.shot_lane(s), float(mediatime.rational(s["at"])), s["id"]))
    edges: set[float] = {win_lo, win_hi}
    spans: list[tuple[dict[str, Any], float, float, float]] = []
    for s in video_shots:
        sa = float(mediatime.rational(s["at"]))
        ss = float(mediatime.rational(s["start"]))
        se = float(mediatime.rational(s["end"]))
        raw_spd = s.get("speed")
        spd = float(raw_spd) if isinstance(raw_spd, (int, float)) and raw_spd > 0.0 else 1.0
        sb = sa + (se - ss) / spd
        if sb <= win_lo or sa >= win_hi:
            continue
        ca, cb = max(win_lo, sa), min(win_hi, sb)
        edges.add(ca)
        edges.add(cb)
        spans.append((s, sa, sb, ss))

    sorted_edges = sorted(edges)
    sources_by_id: dict[int, Source] = {}
    face_samples: dict[int, list[_FaceSample]] = {}
    src_aspects: dict[int, float] = {}
    checked_sids: set[int] = set()
    for s, _, _, _ in spans:
        sid = int(s["source_id"])
        if sid not in checked_sids:
            checked_sids.add(sid)
            src = db.get(Source, sid)
            if src is not None:
                sources_by_id[sid] = src
                face_samples[sid] = _face_samples_for_source(db, src)
                src_aspects[sid] = _source_aspect(src)

    segments: list[VisionSegmentOut] = []
    for a, b in itertools.pairwise(sorted_edges):
        if b - a <= 1e-3:
            continue
        mid = 0.5 * (a + b)
        active = next(((s, sa, ss) for s, sa, sb, ss in spans if sa <= mid <= sb), None)
        if active is None:
            continue
        s, sa, ss = active
        sid = int(s["source_id"])
        if sid not in sources_by_id:
            continue
        s_aspect = src_aspects[sid]
        raw_spd = s.get("speed")
        spd = float(raw_spd) if isinstance(raw_spd, (int, float)) and raw_spd > 0.0 else 1.0
        # Subdivide long shots so pan-and-scan tracks moving faces
        cur = a
        while cur < b - 1e-3:
            nxt = min(b, cur + max(1.0, step_s))
            st0 = ss + (cur - sa) * spd
            st1 = ss + (nxt - sa) * spd
            f_tracks, _, _, _ = _face_tracks_in(face_samples.get(sid, ()), st0, st1)
            f_boxes = [(box, wt) for box, wt, _ in f_tracks]
            crop = compute_crop(
                src_aspect=s_aspect,
                tile_aspect=target_aspect,
                area_share=1.0,
                focus_box=None,
                face_zoom=0.0,
                face_boxes=f_boxes,
            )
            segments.append(
                VisionSegmentOut(
                    start=round(cur, 4),
                    end=round(nxt, 4),
                    layout="single",
                    tiles=[
                        VisionTileOut(
                            shot_id=str(s["id"]),
                            source_id=sid,
                            lane=timeline_doc.shot_lane(s),
                            src_start=round(st0, 4),
                            src_end=round(st1, 4),
                            rect=RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                            crop=crop,
                            src_aspect=round(s_aspect, 4),
                            speed=round(spd, 6),
                            area_share=1.0,
                            boost_db=0.0,
                            score=1.0,
                        )
                    ],
                )
            )
            cur = nxt

    return VisionMixPlanOut(
        filter_id=PAN_SCAN_FILTER_ID,
        bpm=0.0,
        beats=[],
        output_aspect=round(target_aspect, 4),
        segments=segments,
    )


# --- FFmpeg rendering & dynamic audio boost --------------------------------------------------------------------------


def audio_boost_expr(
    shot_id: str,
    base_gain_db: float,
    segments: Sequence[VisionSegmentOut],
    origin_s: float,
    *,
    track_timeline_at_s: float = 0.0,
    speed: float = 1.0,
    offscreen_duck_db: float = 0.0,
    ramp_s: float = 0.0,
    music_span: tuple[float, float] | None = None,
    banter_offscreen_duck_db: float = -45.0,
) -> str:
    """Build a piecewise ffmpeg `volume='...':eval=frame` dB expression for `shot_id` across `segments`.

    `t` in ffmpeg's `volume` filter is local to the trimmed input (starting at 0 before `atempo` and `adelay`),
    so each segment's timeline bounds are shifted by `origin_s + track_timeline_at_s` and scaled by `speed`.

    When `offscreen_duck_db < 0`, the track's off-screen base is ducked by `offscreen_duck_db` and each on-screen
    segment lifts it smoothly in proportion to its screen area (`area_share ** 0.45`) so larger tiles have higher
    prominence while multi-way splits sum to a consistent perceived level. When `music_span = (m_start, m_end)` is
    also provided, off-screen audio outside the singing/music span is hard-ducked to `banter_offscreen_duck_db`
    (effectively muted) so non-singing banter/speaking is only heard from the on-screen camera(s).
    """
    offset = origin_s + track_timeline_at_s
    rate = speed if speed > 0.0 else 1.0
    duck = min(0.0, float(offscreen_duck_db))
    use_banter_gate = music_span is not None and duck < 0.0 and banter_offscreen_duck_db < duck
    floor_duck = float(banter_offscreen_duck_db) if use_banter_gate else duck
    eff_base = base_gain_db + floor_duck
    terms: list[str] = []

    def _add_term(
        t0_tl: float,
        t1_tl: float,
        lift_db: float,
        edge_ramp: float,
        *,
        ramp_in: bool = True,
        ramp_out: bool = True,
    ) -> None:
        if lift_db <= 0.0:
            return
        b = (t1_tl - offset) * rate
        if b <= 0.0:
            return
        a = max(0.0, (t0_tl - offset) * rate)
        if b <= a:
            return
        if edge_ramp > 0.0 and (ramp_in or ramp_out) and (b - a) > 1e-3:
            r_eff = min(edge_ramp, (b - a) * 0.45)
            if ramp_in and ramp_out:
                env = f"min(1,min((t-{a:.3f})/{r_eff:.3f},({b:.3f}-t)/{r_eff:.3f}))"
            elif ramp_in:
                env = f"min(1,(t-{a:.3f})/{r_eff:.3f})"
            else:
                env = f"min(1,({b:.3f}-t)/{r_eff:.3f})"
            terms.append(f"between(t,{a:.3f},{b:.3f})*{env}*{lift_db:.2f}")
        else:
            terms.append(f"between(t,{a:.3f},{b:.3f})*{lift_db:.2f}")

    if use_banter_gate and music_span is not None:
        # Lift off-screen ensemble bed from `banter_offscreen_duck_db` up to `offscreen_duck_db` during the music span
        _add_term(music_span[0], music_span[1], duck - floor_duck, max(0.15, float(ramp_s)))

    # Collect per-segment lift pieces first so touching on-screen segments of the same camera don't dip to the floor
    # at segment boundaries, while isolated entries/exits from muted banter get a smooth 100ms click-free fade.
    pieces: list[tuple[float, float, float, float]] = []
    for seg in segments:
        for tile in seg.tiles:
            if tile.shot_id != shot_id:
                continue
            if duck < 0.0:
                area = max(0.0, min(1.0, float(tile.area_share)))
                if area <= 0.0:
                    continue
                peak_boost = float(tile.boost_db) / area if tile.boost_db > 0.0 else 0.0
                on_target_rel = duck + (peak_boost - duck) * (area**0.45)
                if use_banter_gate and music_span is not None:
                    # Split segment at music_span boundaries so lift is exact above the local floor (banter vs singing)
                    ms0, ms1 = music_span
                    cuts = sorted({seg.start, seg.end} | {x for x in (ms0, ms1) if seg.start < x < seg.end})
                    for p0, p1 in itertools.pairwise(cuts):
                        mid_t = 0.5 * (p0 + p1)
                        in_music = ms0 <= mid_t <= ms1
                        local_floor = duck if in_music else floor_duck
                        lift = on_target_rel - local_floor
                        r_s = float(ramp_s) if in_music else max(0.10, float(ramp_s))
                        pieces.append((p0, p1, lift, r_s))
                else:
                    pieces.append((seg.start, seg.end, on_target_rel - duck, float(ramp_s)))
            else:
                pieces.append((seg.start, seg.end, float(tile.boost_db), float(ramp_s)))

    pieces.sort(key=lambda x: x[0])
    # Merge adjacent pieces with nearly identical lift so continuous holds stay rock-steady
    merged: list[list[float]] = []
    for p0, p1, lift, r_s in pieces:
        if merged and abs(merged[-1][1] - p0) <= 0.02 and abs(merged[-1][2] - lift) <= 0.5:
            merged[-1][1] = max(merged[-1][1], p1)
            merged[-1][3] = max(merged[-1][3], r_s)
        else:
            merged.append([p0, p1, lift, r_s])

    for i, (p0, p1, lift, r_s) in enumerate(merged):
        touch_prev = i > 0 and abs(merged[i - 1][1] - p0) <= 0.02
        touch_next = i + 1 < len(merged) and abs(p1 - merged[i + 1][0]) <= 0.02
        _add_term(p0, p1, lift, r_s, ramp_in=not touch_prev, ramp_out=not touch_next)
    if not terms:
        return f"{eff_base:.2f}dB"
    boost_sum = "+".join(terms)
    return f"10^(({eff_base:.2f}+{boost_sum})/20)"


def _source_dims(source: Source) -> tuple[int, int]:
    probe = media.Probe.from_json(source.path, source.probe)
    if probe.video is not None and probe.video.width and probe.video.height:
        return int(probe.video.width), int(probe.video.height)
    return 1920, 1080


def _camera_pan_zoom_filters(
    crop0: RectOut,
    crop1: RectOut,
    *,
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    dur_s: float,
    fps: float,
    ease: str = "inout",
) -> list[str]:
    """Build subpixel-smooth prescaled pan & zoom FFmpeg filters from `crop0` to `crop1` via
    `strata_python.effects.camera.video_filters`."""
    src_ar = src_w / max(1.0, float(src_h))
    out_ar = out_w / max(1.0, float(out_h))
    # Largest output-aspect window fitting inside the source frame
    base_w = min(1.0, out_ar / max(1e-4, src_ar))
    z0 = max(1.0, min(cam_fx.MAX_ZOOM, base_w / max(0.05, crop0.w)))
    z1 = max(1.0, min(cam_fx.MAX_ZOOM, base_w / max(0.05, crop1.w)))
    cx0 = max(0.0, min(1.0, crop0.x + crop0.w * 0.5))
    cy0 = max(0.0, min(1.0, crop0.y + crop0.h * 0.5))
    cx1 = max(0.0, min(1.0, crop1.x + crop1.w * 0.5))
    cy1 = max(0.0, min(1.0, crop1.y + crop1.h * 0.5))
    ease_ok = ease if ease in cam_fx.EASES else "inout"
    params = cam_fx.CameraParams(
        waypoints=(
            cam_fx.Waypoint(0.0, cx0, cy0, z0, ease=ease_ok),
            cam_fx.Waypoint(1.0, cx1, cy1, z1, ease=ease_ok),
        )
    )
    rate = mediatime.Rate(Fraction(round(fps * 1000), 1000))
    sched = cam_fx.schedule(params, 0, Fraction(str(round(max(0.05, dur_s), 4))), rate)
    return cam_fx.video_filters(sched, src_w, src_h, out_w, out_h)


def _eval_shape_sdf_box(
    mask: str,
    xs: Any,
    ys: Any,
    bx: float,
    by: float,
    bw: float,
    bh: float,
    pad: float,
) -> NDArray[np.float32]:
    """Signed distance field (negative inside, positive outside, in pixels) for a PiP shape placed inside `(bx, by, bw, bh)`."""
    cx, cy = bx + bw * 0.5, by + bh * 0.5
    rad = max(2.0, min(bw, bh) * 0.5 - pad)
    if mask == "circle":
        return (_np.sqrt((xs - cx) ** 2 + (ys - cy) ** 2) - rad).astype(np.float32)
    if mask == "diamond":
        return ((_np.abs(xs - cx) + _np.abs(ys - cy) - rad) * 0.70710678).astype(np.float32)
    if mask == "hex":
        px = _np.abs(xs - cx)
        py = _np.abs(ys - cy)
        return (_np.maximum(px * 0.8660254 + py * 0.5, py) - rad * 0.8660254).astype(np.float32)
    if mask == "rounded":
        r = max(4.0, min(bw, bh) * 0.07)
        qx = _np.abs(xs - cx) - max(0.0, bw * 0.5 - r - pad)
        qy = _np.abs(ys - cy) - max(0.0, bh * 0.5 - r - pad)
        return (
            _np.sqrt(_np.maximum(qx, 0.0) ** 2 + _np.maximum(qy, 0.0) ** 2) + _np.minimum(_np.maximum(qx, qy), 0.0) - r
        ).astype(np.float32)
    qx = _np.abs(xs - cx) - max(0.0, bw * 0.5 - pad)
    qy = _np.abs(ys - cy) - max(0.0, bh * 0.5 - pad)
    return _np.maximum(qx, qy).astype(np.float32)


def _eval_curve_signed_2x(
    mask: str,
    sw: int,
    sh_px: int,
    xs: NDArray[np.float32],
) -> tuple[NDArray[np.float32], bool]:
    """Return `(signed_perp_px, is_left)` for a diagonal/Bézier/wave split mask in supersampled `sw x sh_px` coords."""
    is_left = mask in ("diag_tl", "diag_bl", "bezier_l", "wave_l")
    rx_start = 0.0 if is_left else (1.0 - _SPLIT_HALF_W)
    yn = (_np.arange(sh_px, dtype=np.float32) + 0.5) / float(sh_px)
    u = 1.0 - yn
    if mask in ("diag_tl", "diag_br"):
        xc = _DIAG_X0 + (_DIAG_X1 - _DIAG_X0) * yn
        dx_dy = np.full_like(yn, _DIAG_X1 - _DIAG_X0)
    elif mask in ("diag_bl", "diag_tr"):
        xc = _DIAG_X1 + (_DIAG_X0 - _DIAG_X1) * yn
        dx_dy = np.full_like(yn, _DIAG_X0 - _DIAG_X1)
    elif mask in ("bezier_l", "bezier_r"):
        xc = (u**3) * 0.58 + 3.0 * (u**2) * yn * 0.38 + 3.0 * u * (yn**2) * 0.62 + (yn**3) * 0.42
        dx_dy = 3.0 * (u**2) * (0.38 - 0.58) + 6.0 * u * yn * (0.62 - 0.38) + 3.0 * (yn**2) * (0.42 - 0.62)
    else:
        xc = (u**3) * 0.46 + 3.0 * (u**2) * yn * 0.59 + 3.0 * u * (yn**2) * 0.59 + (yn**3) * 0.46
        dx_dy = 3.0 * (u**2) * (0.59 - 0.46) + 3.0 * (yn**2) * (0.46 - 0.59)
    x_curve_px = ((xc - rx_start) / _SPLIT_HALF_W) * float(sw)
    slope_px = dx_dy * (float(sw) / _SPLIT_HALF_W) / float(sh_px)
    perp_scale = 1.0 / _np.sqrt(1.0 + slope_px * slope_px)
    signed = ((xs - x_curve_px[:, None]) * perp_scale[:, None]).astype(np.float32)
    return signed, is_left


def _open_lossless_rgba_writer(
    exe: str, out_path: str, w: int, h: int, fps: float, *, pix_fmt: str = "rgba"
) -> subprocess.Popen[bytes]:
    codec = "ffv1"
    out_pf = "bgra" if pix_fmt == "rgba" else "gray"
    return subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            pix_fmt,
            "-s",
            f"{w}x{h}",
            "-r",
            f"{fps:.4f}",
            "-i",
            "pipe:0",
            "-c:v",
            codec,
            "-level",
            "3",
            "-slices",
            "4",
            "-pix_fmt",
            out_pf,
            out_path,
        ],
        stdin=subprocess.PIPE,
    )


def _write_animated_mask_and_border_videos(
    exe: str,
    mask0: str,
    mask1: str,
    w: int,
    h: int,
    frames: int,
    fps: float,
    directory: str,
    tag: str,
    *,
    color0: str = "#F2ECE1",
    color1: str = "",
    bw0: float = 1.0,
    bw1: float = 1.0,
    ease: str = "inout",
    box0: tuple[float, float, float, float] | None = None,
    box1: tuple[float, float, float, float] | None = None,
) -> tuple[str, str | None]:
    """Stream 2x-supersampled animated SDF-morphed alpha mask (`gray` ffv1) and coloured border + drop shadow (`bgra` ffv1)."""
    m1 = mask1 or mask0
    c1 = color1 or color0
    ss = 2
    sw, sh_px = w * ss, h * ss
    ys = (_np.arange(sh_px, dtype=np.float32) + 0.5)[:, None]
    xs = (_np.arange(sw, dtype=np.float32) + 0.5)[None, :]
    aa = 1.6 * ss
    curve_masks = ("diag_tl", "diag_br", "diag_bl", "diag_tr", "bezier_l", "bezier_r", "wave_l", "wave_r")
    is_curve = mask0 in curve_masks and m1 in curve_masks
    has_border = not (is_curve and mask0 in ("diag_tl", "diag_bl", "bezier_l", "wave_l"))

    mask_path = os.path.join(directory, f"amask-{tag}.mkv")
    border_path = os.path.join(directory, f"aborder-{tag}.mkv") if has_border else None

    m_proc = _open_lossless_rgba_writer(exe, mask_path, w, h, fps, pix_fmt="gray")
    b_proc = _open_lossless_rgba_writer(exe, border_path, w, h, fps, pix_fmt="rgba") if border_path else None
    if m_proc.stdin is None:
        raise RuntimeError("animated mask writer stdin missing")

    try:
        if is_curve:
            s0, is_left = _eval_curve_signed_2x(mask0, sw, sh_px, xs)
            s1, _ = _eval_curve_signed_2x(m1, sw, sh_px, xs) if m1 != mask0 else (s0, is_left)
            base_lh = max(2.0, (w / _SPLIT_HALF_W) * 0.0020) * ss
            sh_sig = 7.0 * ss
            for fi in range(frames):
                u = _eval_ease(fi / max(1, frames - 1), ease)
                signed = ((1.0 - u) * s0 + u * s1).astype(np.float32)
                dist = signed if is_left else (-signed).astype(np.float32)
                alpha = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, dist)).astype(np.float32)
                alpha_ds = _downsample_2x_gray(alpha)
                m_proc.stdin.write(_np.clip(np.rint(alpha_ds * 255.0), 0, 255).astype(np.uint8).tobytes())
                if b_proc is not None and b_proc.stdin is not None:
                    lh = base_lh * (bw0 + (bw1 - bw0) * u)
                    border_a = _stroke_alpha(signed, lh, aa)
                    shadow_a = (_np.exp(-(((signed - 2.2 * ss) / sh_sig) ** 2)) * 0.40).astype(np.float32)
                    col_u = _lerp_hex(color0, c1, u)
                    b_rgba = _compose_line_over_shadow(border_a, shadow_a, col_u, downsample_2x=True)
                    b_proc.stdin.write(b_rgba.tobytes())
        else:
            b0 = box0 or (0.0, 0.0, float(w), float(h))
            b1 = box1 or b0
            sh_dx, sh_dy = 3.0 * ss, 4.5 * ss
            for fi in range(frames):
                u = _eval_ease(fi / max(1, frames - 1), ease)
                bx = (b0[0] + (b1[0] - b0[0]) * u) * ss
                by = (b0[1] + (b1[1] - b0[1]) * u) * ss
                bw = (b0[2] + (b1[2] - b0[2]) * u) * ss
                bh = (b0[3] + (b1[3] - b0[3]) * u) * ss
                min_d = min(bw, bh) / ss
                pad = max(8.0, min_d * 0.028) * ss
                sh_blur = max(5.5, min_d * 0.020) * ss
                d0 = _eval_shape_sdf_box(mask0, xs, ys, bx, by, bw, bh, pad)
                d1 = _eval_shape_sdf_box(m1, xs, ys, bx, by, bw, bh, pad) if m1 != mask0 else d0
                dist = ((1.0 - u) * d0 + u * d1).astype(np.float32)
                d0_s = _eval_shape_sdf_box(mask0, xs, ys, bx + sh_dx, by + sh_dy, bw, bh, pad)
                d1_s = _eval_shape_sdf_box(m1, xs, ys, bx + sh_dx, by + sh_dy, bw, bh, pad) if m1 != mask0 else d0_s
                dist_sh = ((1.0 - u) * d0_s + u * d1_s).astype(np.float32)
                alpha = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, dist)).astype(np.float32)
                alpha_ds = _downsample_2x_gray(alpha)
                m_proc.stdin.write(_np.clip(np.rint(alpha_ds * 255.0), 0, 255).astype(np.uint8).tobytes())
                if b_proc is not None and b_proc.stdin is not None:
                    b_w = max(2.6, min_d * 0.009) * ss * (bw0 + (bw1 - bw0) * u)
                    border_a = _stroke_alpha((dist + b_w * 0.45).astype(np.float32), b_w * 0.5, aa)
                    shadow_a = ((1.0 - alpha) * _np.exp(-((_np.maximum(dist_sh, 0.0) / sh_blur) ** 2)) * 0.44).astype(
                        np.float32
                    )
                    col_u = _lerp_hex(color0, c1, u)
                    b_rgba = _compose_line_over_shadow(border_a, shadow_a, col_u, downsample_2x=True)
                    b_proc.stdin.write(b_rgba.tobytes())
    finally:
        m_proc.stdin.close()
        if b_proc is not None and b_proc.stdin is not None:
            b_proc.stdin.close()
        if m_proc.wait() != 0:
            raise RuntimeError("animated mask ffmpeg encode failed")
        if b_proc is not None and b_proc.wait() != 0:
            raise RuntimeError("animated border ffmpeg encode failed")

    return mask_path, border_path


def _bilinear_sample_rgba(
    img: NDArray[np.float32],
    sx: Any,
    sy: Any,
) -> NDArray[np.float32]:
    """Vectorised bilinear sampler for an `(H, W, 4)` float32 RGBA image (returns transparent outside bounds)."""
    h, w, _ = img.shape
    x0 = _np.floor(sx).astype(np.int32)
    y0 = _np.floor(sy).astype(np.int32)
    fx = (sx - x0)[..., None]
    fy = (sy - y0)[..., None]
    valid = (sx >= 0.0) & (sx <= w - 1.001) & (sy >= 0.0) & (sy <= h - 1.001)
    x0c = _np.clip(x0, 0, w - 1)
    x1c = _np.clip(x0 + 1, 0, w - 1)
    y0c = _np.clip(y0, 0, h - 1)
    y1c = _np.clip(y0 + 1, 0, h - 1)
    c00 = img[y0c, x0c]
    c10 = img[y0c, x1c]
    c01 = img[y1c, x0c]
    c11 = img[y1c, x1c]
    top = c00 * (1.0 - fx) + c10 * fx
    bot = c01 * (1.0 - fx) + c11 * fx
    out = top * (1.0 - fy) + bot * fy
    out = _np.where(valid[..., None], out, 0.0).astype(np.float32)
    return out


def _decode_pip_clip_rgb(
    exe: str,
    src_path: str,
    *,
    src_start: float,
    dur_s: float,
    crop: RectOut,
    tw: int,
    th: int,
    fps: float,
    speed: float,
    n_frames: int,
    look: Look | None = None,
) -> list[NDArray[np.uint8]]:
    """Decode `n_frames` RGB24 frames of a cropped/scaled/LUT'd PiP tile for geometric/3D transition rendering."""
    pts_f = f"setpts=(PTS-STARTPTS)/{speed:.6f}," if abs(speed - 1.0) >= 1e-5 else "setpts=PTS-STARTPTS,"
    crop_f = f"crop=iw*{crop.w:.4f}:ih*{crop.h:.4f}:iw*{crop.x:.4f}:ih*{crop.y:.4f}"
    base = (
        f"[0:v]{pts_f}{crop_f},"
        f"scale={tw}:{th}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={tw}:{th},"
        f"fps={fps:.4f},setsar=1"
    )
    if look is not None and look.strength > 0.0 and os.path.isfile(look.path):
        esc = _lut3d_escape(look.path)
        if look.strength >= 0.999:
            fc = f"{base},format=rgb24,lut3d=file='{esc}'[out]"
        else:
            sv = max(0.0, min(1.0, float(look.strength)))
            fc = (
                f"{base},format=rgb24,split=2[o][l];"
                f"[l]lut3d=file='{esc}'[g];"
                f"[o][g]blend=all_expr='A*{1.0 - sv:.4f}+B*{sv:.4f}'[out]"
            )
    else:
        fc = f"{base},format=rgb24[out]"
    cmd = [
        exe,
        "-y",
        "-v",
        "error",
        "-ss",
        f"{max(0.0, src_start):.4f}",
        "-t",
        f"{max(0.05, dur_s + 0.15):.4f}",
        "-i",
        src_path,
        "-filter_complex",
        fc,
        "-map",
        "[out]",
        "-frames:v",
        str(n_frames),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, check=False)  # noqa: S603
    raw = res.stdout
    fb = tw * th * 3
    got = len(raw) // fb if fb > 0 else 0
    if got <= 0:
        return [_np.zeros((th, tw, 3), dtype=np.uint8) for _ in range(n_frames)]
    frames = [
        _np.frombuffer(raw[i * fb : (i + 1) * fb], dtype=np.uint8).reshape((th, tw, 3))
        for i in range(min(got, n_frames))
    ]
    while len(frames) < n_frames:
        frames.append(frames[-1])
    return frames


def _compose_resting_pip_rgba(
    rgb: NDArray[np.uint8],
    mask_name: str,
    border_rgb: tuple[float, float, float],
    stroke_w: float,
) -> NDArray[np.float32]:
    """Composite a single resting PiP `(th, tw, 3)` RGB frame with its antialiased SDF mask, border, and drop shadow
    into a `(th, tw, 4)` float32 RGBA array in `[0, 1]`."""
    th, tw, _ = rgb.shape
    ys = (_np.arange(th, dtype=np.float32) + 0.5)[:, None]
    xs = (_np.arange(tw, dtype=np.float32) + 0.5)[None, :]
    pad_sdf = max(6.0, min(tw, th) * 0.03)
    sdf = _eval_shape_sdf_box(mask_name, xs, ys, 0.0, 0.0, float(tw), float(th), pad_sdf)
    aa = 1.4
    fill_a = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, sdf)).astype(np.float32)
    sh_d = _np.maximum(0.0, sdf - stroke_w * 0.5)
    sh_a = (0.46 * _np.exp(-0.5 * (sh_d / 6.5) ** 2) * (1.0 - fill_a)).astype(np.float32)
    bdr_a = (1.0 - _smoothstep(stroke_w - aa, stroke_w + aa, _np.abs(sdf))).astype(np.float32)

    # Start with drop shadow (black with alpha sh_a), then over-composite video fill, then coloured border
    out_a = sh_a.copy()
    out_r = _np.zeros_like(out_a)
    out_g = _np.zeros_like(out_a)
    out_b = _np.zeros_like(out_a)

    vid = rgb.astype(np.float32) / 255.0
    # Pre-multiplied over for video fill
    inv_f = 1.0 - fill_a
    out_r = vid[..., 0] * fill_a + out_r * inv_f
    out_g = vid[..., 1] * fill_a + out_g * inv_f
    out_b = vid[..., 2] * fill_a + out_b * inv_f
    out_a = fill_a + out_a * inv_f

    # Pre-multiplied over for coloured border
    inv_b = 1.0 - bdr_a
    out_r = border_rgb[0] * bdr_a + out_r * inv_b
    out_g = border_rgb[1] * bdr_a + out_g * inv_b
    out_b = border_rgb[2] * bdr_a + out_b * inv_b
    out_a = bdr_a + out_a * inv_b

    safe_a = _np.maximum(out_a, 1e-5)
    rgba = _np.empty((th, tw, 4), dtype=np.float32)
    rgba[..., 0] = _np.where(out_a > 1e-5, out_r / safe_a, 0.0)
    rgba[..., 1] = _np.where(out_a > 1e-5, out_g / safe_a, 0.0)
    rgba[..., 2] = _np.where(out_a > 1e-5, out_b / safe_a, 0.0)
    rgba[..., 3] = _np.clip(out_a, 0.0, 1.0)
    return rgba


def _write_pip_transition_video(
    exe: str,
    style: str,
    direction: str,
    frames_rgb: Sequence[NDArray[np.uint8]],
    *,
    mask_name: str,
    border_hex: str,
    tw: int,
    th: int,
    pad: int,
    fps: float,
    hinge_right: bool,
    directory: str,
    tag: str,
) -> str:
    """Render an animated 3D / geometric PiP entry or exit transition (`pop`, `flip3d`, `swing3d`, `unfold`,
    `explode`) onto a padded `(tw + 2*pad, th + 2*pad)` lossless RGBA video."""
    cw, ch = tw + 2 * pad, th + 2 * pad
    out_path = os.path.join(directory, f"piptx-{tag}.mkv")
    proc = _open_lossless_rgba_writer(exe, out_path, cw, ch, fps, pix_fmt="rgba")
    if proc.stdin is None:
        raise media.MediaError("ffmpeg stdin unavailable for PiP transition")

    br, bg, bb = _hex_to_rgb01(border_hex or "#F2ECE1")
    stroke_w = max(2.2, min(tw, th) * 0.0115)
    n_f = len(frames_rgb)
    cy_c, cx_c = ch * 0.5, cw * 0.5
    ys = (_np.arange(ch, dtype=np.float32) + 0.5)[:, None]
    xs = (_np.arange(cw, dtype=np.float32) + 0.5)[None, :]
    dx = xs - cx_c
    dy = ys - cy_c
    focal = float(max(tw, th)) * 2.5

    # Precompute 8 deterministic radial shard sectors for `explode`
    n_shards = 8
    shard_angles = _np.linspace(-math.pi, math.pi, n_shards + 1, dtype=np.float32)
    shard_jitter = _np.array([0.0, 0.11, -0.09, 0.14, -0.12, 0.08, -0.10, 0.12, 0.0], dtype=np.float32)
    shard_bounds = shard_angles + shard_jitter
    fc_x, fc_y = tw * 0.48, th * 0.46

    try:
        for fi in range(n_f):
            # Progress u in (0, 1): 0 = fully absent, 1 = resting PiP
            u = (fi + 0.5) / max(1, n_f) if direction == "in" else 1.0 - (fi + 0.5) / max(1, n_f)
            u = max(0.01, min(0.99, u))

            resting = _compose_resting_pip_rgba(frames_rgb[fi], mask_name, (br, bg, bb), stroke_w)
            canvas = _np.zeros((ch, cw, 4), dtype=np.float32)

            if style == "pop":
                # Elastic spring bounce with gentle twist
                s = 0.08 + 0.92 * (1.0 - (1.0 - u) ** 3) + 0.13 * math.sin(math.pi * u) * (1.0 - u)
                s = max(0.05, s)
                ang = math.radians(14.0 * ((1.0 - u) ** 2)) * (1.0 if direction == "in" else -1.0)
                ca, sa = math.cos(ang), math.sin(ang)
                sx = (dx * ca + dy * sa) / s + tw * 0.5
                sy = (-dx * sa + dy * ca) / s + th * 0.5
                canvas = _bilinear_sample_rgba(resting, sx, sy)
                canvas[..., 3] *= min(1.0, u * 4.0)

            elif style == "flip3d":
                # True 3D perspective Y-axis card flip with directional shading
                if direction == "in":
                    theta = math.radians(85.0 * ((1.0 - u) ** 2.1) - 7.0 * math.sin(math.pi * u) * (1.0 - u))
                else:
                    theta = -math.radians(85.0 * ((1.0 - u) ** 2.0))
                ct, st = math.cos(theta), math.sin(theta)
                denom = focal * ct + dx * st
                ok = denom > 1e-2
                safe_d = _np.where(ok, denom, 1.0)
                x3 = focal * dx / safe_d
                y3 = dy * (focal - x3 * st) / focal
                sx = x3 + tw * 0.5
                sy = y3 + th * 0.5
                canvas = _bilinear_sample_rgba(resting, sx, sy)
                shade = 0.68 + 0.32 * abs(ct)
                canvas[..., :3] *= shade
                canvas[..., 3] = _np.where(ok, canvas[..., 3] * min(1.0, u * 5.0), 0.0)

            elif style == "swing3d":
                # True 3D door/hinge swing anchored to the PiP's nearest outer screen edge
                side = 1.0 if hinge_right else -1.0
                hx_local = tw if hinge_right else 0.0
                hx_off = (tw * 0.5) * side
                theta = side * math.radians(84.0 * ((1.0 - u) ** 2.1) - 6.0 * math.sin(math.pi * u) * (1.0 - u))
                ct, st = math.cos(theta), math.sin(theta)
                dx_h = dx - hx_off
                denom = focal * ct + dx_h * st
                ok = denom > 1e-2
                safe_d = _np.where(ok, denom, 1.0)
                xh = focal * dx_h / safe_d
                y3 = dy * (focal - xh * st) / focal
                sx = xh + hx_local
                sy = y3 + th * 0.5
                canvas = _bilinear_sample_rgba(resting, sx, sy)
                shade = 0.68 + 0.32 * abs(ct)
                canvas[..., :3] *= shade
                canvas[..., 3] = _np.where(ok, canvas[..., 3] * min(1.0, u * 5.0), 0.0)

            elif style == "unfold":
                # Geometric polygon/shape iris bloom + rotational unfold with live border tracing
                rad_s = 0.06 + 0.94 * (1.0 - (1.0 - u) ** 2.5) + 0.06 * math.sin(math.pi * u) * (1.0 - u)
                ang = math.radians(46.0 * ((1.0 - u) ** 1.7)) * (1.0 if direction == "in" else -1.0)
                ca, sa = math.cos(ang), math.sin(ang)
                gx = (dx * ca + dy * sa) / max(0.05, rad_s) + tw * 0.5
                gy = (-dx * sa + dy * ca) / max(0.05, rad_s) + th * 0.5
                pad_sdf = max(6.0, min(tw, th) * 0.03)
                sdf = _eval_shape_sdf_box(mask_name, gx, gy, 0.0, 0.0, float(tw), float(th), pad_sdf) * rad_s
                aa = 1.4
                fill_a = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, sdf)).astype(np.float32)
                bdr_a = (1.0 - _smoothstep(stroke_w - aa, stroke_w + aa, _np.abs(sdf))).astype(np.float32)
                sh_d = _np.maximum(0.0, sdf - stroke_w * 0.5)
                sh_a = (0.46 * _np.exp(-0.5 * (sh_d / 6.5) ** 2) * (1.0 - fill_a)).astype(np.float32)
                # Subtle counter-spin on video inside the unfolding shape
                va = ang * 0.35
                cva, sva = math.cos(va), math.sin(va)
                vs = 0.72 + 0.28 * u
                vx = (dx * cva + dy * sva) / vs + tw * 0.5
                vy = (-dx * sva + dy * cva) / vs + th * 0.5
                vid_rgba = _np.ones((th, tw, 4), dtype=np.float32)
                vid_rgba[..., :3] = frames_rgb[fi].astype(np.float32) / 255.0
                sampled = _bilinear_sample_rgba(vid_rgba, vx, vy)
                fade = min(1.0, u * 4.5)
                out_a = sh_a
                out_r = _np.zeros_like(out_a)
                out_g = _np.zeros_like(out_a)
                out_b = _np.zeros_like(out_a)
                inv_f = 1.0 - fill_a
                out_r = sampled[..., 0] * fill_a + out_r * inv_f
                out_g = sampled[..., 1] * fill_a + out_g * inv_f
                out_b = sampled[..., 2] * fill_a + out_b * inv_f
                out_a = fill_a + out_a * inv_f
                inv_b = 1.0 - bdr_a
                out_r = br * bdr_a + out_r * inv_b
                out_g = bg * bdr_a + out_g * inv_b
                out_b = bb * bdr_a + out_b * inv_b
                out_a = bdr_a + out_a * inv_b
                safe_a = _np.maximum(out_a, 1e-5)
                canvas[..., 0] = _np.where(out_a > 1e-5, out_r / safe_a, 0.0)
                canvas[..., 1] = _np.where(out_a > 1e-5, out_g / safe_a, 0.0)
                canvas[..., 2] = _np.where(out_a > 1e-5, out_b / safe_a, 0.0)
                canvas[..., 3] = _np.clip(out_a * fade, 0.0, 1.0)

            elif style in ("snowflake", "starburst"):
                # Festive 6-fold crystalline snowflake or 8-point Christmas star bloom morphing into the PiP shape
                is_flake = style == "snowflake"
                rad_s = 0.07 + 0.93 * (1.0 - (1.0 - u) ** 2.4) + 0.07 * math.sin(math.pi * u) * (1.0 - u)
                spin_deg = 60.0 if is_flake else 45.0
                ang = math.radians(spin_deg * ((1.0 - u) ** 1.65)) * (1.0 if direction == "in" else -1.0)
                ca, sa = math.cos(ang), math.sin(ang)
                gx = (dx * ca + dy * sa) / max(0.05, rad_s) + tw * 0.5
                gy = (-dx * sa + dy * ca) / max(0.05, rad_s) + th * 0.5
                pad_sdf = max(6.0, min(tw, th) * 0.03)
                sdf_rest = _eval_shape_sdf_box(mask_name, gx, gy, 0.0, 0.0, float(tw), float(th), pad_sdf)
                # Polar star / crystal SDF in local coords around (tw/2, th/2)
                lx = gx - tw * 0.5
                ly = gy - th * 0.5
                rr = _np.sqrt(lx * lx + ly * ly)
                phi = _np.arctan2(ly, lx)
                base_r = max(4.0, min(tw, th) * 0.5 - pad_sdf)
                if is_flake:
                    r_geom = base_r * (
                        0.60
                        + 0.36 * (_np.abs(_np.cos(3.0 * phi)) ** 0.65)
                        + 0.16 * (_np.maximum(0.0, _np.cos(6.0 * phi)) ** 4)
                    )
                else:
                    r_geom = base_r * (0.56 + 0.44 * (_np.abs(_np.cos(4.0 * phi)) ** 0.55))
                sdf_geom = (rr - r_geom).astype(np.float32)
                t_morph = u**1.8
                sdf = ((1.0 - t_morph) * sdf_geom + t_morph * sdf_rest) * rad_s
                aa = 1.4
                fill_a = (1.0 - _smoothstep(-aa * 0.5, aa * 0.5, sdf)).astype(np.float32)
                bdr_a = (1.0 - _smoothstep(stroke_w - aa, stroke_w + aa, _np.abs(sdf))).astype(np.float32)
                sh_d = _np.maximum(0.0, sdf - stroke_w * 0.5)
                sh_a = (0.46 * _np.exp(-0.5 * (sh_d / 6.5) ** 2) * (1.0 - fill_a)).astype(np.float32)
                # Subtle icy-white / warm-gold festive border highlight that settles to the PiP border colour
                glint = (1.0 - u) * 0.65
                hr = br * (1.0 - glint) + (0.94 if is_flake else 1.0) * glint
                hg = bg * (1.0 - glint) + (0.97 if is_flake else 0.90) * glint
                hb = bb * (1.0 - glint) + (1.0 if is_flake else 0.58) * glint
                vs = 0.78 + 0.22 * u
                vx = (dx * math.cos(ang * 0.25) + dy * math.sin(ang * 0.25)) / vs + tw * 0.5
                vy = (-dx * math.sin(ang * 0.25) + dy * math.cos(ang * 0.25)) / vs + th * 0.5
                vid_rgba = _np.ones((th, tw, 4), dtype=np.float32)
                vid_rgba[..., :3] = frames_rgb[fi].astype(np.float32) / 255.0
                sampled = _bilinear_sample_rgba(vid_rgba, vx, vy)
                out_a = sh_a
                out_r = _np.zeros_like(out_a)
                out_g = _np.zeros_like(out_a)
                out_b = _np.zeros_like(out_a)
                inv_f = 1.0 - fill_a
                out_r = sampled[..., 0] * fill_a + out_r * inv_f
                out_g = sampled[..., 1] * fill_a + out_g * inv_f
                out_b = sampled[..., 2] * fill_a + out_b * inv_f
                out_a = fill_a + out_a * inv_f
                inv_b = 1.0 - bdr_a
                out_r = hr * bdr_a + out_r * inv_b
                out_g = hg * bdr_a + out_g * inv_b
                out_b = hb * bdr_a + out_b * inv_b
                out_a = bdr_a + out_a * inv_b
                # Radiating crisp 4-point diamond sparkles along the star/crystal tips
                n_sp = 6 if is_flake else 8
                sp_alpha = _np.zeros_like(out_a)
                sp_fade = math.sin(math.pi * u) * (1.0 - 0.35 * u)
                if sp_fade > 0.05:
                    sp_dist = base_r * (0.86 + 0.44 * u)
                    sp_rad = max(3.5, min(tw, th) * 0.042 * sp_fade)
                    for si_k in range(n_sp):
                        sa_k = (2.0 * math.pi * si_k / n_sp) - ang * 0.6
                        spx = cx_c + math.cos(sa_k) * sp_dist
                        spy = cy_c + math.sin(sa_k) * sp_dist
                        d_sp = _np.abs(xs - spx) + _np.abs(ys - spy)
                        sp_alpha = _np.maximum(sp_alpha, (1.0 - _smoothstep(sp_rad * 0.3, sp_rad, d_sp)) * sp_fade)
                    inv_sp = 1.0 - sp_alpha
                    sp_col = (0.95, 0.98, 1.0) if is_flake else (1.0, 0.92, 0.62)
                    out_r = sp_col[0] * sp_alpha + out_r * inv_sp
                    out_g = sp_col[1] * sp_alpha + out_g * inv_sp
                    out_b = sp_col[2] * sp_alpha + out_b * inv_sp
                    out_a = sp_alpha + out_a * inv_sp
                fade = min(1.0, u * 4.5)
                safe_a = _np.maximum(out_a, 1e-5)
                canvas[..., 0] = _np.where(out_a > 1e-5, out_r / safe_a, 0.0)
                canvas[..., 1] = _np.where(out_a > 1e-5, out_g / safe_a, 0.0)
                canvas[..., 2] = _np.where(out_a > 1e-5, out_b / safe_a, 0.0)
                canvas[..., 3] = _np.clip(out_a * fade, 0.0, 1.0)

            elif style == "bauble":
                # Hanging Christmas bauble drop-in with damped pendulum swing, gold ornament cap, and glass sheen
                drop_y = -float(pad) * 1.15 * ((1.0 - u) ** 2.1)
                pend = math.radians(24.0 * math.sin(2.5 * math.pi * u) * ((1.0 - u) ** 1.15))
                piv_y = -th * 0.55
                ca, sa = math.cos(pend), math.sin(pend)
                px = dx
                py = (dy - drop_y) - piv_y
                rx_p = px * ca + py * sa
                ry_p = -px * sa + py * ca + piv_y
                sx = rx_p + tw * 0.5
                sy = ry_p + th * 0.5
                canvas = _bilinear_sample_rgba(resting, sx, sy)
                # Subtle sweeping 3D glass specular highlight across the bauble
                sheen_pos = -tw * 0.6 + tw * 1.3 * u
                sheen_d = _np.abs((rx_p * 0.75 + ry_p * 0.65) - sheen_pos)
                sheen = (0.28 * _np.exp(-0.5 * (sheen_d / (tw * 0.11)) ** 2) * (1.0 - u)).astype(np.float32)
                canvas[..., :3] = _np.clip(canvas[..., :3] + sheen[..., None], 0.0, 1.0)
                # Tiny metallic gold ornament cap + hanging thread at top that fades cleanly as it settles
                cap_fade = (1.0 - u) ** 1.3
                if cap_fade > 0.04:
                    cap_w = max(8.0, tw * 0.09)
                    cap_h = max(6.0, th * 0.055)
                    cap_y0 = -th * 0.5 - cap_h * 0.35
                    in_cap = (_np.abs(rx_p) <= cap_w) & (ry_p >= cap_y0) & (ry_p <= cap_y0 + cap_h)
                    in_str = (_np.abs(rx_p) <= 1.2) & (ry_p < cap_y0) & (ry_p >= cap_y0 - pad * 0.9)
                    orn_a = _np.where(in_cap, 0.92 * cap_fade, _np.where(in_str, 0.65 * cap_fade, 0.0)).astype(
                        np.float32
                    )
                    inv_o = 1.0 - orn_a
                    canvas[..., 0] = 0.95 * orn_a + canvas[..., 0] * inv_o
                    canvas[..., 1] = 0.80 * orn_a + canvas[..., 1] * inv_o
                    canvas[..., 2] = 0.36 * orn_a + canvas[..., 2] * inv_o
                    canvas[..., 3] = _np.clip(orn_a + canvas[..., 3] * inv_o, 0.0, 1.0)
                canvas[..., 3] *= min(1.0, u * 4.5)

            elif style == "giftwrap":
                # Two symmetrical 3D hinged gift-unwrap panels swinging open from the left & right edges
                theta_abs = math.radians(84.0 * ((1.0 - u) ** 2.0) - 5.0 * math.sin(math.pi * u) * (1.0 - u))
                ct = math.cos(theta_abs)
                shade = 0.68 + 0.32 * abs(ct)
                acc_r = _np.zeros((ch, cw), dtype=np.float32)
                acc_g = _np.zeros((ch, cw), dtype=np.float32)
                acc_b = _np.zeros((ch, cw), dtype=np.float32)
                acc_a = _np.zeros((ch, cw), dtype=np.float32)
                for side in (-1.0, 1.0):
                    theta = side * theta_abs
                    st = math.sin(theta)
                    hx_local = tw if side > 0 else 0.0
                    hx_off = (tw * 0.5) * side
                    dx_h = dx - hx_off
                    denom = focal * ct + dx_h * st
                    ok = denom > 1e-2
                    safe_d = _np.where(ok, denom, 1.0)
                    xh = focal * dx_h / safe_d
                    y3 = dy * (focal - xh * st) / focal
                    sx = xh + hx_local
                    sy = y3 + th * 0.5
                    in_half = ok & ((sx < tw * 0.5) if side < 0 else (sx >= tw * 0.5))
                    samp = _bilinear_sample_rgba(resting, sx, sy)
                    sa_h = _np.where(in_half, samp[..., 3] * min(1.0, u * 5.0), 0.0)
                    # Warm festive gold ribbon highlight along the opening vertical centre seam
                    seam_hl = _np.where(
                        in_half & (_np.abs(sx - tw * 0.5) < max(3.0, tw * 0.022)), (1.0 - u) * 0.85, 0.0
                    )
                    sr = samp[..., 0] * shade * (1.0 - seam_hl) + 0.98 * seam_hl
                    sg = samp[..., 1] * shade * (1.0 - seam_hl) + 0.82 * seam_hl
                    sb = samp[..., 2] * shade * (1.0 - seam_hl) + 0.38 * seam_hl
                    inv = 1.0 - sa_h
                    acc_r = sr * sa_h + acc_r * inv
                    acc_g = sg * sa_h + acc_g * inv
                    acc_b = sb * sa_h + acc_b * inv
                    acc_a = sa_h + acc_a * inv
                safe_a = _np.maximum(acc_a, 1e-5)
                canvas[..., 0] = _np.where(acc_a > 1e-5, acc_r / safe_a, 0.0)
                canvas[..., 1] = _np.where(acc_a > 1e-5, acc_g / safe_a, 0.0)
                canvas[..., 2] = _np.where(acc_a > 1e-5, acc_b / safe_a, 0.0)
                canvas[..., 3] = _np.clip(acc_a, 0.0, 1.0)

            elif style == "jingle":
                # Upbeat Jingle-Bells pop + rhythmic bell-shake + expanding golden chime sparkle ring
                s = 0.10 + 0.90 * (1.0 - (1.0 - u) ** 2.8) + 0.11 * math.sin(math.pi * u) * (1.0 - u)
                s = max(0.05, s)
                shake = math.radians(17.0 * math.sin(3.5 * math.pi * u) * ((1.0 - u) ** 1.25))
                ca, sa = math.cos(shake), math.sin(shake)
                sx = (dx * ca + dy * sa) / s + tw * 0.5
                sy = (-dx * sa + dy * ca) / s + th * 0.5
                canvas = _bilinear_sample_rgba(resting, sx, sy)
                canvas[..., 3] *= min(1.0, u * 4.5)
                # Expanding ring of 12 crisp golden chime sparkles around the PiP border
                ring_fade = math.sin(math.pi * u)
                if ring_fade > 0.05:
                    ring_r = min(tw, th) * (0.48 + 0.22 * (1.0 - (1.0 - u) ** 2))
                    sp_a = _np.zeros((ch, cw), dtype=np.float32)
                    sp_sz = max(3.0, min(tw, th) * 0.032 * ring_fade)
                    for ck in range(12):
                        ang_c = 2.0 * math.pi * ck / 12.0 + 0.35 * u
                        cpx = cx_c + math.cos(ang_c) * ring_r
                        cpy = cy_c + math.sin(ang_c) * ring_r
                        d_c = _np.abs(xs - cpx) + _np.abs(ys - cpy)
                        sp_a = _np.maximum(sp_a, (1.0 - _smoothstep(sp_sz * 0.25, sp_sz, d_c)) * ring_fade)
                    inv_c = 1.0 - sp_a
                    canvas[..., 0] = 1.0 * sp_a + canvas[..., 0] * inv_c
                    canvas[..., 1] = 0.89 * sp_a + canvas[..., 1] * inv_c
                    canvas[..., 2] = 0.48 * sp_a + canvas[..., 2] * inv_c
                    canvas[..., 3] = _np.clip(sp_a + canvas[..., 3] * inv_c, 0.0, 1.0)

            else:
                # `explode`: 8 radial geometric shards bursting outward (or assembling inward) with spin & depth
                e = (1.0 - u) ** 1.65
                fade = 1.0 if e < 0.70 else max(0.0, (1.0 - e) / 0.30)
                acc_r = _np.zeros((ch, cw), dtype=np.float32)
                acc_g = _np.zeros((ch, cw), dtype=np.float32)
                acc_b = _np.zeros((ch, cw), dtype=np.float32)
                acc_a = _np.zeros((ch, cw), dtype=np.float32)
                for sk in range(n_shards):
                    a0 = float(shard_bounds[sk])
                    a1 = float(shard_bounds[sk + 1])
                    amid = 0.5 * (a0 + a1)
                    speed_mul = 0.85 + 0.35 * ((sk % 3) / 2.0)
                    dist = float(pad) * 1.05 * speed_mul * e
                    tx_s = math.cos(amid) * dist
                    ty_s = math.sin(amid) * dist
                    spin = (1.0 if sk % 2 == 0 else -1.0) * math.radians(34.0 + 10.0 * (sk % 3)) * e
                    sc_s = max(0.35, 1.0 - 0.30 * e)
                    cs, sn = math.cos(spin), math.sin(spin)
                    # Inverse-map canvas coords back to shard's local resting PiP coords
                    px = (dx - tx_s) / sc_s
                    py = (dy - ty_s) / sc_s
                    sx = px * cs + py * sn + tw * 0.5
                    sy = -px * sn + py * cs + th * 0.5
                    ang_s = _np.arctan2(sy - fc_y, sx - fc_x)
                    in_shard = (ang_s >= a0) & (ang_s < a1)
                    if not _np.any(in_shard):
                        continue
                    samp = _bilinear_sample_rgba(resting, sx, sy)
                    sa_sh = _np.where(in_shard, samp[..., 3] * fade, 0.0)
                    # Subtle luminous facet edge highlight along the fracture lines while separated
                    edge_d = _np.minimum(_np.abs(ang_s - a0), _np.abs(a1 - ang_s))
                    edge_hl = _np.where(in_shard & (edge_d < 0.045), min(0.55, e * 1.4), 0.0).astype(np.float32)
                    sr = samp[..., 0] * (1.0 - edge_hl) + br * edge_hl
                    sg = samp[..., 1] * (1.0 - edge_hl) + bg * edge_hl
                    sb = samp[..., 2] * (1.0 - edge_hl) + bb * edge_hl
                    inv = 1.0 - sa_sh
                    acc_r = sr * sa_sh + acc_r * inv
                    acc_g = sg * sa_sh + acc_g * inv
                    acc_b = sb * sa_sh + acc_b * inv
                    acc_a = sa_sh + acc_a * inv
                safe_a = _np.maximum(acc_a, 1e-5)
                canvas[..., 0] = _np.where(acc_a > 1e-5, acc_r / safe_a, 0.0)
                canvas[..., 1] = _np.where(acc_a > 1e-5, acc_g / safe_a, 0.0)
                canvas[..., 2] = _np.where(acc_a > 1e-5, acc_b / safe_a, 0.0)
                canvas[..., 3] = _np.clip(acc_a, 0.0, 1.0)

            out_u8 = _np.clip(canvas * 255.0, 0.0, 255.0).astype(np.uint8)
            proc.stdin.write(out_u8.tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait()
        if rc != 0:
            raise media.MediaError(f"ffmpeg PiP transition encoder failed (rc={rc})")
    return out_path


def _write_animated_split_seams_video(
    exe: str,
    rects0: Sequence[RectOut],
    rects1: Sequence[RectOut],
    w: int,
    h: int,
    frames: int,
    fps: float,
    color0: str,
    color1: str,
    bw0: float,
    bw1: float,
    ease: str,
    directory: str,
    tag: str,
) -> tuple[str, str | None]:
    """Stream 2x-supersampled animated rectangular split seam divider + optional sliding clip mask for tile 2."""
    c1 = color1 or color0
    ss = 2
    sw, sh_px = w * ss, h * ss
    ys = (_np.arange(sh_px, dtype=np.float32) + 0.5)[:, None]
    xs = (_np.arange(sw, dtype=np.float32) + 0.5)[None, :]
    aa = 1.6 * ss
    base_lh = max(2.0, w * 0.0020) * ss
    sh_sig = 7.0 * ss

    seams_path = os.path.join(directory, f"aseams-{tag}.mkv")
    # For a 2-way sliding split, also emit a crisp sliding alpha mask for tile 1 so the boundary moves smoothly
    is_vslide = (
        len(rects0) == 2
        and len(rects1) == 2
        and abs(rects0[0].h - 1.0) < 0.02
        and abs(rects1[0].h - 1.0) < 0.02
        and abs(rects0[0].w - rects1[0].w) > 0.004
    )
    is_hslide = (
        len(rects0) == 2
        and len(rects1) == 2
        and abs(rects0[0].w - 1.0) < 0.02
        and abs(rects1[0].w - 1.0) < 0.02
        and abs(rects0[0].h - rects1[0].h) > 0.004
    )
    clip_path = os.path.join(directory, f"aslide-{tag}.mkv") if (is_vslide or is_hslide) else None

    s_proc = _open_lossless_rgba_writer(exe, seams_path, w, h, fps, pix_fmt="rgba")
    c_proc = _open_lossless_rgba_writer(exe, clip_path, w, h, fps, pix_fmt="gray") if clip_path else None
    if s_proc.stdin is None:
        raise RuntimeError("animated seams writer stdin missing")

    try:
        for fi in range(frames):
            u = _eval_ease(fi / max(1, frames - 1), ease)
            lh = base_lh * (bw0 + (bw1 - bw0) * u)
            line_a = _np.zeros((sh_px, sw), dtype=np.float32)
            shadow_a = _np.zeros((sh_px, sw), dtype=np.float32)
            for r0, r1 in zip(rects0, rects1, strict=True):
                rx = r0.x + (r1.x - r0.x) * u
                ry = r0.y + (r1.y - r0.y) * u
                rw = r0.w + (r1.w - r0.w) * u
                rh = r0.h + (r1.h - r0.h) * u
                x0, y0, x1, y1 = rx * sw, ry * sh_px, (rx + rw) * sw, (ry + rh) * sh_px
                for sx in ([x0] if rx > 0.005 else []) + ([x1] if rx + rw < 0.995 else []):
                    in_y = (ys >= y0 - lh) & (ys <= y1 + lh)
                    dx = (xs - sx).astype(np.float32)
                    line_a = _np.maximum(line_a, _np.where(in_y, _stroke_alpha(dx, lh, aa), 0.0)).astype(np.float32)
                    shadow_a = _np.maximum(
                        shadow_a, _np.where(in_y, _np.exp(-(((dx - 2.2 * ss) / sh_sig) ** 2)) * 0.40, 0.0)
                    ).astype(np.float32)
                for sy in ([y0] if ry > 0.005 else []) + ([y1] if ry + rh < 0.995 else []):
                    in_x = (xs >= x0 - lh) & (xs <= x1 + lh)
                    dy = (ys - sy).astype(np.float32)
                    line_a = _np.maximum(line_a, _np.where(in_x, _stroke_alpha(dy, lh, aa), 0.0)).astype(np.float32)
                    shadow_a = _np.maximum(
                        shadow_a, _np.where(in_x, _np.exp(-(((dy - 2.2 * ss) / sh_sig) ** 2)) * 0.40, 0.0)
                    ).astype(np.float32)
            col_u = _lerp_hex(color0, c1, u)
            s_proc.stdin.write(_compose_line_over_shadow(line_a, shadow_a, col_u, downsample_2x=True).tobytes())
            if c_proc is not None and c_proc.stdin is not None:
                if is_vslide:
                    sx_cut = (rects0[0].w + (rects1[0].w - rects0[0].w) * u) * sw
                    alpha_c = _smoothstep(sx_cut - aa * 0.5, sx_cut + aa * 0.5, xs)
                else:
                    sy_cut = (rects0[0].h + (rects1[0].h - rects0[0].h) * u) * sh_px
                    alpha_c = _smoothstep(sy_cut - aa * 0.5, sy_cut + aa * 0.5, ys)
                alpha_ds = _downsample_2x_gray(_np.broadcast_to(alpha_c, (sh_px, sw)).astype(np.float32))
                c_proc.stdin.write(_np.clip(np.rint(alpha_ds * 255.0), 0, 255).astype(np.uint8).tobytes())
    finally:
        s_proc.stdin.close()
        if c_proc is not None and c_proc.stdin is not None:
            c_proc.stdin.close()
        if s_proc.wait() != 0:
            raise RuntimeError("animated seams ffmpeg encode failed")
        if c_proc is not None and c_proc.wait() != 0:
            raise RuntimeError("animated slide mask ffmpeg encode failed")

    return seams_path, clip_path


_FESTIVE_HAT_STYLES: tuple[str, ...] = (
    "classic_santa",
    "elf_green",
    "reindeer_antlers",
    "nordic_santa",
    "elf_striped",
    "reindeer_antlers",
)


def _make_santa_hat_sprite(
    size: int = 256,
    *,
    flip: bool = False,
    style: str = "classic_santa",
) -> NDArray[np.float32]:
    """Render a 2x-supersampled, antialiased 3D-style festive headwear RGBA float32 sprite `(size, size, 4)` in `[0, 1]`.
    Supports `classic_santa`, `tall_santa`, `nordic_santa`, `elf_green`, `elf_striped`, and `reindeer_antlers`.
    Forehead brim bottom-centre anchor is at `(0.50 * size, 0.80 * size)`, brim width `~0.62 * size`."""
    ss_n = size * 2
    ys = (_np.arange(ss_n, dtype=np.float32) + 0.5)[:, None] / ss_n
    xs = (_np.arange(ss_n, dtype=np.float32) + 0.5)[None, :] / ss_n
    if flip:
        xs = 1.0 - xs
    r = _np.zeros((ss_n, ss_n), dtype=np.float32)
    g = _np.zeros((ss_n, ss_n), dtype=np.float32)
    b = _np.zeros((ss_n, ss_n), dtype=np.float32)
    a = _np.zeros((ss_n, ss_n), dtype=np.float32)

    def _over(
        cr: float | NDArray[np.float32],
        cg: float | NDArray[np.float32],
        cb: float | NDArray[np.float32],
        ca: NDArray[np.float32],
    ) -> None:
        nonlocal r, g, b, a
        inv = 1.0 - ca
        r = cr * ca + r * inv
        g = cg * ca + g * inv
        b = cb * ca + b * inv
        a = ca + a * inv

    def _ss_arr(
        e0: float | NDArray[np.float32], e1: float | NDArray[np.float32], x: NDArray[np.float32]
    ) -> NDArray[np.float32]:
        t = _np.clip((x - e0) / _np.maximum(1e-6, e1 - e0), 0.0, 1.0)
        return (t * t * (3.0 - 2.0 * t)).astype(np.float32)

    f_x = _np.clip((xs - 0.50) / 0.30, -1.2, 1.2)
    brim_cy = 0.78 - 0.028 * (1.0 - _np.minimum(1.0, f_x**2))

    if style == "reindeer_antlers":
        hb_cy = 0.79 - 0.045 * (1.0 - _np.minimum(1.0, f_x**2))
        hb_mask_x = 1.0 - _ss_arr(0.26, 0.30, _np.abs(xs - 0.50))
        sh_a = (0.20 * hb_mask_x * _np.exp(-0.5 * ((ys - (hb_cy + 0.026)) / 0.016) ** 2)).astype(np.float32)
        _over(0.05, 0.02, 0.02, sh_a)

        def _cap_seg(
            p0: tuple[float, float], p1: tuple[float, float], r0: float, r1: float
        ) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
            d_m = _np.full((ss_n, ss_n), 1e9, dtype=np.float32)
            s_m = _np.zeros((ss_n, ss_n), dtype=np.float32)
            for si in range(26):
                t = si / 25.0
                cx = p0[0] + (p1[0] - p0[0]) * t
                cy = p0[1] + (p1[1] - p0[1]) * t
                rad = r0 + (r1 - r0) * t
                d = _np.sqrt((xs - cx) ** 2 + (ys - cy) ** 2) - rad
                bt = d < d_m
                d_m = _np.where(bt, d, d_m)
                s_m = _np.where(bt, (xs - cx) / max(0.01, rad), s_m)
            return d_m, s_m

        ant_d = _np.full((ss_n, ss_n), 1e9, dtype=np.float32)
        ant_s = _np.zeros((ss_n, ss_n), dtype=np.float32)
        for side in (-1.0, 1.0):
            for p0_a, p1_a, r0_a, r1_a in (
                ((0.50 + side * 0.14, 0.74), (0.50 + side * 0.24, 0.52), 0.034, 0.028),
                ((0.50 + side * 0.24, 0.52), (0.50 + side * 0.33, 0.30), 0.028, 0.020),
                ((0.50 + side * 0.33, 0.30), (0.50 + side * 0.30, 0.16), 0.020, 0.013),
                ((0.50 + side * 0.21, 0.58), (0.50 + side * 0.13, 0.41), 0.022, 0.013),
                ((0.50 + side * 0.27, 0.45), (0.50 + side * 0.40, 0.36), 0.021, 0.012),
                ((0.50 + side * 0.32, 0.32), (0.50 + side * 0.22, 0.22), 0.018, 0.011),
            ):
                d_s, sd_s = _cap_seg(p0_a, p1_a, r0_a, r1_a)
                bt = d_s < ant_d
                ant_d = _np.where(bt, d_s, ant_d)
                ant_s = _np.where(bt, sd_s, ant_s)
        ant_a = (1.0 - _ss_arr(-0.005, 0.005, ant_d)).astype(np.float32)
        lit_a = _np.clip(0.82 - 0.30 * ant_s, 0.38, 1.08)
        _over(
            _np.clip(0.56 * lit_a, 0.0, 1.0), _np.clip(0.34 * lit_a, 0.0, 1.0), _np.clip(0.18 * lit_a, 0.0, 1.0), ant_a
        )

        hb_d = _np.abs(ys - hb_cy) - 0.032
        hb_x = 1.0 - _ss_arr(0.28, 0.31, _np.abs(xs - 0.50))
        hb_a = ((1.0 - _ss_arr(-0.005, 0.005, hb_d)) * hb_x).astype(np.float32)
        hblit = _np.clip(0.88 - 0.22 * _np.abs(f_x), 0.5, 1.0)
        _over(0.82 * hblit, 0.11 * hblit, 0.14 * hblit, hb_a)

        for side in (-1.0, 1.0):
            lx = (xs - (0.50 + side * 0.065)) * math.cos(side * 0.35) + (ys - 0.74) * math.sin(side * 0.35)
            ly = -(xs - (0.50 + side * 0.065)) * math.sin(side * 0.35) + (ys - 0.74) * math.cos(side * 0.35)
            ld = _np.sqrt((lx / 0.060) ** 2 + (ly / 0.028) ** 2) - 1.0
            _over(0.11, 0.52, 0.21, (1.0 - _ss_arr(-0.08, 0.08, ld)).astype(np.float32))
        for bx_p, by_p in ((0.50, 0.735), (0.478, 0.755), (0.522, 0.755)):
            bd = _np.sqrt((xs - bx_p) ** 2 + (ys - by_p) ** 2) - 0.022
            ba = (1.0 - _ss_arr(-0.004, 0.004, bd)).astype(np.float32)
            hl = _np.exp(-0.5 * (((xs - (bx_p - 0.007)) / 0.008) ** 2 + ((ys - (by_p - 0.007)) / 0.008) ** 2))
            _over(
                _np.clip(0.88 + 0.15 * hl, 0.0, 1.0),
                _np.clip(0.10 + 0.30 * hl, 0.0, 1.0),
                _np.clip(0.12 + 0.25 * hl, 0.0, 1.0),
                ba,
            )
    else:
        # 1. Tight forehead cast shadow strictly under the brim (never stretching past either side!)
        brim_mask_x = 1.0 - _ss_arr(0.25, 0.295, _np.abs(xs - 0.50))
        sh_a = (0.22 * brim_mask_x * _np.exp(-0.5 * ((ys - (brim_cy + 0.032)) / 0.018) ** 2)).astype(np.float32)
        _over(0.05, 0.02, 0.02, sh_a)

        # 2. Curved cone spine per style
        if style == "tall_santa":
            p0, p1, p2, p3 = (0.50, 0.77), (0.45, 0.16), (0.64, 0.08), (0.77, 0.28)
            base_rad, tip_rad = 0.270, 0.028
        elif style == "nordic_santa":
            p0, p1, p2, p3 = (0.50, 0.77), (0.40, 0.32), (0.68, 0.22), (0.87, 0.56)
            base_rad, tip_rad = 0.280, 0.032
        elif style == "elf_green":
            p0, p1, p2, p3 = (0.50, 0.77), (0.46, 0.22), (0.66, 0.10), (0.88, 0.34)
            base_rad, tip_rad = 0.265, 0.018
        elif style == "elf_striped":
            p0, p1, p2, p3 = (0.50, 0.77), (0.42, 0.18), (0.72, 0.08), (0.86, 0.42)
            base_rad, tip_rad = 0.265, 0.018
        else:
            p0, p1, p2, p3 = (0.50, 0.77), (0.43, 0.28), (0.71, 0.17), (0.85, 0.49)
            base_rad, tip_rad = 0.275, 0.030

        cap_d = _np.full((ss_n, ss_n), 1e9, dtype=np.float32)
        cap_u = _np.zeros((ss_n, ss_n), dtype=np.float32)
        cap_side = _np.zeros((ss_n, ss_n), dtype=np.float32)
        for i in range(46):
            t = i / 45.0
            u = 1.0 - t
            cx = u**3 * p0[0] + 3 * u**2 * t * p1[0] + 3 * u * t**2 * p2[0] + t**3 * p3[0]
            cy = u**3 * p0[1] + 3 * u**2 * t * p1[1] + 3 * u * t**2 * p2[1] + t**3 * p3[1]
            rad = base_rad * ((1.0 - t) ** 0.92) + tip_rad * t
            d = _np.sqrt((xs - cx) ** 2 + (ys - cy) ** 2) - rad
            better = d < cap_d
            cap_d = _np.where(better, d, cap_d)
            cap_u = _np.where(better, t, cap_u)
            cap_side = _np.where(better, (xs - cx) / max(0.02, rad), cap_side)
        above_brim = (1.0 - _ss_arr(brim_cy - 0.012, brim_cy + 0.012, ys)).astype(np.float32)
        cap_a = ((1.0 - _ss_arr(-0.005, 0.005, cap_d)) * above_brim).astype(np.float32)
        lit = _np.clip(0.78 - 0.28 * cap_side - 0.14 * (cap_u - 0.35) ** 2, 0.32, 1.06)

        if style == "elf_green":
            _over(_np.clip(0.11 * lit, 0.0, 1.0), _np.clip(0.58 * lit, 0.0, 1.0), _np.clip(0.24 * lit, 0.0, 1.0), cap_a)
        elif style == "elf_striped":
            stripe = _np.sin((cap_u * 6.5 + cap_side * 0.25) * math.pi) > 0.0
            _over(
                _np.clip(_np.where(stripe, 0.84 * lit, 0.12 * lit), 0.0, 1.0),
                _np.clip(_np.where(stripe, 0.13 * lit * lit, 0.56 * lit), 0.0, 1.0),
                _np.clip(_np.where(stripe, 0.14 * lit * lit, 0.23 * lit), 0.0, 1.0),
                cap_a,
            )
        elif style == "nordic_santa":
            _over(
                _np.clip(0.64 * lit, 0.0, 1.0),
                _np.clip(0.08 * lit * lit, 0.0, 1.0),
                _np.clip(0.18 * lit * lit, 0.0, 1.0),
                cap_a,
            )
        else:
            _over(
                _np.clip(0.86 * lit, 0.0, 1.0),
                _np.clip(0.11 * lit * lit, 0.0, 1.0),
                _np.clip(0.13 * lit * lit, 0.0, 1.0),
                cap_a,
            )

        if style == "tall_santa":
            band_a = (cap_a * (1.0 - _ss_arr(0.014, 0.022, _np.abs(ys - (brim_cy - 0.068))))).astype(np.float32)
            _over(0.95 * lit, 0.78 * lit, 0.28 * lit, band_a)

        # 3. Brim: elf zig-zag collar OR plush fur brim
        if style in ("elf_green", "elf_striped"):
            zig = 0.048 * _np.abs(((f_x * 3.5 + 10.0) % 1.0) * 2.0 - 1.0)
            in_x = 1.0 - _ss_arr(0.295, 0.315, _np.abs(xs - 0.50))
            top_e = _ss_arr(brim_cy - 0.075, brim_cy - 0.055, ys)
            bot_e = 1.0 - _ss_arr(brim_cy + 0.015 + zig, brim_cy + 0.032 + zig, ys)
            col_a = (in_x * top_e * bot_e).astype(np.float32)
            clit = _np.clip(0.88 - 0.18 * _np.abs(f_x), 0.55, 1.0)
            if style == "elf_green":
                _over(0.84 * clit, 0.13 * clit, 0.15 * clit, col_a)
            else:
                _over(0.13 * clit, 0.56 * clit, 0.24 * clit, col_a)
            for tk in range(-3, 4):
                tx_p = 0.50 + (tk / 3.5) * 0.30
                ty_p = 0.78 - 0.028 * (1.0 - min(1.0, (tk / 3.5) ** 2)) + 0.055
                da = (1.0 - _ss_arr(0.010, 0.016, _np.sqrt((xs - tx_p) ** 2 + (ys - ty_p) ** 2))).astype(np.float32)
                _over(0.98, 0.84, 0.32, da)
        else:
            brim_d = _np.full((ss_n, ss_n), 1e9, dtype=np.float32)
            brim_y_rel = _np.zeros((ss_n, ss_n), dtype=np.float32)
            for k in range(15):
                f = (k / 14.0) * 2.0 - 1.0
                bx = 0.50 + f * 0.295
                by = 0.78 - 0.028 * (1.0 - f * f) + 0.006 * math.sin(k * 2.3)
                br = 0.062 + 0.009 * math.cos(k * 1.9)
                d = _np.sqrt((xs - bx) ** 2 + (ys - by) ** 2) - br
                better = d < brim_d
                brim_d = _np.where(better, d, brim_d)
                brim_y_rel = _np.where(better, (ys - by) / br, brim_y_rel)
            brim_a = (1.0 - _ss_arr(-0.006, 0.006, brim_d)).astype(np.float32)
            fur_l = _np.clip(0.97 - 0.14 * _np.maximum(0.0, brim_y_rel), 0.76, 1.0)
            tint = (0.98, 0.94, 0.86) if style == "nordic_santa" else (0.99, 0.97, 0.94)
            _over(fur_l * tint[0], fur_l * tint[1], fur_l * tint[2], brim_a)

        # 4. Tip: 3D gold jingle bell (elves) OR fluffy pom-pom (Santas)
        tx_tip, ty_tip = p3[0] + 0.01, p3[1] + 0.015
        if style in ("elf_green", "elf_striped"):
            bd = _np.sqrt((xs - tx_tip) ** 2 + (ys - ty_tip) ** 2) - 0.044
            ba = (1.0 - _ss_arr(-0.005, 0.005, bd)).astype(np.float32)
            hl = _np.exp(-0.5 * (((xs - (tx_tip - 0.015)) / 0.016) ** 2 + ((ys - (ty_tip - 0.015)) / 0.016) ** 2))
            b_lit = _np.clip(0.75 + 0.35 * hl - 0.25 * (ys - ty_tip) / 0.045, 0.35, 1.1)
            _over(
                _np.clip(0.98 * b_lit, 0.0, 1.0), _np.clip(0.80 * b_lit, 0.0, 1.0), _np.clip(0.24 * b_lit, 0.0, 1.0), ba
            )
        else:
            pom_d = _np.full((ss_n, ss_n), 1e9, dtype=np.float32)
            pom_y = _np.zeros((ss_n, ss_n), dtype=np.float32)
            for k in range(9):
                ang = 2.0 * math.pi * k / 9.0
                px = tx_tip + (0.025 * math.cos(ang) if k > 0 else 0.0)
                py = ty_tip + (0.025 * math.sin(ang) if k > 0 else 0.0)
                pr = 0.050 if k == 0 else 0.034
                d = _np.sqrt((xs - px) ** 2 + (ys - py) ** 2) - pr
                better = d < pom_d
                pom_d = _np.where(better, d, pom_d)
                pom_y = _np.where(better, (ys - ty_tip) / 0.065, pom_y)
            pom_a = (1.0 - _ss_arr(-0.006, 0.006, pom_d)).astype(np.float32)
            pom_l = _np.clip(0.98 - 0.15 * _np.maximum(0.0, pom_y), 0.75, 1.0)
            tint = (0.98, 0.94, 0.86) if style == "nordic_santa" else (0.99, 0.97, 0.94)
            _over(pom_l * tint[0], pom_l * tint[1], pom_l * tint[2], pom_a)

    # Box-downsample premultiplied 2x RGBA -> `size x size` for razor-sharp antialiased edges
    r_ds = r.reshape(size, 2, size, 2).mean(axis=(1, 3))
    g_ds = g.reshape(size, 2, size, 2).mean(axis=(1, 3))
    b_ds = b.reshape(size, 2, size, 2).mean(axis=(1, 3))
    a_ds = a.reshape(size, 2, size, 2).mean(axis=(1, 3))
    a_ds = _np.where(a_ds >= 0.025, a_ds, 0.0).astype(np.float32)
    safe = _np.maximum(a_ds, 1e-5)
    out = _np.zeros((size, size, 4), dtype=np.float32)
    out[..., 0] = _np.where(a_ds > 1e-5, r_ds / safe, 0.0)
    out[..., 1] = _np.where(a_ds > 1e-5, g_ds / safe, 0.0)
    out[..., 2] = _np.where(a_ds > 1e-5, b_ds / safe, 0.0)
    out[..., 3] = _np.clip(a_ds, 0.0, 1.0)
    return out


def _interp_face_track(
    track_samples: Sequence[_FaceSample],
    t_src: float,
    max_gap: float = 0.65,
) -> tuple[float, float, float, float] | None:
    """Linearly interpolate a face track's `(x1, y1, x2, y2)` box at `t_src` if within `max_gap` of a detection."""
    if not track_samples:
        return None
    if t_src < track_samples[0].time - max_gap or t_src > track_samples[-1].time + max_gap:
        return None
    if t_src <= track_samples[0].time:
        return track_samples[0].box
    if t_src >= track_samples[-1].time:
        return track_samples[-1].box
    lo, hi = 0, len(track_samples) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if track_samples[mid].time <= t_src:
            lo = mid
        else:
            hi = mid
    a, b = track_samples[lo], track_samples[hi]
    if b.time - a.time > max_gap * 2.5:
        if t_src - a.time <= max_gap:
            return a.box
        if b.time - t_src <= max_gap:
            return b.box
        return None
    u = (t_src - a.time) / max(1e-6, b.time - a.time)
    return (
        a.box[0] + (b.box[0] - a.box[0]) * u,
        a.box[1] + (b.box[1] - a.box[1]) * u,
        a.box[2] + (b.box[2] - a.box[2]) * u,
        a.box[3] + (b.box[3] - a.box[3]) * u,
    )


def _one_euro_1d(
    vals: Sequence[float | None],
    fps: float,
    *,
    min_cutoff: float = 1.4,
    beta: float = 22.0,
    d_cutoff: float = 1.5,
) -> list[float | None]:
    """Zero-lag bidirectional One-Euro filter: rock-solid against back-and-forth jitter when still,
    yet responds promptly in 1-2 frames when moving steadily in one direction."""
    dt = 1.0 / max(1.0, fps)

    def _alpha(cutoff: float) -> float:
        tau = 1.0 / (2.0 * math.pi * max(1e-4, cutoff))
        return 1.0 / (1.0 + tau / dt)

    def _pass(seq: Sequence[float | None]) -> list[float | None]:
        out_p: list[float | None] = []
        x_prev: float | None = None
        dx_prev = 0.0
        a_d = _alpha(d_cutoff)
        for v in seq:
            if v is None:
                out_p.append(None)
                x_prev = None
                dx_prev = 0.0
                continue
            if x_prev is None:
                x_prev = v
                dx_prev = 0.0
                out_p.append(v)
                continue
            dx = (v - x_prev) / dt
            edx = a_d * dx + (1.0 - a_d) * dx_prev
            cutoff = min_cutoff + beta * abs(edx)
            a_x = _alpha(cutoff)
            x_hat = a_x * v + (1.0 - a_x) * x_prev
            x_prev = x_hat
            dx_prev = edx
            out_p.append(x_hat)
        return out_p

    fwd = _pass(vals)
    bwd = list(reversed(_pass(list(reversed(vals)))))
    return [
        0.5 * (f + b) if (f is not None and b is not None) else (f if f is not None else b)
        for f, b in zip(fwd, bwd, strict=True)
    ]


def _gaussian_smooth_track(
    raw_boxes: Sequence[tuple[float, float, float, float] | None],
    fps: float,
    *,
    size_sigma_s: float = 0.25,
) -> list[tuple[float, float, float, float] | None]:
    """Apply velocity-adaptive bidirectional One-Euro smoothing to `(cx, top_y)` (zero judder when still,
    prompt 1-2 frame response when moving in one direction) and gentle Gaussian smoothing to `(fw, fh)`."""
    n = len(raw_boxes)
    sig_s = max(1.2, size_sigma_s * fps)
    rad_s = math.ceil(sig_s * 2.5)
    pts: list[tuple[float, float, float, float] | None] = [
        (0.5 * (b[0] + b[2]), b[1], b[2] - b[0], b[3] - b[1]) if b is not None else None for b in raw_boxes
    ]
    cxs = _one_euro_1d([p[0] if p is not None else None for p in pts], fps)
    tys = _one_euro_1d([p[1] if p is not None else None for p in pts], fps)
    out: list[tuple[float, float, float, float] | None] = []
    for i in range(n):
        cx_v = cxs[i]
        ty_v = tys[i]
        if pts[i] is None or cx_v is None or ty_v is None:
            out.append(None)
            continue
        ws_sum = fw_sum = fh_sum = 0.0
        for j in range(max(0, i - rad_s), min(n, i + rad_s + 1)):
            pj = pts[j]
            if pj is None:
                continue
            w = math.exp(-0.5 * ((j - i) / sig_s) ** 2)
            ws_sum += w
            fw_sum += w * pj[2]
            fh_sum += w * pj[3]
        out.append((cx_v, ty_v, fw_sum / ws_sum, fh_sum / ws_sum))
    return out


def _has_real_festive_headwear(
    exe: str,
    src: Source,
    tile: VisionTileOut,
    group: Sequence[_FaceSample],
    fps: float,
    *,
    full_group: Sequence[_FaceSample] | None = None,
) -> bool:
    """Check uncropped source frames across the person's full track and this tile in a tall crown strip above the
    forehead so anyone already wearing a real Santa hat (including thick white-brimmed hats or hats clipped by a
    tight 4:3/PiP crop) is reliably skipped."""
    full_crop = RectOut(x=0.0, y=0.0, w=1.0, h=1.0)

    def _crown_is_festive(t_s: float, box: tuple[float, float, float, float]) -> bool:
        rgb = (
            _decode_pip_clip_rgb(
                exe,
                src.path,
                src_start=t_s,
                dur_s=0.08,
                crop=full_crop,
                tw=320,
                th=180,
                fps=fps,
                speed=1.0,
                n_frames=1,
            )[0].astype(np.float32)
            / 255.0
        )
        mh, mw, _ = rgb.shape
        fw_m = (box[2] - box[0]) * mw
        fh_m = (box[3] - box[1]) * mh
        if fw_m < 8.0 or fh_m < 8.0:
            return False
        cx_m = 0.5 * (box[0] + box[2]) * mw
        top_m = box[1] * mh
        # Tall crown region catches red velvet cap even above a thick white fur brim, plus red antlers
        cy0 = max(0, int(top_m - 0.85 * fh_m))
        cy1 = max(cy0 + 1, int(top_m + 0.06 * fh_m))
        cx0 = max(0, int(cx_m - 0.50 * fw_m))
        cx1 = min(mw, int(cx_m + 0.50 * fw_m))
        if cy1 <= cy0 or cx1 <= cx0:
            return False
        crown = rgb[cy0:cy1, cx0:cx1]
        if crown.size == 0:
            return False
        r_ch, g_ch, b_ch = crown[..., 0], crown[..., 1], crown[..., 2]
        red_diff = r_ch - _np.maximum(g_ch, b_ch)
        vivid_red_frac = float(_np.mean((r_ch > 0.46) & (red_diff > 0.21)))
        if vivid_red_frac >= 0.09:
            return True
        # Also catch white-fur / white Santa hats clipped right at the top edge of the frame (bounded over the head,
        # not a uniform white wall/ceiling behind a bare head!)
        if box[1] <= 0.14:
            bright_white_frac = float(_np.mean((r_ch > 0.72) & (g_ch > 0.72) & (b_ch > 0.72)))
            if bright_white_frac >= 0.42:
                # Check flanking background strips on left/right of the crown: a white cap is brighter than the room
                # beside it (or has red festive stitching on the white fabric).
                has_red_stitch = float(_np.mean((r_ch > 0.45) & (red_diff > 0.10))) >= 0.02
                flank_l = rgb[cy0:cy1, max(0, cx0 - max(4, int(0.35 * fw_m))) : cx0]
                flank_r = rgb[cy0:cy1, cx1 : min(mw, cx1 + max(4, int(0.35 * fw_m)))]
                flank_lumas = [float(_np.mean(fl)) for fl in (flank_l, flank_r) if fl.size > 0]
                crown_luma = float(_np.mean(crown))
                bounded_cap = bool(flank_lumas) and (crown_luma - min(flank_lumas)) >= 0.08
                if has_red_stitch or bounded_cap:
                    return True
        return False

    # 1. Check 5 evenly-spaced samples across the person's full track in this source (consensus >= 2 skips everywhere)
    if full_group and len(full_group) >= 5:
        hits = 0
        n_fg = len(full_group)
        for q in (0.12, 0.30, 0.50, 0.70, 0.88):
            smp = full_group[min(n_fg - 1, int(q * n_fg))]
            if _crown_is_festive(smp.time, smp.box):
                hits += 1
                if hits >= 2:
                    return True
        return False

    # 2. Fallback for short / unnamed tracks: check 3 timestamps across this tile on the uncropped source frame
    dur_src = max(0.05, tile.src_end - tile.src_start)
    for frac in (0.2, 0.5, 0.8):
        t_s = tile.src_start + dur_src * frac
        box = _interp_face_track(group, t_s, max_gap=0.8)
        if box is None:
            continue
        if _crown_is_festive(t_s, box):
            return True
    return False


def _write_tile_santa_hats_overlay(
    exe: str,
    tile: VisionTileOut,
    src: Source,
    face_samples: Sequence[_FaceSample],
    *,
    tw: int,
    th: int,
    seg_frames: int,
    fps: float,
    hat_wardrobe: Sequence[tuple[NDArray[np.float32], NDArray[np.float32]]],
    directory: str,
    tag: str,
    real_hat_cache: dict[tuple[int, int], bool] | None = None,
) -> str | None:
    """Stream a full-native-resolution `(tw, th)` antialiased RGBA festive headwear overlay for one tile (applied BEFORE
    masking, PiP overlays, and split dividers), with Gaussian temporal smoothing & sub-pixel bilinear placement."""
    if seg_frames < 2 or not face_samples or not hat_wardrobe:
        return None
    by_tid: dict[int, list[_FaceSample]] = {}
    full_by_pid: dict[int, list[_FaceSample]] = {}
    for f in face_samples:
        if f.score >= 0.45:
            if f.person_id is not None:
                full_by_pid.setdefault(f.person_id, []).append(f)
            if tile.src_start - 1.2 <= f.time <= tile.src_end + 1.2:
                by_tid.setdefault(f.track_id, []).append(f)
    if not by_tid:
        return None

    spd = tile.speed if tile.speed > 0.0 else 1.0
    eligible: list[tuple[int, list[tuple[float, float, float, float] | None]]] = []
    for tid, group in by_tid.items():
        group.sort(key=lambda x: x.time)
        pid = next((f.person_id for f in group if f.person_id is not None), None)
        # Skip tiny / low-confidence unnamed tracks (e.g. background objects or turkey wattles!)
        if pid is None:
            med_fw = sorted(f.box[2] - f.box[0] for f in group)[len(group) // 2]
            max_sc = max(f.score for f in group)
            if med_fw < 0.055 or max_sc < 0.80:
                continue
        cache_key = (src.id, pid if pid is not None else -(tid + 1))
        if real_hat_cache is not None and cache_key in real_hat_cache:
            has_real = real_hat_cache[cache_key]
        else:
            fg = full_by_pid.get(pid) if pid is not None else None
            has_real = _has_real_festive_headwear(exe, src, tile, group, fps, full_group=fg)
            if real_hat_cache is not None and pid is not None:
                real_hat_cache[cache_key] = has_real
        if has_real:
            continue
        raw_boxes = [
            _interp_face_track(group, tile.src_start + (fi / fps) * spd, max_gap=0.55) for fi in range(seg_frames)
        ]
        if not any(b is not None for b in raw_boxes):
            continue
        style_key = pid if pid is not None else tid
        eligible.append((style_key, _gaussian_smooth_track(raw_boxes, fps, size_sigma_s=0.25)))
    if not eligible:
        return None

    spr_max = float(hat_wardrobe[0][0].shape[0] - 1)
    n_styles = len(hat_wardrobe)
    c0 = tile.crop
    c1 = tile.crop_end or tile.crop
    out_path = os.path.join(directory, f"hats-{tag}.mkv")
    proc = _open_lossless_rgba_writer(exe, out_path, tw, th, fps, pix_fmt="rgba")
    if proc.stdin is None:
        raise media.MediaError("ffmpeg stdin unavailable for tile Santa hats")

    try:
        for fi in range(seg_frames):
            u = fi / max(1, seg_frames - 1)
            eu = _eval_ease(u, tile.motion_ease)
            cx_c = c0.x + (c1.x - c0.x) * eu
            cy_c = c0.y + (c1.y - c0.y) * eu
            cw_c = max(1e-4, c0.w + (c1.w - c0.w) * eu)
            ch_c = max(1e-4, c0.h + (c1.h - c0.h) * eu)
            canvas = _np.zeros((th, tw, 4), dtype=np.float32)

            for tid, sm_tracks in eligible:
                pt = sm_tracks[fi]
                if pt is None:
                    continue
                fcx, ftop, ffw, ffh = pt
                fw_px = (ffw / cw_c) * tw
                fh_px = (ffh / ch_c) * th
                if fw_px < 26.0:
                    continue
                cx_px = ((fcx - cx_c) / cw_c) * tw
                top_px = ((ftop - cy_c) / ch_c) * th
                hat_sz_f = max(32.0, (fw_px * 1.28) / 0.62)
                # Deterministic per-person style & independent droop direction (coprime step -> cycles Santa/Elf/Antlers!)
                st_idx = (tile.source_id * 7 + tid) % n_styles
                flip_i = ((tile.source_id * 3 + tid) // n_styles) % 2
                spr = hat_wardrobe[st_idx][flip_i]
                # True sub-pixel floating-point anchor (no integer-pixel snapping -> zero judder!)
                x0_f = cx_px - 0.50 * hat_sz_f
                y0_f = top_px + 0.04 * fh_px - 0.80 * hat_sz_f
                yy0 = max(0, math.floor(y0_f))
                yy1 = min(th, math.ceil(y0_f + hat_sz_f))
                xx0 = max(0, math.floor(x0_f))
                xx1 = min(tw, math.ceil(x0_f + hat_sz_f))
                if yy1 <= yy0 or xx1 <= xx0:
                    continue
                sy = ((_np.arange(yy0, yy1, dtype=np.float32) + 0.5 - y0_f) / hat_sz_f * spr_max)[:, None]
                sx = ((_np.arange(xx0, xx1, dtype=np.float32) + 0.5 - x0_f) / hat_sz_f * spr_max)[None, :]
                samp = _bilinear_sample_rgba(
                    spr,
                    _np.broadcast_to(sx, (yy1 - yy0, xx1 - xx0)),
                    _np.broadcast_to(sy, (yy1 - yy0, xx1 - xx0)),
                )
                ha = samp[..., 3]
                inv = 1.0 - ha
                sub = canvas[yy0:yy1, xx0:xx1]
                out_a = ha + sub[..., 3] * inv
                safe_a = _np.maximum(out_a, 1e-5)
                for ch_i in range(3):
                    sub[..., ch_i] = _np.where(
                        out_a > 1e-5,
                        (samp[..., ch_i] * ha + sub[..., ch_i] * sub[..., 3] * inv) / safe_a,
                        0.0,
                    )
                sub[..., 3] = _np.clip(out_a, 0.0, 1.0)
            proc.stdin.write(_np.clip(canvas * 255.0, 0.0, 255.0).astype(np.uint8).tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait()
        if rc != 0:
            raise media.MediaError(f"ffmpeg tile Santa hats encoder failed (rc={rc})")
    return out_path


def _write_snowfall_overlay(
    exe: str,
    seg_start: float,
    *,
    w: int,
    h: int,
    seg_frames: int,
    fps: float,
    directory: str,
    tag: str,
) -> str | None:
    """Stream a continuous world-time 3-layer parallax soft-bokeh snowfall RGBA overlay."""
    if seg_frames < 2:
        return None
    ow = max(2, (w // 2) - ((w // 2) % 2))
    oh = max(2, (h // 2) - ((h // 2) % 2))
    rad_scale = max(1.0, oh / 540.0)
    rng_s = random.Random(20251225)  # noqa: S311
    flakes: list[tuple[float, float, float, float, float, float, float, float]] = []
    for _layer, count, vy_lo, vy_hi, rad_lo, rad_hi, al_lo, al_hi in (
        (0, 38, 0.045, 0.075, 1.4, 2.4, 0.24, 0.40),
        (1, 26, 0.085, 0.135, 2.5, 3.8, 0.42, 0.62),
        (2, 14, 0.145, 0.210, 4.0, 5.8, 0.58, 0.78),
    ):
        for _ in range(count):
            flakes.append(
                (
                    rng_s.random(),
                    rng_s.random(),
                    rng_s.uniform(vy_lo, vy_hi),
                    rng_s.uniform(-0.015, 0.025),
                    rng_s.uniform(0.008, 0.026),
                    rng_s.uniform(0.6, 1.6),
                    rng_s.uniform(rad_lo, rad_hi) * rad_scale,
                    rng_s.uniform(al_lo, al_hi),
                )
            )
    max_sr = max(7, min(16, math.ceil(6.0 * rad_scale)))
    stamps: dict[int, NDArray[np.float32]] = {}
    for sr in range(2, max_sr + 1):
        gy, gx = _np.mgrid[-sr : sr + 1, -sr : sr + 1].astype(np.float32)
        stamps[sr] = _np.exp(-0.5 * (gx * gx + gy * gy) / max(0.5, (sr * 0.48) ** 2)).astype(np.float32)

    out_path = os.path.join(directory, f"snow-{tag}.mkv")
    proc = _open_lossless_rgba_writer(exe, out_path, ow, oh, fps, pix_fmt="rgba")
    if proc.stdin is None:
        raise media.MediaError("ffmpeg stdin unavailable for snowfall")
    try:
        for fi in range(seg_frames):
            t_world = seg_start + fi / fps
            snow_env = min(1.0, max(0.25, (t_world - 8.0) / 10.0))
            snow_a = _np.zeros((oh, ow), dtype=np.float32)
            for x0_n, y0_n, vy_n, vx_n, amp, freq, rad_f, op in flakes:
                sr = max(2, min(max_sr, round(rad_f)))
                fx = round(((x0_n + vx_n * t_world + amp * math.sin(freq * t_world + x0_n * 17.0)) % 1.0) * ow)
                fy = round(((y0_n + vy_n * t_world) % 1.0) * oh)
                y0, y1 = max(0, fy - sr), min(oh, fy + sr + 1)
                x0, x1 = max(0, fx - sr), min(ow, fx + sr + 1)
                if y1 <= y0 or x1 <= x0:
                    continue
                st_sub = stamps[sr][y0 - (fy - sr) : y1 - (fy - sr), x0 - (fx - sr) : x1 - (fx - sr)]
                snow_a[y0:y1, x0:x1] = _np.maximum(snow_a[y0:y1, x0:x1], st_sub * (op * snow_env))
            out_u8 = _np.zeros((oh, ow, 4), dtype=np.uint8)
            out_u8[..., 0] = 248
            out_u8[..., 1] = 250
            out_u8[..., 2] = 255
            out_u8[..., 3] = _np.clip(snow_a * 255.0, 0.0, 255.0).astype(np.uint8)
            proc.stdin.write(out_u8.tobytes())
    finally:
        proc.stdin.close()
        rc = proc.wait()
        if rc != 0:
            raise media.MediaError(f"ffmpeg snowfall encoder failed (rc={rc})")
    return out_path


def _split_slide_exprs(
    tile: VisionTileOut,
    tx: int,
    ty: int,
    tw: int,
    th: int,
    *,
    slide_d: float = 0.36,
) -> tuple[str, str]:
    """Return FFmpeg overlay `(x_expr, y_expr)` sliding a split/diagonal/grid panel independently from its
    outer screen edge or corner with a smooth ease-out cubic curve (`0 -> slide_d`)."""
    ease = f"pow(1-min(1,t/{slide_d:.3f}),3)"
    rx, ry, rw, rh = tile.rect.x, tile.rect.y, tile.rect.w, tile.rect.h
    if tile.mask in ("diag_tl", "diag_bl", "bezier_l", "wave_l"):
        return f"'{tx}-{tw}*{ease}'", f"{ty}"
    if tile.mask in ("diag_br", "diag_tr", "bezier_r", "wave_r"):
        return f"'{tx}+{tw}*{ease}'", f"{ty}"
    if rw >= 0.92 and rh < 0.85:
        # Horizontal split: top slides down from top, bottom slides up from bottom
        sign_y = "-" if (ry + rh * 0.5) < 0.5 else "+"
        return f"{tx}", f"'{ty}{sign_y}{th}*{ease}'"
    if rh >= 0.92 and rw < 0.85:
        # Vertical split: left slides from left, right slides from right
        sign_x = "-" if (rx + rw * 0.5) < 0.5 else "+"
        return f"'{tx}{sign_x}{tw}*{ease}'", f"{ty}"
    # 3-way / 4-way corner tile: slide diagonally from its nearest corner
    sign_x = "-" if (rx + rw * 0.5) < 0.5 else "+"
    sign_y = "-" if (ry + rh * 0.5) < 0.5 else "+"
    return f"'{tx}{sign_x}{tw}*{ease}'", f"'{ty}{sign_y}{th}*{ease}'"


FaceSample = _FaceSample
face_samples_for_source = _face_samples_for_source


def _lut3d_escape(path: str) -> str:
    return path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def render_vision_mix(
    segments: Sequence[VisionSegmentOut],
    sources_by_id: dict[int, Source],
    dest: str,
    *,
    width: int,
    height: int,
    fps: float = 25.0,
    crf: int = 18,
    preset: str = "medium",
    origin_s: float = 0.0,
    total_s: float | None = None,
    source_looks: dict[int, Look] | None = None,
    festive_flair: str = "none",
    face_samples_by_source: dict[int, Sequence[_FaceSample]] | None = None,
) -> None:
    """Composite `segments` (cropped, scaled, LUT-graded, masked, and stacked onto `width x height`) into a silent video
    file at `dest`.

    Inserts black gap segments for any leading offset (`seg.start - origin_s`), internal uncovered gaps, and trailing
    remainder (`origin_s + total_s - last_end`) so every frame lands at its exact timeline timestamp in sync with audio.
    """
    if not segments:
        raise ValueError("visionmixer has no segments to render")
    exe = media.tool("ffmpeg")
    w = max(2, width - (width % 2))
    h = max(2, height - (height % 2))
    looks_map = source_looks or {}
    hat_spr_sz = 512 if h >= 1800 else 256
    hat_wardrobe: list[tuple[NDArray[np.float32], NDArray[np.float32]]] = (
        [
            (
                _make_santa_hat_sprite(hat_spr_sz, flip=False, style=st),
                _make_santa_hat_sprite(hat_spr_sz, flip=True, style=st),
            )
            for st in _FESTIVE_HAT_STYLES
        ]
        if festive_flair == "festive"
        else []
    )
    real_hat_cache: dict[tuple[int, int], bool] = {}

    def _encode_black(out_path: str, frames: int) -> None:
        dur_s = frames / fps + 0.5
        subprocess.run(  # noqa: S603 - fixed ffmpeg argv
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
                f"{dur_s:.6f}",
                "-i",
                f"color=c=black:s={w}x{h}:r={fps:.4f}",
                "-an",
                "-c:v",
                "libx264",
                "-crf",
                str(crf),
                "-preset",
                preset,
                "-pix_fmt",
                "yuv420p",
                "-frames:v",
                str(frames),
                out_path,
            ],
            check=True,
        )

    with tempfile.TemporaryDirectory(prefix="reels-vm-") as tmp_dir:
        # Each record: (path, base_timeline_frames, tx_in_style, tx_in_frames)
        seg_records: list[tuple[str, int, str, int]] = []
        emitted_frames = 0
        part_idx = 0
        prev_tx_out_frames = 0
        for seg_idx, seg in enumerate(segments):
            gap_target = round((seg.start - origin_s) * fps)
            gap_frames = gap_target - emitted_frames
            if gap_frames > 0:
                gap_out = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
                _encode_black(gap_out, gap_frames)
                seg_records.append((gap_out, gap_frames, "", 0))
                part_idx += 1
                emitted_frames += gap_frames
                prev_tx_out_frames = 0
            seg_target = round((seg.end - origin_s) * fps)
            base_frames = max(1, seg_target - emitted_frames)
            tx_in_style = seg.transition_in if prev_tx_out_frames > 0 else ""
            tx_in_frames = prev_tx_out_frames if tx_in_style else 0

            # Peek ahead: if the next contiguous segment requests an xfade transition, render extra tail handle
            # frames on this segment so xfade overlaps the handle with the next segment at 0.000 ms timeline drift!
            tx_out_frames = 0
            if seg_idx + 1 < len(segments):
                nxt_seg = segments[seg_idx + 1]
                if (
                    abs(nxt_seg.start - seg.end) <= 0.05
                    and nxt_seg.transition_in
                    and nxt_seg.transition_dur > 0.0
                    and base_frames >= 12
                ):
                    nxt_frames = max(1, round((nxt_seg.end - origin_s) * fps) - seg_target)
                    if nxt_frames >= 12:
                        tx_out_frames = max(
                            2, min(round(nxt_seg.transition_dur * fps), base_frames // 3, nxt_frames // 3)
                        )

            seg_frames = base_frames + tx_out_frames + (2 if tx_out_frames > 0 else 0)
            seg_dur = seg_frames / fps
            seg_out = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
            part_idx += 1
            use_split_slide = (
                seg_idx > 0
                and seg.layout in ("split", "diagonal", "weighted")
                and len(seg.tiles) >= 2
                and base_frames >= 16
                and bool(seg_records)
                and not tx_in_style
            )
            cmd: list[str] = [exe, "-nostdin", "-hide_banner", "-v", "error", "-y"]
            if use_split_slide:
                cmd += ["-sseof", f"-{max(0.15, 2.0 / fps):.3f}", "-i", seg_records[-1][0]]
            else:
                cmd += ["-f", "lavfi", "-t", f"{seg_dur + 0.5:.6f}", "-i", f"color=c=black:s={w}x{h}:r={fps:.4f}"]
            in_idx = 1

            fc: list[str] = []
            has_overlays = len(seg.tiles) > 1 or any(t.mask != "rect" for t in seg.tiles)
            if use_split_slide:
                fc.append(
                    f"[0:v]setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration={seg_dur + 0.5:.4f},fps={fps:.4f},format=rgba[bg0]"
                )
                prev = "[bg0]"
            elif has_overlays:
                # Composite all masks, curved dividers, coloured lines, and drop shadows in full 4:4:4 RGB
                # before converting once to yuv420p at [vout], avoiding 4:2:0 chroma stair-stepping on thin lines.
                fc.append("[0:v]format=rgba[bg0]")
                prev = "[bg0]"
            else:
                prev = "[0:v]"
            ov_fmt = ":format=rgb" if (has_overlays or use_split_slide) else ""

            # Precompute animated split seams + optional sliding clip mask for rectangular multi-tile splits
            is_rect_split = len(seg.tiles) > 1 and all(t.mask == "rect" for t in seg.tiles)
            anim_split_seams: str | None = None
            anim_slide_clip: str | None = None
            if is_rect_split and seg_frames >= 2:
                has_slide = any(_rects_differ(t.rect, t.rect_end) for t in seg.tiles)
                has_seam_anim = has_slide or any(
                    (t.border_color_end and t.border_color_end != t.border_color)
                    or abs(t.border_width_scale - t.border_width_scale_end) > 0.01
                    for t in seg.tiles
                )
                if has_seam_anim:
                    t0_s = seg.tiles[0]
                    seam_c0 = next((t.border_color for t in seg.tiles if t.border_color), "#F2ECE1")
                    seam_c1 = next((t.border_color_end for t in seg.tiles if t.border_color_end), "")
                    anim_split_seams, anim_slide_clip = _write_animated_split_seams_video(
                        exe,
                        [t.rect for t in seg.tiles],
                        [t.rect_end or t.rect for t in seg.tiles],
                        w,
                        h,
                        seg_frames,
                        fps,
                        seam_c0,
                        seam_c1,
                        t0_s.border_width_scale,
                        t0_s.border_width_scale_end,
                        t0_s.motion_ease,
                        tmp_dir,
                        f"p{part_idx}",
                    )

            for ti, tile in enumerate(seg.tiles, start=1):
                src = sources_by_id.get(tile.source_id)
                if src is None:
                    continue
                clip_off = float(src.clip_start or 0.0)
                spd = tile.speed if tile.speed > 0.0 else 1.0
                src_read_dur = seg_dur * spd + 0.5
                vid_in = in_idx
                cmd += ["-ss", f"{clip_off + tile.src_start:.6f}", "-t", f"{src_read_dur:.6f}", "-i", src.path]
                in_idx += 1

                # Compute tile canvas placement (for animated sliding/growing tiles, render into the union bbox)
                if anim_slide_clip is not None and is_rect_split:
                    # Sliding 2-way split: render each half into its own union rect (never full canvas, which would
                    # pillarbox a half-width crop with black bars!), and clip tile 2 at the sliding seam in local coords.
                    r_u0 = tile.rect
                    r_u1 = tile.rect_end or tile.rect
                    ux0 = min(r_u0.x, r_u1.x)
                    uy0 = min(r_u0.y, r_u1.y)
                    ux1 = max(r_u0.x + r_u0.w, r_u1.x + r_u1.w)
                    uy1 = max(r_u0.y + r_u0.h, r_u1.y + r_u1.h)
                    tw = max(2, round((ux1 - ux0) * w) & ~1)
                    th = max(2, round((uy1 - uy0) * h) & ~1)
                    tx = max(0, min(w - tw, round(ux0 * w)))
                    ty = max(0, min(h - th, round(uy0 * h)))
                    box0_local = None
                    box1_local = None
                elif tile.mask != "rect" and _rects_differ(tile.rect, tile.rect_end):
                    r_u0 = tile.rect
                    r_u1 = tile.rect_end or tile.rect
                    ux0 = max(0.0, min(r_u0.x, r_u1.x) - 0.01)
                    uy0 = max(0.0, min(r_u0.y, r_u1.y) - 0.01)
                    ux1 = min(1.0, max(r_u0.x + r_u0.w, r_u1.x + r_u1.w) + 0.01)
                    uy1 = min(1.0, max(r_u0.y + r_u0.h, r_u1.y + r_u1.h) + 0.01)
                    tw = max(2, round((ux1 - ux0) * w) & ~1)
                    th = max(2, round((uy1 - uy0) * h) & ~1)
                    tx = max(0, min(w - tw, round(ux0 * w)))
                    ty = max(0, min(h - th, round(uy0 * h)))
                    box0_local = (r_u0.x * w - tx, r_u0.y * h - ty, r_u0.w * w, r_u0.h * h)
                    box1_local = (r_u1.x * w - tx, r_u1.y * h - ty, r_u1.w * w, r_u1.h * h)
                else:
                    tw = max(2, round(tile.rect.w * w) & ~1)
                    th = max(2, round(tile.rect.h * h) & ~1)
                    tx = max(0, min(w - tw, round(tile.rect.x * w)))
                    ty = max(0, min(h - th, round(tile.rect.y * h)))
                    box0_local = None
                    box1_local = None

                pts_f = f"setpts=(PTS-STARTPTS)/{spd:.6f}," if abs(spd - 1.0) >= 1e-5 else "setpts=PTS-STARTPTS,"
                has_pan_zoom = seg_frames >= 4 and tile.crop_end is not None and _rects_differ(tile.crop, tile.crop_end)
                if has_pan_zoom and tile.crop_end is not None:
                    sw_src, sh_src = _source_dims(src)
                    cam_filters = _camera_pan_zoom_filters(
                        tile.crop,
                        tile.crop_end,
                        src_w=sw_src,
                        src_h=sh_src,
                        out_w=tw,
                        out_h=th,
                        dur_s=seg_dur,
                        fps=fps,
                        ease=tile.motion_ease,
                    )
                    base_chain = f"[{vid_in}:v]{pts_f}fps={fps:.4f}," + ",".join(cam_filters) + ",setsar=1"
                else:
                    c = tile.crop
                    crop_f = f"crop=iw*{c.w:.4f}:ih*{c.h:.4f}:iw*{c.x:.4f}:ih*{c.y:.4f}"
                    base_chain = (
                        f"[{vid_in}:v]{pts_f}{crop_f},"
                        f"scale={tw}:{th}:force_original_aspect_ratio=increase:flags=lanczos,"
                        f"crop={tw}:{th},"
                        f"fps={fps:.4f},setsar=1"
                    )
                look = looks_map.get(tile.source_id)
                tile_lbl = f"[t{ti}]"
                if look is not None and look.strength > 0.0 and os.path.isfile(look.path):
                    esc = _lut3d_escape(look.path)
                    if look.strength >= 0.999:
                        fc.append(f"{base_chain},format=rgb24,lut3d=file='{esc}'{tile_lbl}")
                    else:
                        s_val = max(0.0, min(1.0, float(look.strength)))
                        fc.append(f"{base_chain},format=rgb24,split=2[to{ti}][tl{ti}]")
                        fc.append(f"[tl{ti}]lut3d=file='{esc}'[tg{ti}]")
                        fc.append(f"[to{ti}][tg{ti}]blend=all_expr='A*{1.0 - s_val:.4f}+B*{s_val:.4f}'{tile_lbl}")
                else:
                    fc.append(f"{base_chain}{tile_lbl}")

                # Render face-tracked Santa hats directly onto each tile at native resolution BEFORE masking,
                # split slide-ins, PiP overlays, and split dividers (so hats stay inside their tile & behind seams!)
                if (
                    festive_flair == "festive"
                    and hat_wardrobe
                    and face_samples_by_source is not None
                    and tile.mask not in ("circle", "rounded", "diamond", "hex")
                ):
                    tile_fs = face_samples_by_source.get(tile.source_id, ())
                    hat_vid = _write_tile_santa_hats_overlay(
                        exe,
                        tile,
                        src,
                        tile_fs,
                        tw=tw,
                        th=th,
                        seg_frames=seg_frames,
                        fps=fps,
                        hat_wardrobe=hat_wardrobe,
                        directory=tmp_dir,
                        tag=f"p{part_idx}-t{ti}",
                        real_hat_cache=real_hat_cache,
                    )
                    if hat_vid is not None:
                        hat_in = in_idx
                        cmd += ["-i", hat_vid]
                        in_idx += 1
                        hat_lbl = f"[th{ti}]"
                        fc.append(
                            f"{tile_lbl}format=rgba[tb{ti}];"
                            f"[{hat_in}:v]setpts=PTS-STARTPTS,format=rgba[ho{ti}];"
                            f"[tb{ti}][ho{ti}]overlay=0:0:format=rgb:eof_action=repeat:shortest=1{hat_lbl}"
                        )
                        tile_lbl = hat_lbl

                if tile.mask != "rect":
                    is_anim_mask = seg_frames >= 2 and (
                        bool(tile.mask_end and tile.mask_end != tile.mask)
                        or box0_local is not None
                        or bool(tile.border_color_end and tile.border_color_end != tile.border_color)
                        or abs(tile.border_width_scale - tile.border_width_scale_end) > 0.01
                    )
                    if is_anim_mask:
                        mask_media, border_media = _write_animated_mask_and_border_videos(
                            exe,
                            tile.mask,
                            tile.mask_end or tile.mask,
                            tw,
                            th,
                            seg_frames,
                            fps,
                            tmp_dir,
                            f"p{part_idx}-t{ti}",
                            color0=tile.border_color or "#F2ECE1",
                            color1=tile.border_color_end,
                            bw0=tile.border_width_scale,
                            bw1=tile.border_width_scale_end,
                            ease=tile.motion_ease,
                            box0=box0_local,
                            box1=box1_local,
                        )
                        mask_in = in_idx
                        cmd += ["-i", mask_media]
                        in_idx += 1
                    else:
                        mask_media, border_media = _write_mask_and_border_pngs(
                            tile.mask, tw, th, tmp_dir, color_hex=tile.border_color or "#F2ECE1"
                        )
                        mask_in = in_idx
                        cmd += ["-loop", "1", "-i", mask_media]
                        in_idx += 1
                    fc.append(f"{tile_lbl}format=rgba[tr{ti}]")
                    fc.append(f"[{mask_in}:v]setpts=PTS-STARTPTS,format=gray[ma{ti}]")
                    fc.append(f"[tr{ti}][ma{ti}]alphamerge[tm{ti}]")

                    # Optional 3D / geometric PiP entry & exit transitions (`pop`, `flip3d`, `swing3d`, `unfold`, `explode`)
                    has_pip_tx = (
                        seg_frames >= 16
                        and box0_local is None
                        and bool(tile.pip_in or tile.pip_out)
                        and tile.mask in ("circle", "rounded", "diamond", "hex")
                    )
                    n_tx_in = min(11, seg_frames // 4) if (has_pip_tx and tile.pip_in) else 0
                    n_tx_out = min(11, seg_frames // 4) if (has_pip_tx and tile.pip_out) else 0
                    t_in_edge = (n_tx_in - 0.5) / fps if n_tx_in > 0 else -1.0
                    t_out_edge = (seg_frames - n_tx_out - 0.5) / fps if n_tx_out > 0 else seg_dur + 1.0
                    steady_en = (
                        f":enable='between(t,{max(0.0, t_in_edge):.4f},{t_out_edge:.4f})'"
                        if (n_tx_in > 0 or n_tx_out > 0)
                        else ""
                    )

                    ov_x, ov_y = (
                        _split_slide_exprs(tile, tx, ty, tw, th)
                        if (use_split_slide and tile.mask not in ("circle", "rounded", "diamond", "hex"))
                        else (f"{tx}", f"{ty}")
                    )
                    nxt = f"[v{ti}]"
                    fc.append(
                        f"{prev}[tm{ti}]overlay={ov_x}:{ov_y}{ov_fmt}:eof_action=repeat:shortest=1{steady_en}{nxt}"
                    )
                    prev = nxt
                    if border_media is not None:
                        bdr_in = in_idx
                        cmd += ([] if is_anim_mask else ["-loop", "1"]) + ["-i", border_media]
                        in_idx += 1
                        bnxt = f"[vb{ti}]"
                        fc.append(
                            f"[{bdr_in}:v]setpts=PTS-STARTPTS,format=rgba[bd{ti}];"
                            f"{prev}[bd{ti}]overlay={ov_x}:{ov_y}{ov_fmt}:eof_action=repeat:shortest=1{steady_en}{bnxt}"
                        )
                        prev = bnxt

                    if n_tx_in > 0 or n_tx_out > 0:
                        tx_pad = max(48, int(min(tw, th) * 0.28))
                        hinge_r = (tile.rect.x + tile.rect.w * 0.5) >= 0.5
                        if n_tx_in > 0:
                            in_rgb = _decode_pip_clip_rgb(
                                exe,
                                src.path,
                                src_start=tile.src_start,
                                dur_s=n_tx_in / fps * spd,
                                crop=tile.crop,
                                tw=tw,
                                th=th,
                                fps=fps,
                                speed=spd,
                                n_frames=n_tx_in,
                                look=look,
                            )
                            in_vid = _write_pip_transition_video(
                                exe,
                                tile.pip_in,
                                "in",
                                in_rgb,
                                mask_name=tile.mask,
                                border_hex=tile.border_color or "#F2ECE1",
                                tw=tw,
                                th=th,
                                pad=tx_pad,
                                fps=fps,
                                hinge_right=hinge_r,
                                directory=tmp_dir,
                                tag=f"p{part_idx}-t{ti}-in",
                            )
                            txi_in = in_idx
                            cmd += ["-i", in_vid]
                            in_idx += 1
                            in_nxt = f"[vti{ti}]"
                            fc.append(
                                f"[{txi_in}:v]setpts=PTS-STARTPTS,format=rgba[ptxi{ti}];"
                                f"{prev}[ptxi{ti}]overlay={tx - tx_pad}:{ty - tx_pad}{ov_fmt}"
                                f":eof_action=pass:enable='lt(t,{t_in_edge:.4f})'{in_nxt}"
                            )
                            prev = in_nxt
                        if n_tx_out > 0:
                            out_t0_seg = (seg_frames - n_tx_out) / fps
                            out_rgb = _decode_pip_clip_rgb(
                                exe,
                                src.path,
                                src_start=tile.src_start + out_t0_seg * spd,
                                dur_s=n_tx_out / fps * spd,
                                crop=tile.crop_end or tile.crop,
                                tw=tw,
                                th=th,
                                fps=fps,
                                speed=spd,
                                n_frames=n_tx_out,
                                look=look,
                            )
                            out_vid = _write_pip_transition_video(
                                exe,
                                tile.pip_out,
                                "out",
                                out_rgb,
                                mask_name=tile.mask_end or tile.mask,
                                border_hex=tile.border_color_end or tile.border_color or "#F2ECE1",
                                tw=tw,
                                th=th,
                                pad=tx_pad,
                                fps=fps,
                                hinge_right=hinge_r,
                                directory=tmp_dir,
                                tag=f"p{part_idx}-t{ti}-out",
                            )
                            txo_in = in_idx
                            cmd += ["-i", out_vid]
                            in_idx += 1
                            out_nxt = f"[vto{ti}]"
                            fc.append(
                                f"[{txo_in}:v]setpts=PTS-STARTPTS+{out_t0_seg:.4f}/TB,format=rgba[ptxo{ti}];"
                                f"{prev}[ptxo{ti}]overlay={tx - tx_pad}:{ty - tx_pad}{ov_fmt}"
                                f":eof_action=pass:enable='gte(t,{t_out_edge:.4f})'{out_nxt}"
                            )
                            prev = out_nxt
                elif anim_slide_clip is not None and ti == 2:
                    clip_in = in_idx
                    cmd += ["-i", anim_slide_clip]
                    in_idx += 1
                    fc.append(f"{tile_lbl}format=rgba[tr{ti}]")
                    fc.append(f"[{clip_in}:v]setpts=PTS-STARTPTS,crop={tw}:{th}:{tx}:{ty},format=gray[ma{ti}]")
                    fc.append(f"[tr{ti}][ma{ti}]alphamerge[tm{ti}]")
                    nxt = f"[v{ti}]"
                    fc.append(f"{prev}[tm{ti}]overlay={tx}:{ty}{ov_fmt}:eof_action=repeat:shortest=1{nxt}")
                    prev = nxt
                else:
                    tile_fmt = "rgba" if (has_overlays or use_split_slide) else "yuv420p"
                    fc.append(f"{tile_lbl}format={tile_fmt}[ty{ti}]")
                    ov_x, ov_y = _split_slide_exprs(tile, tx, ty, tw, th) if use_split_slide else (f"{tx}", f"{ty}")
                    nxt = f"[v{ti}]"
                    fc.append(f"{prev}[ty{ti}]overlay={ov_x}:{ov_y}{ov_fmt}:eof_action=repeat{nxt}")
                    prev = nxt

            # Consistent drawn dividers + soft drop shadow on rectangular split layouts (`split`, `weighted`, `bento`)
            if is_rect_split:
                seam_en = ":enable='gte(t,0.34)'" if use_split_slide else ""
                if anim_split_seams is not None:
                    seam_in = in_idx
                    cmd += ["-i", anim_split_seams]
                    in_idx += 1
                    snxt = "[vseams]"
                    fc.append(
                        f"[{seam_in}:v]setpts=PTS-STARTPTS,format=rgba[sm0];"
                        f"{prev}[sm0]overlay=0:0{ov_fmt}:eof_action=repeat:shortest=1{seam_en}{snxt}"
                    )
                    prev = snxt
                else:
                    seam_col = next((t.border_color for t in seg.tiles if t.border_color), "#F2ECE1")
                    seams_png = _write_split_seams_png([t.rect for t in seg.tiles], w, h, seam_col, tmp_dir)
                    if seams_png is not None:
                        seam_in = in_idx
                        cmd += ["-loop", "1", "-i", seams_png]
                        in_idx += 1
                        snxt = "[vseams]"
                        fc.append(f"{prev}[{seam_in}:v]overlay=0:0{ov_fmt}:eof_action=repeat:shortest=1{seam_en}{snxt}")
                        prev = snxt

            if festive_flair in ("snow", "festive"):
                snow_vid = _write_snowfall_overlay(
                    exe,
                    seg.start,
                    w=w,
                    h=h,
                    seg_frames=seg_frames,
                    fps=fps,
                    directory=tmp_dir,
                    tag=f"p{part_idx}",
                )
                if snow_vid is not None:
                    fl_in = in_idx
                    cmd += ["-i", snow_vid]
                    in_idx += 1
                    fnxt = "[vflair]"
                    fc.append(
                        f"[{fl_in}:v]setpts=PTS-STARTPTS,scale={w}:{h}:flags=bicubic,format=rgba[flov];"
                        f"{prev}[flov]overlay=0:0{ov_fmt}:eof_action=repeat:shortest=1{fnxt}"
                    )
                    prev = fnxt

            if fc:
                fc.append(f"{prev}tpad=stop_mode=clone:stop_duration=0.5,fps={fps:.4f},format=yuv420p[vout]")
                out_lbl = "[vout]"
            else:
                fc.append(f"[0:v]tpad=stop_mode=clone:stop_duration=0.5,fps={fps:.4f},format=yuv420p[vout]")
                out_lbl = "[vout]"

            cmd += [
                "-filter_complex",
                ";".join(fc),
                "-map",
                out_lbl,
                "-an",
                "-c:v",
                "libx264",
                "-crf",
                str(crf),
                "-preset",
                preset,
                "-pix_fmt",
                "yuv420p",
                "-frames:v",
                str(seg_frames),
                seg_out,
            ]
            subprocess.run(cmd, check=True)  # noqa: S603 - fixed ffmpeg argv
            seg_records.append((seg_out, base_frames, tx_in_style, tx_in_frames))
            emitted_frames += base_frames
            prev_tx_out_frames = tx_out_frames

        if total_s is not None:
            tail_target = round(total_s * fps)
            tail_frames = tail_target - emitted_frames
            if tail_frames > 0:
                tail_out = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
                _encode_black(tail_out, tail_frames)
                seg_records.append((tail_out, tail_frames, "", 0))
                emitted_frames += tail_frames

        # Collapse contiguous xfade runs (exact zero-drift handle overlap) while keeping non-transitioning segments
        # untouched for zero-reencode concat copy.
        seg_files: list[str] = []
        ri = 0
        while ri < len(seg_records):
            rj = ri
            while rj + 1 < len(seg_records) and seg_records[rj + 1][3] > 0 and seg_records[rj + 1][2]:
                rj += 1
            if rj == ri:
                seg_files.append(seg_records[ri][0])
            else:
                run = seg_records[ri : rj + 1]
                xf_out = os.path.join(tmp_dir, f"xf-{ri:04d}-{rj:04d}.mp4")
                xf_cmd: list[str] = [exe, "-nostdin", "-hide_banner", "-v", "error", "-y"]
                for path_k, _, _, _ in run:
                    xf_cmd += ["-i", path_k]
                xf_fc: list[str] = []
                for k in range(len(run)):
                    xf_fc.append(f"[{k}:v]settb=1/90000,fps={fps:.4f},setpts=PTS-STARTPTS[xfin{k}]")
                cur_lbl = "[xfin0]"
                cum_base_f = run[0][1]
                for k in range(1, len(run)):
                    _, b_k, style_k, txf_k = run[k]
                    nxt_lbl = f"[xf{k}]"
                    xf_fc.append(
                        f"{cur_lbl}[xfin{k}]xfade=transition={style_k}:duration={txf_k / fps:.6f}"
                        f":offset={cum_base_f / fps:.6f}{nxt_lbl}"
                    )
                    cur_lbl = nxt_lbl
                    cum_base_f += b_k
                xf_fc.append(f"{cur_lbl}tpad=stop_mode=clone:stop_duration=0.25,format=yuv420p[xfout]")
                xf_cmd += [
                    "-filter_complex",
                    ";".join(xf_fc),
                    "-map",
                    "[xfout]",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-crf",
                    str(crf),
                    "-preset",
                    preset,
                    "-pix_fmt",
                    "yuv420p",
                    "-frames:v",
                    str(cum_base_f),
                    xf_out,
                ]
                subprocess.run(xf_cmd, check=True)  # noqa: S603 - fixed ffmpeg argv
                seg_files.append(xf_out)
            ri = rj + 1

        if len(seg_files) == 1:
            os.replace(seg_files[0], dest)
            return

        concat_txt = os.path.join(tmp_dir, "concat.txt")
        with open(concat_txt, "w", encoding="utf-8") as f:
            for sf in seg_files:
                f.write(f"file '{sf}'\n")
        subprocess.run(  # noqa: S603 - fixed ffmpeg argv
            [
                exe,
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                concat_txt,
                "-c",
                "copy",
                dest,
            ],
            check=True,
        )
