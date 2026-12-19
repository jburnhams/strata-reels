"""Smart still extraction for video sources: hash-reusable, pan-aware, face-prioritised, and sharpness-selected via
simulated annealing (`strata_python.search.anneal_state`).

During ingest (`jobs.TAPE`, stage `stills`, after `hash` and `face_tracks`), every video source is scanned once to pick
a set of representative, sharp still frames stored as JPEGs under `derived/<cache_key>/stills/`.

Design choices (calibrated on real handheld VHS footage in `strata-reels`):

- **Keyed by raw file hash (`source.sha256`), never by project or clip bounds**: if the same video file belongs to
  multiple projects, or is split/trimmed into multiple clipped `Source` records (`clip_start` / `clip_end`), the scan
  and JPEG extraction run **once** for that file hash. When serving stills for a `Source`, we filter to its
  `[clip_start, clip_end]` range and express timestamps relative to the clip start so seeking aligns with the player.
- **Handheld-jitter-resistant net pan + pairwise visual distance**: consecutive sampled frames are compared via 2D FFT
  phase correlation (pure `numpy`) to track *signed* cumulative pan `(cum_x, cum_y)`. Comparing any two frames in a
  continuous shot via `|cum_x[j] - cum_x[i]| + |cum_y[j] - cum_y[i]|` cancels handheld camera shake while measuring true
  camera pans accurately (0.5 = 50% spatial overlap). Combining net pan with direct z-scored `16x9` thumbnail + 16-bin
  histogram distance detects cuts, zooms, and in-frame action without false triggers from VHS grain.
- **Joint optimisation via `strata_python.search.anneal_state`**: simulated annealing searches over sorted subsets of
  sampled frames of size `N ∈ [min_stills, max_stills]` (derived from `MIN_PER_MINUTE`..`MAX_PER_MINUTE`) with shift,
  add, and remove moves, maximising:
    1. Complete visual coverage (keeping every frame within half-overlap radius `0.25` of its nearest still).
    2. Non-redundancy (penalising near-duplicate stills and parsimony cost per still so static video stays sparse while
       active panning video adds stills up to ~50% overlap).
    3. Local sharpness (Laplacian variance normalised within a ±1.5 s window, with heavy blank/black-frame penalty).
    4. Face clarity & people coverage (using `face_tracks` detections, bounding-box size, and frontal-still quality to
       prefer frames with maximum clear faces without sacrificing coverage of non-face scenes).
"""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from strata_python import derive, media, mediatime
from strata_python.contracts import ApiModel
from strata_python.search import anneal_state
from strata_python.tasks import report_progress

from app import derived, people, results, settings, shots, sources
from app.models import Result, Source

KIND = "stills"
PRODUCER = results.Provenance(role="stills-extract")
VERSION = 3

# Analysis & annealing parameters (calibrated on real VHS footage). Every parameter is part of the cache key.
SAMPLE_FPS = 5.0
SCAN_WIDTH = 240
MIN_PER_MINUTE = 6.0  # at least 1 still per non-black shot, and >= 1 every ~10 s in long static shots
MAX_PER_MINUTE = 120.0  # per shot: up to 2 stills/s in one pan or action shot. Not a tape total: every shot keeps its
# one still, so a staccato tape with more shots than this per minute exceeds it on purpose
MIN_FALLBACK_SHOT_S = 1.0  # a visual cut closer than this to the last is scan noise (a flash, a tracking glitch)
TARGET_OVERLAP = 0.5  # ~50% spatial overlap during a pan -> step of 0.5 frame-widths
STILL_HEIGHT = 720
STILL_QUALITY = 2  # ffmpeg -q:v 2 (high-quality JPEG)

PHASE_PEAK_MIN = 0.12  # minimum phase-correlation peak to trust translational pan estimate
SMALL_W = 16
SMALL_H = 9
HIST_BINS = 16

# Per-shot simulated annealing weights & schedule.
# `W_COUNT` is normalised by `max(shot_dur / 10.0, 1.0)` so long shots and long tapes never starve coverage.
W_COVERAGE = 6.0
W_REDUNDANCY = 0.6
W_COUNT = 0.06
W_SHARPNESS = 0.9
W_FACE = 0.9
W_PEOPLE = 0.6
ANNEAL_ITERS = 600
ANNEAL_T0 = 0.25
ANNEAL_COOLING = 0.992
ANNEAL_FLOOR = 1e-3
ANNEAL_SEED = 42

StillReason = Literal["cut", "pan", "action", "coverage"]

PARAMETERS: dict[str, Any] = {
    "version": VERSION,
    "sample_fps": SAMPLE_FPS,
    "scan_width": SCAN_WIDTH,
    "min_per_minute": MIN_PER_MINUTE,
    "max_per_minute": MAX_PER_MINUTE,
    "target_overlap": TARGET_OVERLAP,
    "min_fallback_shot_s": MIN_FALLBACK_SHOT_S,
    "height": STILL_HEIGHT,
    "quality": STILL_QUALITY,
    "weights": [W_COVERAGE, W_REDUNDANCY, W_COUNT, W_SHARPNESS, W_FACE, W_PEOPLE],
    "anneal": [ANNEAL_ITERS, ANNEAL_T0, ANNEAL_COOLING, ANNEAL_SEED],
    "recipe": derive.RECIPE["frames"],
}


class StillItem(ApiModel):
    """One extracted still frame in a source video's active range."""

    frame: int = Field(description="0-based frame index in the underlying video file")
    time: float = Field(description="seconds from the start of this source (0-based for clipped sources)")
    file_time: float = Field(description="seconds from the start of the underlying video file")
    url: str = Field(description="app-root image URL for this still JPEG")
    sharpness: float = Field(description="Laplacian variance sharpness score measured at scan resolution")
    faces: int = Field(default=0, description="number of detected faces visible in this still")
    reason: StillReason = Field(description="why this still was chosen: cut, pan, action, or coverage")


