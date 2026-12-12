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
import subprocess
import tempfile
from collections.abc import Sequence
from fractions import Fraction
from typing import Any, cast

import numpy as np
from numpy.typing import NDArray
from pydantic import Field
from sqlalchemy.orm import Session
from strata_python import media, mediatime
from strata_python.contracts import ApiModel

from app import people, ratings, settings, shots, speech, timeline_doc
from app.models import Source

NAME = "visionmixer"
log = logging.getLogger(__name__)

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
        "choices": ["auto", "single", "split", "weighted"],
        "help": "Full screen (single), equal grid (split), hero + side tiles (weighted), or automatic mix.",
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


class VisionSegmentOut(ApiModel):
    """One layout interval `[start, end)` on the timeline."""

    start: float
    end: float
    layout: str  # "single" | "split" | "weighted"
    tiles: list[VisionTileOut]


class VisionMixPlanOut(ApiModel):
    """Complete beat-synced vision-mix plan for a timeline."""

    filter_id: str
    bpm: float
    beats: list[float] = Field(default_factory=list[float])
    output_aspect: float
    segments: list[VisionSegmentOut] = Field(default_factory=list[VisionSegmentOut])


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
    if not beats or beats[0] > win_lo + 0.15:
        beats.insert(0, round(win_lo, 4))
    while beats[-1] + step_s < win_hi - 0.1:
        beats.append(round(beats[-1] + step_s, 4))
    if beats[-1] < win_hi - 0.05:
        beats.append(round(win_hi, 4))

    # Preload per-source ratings, cuts, face boxes, speech words, and motion grids
    rating_pts: dict[int, list[tuple[float, int]]] = {}
    rating_cuts: dict[int, list[tuple[float, float]]] = {}
    face_samples: dict[int, list[_FaceSample]] = {}
    speech_words: dict[int, list[tuple[float, float]]] = {}
    motion_grids: dict[int, list[tuple[float, float, tuple[float, float, float, float] | None]]] = {}
    src_aspects: dict[int, float] = {}

    for sid, src in sources_by_id.items():
        if not any(int(s["source_id"]) == sid for s in video_shots):
            continue
        dur = float(src.duration or 0.0)
        rating_pts[sid] = [(r.at, r.rating) for r in ratings.list_ratings(db, src)]
        rating_cuts[sid] = _cuts_from_shots(db, src, dur)
        face_samples[sid] = _face_samples_for_source(db, src)
        speech_words[sid] = _speech_words_for_source(db, src)
        src_aspects[sid] = _source_aspect(src)
        motion_grids[sid] = _motion_grid_for_source(
            src.path, start=float(src.clip_start or 0.0), duration=min(dur, 600.0), allow_decode=compute_motion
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

    def raw_score_and_focus(
        s: dict[str, Any], t0: float, t1: float
    ) -> tuple[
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

        # 1. Rating (1..5 -> 0..1; unrated -> 0.5)
        r_val = evaluate_rating_at(mid, rating_pts.get(sid, ()), rating_cuts.get(sid, ()))
        r_norm = 0.5 if r_val is None else (r_val - 1.0) / 4.0

        # 2. Faces (individual per-track boxes with unified person keys + identified person IDs + unit embeddings)
        f_tracks, f_score, person_ids, embeddings = _face_tracks_in(face_samples.get(sid, ()), st0, st1)
        tracked_faces = [(box, wt, person_keys.get((sid, tid), f"t:{sid}:{tid}")) for box, wt, tid in f_tracks]

        # 3. Motion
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

        score = float(params["rating_weight"]) * r_norm + 0.6 * f_score + float(params["motion_weight"]) * m_score
        return score, tracked_faces, m_box, person_ids, embeddings

    # Precompute per-shot raw scores and deduplicated per-person availability across every beat interval
    n_intervals = max(0, len(beats) - 1)
    shot_raw: dict[str, list[float]] = {s["id"]: [] for s in video_shots}
    person_avail_s: dict[str, float] = {}
    for i in range(n_intervals):
        b0, b1 = beats[i], beats[i + 1]
        dt = b1 - b0
        present_in_beat: set[str] = set()
        for s in video_shots:
            sa, sb, _, _ = shot_span(s)
            if sa <= b0 + 1e-4 and sb >= b1 - 1e-4:
                sc, tracked_faces, _, _, _ = raw_score_and_focus(s, b0, b1)
                shot_raw[s["id"]].append(sc)
                if tracked_faces:
                    for _, _, pk in tracked_faces:
                        present_in_beat.add(pk)
                else:
                    present_in_beat.add(f"s:{s['id']}")
        for pk in present_in_beat:
            person_avail_s[pk] = person_avail_s.get(pk, 0.0) + dt

    shot_mean: dict[str, float] = {}
    shot_std: dict[str, float] = {}
    for sid_str, vals in shot_raw.items():
        if vals:
            shot_mean[sid_str] = float(np.mean(vals))
            shot_std[sid_str] = max(0.15, float(np.std(vals)))
        else:
            shot_mean[sid_str] = 0.5
            shot_std[sid_str] = 0.25

    person_shown_s: dict[str, float] = dict.fromkeys(person_avail_s, 0.0)

    def person_rate(pk: str) -> float:
        return person_shown_s.get(pk, 0.0) / max(1.0, person_avail_s.get(pk, 1.0))

    def speech_penalty_at(tl_t: float, active_shots: Sequence[dict[str, Any]]) -> float:
        hits = 0
        for s in active_shots:
            sid = int(s["source_id"])
            if _is_mid_word(to_src_time(s, tl_t), speech_words.get(sid, ())):
                hits += 1
        return float(params["speech_guard"]) * hits

    # Beat-synced cut segmentation
    cut_rate = float(params["cut_rate"])
    target_beats = max(2, round(8.0 / cut_rate))
    min_beats = max(1, target_beats // 2)
    max_beats = max(min_beats + 1, target_beats * 2)

    segments: list[VisionSegmentOut] = []
    cursor_idx = 0

    while cursor_idx < len(beats) - 1:
        t_start = beats[cursor_idx]
        # Candidate end beat index
        lo_idx = min(len(beats) - 1, cursor_idx + min_beats)
        hi_idx = min(len(beats) - 1, cursor_idx + max_beats)
        best_idx = hi_idx
        if lo_idx < hi_idx:
            best_cost = 1e18
            avail_here = [
                s for s in video_shots if shot_span(s)[0] <= t_start + 1e-4 and shot_span(s)[1] > t_start + 0.05
            ]
            for cand in range(lo_idx, hi_idx + 1):
                dist_pen = abs(cand - (cursor_idx + target_beats)) * 0.18
                sp_pen = speech_penalty_at(beats[cand], avail_here) if cand < len(beats) - 1 else 0.0
                # Tiny deterministic jitter for variety with seed
                jitter = rng.uniform(0.0, 0.02)
                cost = dist_pen + sp_pen + jitter
                if cost < best_cost:
                    best_cost = cost
                    best_idx = cand

        t_end = beats[best_idx]
        seg_dur = t_end - t_start
        if seg_dur <= 1e-3:
            cursor_idx = best_idx
            continue

        # Score every camera covering the midpoint of [t_start, t_end)
        mid = 0.5 * (t_start + t_end)
        avg_rate = sum(person_rate(pk) for pk in person_avail_s) / len(person_avail_s) if person_avail_s else 0.0
        candidates: list[
            tuple[
                float,
                dict[str, Any],
                list[tuple[tuple[float, float, float, float], float, str]],
                tuple[float, float, float, float] | None,
                frozenset[int],
                list[NDArray[np.float32]],
            ]
        ] = []
        for s in video_shots:
            sa, sb, _, _ = shot_span(s)
            if sa <= mid <= sb:
                raw_sc, tracked_faces, m_box, person_ids, embs = raw_score_and_focus(s, t_start, t_end)
                if params["normalize_scores"]:
                    z = (raw_sc - shot_mean[s["id"]]) / shot_std[s["id"]]
                    # Per-person fairness: prioritise raising the most under-represented person's participation rate,
                    # allowing a co-star to appear more if needed to give everyone else an equal minimum share.
                    shot_pkeys = {pk for _, _, pk in tracked_faces} or {f"s:{s['id']}"}
                    min_p_rate = min(person_rate(pk) for pk in shot_pkeys)
                    mean_p_rate = sum(person_rate(pk) for pk in shot_pkeys) / len(shot_pkeys)
                    deficit = avg_rate - min_p_rate
                    costar_pen = max(0.0, mean_p_rate - avg_rate) * 0.35
                    adj = z + deficit * 3.0 - costar_pen + rng.uniform(-0.05, 0.05)
                else:
                    adj = raw_sc + rng.uniform(-0.02, 0.02)
                candidates.append((adj, s, tracked_faces, m_box, person_ids, embs))

        if not candidates:
            cursor_idx = best_idx
            continue

        candidates.sort(key=lambda item: item[0], reverse=True)
        # Never show the same person (named OR matched by face embedding) or two split clips of the same file at once
        deduped: list[
            tuple[
                float,
                dict[str, Any],
                list[tuple[tuple[float, float, float, float], float, str]],
                tuple[float, float, float, float] | None,
                frozenset[int],
                list[NDArray[np.float32]],
            ]
        ] = []
        shown_people: set[int] = set()
        shown_embs: list[NDArray[np.float32]] = []
        shown_fps: set[str] = set()
        for item in candidates:
            s_cand = item[1]
            pids = item[4]
            embs = item[5]
            src_cand = sources_by_id.get(int(s_cand["source_id"]))
            fp = src_cand.fingerprint if src_cand is not None else ""
            if fp and fp in shown_fps:
                continue
            if pids and (pids & shown_people):
                continue
            if embs and shown_embs and _embeddings_match(embs, shown_embs):
                continue
            deduped.append(item)
            if fp:
                shown_fps.add(fp)
            shown_people.update(pids)
            shown_embs.extend(embs)

        max_sim = min(int(params["max_simultaneous"]), len(deduped))
        mode = str(params["layout_mode"])

        # Decide how many cameras and which layout mode for this segment
        if max_sim == 1 or mode == "single":
            chosen_layout = "single"
            n_show = 1
        elif mode == "split":
            chosen_layout = "split"
            n_show = max_sim
        elif mode == "weighted":
            chosen_layout = "weighted"
            n_show = max_sim
        else:
            # Auto: choose dynamically from score spread, scaling up to max_sim (all eligible cameras)
            top_sc = deduped[0][0]
            second_sc = deduped[1][0]
            gap = top_sc - second_sc
            if gap > 0.55:
                chosen_layout = "single"
                n_show = 1
            elif gap < 0.2:
                chosen_layout = "split"
                n_show = min(max_sim, sum(1 for item in deduped if top_sc - item[0] < 0.35))
                n_show = max(2, n_show)
            else:
                chosen_layout = "weighted"
                n_show = min(max_sim, sum(1 for item in deduped if top_sc - item[0] < 0.55))
                n_show = max(2, n_show)

        rects = layout_rects(n_show, chosen_layout)
        tiles: list[VisionTileOut] = []
        audio_boost = float(params["audio_boost_db"])
        face_zoom = float(params["face_zoom"])

        for (sc, s, tracked_faces, m_box, _, _), (rx, ry, rw, rh) in zip(deduped[:n_show], rects, strict=True):
            sid = int(s["source_id"])
            s_aspect = src_aspects.get(sid, 16.0 / 9.0)
            area_share = round(rw * rh, 4)
            tile_ar = (rw * out_aspect) / max(1e-4, rh)
            # Prefer keeping under-shown people if a narrow tile has to exclude peripheral faces
            ordered_faces = sorted(
                tracked_faces,
                key=lambda item: item[1] * (1.0 + max(0.0, avg_rate - person_rate(item[2])) * 2.0),
                reverse=True,
            )
            crop = compute_crop(
                src_aspect=s_aspect,
                tile_aspect=tile_ar,
                area_share=area_share,
                focus_box=m_box,
                face_zoom=face_zoom,
                face_boxes=[(b, w) for b, w, _ in ordered_faces],
            )
            sa, _, ss, se = shot_span(s)
            spd = shot_speed(s)
            clip_s0 = max(ss, ss + (t_start - sa) * spd)
            clip_s1 = min(se, ss + (t_end - sa) * spd)
            boost = round(audio_boost * area_share, 2)
            tiles.append(
                VisionTileOut(
                    shot_id=str(s["id"]),
                    source_id=sid,
                    lane=timeline_doc.shot_lane(s),
                    src_start=round(clip_s0, 4),
                    src_end=round(clip_s1, 4),
                    rect=RectOut(x=round(rx, 4), y=round(ry, 4), w=round(rw, 4), h=round(rh, 4)),
                    crop=crop,
                    src_aspect=round(s_aspect, 4),
                    speed=round(spd, 6),
                    area_share=area_share,
                    boost_db=boost,
                    score=round(sc, 3),
                )
            )
            # Credit screen time only to people actually visible inside the chosen crop
            if tracked_faces:
                for pk in _visible_people_in_crop(crop, tracked_faces):
                    person_shown_s[pk] = person_shown_s.get(pk, 0.0) + seg_dur
            else:
                sk = f"s:{s['id']}"
                person_shown_s[sk] = person_shown_s.get(sk, 0.0) + seg_dur

        segments.append(
            VisionSegmentOut(
                start=round(t_start, 4),
                end=round(t_end, 4),
                layout=chosen_layout,
                tiles=tiles,
            )
        )
        cursor_idx = best_idx

    return VisionMixPlanOut(
        filter_id=str(vm_filter["id"]),
        bpm=bpm,
        beats=beats,
        output_aspect=round(out_aspect, 4),
        segments=segments,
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
) -> str:
    """Build a piecewise-constant ffmpeg `volume='...':eval=frame` dB expression for `shot_id` across `segments`.

    `t` in ffmpeg's `volume` filter is local to the trimmed input (starting at 0 before `atempo` and `adelay`),
    so each segment's timeline bounds are shifted by `origin_s + track_timeline_at_s` and scaled by `speed`.
    """
    offset = origin_s + track_timeline_at_s
    rate = speed if speed > 0.0 else 1.0
    terms: list[str] = []
    for seg in segments:
        for tile in seg.tiles:
            if tile.shot_id == shot_id and tile.boost_db > 0.0:
                b = (seg.end - offset) * rate
                if b <= 0.0:
                    continue
                a = max(0.0, (seg.start - offset) * rate)
                if b > a:
                    terms.append(f"between(t,{a:.3f},{b:.3f})*{tile.boost_db:.2f}")
    if not terms:
        return f"{base_gain_db:.2f}dB"
    boost_sum = "+".join(terms)
    return f"10^(({base_gain_db:.2f}+{boost_sum})/20)"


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
) -> None:
    """Composite `segments` (cropped, scaled, and stacked onto `width x height`) into a silent video file at `dest`.

    Inserts black gap segments for any leading offset (`seg.start - origin_s`), internal uncovered gaps, and trailing
    remainder (`origin_s + total_s - last_end`) so every frame lands at its exact timeline timestamp in sync with audio.
    """
    if not segments:
        raise ValueError("visionmixer has no segments to render")
    exe = media.tool("ffmpeg")
    w = max(2, width - (width % 2))
    h = max(2, height - (height % 2))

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
        seg_files: list[str] = []
        emitted_frames = 0
        part_idx = 0
        for seg in segments:
            gap_target = round((seg.start - origin_s) * fps)
            gap_frames = gap_target - emitted_frames
            if gap_frames > 0:
                gap_out = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
                _encode_black(gap_out, gap_frames)
                seg_files.append(gap_out)
                part_idx += 1
                emitted_frames += gap_frames
            seg_target = round((seg.end - origin_s) * fps)
            seg_frames = max(1, seg_target - emitted_frames)
            seg_dur = seg_frames / fps
            seg_out = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
            part_idx += 1
            cmd: list[str] = [exe, "-nostdin", "-hide_banner", "-v", "error", "-y"]
            cmd += ["-f", "lavfi", "-t", f"{seg_dur + 0.5:.6f}", "-i", f"color=c=black:s={w}x{h}:r={fps:.4f}"]

            fc: list[str] = []
            prev = "[0:v]"
            for ti, tile in enumerate(seg.tiles, start=1):
                src = sources_by_id.get(tile.source_id)
                if src is None:
                    continue
                clip_off = float(src.clip_start or 0.0)
                spd = tile.speed if tile.speed > 0.0 else 1.0
                src_read_dur = seg_dur * spd + 0.5
                cmd += ["-ss", f"{clip_off + tile.src_start:.6f}", "-t", f"{src_read_dur:.6f}", "-i", src.path]
                tw = max(2, round(tile.rect.w * w) & ~1)
                th = max(2, round(tile.rect.h * h) & ~1)
                tx = max(0, min(w - tw, round(tile.rect.x * w)))
                ty = max(0, min(h - th, round(tile.rect.y * h)))
                c = tile.crop
                crop_f = f"crop=iw*{c.w:.4f}:ih*{c.h:.4f}:iw*{c.x:.4f}:ih*{c.y:.4f}"
                pts_f = f"setpts=(PTS-STARTPTS)/{spd:.6f}," if abs(spd - 1.0) >= 1e-5 else ""
                fc.append(
                    f"[{ti}:v]{pts_f}{crop_f},"
                    f"scale={tw}:{th}:force_original_aspect_ratio=decrease:flags=lanczos,"
                    f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2:color=black,"
                    f"fps={fps:.4f},setsar=1,format=yuv420p[t{ti}]"
                )
                nxt = f"[v{ti}]"
                fc.append(f"{prev}[t{ti}]overlay={tx}:{ty}:eof_action=repeat{nxt}")
                prev = nxt

            cmd += [
                "-filter_complex",
                ";".join(fc) if fc else "[0:v]format=yuv420p[v0]",
                "-map",
                prev if fc else "[v0]",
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
            seg_files.append(seg_out)
            emitted_frames += seg_frames

        if total_s is not None:
            tail_target = round(total_s * fps)
            tail_frames = tail_target - emitted_frames
            if tail_frames > 0:
                tail_out = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
                _encode_black(tail_out, tail_frames)
                seg_files.append(tail_out)
                emitted_frames += tail_frames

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