class SourceStills(ApiModel):
    """The extracted stills of a source video, filtered to its `[clip_start, clip_end]` range."""

    ready: bool = Field(description="whether still extraction has completed for this file hash")
    source_id: int
    duration: float | None = Field(default=None, description="effective duration of this source in seconds")
    clip_start: float | None = Field(default=None, description="start offset in underlying file seconds, if clipped")
    clip_end: float | None = Field(default=None, description="end offset in underlying file seconds, if clipped")
    total_in_file: int = Field(default=0, description="total stills extracted across the whole underlying file")
    stills: list[StillItem] = Field(default_factory=lambda: [])


@dataclass(frozen=True)
class FrameAnalysis:
    """Per-sample quality, pan-position, compact visual signature, and face metadata from the video scan."""

    frame: int
    seconds: float
    sharpness: float
    mean_luma: float
    std_luma: float
    cum_x: float = 0.0
    cum_y: float = 0.0
    shot_id: int = 0
    small_norm: NDArray[np.float32] | None = None
    hist: NDArray[np.float32] | None = None
    face_count: int = 0
    face_score: float = 0.0
    face_tracks: frozenset[int] = frozenset()


@dataclass(frozen=True)
class SelectedStill:
    """A frame chosen by `select_stills` to be extracted as a JPEG still."""

    frame: int
    seconds: float
    sharpness: float
    faces: int
    reason: StillReason


def sharpness_score(gray: NDArray[np.float32]) -> tuple[float, float, float]:
    """Return `(laplacian_variance, mean_luma, std_luma)` for a 2D float32 grayscale frame in `[0, 255]`."""
    mean = float(np.mean(gray))
    std = float(np.std(gray))
    if gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.0, mean, std
    lap = gray[:-2, 1:-1] + gray[2:, 1:-1] + gray[1:-1, :-2] + gray[1:-1, 2:] - 4.0 * gray[1:-1, 1:-1]
    return float(np.var(lap)), mean, std


def _hann_window(height: int, width: int) -> NDArray[np.float32]:
    return np.outer(np.hanning(height), np.hanning(width)).astype(np.float32)


def _downsample(gray: NDArray[np.float32], out_h: int = SMALL_H, out_w: int = SMALL_W) -> NDArray[np.float32]:
    """Fast area-pooled downsample to `(out_h, out_w)` for compact structural comparison."""
    h, w = gray.shape
    ys = np.linspace(0, h, out_h + 1, dtype=np.intp)
    xs = np.linspace(0, w, out_w + 1, dtype=np.intp)
    out = np.empty((out_h, out_w), dtype=np.float32)
    for r in range(out_h):
        r0, r1 = int(ys[r]), max(int(ys[r]) + 1, int(ys[r + 1]))
        row_band = gray[r0:r1]
        for c in range(out_w):
            c0, c1 = int(xs[c]), max(int(xs[c]) + 1, int(xs[c + 1]))
            out[r, c] = float(np.mean(row_band[:, c0:c1]))
    return out


def _intensity_hist(gray: NDArray[np.float32], bins: int = HIST_BINS) -> NDArray[np.float32]:
    bucket_size = 256.0 / bins
    idx = np.minimum(np.maximum((gray / bucket_size).astype(np.intp), 0), bins - 1).ravel()
    counts = np.bincount(idx, minlength=bins).astype(np.float32)
    total = float(counts.sum())
    if total <= 0.0:
        return np.zeros(bins, dtype=np.float32)
    return counts / total


def phase_shift(
    prev_fft: NDArray[np.complex128],
    curr_fft: NDArray[np.complex128],
    shape: tuple[int, int],
) -> tuple[float, float, float]:
    """Estimate `(dx, dy, peak)` pixel translation from `prev` to `curr` via 2D FFT phase correlation."""
    h, w = shape
    cross = curr_fft * np.conj(prev_fft)
    mag = np.abs(cross)
    norm_cross = cross / np.maximum(mag, 1e-8)
    corr = np.fft.irfft2(norm_cross, s=(h, w))
    flat_idx = int(corr.ravel().argmax(axis=0))
    py, px = divmod(flat_idx, w)
    peak = float(corr[py, px])
    dy = float(py if py <= h // 2 else py - h)
    dx = float(px if px <= w // 2 else px - w)
    return dx, dy, peak


def content_diff(
    prev_small: NDArray[np.float32],
    curr_small: NDArray[np.float32],
    prev_hist: NDArray[np.float32],
    curr_hist: NDArray[np.float32],
) -> float:
    """Normalised visual difference in `[0, 1]` combining z-scored structural L1 and histogram L1 distance."""
    hist_l1 = 0.5 * float(np.sum(np.abs(prev_hist - curr_hist)))
    p_std = float(np.std(prev_small))
    c_std = float(np.std(curr_small))
    if p_std > 1.0 and c_std > 1.0:
        p_norm = (prev_small - float(np.mean(prev_small))) / p_std
        c_norm = (curr_small - float(np.mean(curr_small))) / c_std
        struct = min(1.0, float(np.mean(np.abs(p_norm - c_norm))) / 1.5)
    else:
        struct = min(1.0, float(np.mean(np.abs(prev_small - curr_small))) / 64.0)
    return min(1.0, 0.65 * struct + 0.35 * hist_l1)


def _normalise_small(small: NDArray[np.float32]) -> NDArray[np.float32]:
    flat = small.ravel().astype(np.float32)
    s_std = float(np.std(flat))
    return ((flat - float(np.mean(flat))) / max(s_std, 1.0)).astype(np.float32)


def attach_faces(
    samples: Sequence[FrameAnalysis],
    tracks_payload: dict[str, Any] | None,
    *,
    time_offset_s: float = 0.0,
) -> tuple[list[FrameAnalysis], int]:
    """Enrich `samples` with per-frame face count, clarity score, and visible track IDs from `face-tracks` JSON.

    `time_offset_s` shifts track timestamps into raw-file time when tracks were computed on a clipped sub-clip.
    Returns `(enriched_samples, total_distinct_tracks)`.
    """
    if not samples or not tracks_payload:
        return list(samples), 0
    tracks: list[dict[str, Any]] = list(tracks_payload.get("tracks") or [])
    if not tracks:
        return list(samples), 0

    iw = float(tracks_payload.get("width") or 720.0)
    ih = float(tracks_payload.get("height") or 576.0)
    area_img = max(iw * ih, 1.0)
    n = len(samples)
    secs = np.array([s.seconds for s in samples], dtype=np.float64)
    counts = np.zeros(n, dtype=np.int32)
    scores = np.zeros(n, dtype=np.float64)
    track_sets: list[set[int]] = [set() for _ in range(n)]

    for t in tracks:
        tid = int(t["id"])
        boxes: list[list[float]] = list(t.get("boxes") or [])
        stills_raw: list[Any] = list(t.get("stills") or [])
        still_times: list[float] = []
        for st in stills_raw:
            if isinstance(st, (int, float)):
                still_times.append(float(st) + time_offset_s)
            elif isinstance(st, dict):
                raw_t: Any = st.get("time")  # pyright: ignore[reportUnknownVariableType,reportUnknownMemberType]
                if isinstance(raw_t, (int, float)):
                    still_times.append(float(raw_t) + time_offset_s)
        if not boxes:
            # Fallback to track span if boxes are absent (e.g. compact outline).
            t0 = float(t.get("start", 0.0)) + time_offset_s
            t1 = float(t.get("end", t0)) + time_offset_s
            for i in range(n):
                if t0 - 0.15 <= secs[i] <= t1 + 0.15:
                    counts[i] += 1
                    bonus = 1.5 if any(abs(st_t - secs[i]) <= 0.25 for st_t in still_times) else 1.0
                    scores[i] += 0.5 * bonus
                    track_sets[i].add(tid)
            continue

        b_times = np.array([float(b[0]) + time_offset_s for b in boxes], dtype=np.float64)
        # Match each sample to its nearest detection box within +-0.15 s.
        pos = b_times.searchsorted(secs)  # pyright: ignore[reportUnknownMemberType]
        for i in range(n):
            p = int(pos[i])
            best_j = -1
            best_dt = 0.15
            for cand in (p - 1, p):
                if 0 <= cand < len(b_times):
                    dt = abs(float(b_times[cand]) - float(secs[i]))
                    if dt <= best_dt:
                        best_dt = dt
                        best_j = cand
            if best_j >= 0:
                b = boxes[best_j]
                bw = max(0.0, float(b[3]) - float(b[1]))
                bh = max(0.0, float(b[4]) - float(b[2]))
                det = float(b[5]) if len(b) > 5 else 0.7
                size_w = min(1.0, math.sqrt((bw * bh) / area_img) * 5.0)
                still_bonus = 1.5 if any(abs(st_t - float(secs[i])) <= 0.25 for st_t in still_times) else 1.0
                counts[i] += 1
                scores[i] += det * size_w * still_bonus
                track_sets[i].add(tid)

    enriched = [
        FrameAnalysis(
            frame=s.frame,
            seconds=s.seconds,
            sharpness=s.sharpness,
            mean_luma=s.mean_luma,
            std_luma=s.std_luma,
            cum_x=s.cum_x,
            cum_y=s.cum_y,
            shot_id=s.shot_id,
            small_norm=s.small_norm,
            hist=s.hist,
            face_count=int(counts[i]),
            face_score=float(scores[i]),
            face_tracks=frozenset(track_sets[i]),
        )
        for i, s in enumerate(samples)
    ]
    return enriched, len(tracks)


@dataclass(frozen=True)
class _AnnealArrays:
    """Vectorised per-sample arrays for fast O(N) annealing evaluations."""

    n: int
    seconds: NDArray[np.float64]
    local_sharp: NDArray[np.float64]
    is_blank: NDArray[np.bool_]
    cum_x: NDArray[np.float64]
    cum_y: NDArray[np.float64]
    shot_id: NDArray[np.int32]
    small_norm: NDArray[np.float32] | None
    hists: NDArray[np.float32] | None
    face_util: NDArray[np.float64]
    face_tracks: list[frozenset[int]]
    total_tracks: int


def _prepare_arrays(samples: Sequence[FrameAnalysis], total_tracks: int | None) -> _AnnealArrays:
    n = len(samples)
    secs = np.array([s.seconds for s in samples], dtype=np.float64)
    sharp = np.array([s.sharpness for s in samples], dtype=np.float64)
    local_sharp = np.zeros(n, dtype=np.float64)
    for i in range(n):
        lo = max(0, i - 8)
        hi = min(n, i + 9)
        win_sorted = sorted(float(x) for x in sharp[lo:hi])
        p95 = win_sorted[min(len(win_sorted) - 1, int(0.95 * (len(win_sorted) - 1)))]
        local_sharp[i] = min(1.0, sharp[i] / max(p95, 1e-6))

    has_small = all(s.small_norm is not None for s in samples)
    has_hist = all(s.hist is not None for s in samples)
    small_arr = (
        np.array([s.small_norm for s in samples if s.small_norm is not None], dtype=np.float32) if has_small else None
    )
    hist_arr = np.array([s.hist for s in samples if s.hist is not None], dtype=np.float32) if has_hist else None

    face_scores = np.array([s.face_score for s in samples], dtype=np.float64)
    face_util = np.log1p(np.maximum(0.0, face_scores)) / math.log1p(4.0)
    track_list = [s.face_tracks for s in samples]
    if total_tracks is None:
        all_tids: set[int] = set()
        for ts in track_list:
            all_tids.update(ts)
        total_tracks = len(all_tids)

    return _AnnealArrays(
        n=n,
        seconds=secs,
        local_sharp=local_sharp,
        is_blank=np.array([s.std_luma < 4.0 or s.mean_luma < 8.0 for s in samples], dtype=bool),
        cum_x=np.array([s.cum_x for s in samples], dtype=np.float64),
        cum_y=np.array([s.cum_y for s in samples], dtype=np.float64),
        shot_id=np.array([s.shot_id for s in samples], dtype=np.int32),
        small_norm=small_arr,
        hists=hist_arr,
        face_util=face_util,
        face_tracks=track_list,
        total_tracks=total_tracks,
    )


def _pair_dist_vec(arr: _AnnealArrays, a: NDArray[np.intp], b: NDArray[np.intp]) -> NDArray[np.float64]:
    """Vectorised visual distance in `[0, 1+]` between index arrays `a` and `b`."""
    net_pan = np.abs(arr.cum_x[b] - arr.cum_x[a]) + np.abs(arr.cum_y[b] - arr.cum_y[a])
    if arr.small_norm is not None and arr.hists is not None:
        struct = np.minimum(1.0, np.mean(np.abs(arr.small_norm[a] - arr.small_norm[b]), axis=1) / 1.5)
        hist_l1 = 0.5 * np.sum(np.abs(arr.hists[a] - arr.hists[b]), axis=1)
        c_diff = (0.65 * struct + 0.35 * hist_l1).astype(np.float64)
        dist = np.maximum(net_pan, c_diff)
    else:
        dist = net_pan
    same_shot = (arr.shot_id[a] == arr.shot_id[b]).astype(np.float64)
    return same_shot * dist + (1.0 - same_shot) * 1.0


def _sample_errors(arr: _AnnealArrays, state: tuple[int, ...], all_idx: NDArray[np.intp]) -> NDArray[np.float64]:
    """Visual distance from every sample to its nearest selected still (left/right in sorted `state`)."""
    st = np.array(state, dtype=np.intp)
    k = len(state)
    pos = st.searchsorted(all_idx, side="right")  # pyright: ignore[reportUnknownMemberType]
    left = st[np.maximum(0, pos - 1)]
    right = st[np.minimum(k - 1, pos)]
    return np.minimum(_pair_dist_vec(arr, all_idx, left), _pair_dist_vec(arr, all_idx, right))


def _classify_still(arr: _AnnealArrays, prev_idx: int | None, cur_idx: int) -> StillReason:
    if prev_idx is None:
        return "coverage"
    if arr.shot_id[cur_idx] != arr.shot_id[prev_idx]:
        return "cut"
    net_pan = abs(float(arr.cum_x[cur_idx] - arr.cum_x[prev_idx])) + abs(
        float(arr.cum_y[cur_idx] - arr.cum_y[prev_idx])
    )
    if net_pan >= 0.15:
        return "pan"
    d = float(_pair_dist_vec(arr, np.array([prev_idx], dtype=np.intp), np.array([cur_idx], dtype=np.intp))[0])
    if d >= 0.25:
        return "action"
    return "coverage"


def _group_by_shot(
    samples: Sequence[FrameAnalysis],
    shot_bounds: Sequence[tuple[int, int]] | None,
) -> list[list[FrameAnalysis]]:
    """Partition `samples` into contiguous per-shot groups so every shot is guaranteed coverage.

    With real `shots` bounds a shot gets the samples inside it; a shot shorter than one sample interval
    (1 / `SAMPLE_FPS`) holds none and gets no still, since a nearest sample would belong to its neighbour and the
    two shots would share one picture. Without bounds, the scan's own `shot_id` cuts are used, with cuts closer than
    `MIN_FALLBACK_SHOT_S` to the last merged away: otherwise noise that flips `shot_id` on every sample makes every
    sample its own shot, and the per-minute ceiling (which applies within a shot) would never bind.
    """
    if not samples:
        return []
    if shot_bounds:
        groups = [
            bucket for start_f, end_f in shot_bounds if (bucket := [s for s in samples if start_f <= s.frame < end_f])
        ]
        if groups:
            return groups

    by_id: list[list[FrameAnalysis]] = [[samples[0]]]
    for s in samples[1:]:
        cur = by_id[-1]
        if s.shot_id != cur[-1].shot_id and s.seconds - cur[0].seconds >= MIN_FALLBACK_SHOT_S:
            by_id.append([s])
        else:
            cur.append(s)
    return by_id


def _anneal_shot(
    shot_samples: Sequence[FrameAnalysis],
    shot_dur_s: float,
    *,
    is_first_shot: bool,
    min_per_minute: float,
    max_per_minute: float,
    target_overlap: float,
    iters: int,
    seed: int,
) -> list[SelectedStill]:
    """Run simulated annealing (`strata_python.search.anneal_state`) on a single shot."""
    n = len(shot_samples)
    if n == 0:
        return []
    if n == 1:
        s0 = shot_samples[0]
        return [
            SelectedStill(
                frame=s0.frame,
                seconds=s0.seconds,
                sharpness=round(s0.sharpness, 2),
                faces=s0.face_count,
                reason="coverage" if is_first_shot else "cut",
            )
        ]

    eff_dur = max(shot_dur_s, shot_samples[-1].seconds - shot_samples[0].seconds, 0.2)
    minutes = eff_dur / 60.0
    # The epsilon keeps 120/min over exactly 1 s at 2 stills: 120 * (1 / 60) is 2.0000000000000004, and ceil makes it 3.
    min_k = min(n, max(1, math.ceil(min_per_minute * minutes - 1e-9)))
    max_k = min(n, max(min_k, max(1, math.ceil(max_per_minute * minutes - 1e-9))))

    arr = _prepare_arrays(shot_samples, None)
    if min_k >= n:
        return [
            SelectedStill(
                frame=shot_samples[i].frame,
                seconds=shot_samples[i].seconds,
                sharpness=round(shot_samples[i].sharpness, 2),
                faces=shot_samples[i].face_count,
                reason=("coverage" if is_first_shot else "cut") if i == 0 else _classify_still(arr, i - 1, i),
            )
            for i in range(n)
        ]

    target_step = max(0.1, 1.0 - max(0.0, min(0.9, target_overlap)))
    radius = target_step * 0.5
    all_idx = np.arange(n, dtype=np.intp)
    frame_quality = W_SHARPNESS * arr.local_sharp + W_FACE * arr.face_util - arr.is_blank.astype(np.float64) * 2.0
    # Normalise per-still parsimony cost by shot length (in 10 s units) so long shots never under-cover pans.
    count_scale = max(eff_dur / 10.0, 1.0)

    def score(state: tuple[int, ...]) -> float:
        errs = _sample_errors(arr, state, all_idx)
        excess = np.maximum(0.0, errs - radius)
        cov_pen = float(np.mean(excess * excess) * 4.0 + 0.35 * np.mean(errs))

        st_arr = np.array(state, dtype=np.intp)
        if len(state) > 1:
            adj_d = _pair_dist_vec(arr, st_arr[:-1], st_arr[1:])
            short = np.maximum(0.0, (0.30 - adj_d) / 0.30)
            dup_pen = float(np.mean(short * short))
        else:
            dup_pen = 0.0

        sharp_term = float(np.mean(arr.local_sharp[st_arr]))
        blank_pen = float(np.mean(arr.is_blank[st_arr])) * 2.0
        face_term = float(np.mean(arr.face_util[st_arr]))
        if arr.total_tracks > 0:
            covered: set[int] = set()
            for idx in state:
                covered.update(arr.face_tracks[idx])
            people_term = len(covered) / arr.total_tracks
        else:
            people_term = 0.0

        return (
            -W_COVERAGE * cov_pen
            - W_REDUNDANCY * dup_pen
            - W_COUNT * (len(state) / count_scale)
            - blank_pen
            + W_SHARPNESS * sharp_term
            + W_FACE * face_term
            + W_PEOPLE * people_term
        )

    init_k = min_k
    start = tuple(sorted({round(i * (n - 1) / max(1, init_k - 1)) for i in range(init_k)}))
    rng = random.Random(seed)  # noqa: S311 - deterministic optimisation RNG, not cryptographic

    def neighbour(state: tuple[int, ...], _step: int, temp: float) -> tuple[int, ...] | None:
        r = rng.random()
        k = len(state)
        if r < 0.62:
            pos = rng.randrange(k)
            cur = state[pos]
            lo = 0 if pos == 0 else state[pos - 1] + 1
            hi = n - 1 if pos == k - 1 else state[pos + 1] - 1
            if lo > hi:
                return None
            if rng.random() < 0.25:
                best_rel = int(frame_quality[lo : hi + 1].argmax(axis=0))
                cand = lo + best_rel
            else:
                span = max(2, int(n * 0.15 * (temp / ANNEAL_T0)))
                cand = max(lo, min(hi, cur + rng.randint(-span, span)))
            if cand == cur:
                return None
            return (*state[:pos], cand, *state[pos + 1 :])
        if r < 0.82 and k < max_k:
            errs = _sample_errors(arr, state, all_idx)
            top_k = min(8, n)
            top = errs.argsort(kind="stable")[-top_k:]
            cand = int(rng.choice([int(x) for x in top]))
            if cand in state:
                return None
            return tuple(sorted((*state, cand)))
        if k > min_k:
            pos = rng.randrange(k)
            return state[:pos] + state[pos + 1 :]
        return None

    best, _ = anneal_state(
        start,
        neighbour,
        score,
        iters=iters,
        t0=ANNEAL_T0,
        schedule="geometric",
        cooling=ANNEAL_COOLING,
        floor=ANNEAL_FLOOR,
        rng=rng,
    )
    out: list[SelectedStill] = []
    for pos_i, idx in enumerate(best):
        s = shot_samples[idx]
        if pos_i == 0:
            reason: StillReason = "coverage" if is_first_shot else "cut"
        else:
            reason = _classify_still(arr, best[pos_i - 1], idx)
        out.append(
            SelectedStill(
                frame=s.frame,
                seconds=s.seconds,
                sharpness=round(s.sharpness, 2),
                faces=s.face_count,
                reason=reason,
            )
        )
    return out


def select_stills(
    samples: Sequence[FrameAnalysis],
    duration_s: float,
    *,
    shot_bounds: Sequence[tuple[int, int]] | None = None,
    total_tracks: int | None = None,
    min_per_minute: float = MIN_PER_MINUTE,
    max_per_minute: float = MAX_PER_MINUTE,
    target_overlap: float = TARGET_OVERLAP,
    iters: int = ANNEAL_ITERS,
    seed: int = ANNEAL_SEED,
) -> list[SelectedStill]:
    """Select sharp, face-aware stills per shot via `anneal_state` so every shot is covered and pans get ~50% overlap.

    Every non-black shot receives at least one still, with longer shots and pans annealed independently so long tapes
    and short shots are both covered thoroughly without length-scaling bias.
    """
    del total_tracks  # people coverage is judged against the tracks seen within each shot, not the whole file
    if not samples:
        return []
    groups = _group_by_shot(samples, shot_bounds)
    eff_total = max(duration_s, samples[-1].seconds - samples[0].seconds, 0.2)
    out: list[SelectedStill] = []
    seen_frames: set[int] = set()
    for gi, grp in enumerate(groups):
        shot_dur = eff_total if len(groups) == 1 else max(0.2, grp[-1].seconds - grp[0].seconds + (1.0 / SAMPLE_FPS))
        picked = _anneal_shot(
            grp,
            shot_dur,
            is_first_shot=(gi == 0),
            min_per_minute=min_per_minute,
            max_per_minute=max_per_minute,
            target_overlap=target_overlap,
            iters=iters,
            seed=seed + gi,
        )
        for st in picked:
            if st.frame not in seen_frames:
                seen_frames.add(st.frame)
                out.append(st)
    return out


def _scan_dimensions(info: media.Probe, width: int = SCAN_WIDTH) -> tuple[int, int]:
    """Even `(height, width)` for the grayscale analysis stream, preserving display aspect ratio."""
    v = info.video
    if v is None or not v.width or not v.height:
        return 136, width
    dar_raw = str(v.raw.get("display_aspect_ratio") or "")
    if ":" in dar_raw:
        parts = dar_raw.split(":", 1)
        try:
            dw, dh = float(parts[0]), float(parts[1])
            ratio = dw / dh if dw > 0 and dh > 0 else v.width / v.height
        except ValueError:
            ratio = v.width / v.height
    else:
        ratio = v.width / v.height
    w = max(32, (min(width, v.width) // 2) * 2)
    h = max(32, (round(w / max(ratio, 0.2)) // 2) * 2)
    return h, w


def scan_video(
    src_path: str,
    info: media.Probe,
    rate: mediatime.Rate,
    *,
    sample_fps: float = SAMPLE_FPS,
    scan_width: int = SCAN_WIDTH,
    interlace: derive.Interlace | None = None,
) -> list[FrameAnalysis]:
    """Stream grayscale frames from `src_path` via ffmpeg and compute sharpness, net pan, shot IDs, and signatures."""
    fields = interlace or derive.interlacing(src_path, info=info)
    h, w = _scan_dimensions(info, scan_width)
    step = max(1, round(float(rate.fps) / max(sample_fps, 0.1)))
    vf_parts: list[str] = []
    if fields != "progressive":
        vf_parts.append(f"bwdif=mode=send_frame:parity={fields}:deint=all")
    if step > 1:
        vf_parts.append(f"select=not(mod(n\\,{step}))")
    vf_parts.append(f"scale={w}:{h},setsar=1")
    vf = ",".join(vf_parts)

    cmd = [
        media.tool("ffmpeg"),
        "-nostdin",
        "-v",
        "error",
        "-i",
        src_path,
        "-map",
        "0:v:0",
        "-vf",
        vf,
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    frame_bytes = h * w
    window = _hann_window(h, w)
    total_s = int(info.duration or 0) or None

    # Redirect stderr to a temporary file rather than a pipe so heavy decoder diagnostics on damaged footage
    # can never fill the OS pipe buffer and deadlock while we read frames from stdout.
    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=stderr_file)  # noqa: S603 - fixed ffmpeg argv
        stdout = proc.stdout
        if stdout is None:
            raise media.MediaError("ffmpeg stills scan could not open stdout pipe")
        samples: list[FrameAnalysis] = []
        prev_fft: NDArray[np.complex128] | None = None
        prev_small: NDArray[np.float32] | None = None
        prev_hist: NDArray[np.float32] | None = None
        prev_std = 0.0
        cum_x = 0.0
        cum_y = 0.0
        cur_shot = 0
        sample_idx = 0
        try:
            while True:
                buf = stdout.read(frame_bytes)
                if len(buf) < frame_bytes:
                    break
                gray = np.asarray(memoryview(buf), dtype=np.uint8).reshape((h, w)).astype(np.float32)
                frame_num = sample_idx * step
                sec = float(rate.time_of(frame_num))
                sharp, mean_l, std_l = sharpness_score(gray)
                centered = ((gray - mean_l) * window).astype(np.float64)
                fft = np.fft.rfft2(centered)
                small = _downsample(gray)
                hist = _intensity_hist(gray)

                if prev_fft is not None and prev_small is not None and prev_hist is not None:
                    hist_l1 = 0.5 * float(np.sum(np.abs(prev_hist - hist)))
                    c_diff = content_diff(prev_small, small, prev_hist, hist)
                    dx = dy = peak = 0.0
                    if prev_std >= 2.0 and std_l >= 2.0:
                        dx, dy, peak = phase_shift(prev_fft, fft, (h, w))
                    sx, sy = abs(dx) / max(w, 1), abs(dy) / max(h, 1)
                    is_cut = (c_diff >= 0.48 and hist_l1 >= 0.22 and peak < 0.20) or (c_diff >= 0.62 and peak < 0.15)
                    if is_cut:
                        cur_shot += 1
                        cum_x = 0.0
                        cum_y = 0.0
                    elif peak >= PHASE_PEAK_MIN and sx < 0.35 and sy < 0.35:
                        cum_x += dx / max(w, 1)
                        cum_y += dy / max(h, 1)

                samples.append(
                    FrameAnalysis(
                        frame=frame_num,
                        seconds=sec,
                        sharpness=sharp,
                        mean_luma=mean_l,
                        std_luma=std_l,
                        cum_x=cum_x,
                        cum_y=cum_y,
                        shot_id=cur_shot,
                        small_norm=_normalise_small(small),
                        hist=hist,
                    )
                )
                prev_fft, prev_small, prev_hist, prev_std = fft, small, hist, std_l
                sample_idx += 1
                if sample_idx % 25 == 0:
                    report_progress(int(sec), total_s, f"stills scan: {int(sec)} s")
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            raise
        finally:
            stdout.close()
            try:
                rc = proc.wait(timeout=30.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = proc.wait()
            stderr_file.seek(0)
            stderr = stderr_file.read().decode("utf-8", errors="replace")
            if rc != 0:
                raise media.MediaError(f"ffmpeg stills scan failed ({rc}): {stderr.strip()}")

    return samples


def _read_tracks_result(tracks_res: Result) -> dict[str, Any]:
    if tracks_res.file is not None:
        path = os.path.join(derived.path_of(tracks_res), "tracks.json")
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    return dict(tracks_res.payload or {})


def _load_shot_bounds(db: Session, source: Source) -> list[tuple[int, int]] | None:
    """Load non-black `(start_frame, end_frame)` shot bounds in raw-file frames, preferring whole-file `shots`."""
    shots_res: Result | None = None
    frame_offset = 0
    if source.sha256 is not None:
        # Only sources of the same raw file are candidates (indexed on `sha256`), not every shots result ever stored.
        # A clipped source's own shots result is about its derived clip (its input is the clip's hash), so matching on
        # the raw hash keeps only whole-file results, in raw-file frames.
        same_file = select(Source.id).where(Source.sha256 == source.sha256)
        whole_candidates = db.scalars(
            select(Result)
            .where(
                Result.kind == "shots",
                Result.superseded_by.is_(None),
                Result.span_start.is_(None),
                Result.source_id.in_(same_file),
            )
            .order_by(Result.id.desc())
        )
        for cand in whole_candidates:
            if source.sha256 in (cand.inputs or ()):
                shots_res = cand
                break
    if shots_res is None:
        shots_res = shots.current(db, source)
        if shots_res is not None and sources.is_clipped(source):
            frame_offset, _ = sources.clip_frame_bounds(source)
    if shots_res is None:
        return None
    payload: dict[str, Any] = shots_res.payload or {}
    raw_shots: list[dict[str, Any]] = list(payload.get("shots") or [])
    bounds = [
        (int(sh["start_frame"]) + frame_offset, int(sh["end_frame"]) + frame_offset)
        for sh in raw_shots
        if not sh.get("black") and int(sh["end_frame"]) > int(sh["start_frame"])
    ]
    return bounds or None


def _load_face_tracks(db: Session, source: Source) -> tuple[dict[str, Any] | None, float]:
    """Load `face-tracks` JSON for `source`, preferring any whole-file tracks matching `source.sha256`."""
    if source.sha256 is not None:
        whole_candidates = db.scalars(
            select(Result)
            .where(Result.kind == "face-tracks", Result.superseded_by.is_(None))
            .order_by(Result.id.desc())
        )
        for cand in whole_candidates:
            if source.sha256 in (cand.inputs or ()):
                return _read_tracks_result(cand), 0.0
    tracks_res = people.current_tracks(db, source)
    if tracks_res is None:
        return None, 0.0
    offset_s = float(sources.clip_exact_bounds(source)[0]) if sources.is_clipped(source) else 0.0
    return _read_tracks_result(tracks_res), offset_s


def _cache_complete(r: Result) -> bool:
    """Whether `r`'s derived stills directory exists and contains every JPEG listed in its manifest."""
    if r.file is None:
        return False
    folder = derived.path_of(r)
    if not os.path.isdir(folder):
        return False
    payload: dict[str, Any] = r.payload or {}
    items: list[dict[str, Any]] = list(payload.get("stills") or [])
    return all(os.path.isfile(os.path.join(folder, str(it["name"]))) for it in items)


def key_for(source: Source) -> str:
    """The cache key for `source`'s raw file stills (keyed on `source.sha256`, shared across projects & clips)."""
    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet: its stills wait for the hash job")
    return results.cache_key(KIND, [source.sha256], PRODUCER, PARAMETERS)


def current(db: Session, source: Source) -> Result | None:
    """The current stills result for `source`, or a matching hash-keyed result from another source of the same file."""
    own = results.current(db, source, KIND)
    if own:
        return own[0]
    if source.sha256 is not None:
        return results.find(db, key_for(source))
    return None


def extract(db: Session, source: Source, *, job_id: int | None = None) -> tuple[Result, bool]:
    """Extract (or reuse by file hash) sharp, pan-aware, face-prioritised stills for `source`.

    Always operates on the raw underlying video file (`source.path`, keyed by `source.sha256`) so multiple projects or
    clipped sub-sources sharing the same video file reuse one extraction without duplicating work or files on disk.
    """
    if sources.kind(source) != "video":
        raise ValueError(f"{source.name} is not a video: stills are extracted from video footage")
    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet: its stills wait for the hash job")

    key = key_for(source)
    found = results.find(db, key)
    if found is not None and _cache_complete(found):
        if found.source_id == source.id:
            return found, False
        row, _ = results.record(
            db,
            source,
            KIND,
            PRODUCER,
            inputs=[source.sha256],
            parameters=PARAMETERS,
            payload=found.payload,
            file=found.file,
            job_id=job_id,
        )
        return row, False

    info = media.Probe.from_json(source.path, source.probe)
    rate = shots.rate_of(source)
    raw_duration = float(info.duration or source.duration or 0.0)
    src_path = source.path
    src_sha = source.sha256
    rel = os.path.join(derived.folder(key), "stills")
    out_dir = os.path.join(settings.SETTINGS.home(), rel)

    if found is not None:
        # Cache directory or one or more listed JPEGs were cleared: restore the exact frames recorded in the
        # append-only manifest so every listed URL resolves cleanly without drifting from the stored payload.
        found_payload: dict[str, Any] = found.payload or {}
        restore_items: list[dict[str, Any]] = list(found_payload.get("stills") or [])
        restore_frames = [int(it["frame"]) for it in restore_items]
        results.release(db)
        fields = derive.interlacing(src_path, info=info)
        if restore_frames:
            derive.frames(
                src_path,
                out_dir,
                restore_frames,
                height=STILL_HEIGHT,
                quality=STILL_QUALITY,
                interlace=fields,
                info=info,
            )
        if found.source_id == source.id:
            return found, True
        row, _ = results.record(
            db,
            source,
            KIND,
            PRODUCER,
            inputs=[src_sha],
            parameters=PARAMETERS,
            payload=found.payload,
            file=found.file,
            job_id=job_id,
        )
        return row, True

    tracks_payload, face_offset_s = _load_face_tracks(db, source)
    shot_bounds = _load_shot_bounds(db, source)

    results.release(db)
    fields = derive.interlacing(src_path, info=info)
    samples = scan_video(src_path, info, rate, interlace=fields)
    samples, total_tracks = attach_faces(samples, tracks_payload, time_offset_s=face_offset_s)
    selected = select_stills(samples, raw_duration, shot_bounds=shot_bounds, total_tracks=total_tracks)
    frame_numbers = [s.frame for s in selected]
    made = (
        derive.frames(
            src_path,
            out_dir,
            frame_numbers,
            height=STILL_HEIGHT,
            quality=STILL_QUALITY,
            interlace=fields,
            info=info,
        )
        if frame_numbers
        else []
    )
    by_frame = {f.number: os.path.basename(f.path) for f in made}
    stills_payload = [
        {
            "frame": s.frame,
            "time": mediatime.text(rate.time_of(s.frame)),
            "seconds": round(float(rate.time_of(s.frame)), 4),
            "name": by_frame[s.frame],
            "sharpness": s.sharpness,
            "faces": s.faces,
            "reason": s.reason,
        }
        for s in selected
        if s.frame in by_frame
    ]
    payload: dict[str, Any] = {
        "rate": mediatime.text(rate.fps),
        "duration": round(raw_duration, 4),
        "min_per_minute": MIN_PER_MINUTE,
        "max_per_minute": MAX_PER_MINUTE,
        "target_overlap": TARGET_OVERLAP,
        "stills": stills_payload,
    }
    return results.record(
        db,
        source,
        KIND,
        PRODUCER,
        inputs=[src_sha],
        parameters=PARAMETERS,
        payload=payload,
        file=rel,
        job_id=job_id,
    )


def _in_source_range(source: Source, item: dict[str, Any]) -> bool:
    """Whether a raw-file still entry falls within `source`'s `[clip_start, clip_end]` bounds."""
    if not sources.is_clipped(source):
        return True
    rate = sources.video_rate(source)
    if rate is not None:
        sf, ef = sources.clip_frame_bounds(source)
        frame = int(item["frame"])
        return frame >= sf and (ef is None or frame < ef)
    start_s, end_s = sources.clip_bounds(source)
    sec = float(item["seconds"])
    return sec >= start_s and (end_s is None or sec < end_s)


def for_source(db: Session, source: Source) -> SourceStills:
    """Return `source`'s extracted stills filtered to `[clip_start, clip_end]` with clip-relative timestamps."""
    res = current(db, source)
    if res is None:
        return SourceStills(
            ready=False,
            source_id=source.id,
            duration=source.duration,
            clip_start=source.clip_start,
            clip_end=source.clip_end,
            total_in_file=0,
            stills=[],
        )
    all_items: list[dict[str, Any]] = list(res.payload.get("stills") or [])
    clip_start_f, _ = sources.clip_exact_bounds(source)
    clip_start_s = float(clip_start_f)
    ver = res.cache_key[:8]
    visible: list[StillItem] = []
    for item in all_items:
        if not _in_source_range(source, item):
            continue
        file_t = float(item["seconds"])
        rel_t = round(max(0.0, file_t - clip_start_s), 3)
        name = str(item["name"])
        reason_raw = str(item.get("reason", "coverage"))
        reason: StillReason = (
            reason_raw if reason_raw in ("cut", "pan", "action", "coverage") else "coverage"  # type: ignore[assignment]
        )
        visible.append(
            StillItem(
                frame=int(item["frame"]),
                time=rel_t,
                file_time=round(file_t, 3),
                url=f"/api/sources/{source.id}/stills/{name}?v={ver}",
                sharpness=float(item.get("sharpness", 0.0)),
                faces=int(item.get("faces", 0)),
                reason=reason,
            )
        )
    return SourceStills(
        ready=True,
        source_id=source.id,
        duration=source.duration,
        clip_start=source.clip_start,
        clip_end=source.clip_end,
        total_in_file=len(all_items),
        stills=visible,
    )


def still_file(db: Session, source: Source, name: str) -> str:
    """Absolute path to one extracted still JPEG of `source` (verified in range and listed in the stored result)."""
    res = current(db, source)
    if res is None:
        raise KeyError(f"{source.name} has no stills yet")
    items: list[dict[str, Any]] = list(res.payload.get("stills") or [])
    match = next((it for it in items if str(it["name"]) == name and _in_source_range(source, it)), None)
    if match is None:
        raise KeyError(f"{source.name} has no still {name!r}")
    path = os.path.join(derived.path_of(res), name)
    if not os.path.isfile(path):
        raise KeyError(f"still file for {source.name} is missing on disk")
    return path
