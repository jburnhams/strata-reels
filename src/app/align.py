# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false
"""Align timeline clips to a reference audio track using complementary local signals:

1. **GCC-PHAT** (bandpassed 150-4000 Hz waveform phase-normalized cross-correlation): locks to +/-1-5 ms whenever the
   reference track is audible in the room mic, even faintly under singing or instruments.
2. **12-bin Chroma (CENS)** (pitch-class melody/chord cross-correlation): timbre-invariant fallback for headphone
   recordings or pure live singing/instruments, weighted by `sqrt(overlap)` to avoid short-edge false peaks.
3. **Transcript word-bigram matching**: cross-checks singing clips and acts as a fallback when both tracks have
   transcribed lyrics.

Each clip is aligned independently with whichever signal locks cleanly; if aligned clips start before the reference
track (pre-roll), the whole timeline is shifted right so the earliest shot starts at `0:00` without trimming."""

from __future__ import annotations

import concurrent.futures
import copy
import logging
import subprocess
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray
from pydantic import Field
from sqlalchemy.orm import Session
from strata_python import media, mediatime
from strata_python.contracts import ApiModel

from app import results, speech, timeline_doc, timelines
from app.models import Project, Source

log = logging.getLogger(__name__)

SR = 16000
HOP = 320  # 20 ms -> 50 Hz feature frame rate
DECODE_TIMEOUT_S = 60.0
MAX_ANALYSE_S = 600.0  # cap analysed audio per shot so long tapes stay bounded in memory & latency
Method = Literal["gcc-phat", "chroma", "transcript", "unchanged"]

# Confidence thresholds (validated on multi-clip Jingle Bells singing + instrumental recordings).
GCC_MIN_SNR = 10.0
GCC_MIN_RATIO = 1.5
CHROMA_MIN_Z = 5.5
CHROMA_MIN_RATIO = 1.25
TRANSCRIPT_MIN_MATCHES = 4


class AlignmentOut(ApiModel):
    """How one shot on the timeline was aligned to the reference track."""

    shot_id: str
    source_id: int
    source_name: str
    offset_s: float = Field(description="seconds the clip starts relative to the reference track (negative = pre-roll)")
    method: Method
    confidence: float = Field(
        description="signal strength (SNR for gcc-phat, z-score for chroma, matches for transcript)"
    )
    applied: bool
    speed: float = 1.0
    drift_ppm: float = 0.0
    sync_points_count: int = 0
    detail: str | None = None


class AlignTimelineOut(ApiModel):
    """The updated timeline after aligning clips to a reference track, plus per-clip alignment details."""

    timeline: timelines.TimelineOut
    reference_shot_id: str
    reference_source_name: str
    shift_s: float = Field(description="seconds the whole timeline was shifted right to preserve pre-roll")
    alignments: list[AlignmentOut]


def _next_pow2(n: int) -> int:
    return 1 << (max(1, n) - 1).bit_length()


def decode_audio(
    path: str,
    *,
    start: float = 0.0,
    duration: float | None = None,
    sr: int = SR,
    timeout: float = DECODE_TIMEOUT_S,
    max_duration: float | None = MAX_ANALYSE_S,
) -> NDArray[np.float32]:
    """Decode mono float32 PCM from `path` using ffmpeg (bounded to `max_duration` seconds and `timeout`)."""
    cmd: list[str] = [media.tool("ffmpeg"), "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.4f}"]
    cmd += ["-i", path]
    limit = duration
    if max_duration is not None and max_duration > 0:
        limit = max_duration if limit is None or limit <= 0 else min(limit, max_duration)
    if limit is not None and limit > 0:
        cmd += ["-t", f"{limit:.4f}"]
    cmd += ["-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1"]
    raw = subprocess.check_output(cmd, timeout=timeout)  # noqa: S603 - fixed ffmpeg argv with source path
    return np.frombuffer(raw, dtype=np.float32).copy()


def _gcc_phat(
    ref: NDArray[np.float32],
    clip: NDArray[np.float32],
    *,
    sr: int = SR,
    lo_hz: float = 150.0,
    hi_hz: float = 4000.0,
) -> tuple[float, float, float]:
    """Return `(offset_s, best_snr, second_snr)` where `ref_time ≈ clip_time + offset_s`."""
    if len(ref) < sr or len(clip) < sr:
        return 0.0, 0.0, 0.0
    n = _next_pow2(len(ref) + len(clip) - 1)
    r_fft = np.fft.rfft(ref.astype(np.float64), n=n)
    c_fft = np.fft.rfft(clip.astype(np.float64), n=n)
    freqs = np.fft.rfftfreq(n, d=1.0 / sr)
    band = (freqs >= lo_hz) & (freqs <= hi_hz)
    cross = np.zeros_like(r_fft)
    cross[band] = r_fft[band] * np.conj(c_fft[band])
    mag = np.abs(cross)
    med = float(np.median(mag[band])) if np.any(band) else 0.0
    norm = np.zeros_like(cross)
    norm[band] = cross[band] / (mag[band] + 1e-8 * med + 1e-12)
    cc = np.fft.irfft(norm, n=n)

    pos = cc[: len(ref)]
    neg = cc[n - len(clip) + 1 :]
    full = np.concatenate([neg, pos])
    lags = np.arange(-(len(clip) - 1), len(ref), dtype=np.float64) / sr

    min_ov = min(10.0, min(len(ref), len(clip)) / sr * 0.5)
    valid = (lags >= -(len(clip) / sr - min_ov)) & (lags <= (len(ref) / sr - min_ov))
    if not np.any(valid):
        return 0.0, 0.0, 0.0
    vals = full[valid]
    lags_v = lags[valid]
    std = float(np.std(vals)) + 1e-12
    idx = int(np.argmax(vals))
    best_lag = float(lags_v[idx])
    best_snr = float(vals[idx] / std)

    guard = int(sr * 1.0)
    masked = vals.copy()
    masked[max(0, idx - guard) : min(len(masked), idx + guard)] = -np.inf
    second_snr = float(np.max(masked) / std) if np.any(np.isfinite(masked)) else 0.0
    return best_lag, best_snr, max(second_snr, 1e-6)


def _gcc_phat_local(
    ref: NDArray[np.float32],
    clip: NDArray[np.float32],
    *,
    sr: int = SR,
    max_lag_s: float = 0.45,
) -> tuple[float, float]:
    """Bandpassed GCC-PHAT restricted to `±max_lag_s`. Returns `(offset_s, snr)` where `ref_time ≈ clip_time + offset_s`."""
    n = _next_pow2(len(ref) + len(clip) - 1)
    r_fft = np.fft.rfft(ref.astype(np.float64), n=n)
    c_fft = np.fft.rfft(clip.astype(np.float64), n=n)
    freqs = np.fft.rfftfreq(n, d=1.0 / sr)
    band = (freqs >= 150.0) & (freqs <= 4000.0)
    cross = np.zeros_like(r_fft)
    cross[band] = r_fft[band] * np.conj(c_fft[band])
    cross[band] /= np.abs(cross[band]) + 1e-12
    cc = np.fft.irfft(cross, n=n)
    ml = min(round(max_lag_s * sr), n // 2 - 1)
    seg = np.concatenate([cc[n - ml :], cc[: ml + 1]])
    idx = int(np.argmax(seg))
    peak = float(seg[idx])
    med = float(np.median(np.abs(seg))) + 1e-12
    mad = float(np.median(np.abs(seg - med))) + 1e-12
    return float((idx - ml) / sr), float(peak / (1.4826 * mad))


def _env_lag_local(
    ref: NDArray[np.float32],
    clip: NDArray[np.float32],
    *,
    sr: int = SR,
    max_lag_s: float = 0.40,
    hop: int = 128,
) -> tuple[float, float]:
    """Log-energy envelope lag restricted to `±max_lag_s`. Returns `(offset_s, corr)` where `ref_time ≈ clip_time + offset_s`."""
    n_r = (len(ref) // hop) * hop
    n_c = (len(clip) // hop) * hop
    if n_r < hop * 8 or n_c < hop * 8:
        return 0.0, 0.0
    er = np.log1p(np.sqrt(np.mean(ref[:n_r].reshape(-1, hop) ** 2, axis=1)) * 100.0)
    ec = np.log1p(np.sqrt(np.mean(clip[:n_c].reshape(-1, hop) ** 2, axis=1)) * 100.0)
    er = er - float(er.mean())
    ec = ec - float(ec.mean())
    er /= float(np.linalg.norm(er)) + 1e-12
    ec /= float(np.linalg.norm(ec)) + 1e-12
    length = min(len(er), len(ec))
    ml = min(round(max_lag_s * sr / hop), length // 3)
    best_c, best_lag = -1.0, 0
    for lag in range(-ml, ml + 1):
        # lag > 0 means ref_time = clip_time + lag (ref[lag:] matches clip[:-lag])
        a_r, b_r = max(0, lag), length + min(0, lag)
        a_c, b_c = max(0, -lag), length - max(0, lag)
        c = float(np.dot(er[a_r:b_r], ec[a_c:b_c]))
        if c > best_c:
            best_c, best_lag = c, lag
    return float(best_lag * hop / sr), best_c


def measure_sync_curve(
    ref: NDArray[np.float32],
    clip: NDArray[np.float32],
    *,
    sr: int = SR,
    window_s: float = 6.0,
    step_s: float = 4.0,
) -> tuple[float, float, float, list[list[float]]]:
    """Measure multi-point sync offsets across the overlapping `ref` and `clip` arrays.

    Returns `(intercept_s, speed, drift_ppm, sync_points)` where:
    - `intercept_s` refines the start offset at `t=0`,
    - `speed` is the global playback speed multiplier (`1.0` when drift is negligible or low-confidence;
      `1.0 / (1.0 + slope)` when a linear crystal drift `>= 100 ppm` is reliably detected across `>= 25 s`),
    - `drift_ppm` is the measured linear slope in parts per million,
    - `sync_points` is `[[t_s, residual_offset_s], ...]` of inlier sync anchors for piecewise fine-sync.
    """
    dur = min(len(ref), len(clip)) / sr
    if dur < window_s + 2.0:
        return 0.0, 1.0, 0.0, []
    pts: list[tuple[float, float]] = []
    t0 = 0.0
    while t0 + window_s <= dur:
        i0, i1 = round(t0 * sr), round((t0 + window_s) * sr)
        r_w, c_w = ref[i0:i1], clip[i0:i1]
        off, snr = _gcc_phat_local(r_w, c_w, sr=sr)
        if snr >= 7.0:
            pts.append((t0 + 0.5 * window_s, off))
        else:
            e_off, corr = _env_lag_local(r_w, c_w, sr=sr)
            if corr >= 0.45:
                pts.append((t0 + 0.5 * window_s, e_off))
        t0 += step_s

    if len(pts) < 3:
        return 0.0, 1.0, 0.0, [[round(t, 2), round(o, 4)] for t, o in pts]

    slopes = [
        (pts[j][1] - pts[i][1]) / (pts[j][0] - pts[i][0])
        for i in range(len(pts))
        for j in range(i + 1, len(pts))
        if pts[j][0] - pts[i][0] >= 15.0
    ]
    slope = float(np.median(slopes)) if slopes else 0.0
    intercept = float(np.median([y - slope * x for x, y in pts]))
    inliers = [(x, y) for x, y in pts if abs(y - (intercept + slope * x)) <= 0.04]
    if len(inliers) >= 3:
        slopes2 = [
            (inliers[j][1] - inliers[i][1]) / (inliers[j][0] - inliers[i][0])
            for i in range(len(inliers))
            for j in range(i + 1, len(inliers))
            if inliers[j][0] - inliers[i][0] >= 15.0
        ]
        if slopes2:
            slope = float(np.median(slopes2))
            intercept = float(np.median([y - slope * x for x, y in inliers]))

    res = [y - (intercept + slope * x) for x, y in inliers]
    med_res = float(np.median([abs(r) for r in res])) if res else 1.0
    span = (inliers[-1][0] - inliers[0][0]) if len(inliers) >= 2 else 0.0
    drift_ppm = round(slope * 1e6, 1)
    apply_speed = len(inliers) >= 3 and span >= 25.0 and 100.0 <= abs(drift_ppm) <= 20000.0 and med_res <= 0.025
    speed = round(1.0 / (1.0 + slope), 6) if apply_speed else 1.0
    applied_slope = slope if apply_speed else 0.0
    applied_intercept = intercept if abs(intercept) <= 0.25 and med_res <= 0.025 else 0.0
    sync_points = [[round(x, 2), round(y - (applied_intercept + applied_slope * x), 4)] for x, y in inliers]
    return applied_intercept, speed, drift_ppm, sync_points


def _chroma_cens(x: NDArray[np.float32], *, sr: int = SR, n_fft: int = 4096, hop: int = HOP) -> NDArray[np.float64]:
    """12-bin pitch-class chroma `[12, T]` (65-2100 Hz), log-compressed, smoothed, and L2-normalized."""
    if len(x) < n_fft:
        return np.zeros((12, 0), dtype=np.float64)
    frames = np.lib.stride_tricks.sliding_window_view(x.astype(np.float64), n_fft)[::hop]
    win = np.hanning(n_fft)
    spec = np.fft.rfft(frames * win[None, :], axis=1)
    power = (spec.real**2 + spec.imag**2).T  # [freq, T]

    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    mask = (freqs >= 65.0) & (freqs <= 2100.0)
    f_sel = freqs[mask]
    p_sel = power[mask]
    midi = 69.0 + 12.0 * np.log2(f_sel / 440.0)
    pc = np.mod(np.round(midi).astype(int), 12)
    chroma = np.zeros((12, p_sel.shape[1]), dtype=np.float64)
    for b in range(12):
        bins = pc == b
        if np.any(bins):
            chroma[b] = p_sel[bins].sum(axis=0)

    scale = float(np.mean(chroma)) + 1e-12
    chroma = np.log1p(10.0 * chroma / scale)
    smooth = np.hanning(13)
    smooth /= smooth.sum()
    for b in range(12):
        chroma[b] = np.convolve(chroma[b], smooth, mode="same")
    chroma -= chroma.mean(axis=0, keepdims=True)
    norms = np.linalg.norm(chroma, axis=0, keepdims=True) + 1e-8
    return chroma / norms


def _align_chroma(
    ref_c: NDArray[np.float64], clip_c: NDArray[np.float64], *, fps: float = SR / HOP
) -> tuple[float, float, float]:
    """Cross-correlate 12-bin chroma features, weighted by `sqrt(overlap)` to suppress short-edge artifacts."""
    tr, tc = ref_c.shape[1], clip_c.shape[1]
    if tr < 10 or tc < 10:
        return 0.0, 0.0, 0.0
    r = ref_c - ref_c.mean(axis=1, keepdims=True)
    c = clip_c - clip_c.mean(axis=1, keepdims=True)
    n = _next_pow2(tr + tc - 1)
    cc_sum = np.zeros(n, dtype=np.float64)
    for b in range(12):
        cc_sum += np.fft.irfft(np.fft.rfft(r[b], n=n) * np.conj(np.fft.rfft(c[b], n=n)), n=n)
    pos = cc_sum[:tr]
    neg = cc_sum[n - tc + 1 :]
    full = np.concatenate([neg, pos])
    lags_f = np.arange(-(tc - 1), tr, dtype=np.float64)
    ov = np.minimum(tr, lags_f + tc) - np.maximum(0.0, lags_f)
    min_ov_f = fps * min(15.0, (min(tr, tc) / fps) * 0.5)
    valid = ov >= min_ov_f
    if not np.any(valid):
        return 0.0, 0.0, 0.0
    # Divide by sqrt(ov) rather than ov so full-length matches beat noisy short-edge overlaps.
    vals = full[valid] / (np.sqrt(ov[valid]) * 12.0)
    mean, std = float(np.mean(vals)), float(np.std(vals)) + 1e-12
    z = (vals - mean) / std
    lags_s = lags_f[valid] / fps
    idx = int(np.argmax(z))
    best_lag = float(lags_s[idx])
    best_z = float(z[idx])
    guard = int(fps * 1.5)
    masked = z.copy()
    masked[max(0, idx - guard) : min(len(masked), idx + guard)] = -np.inf
    second_z = float(np.max(masked)) if np.any(np.isfinite(masked)) else 0.0
    return best_lag, best_z, max(second_z, 1e-6)


def _align_transcript(
    ref_segments: Sequence[Mapping[str, Any]], clip_segments: Sequence[Mapping[str, Any]]
) -> tuple[float | None, int]:
    """Match shared word bigrams between two transcripts and return `(median_offset_s, cluster_size)`."""

    def words_of(segs: Sequence[Mapping[str, Any]]) -> list[tuple[str, float]]:
        out: list[tuple[str, float]] = []
        for s in segs:
            if s.get("doubtful"):
                continue
            for w in s.get("words") or ():
                tok = "".join(ch for ch in str(w.get("word") or "").lower() if ch.isalnum())
                if tok:
                    out.append((tok, float(w["start"])))
        return out

    rw = words_of(ref_segments)
    cw = words_of(clip_segments)
    if len(rw) < 2 or len(cw) < 2:
        return None, 0
    ref_bi: dict[tuple[str, str], list[float]] = {}
    for i in range(len(rw) - 1):
        ref_bi.setdefault((rw[i][0], rw[i + 1][0]), []).append(rw[i][1])
    deltas: list[float] = []
    for i in range(len(cw) - 1):
        key = (cw[i][0], cw[i + 1][0])
        if key in ref_bi:
            for rt in ref_bi[key]:
                deltas.append(rt - cw[i][1])
    if not deltas:
        return None, 0
    best_cluster: list[float] = []
    for d in deltas:
        cl = [x for x in deltas if abs(x - d) <= 1.5]
        if len(cl) > len(best_cluster):
            best_cluster = cl
    return float(np.median(best_cluster)), len(best_cluster)


def align_pair(
    ref_pcm: NDArray[np.float32],
    clip_pcm: NDArray[np.float32],
    *,
    ref_chroma: NDArray[np.float64] | None = None,
    ref_segments: Sequence[Mapping[str, Any]] = (),
    clip_segments: Sequence[Mapping[str, Any]] = (),
    sr: int = SR,
) -> tuple[float, Method, float, bool, str | None]:
    """Find `(offset_s, method, confidence, applied, detail)` aligning `clip_pcm` onto `ref_pcm`."""
    g_lag, g_snr, g_second = _gcc_phat(ref_pcm, clip_pcm, sr=sr)
    if g_snr >= GCC_MIN_SNR and g_snr / g_second >= GCC_MIN_RATIO:
        return round(g_lag, 3), "gcc-phat", round(g_snr, 1), True, None

    rc = _chroma_cens(ref_pcm, sr=sr) if ref_chroma is None else ref_chroma
    cc = _chroma_cens(clip_pcm, sr=sr)
    ch_lag, ch_z, ch_second = _align_chroma(rc, cc, fps=sr / HOP)
    tr_lag, tr_hits = _align_transcript(ref_segments, clip_segments)

    agrees_with_transcript = tr_lag is not None and tr_hits >= TRANSCRIPT_MIN_MATCHES and abs(ch_lag - tr_lag) <= 1.5
    if ch_z >= CHROMA_MIN_Z and (ch_z / max(ch_second, 1.0) >= CHROMA_MIN_RATIO or agrees_with_transcript):
        return round(ch_lag, 3), "chroma", round(ch_z, 2), True, None

    if tr_lag is not None and tr_hits >= TRANSCRIPT_MIN_MATCHES:
        return round(tr_lag, 3), "transcript", float(tr_hits), True, None

    return 0.0, "unchanged", round(max(g_snr, ch_z), 2), False, "no confident audio match found"


def _segments_in(db: Session, source: Source, start: float, end: float) -> list[dict[str, Any]]:
    """Transcript segments overlapping `[start, end)`, shifted so `start` becomes 0."""
    res = speech.current(db, source)
    if res is None:
        return []
    out: list[dict[str, Any]] = []
    for seg in res.payload.get("segments") or ():
        if seg.get("doubtful") or float(seg.get("end", 0)) <= start or float(seg.get("start", 0)) >= end:
            continue
        words = [
            {**w, "start": float(w["start"]) - start, "end": float(w["end"]) - start}
            for w in (seg.get("words") or ())
            if float(w.get("end", 0)) > start and float(w.get("start", 0)) < end
        ]
        out.append({**seg, "start": float(seg["start"]) - start, "end": float(seg["end"]) - start, "words": words})
    return out


def _shift_filter_cluster(doc: dict[str, Any], cluster: list[dict[str, Any]], delta: Fraction) -> bool:
    """Shift a linked-filter cluster by a single clamped `delta` so link spacing holds, refreshing `attach.offset`."""
    clamped = max(delta, -min(mediatime.rational(item["at"]) for item in cluster))
    changed = False
    for item in cluster:
        old_at = mediatime.rational(item["at"])
        new_at = old_at + clamped
        if new_at != old_at:
            item["at"] = mediatime.text(new_at)
            changed = True
        attach = item.get("attach")
        if attach is not None:
            shot_at = mediatime.rational(timeline_doc.by_id(doc, attach["shot"])["at"])
            new_off = mediatime.text(new_at - shot_at)
            if attach.get("offset") != new_off:
                attach["offset"] = new_off
                changed = True
    return changed


def _move_filters_after_align(doc: dict[str, Any], shot_deltas: Mapping[str, Fraction], shift: Fraction) -> bool:
    """Move all filters after alignment, preserving linked-filter clusters and nudging any overlapping cameras."""
    filters = doc.get("filters", [])
    if not filters:
        return False
    changed = False
    seen: set[str] = set()
    for f in filters:
        if f["id"] in seen:
            continue
        cluster = timeline_doc._linked(doc, f)  # pyright: ignore[reportPrivateUsage]
        for item in cluster:
            seen.add(item["id"])
        ordered = sorted(cluster, key=lambda x: (mediatime.rational(x["at"]), str(x["id"])))
        attached_deltas = [shot_deltas[x["attach"]["shot"]] for x in ordered if x.get("attach") is not None]
        delta = attached_deltas[0] if attached_deltas else shift
        if _shift_filter_cluster(doc, cluster, delta):
            changed = True

    # Resolve any camera-filter overlaps introduced by moving attached cameras together so `check()` succeeds.
    remaining = [f for f in filters if f["kind"] == "camera"]
    prev_end: Fraction | None = None
    while remaining:
        remaining.sort(key=lambda x: (mediatime.rational(x["at"]), str(x["id"])))
        cam = remaining.pop(0)
        cur_at = mediatime.rational(cam["at"])
        if prev_end is not None and cur_at < prev_end:
            cluster = timeline_doc._linked(doc, cam)  # pyright: ignore[reportPrivateUsage]
            if _shift_filter_cluster(doc, cluster, prev_end - cur_at):
                changed = True
            cur_at = mediatime.rational(cam["at"])
        prev_end = cur_at + mediatime.rational(cam["length"])
    return changed


def align_timeline(
    db: Session,
    project: Project,
    base: int | None,
    *,
    reference_shot_id: str,
    author: str,
) -> AlignTimelineOut:
    """Align every other shot on the project's timeline to `reference_shot_id`, shifting the whole timeline right if
    needed so pre-roll before the reference track is preserved starting at `0:00`."""
    current = timelines.head(db, project)
    timelines._stale(current, base)  # pyright: ignore[reportPrivateUsage]
    if current is None or not current.doc["shots"]:
        raise ValueError("the timeline has no shots to align")
    doc = copy.deepcopy(current.doc)
    ref_shot = timeline_doc.by_id(doc, reference_shot_id)
    ref_source = db.get(Source, ref_shot["source_id"])
    if ref_source is None:
        raise KeyError(f"there is no source {ref_shot['source_id']}")

    ref_path = ref_source.path
    ref_name = ref_source.name
    ref_clip_off = ref_source.clip_start or 0.0
    ref_start = float(mediatime.rational(ref_shot["start"]))
    ref_end = float(mediatime.rational(ref_shot["end"]))
    ref_at = mediatime.rational(ref_shot["at"])
    ref_segments = _segments_in(db, ref_source, ref_start, min(ref_end, ref_start + MAX_ANALYSE_S))

    group_of: dict[str, dict[str, Any]] = {}
    for g in doc.get("groups", []):
        if len(g["members"]) > 1:
            for m in g["members"]:
                group_of[m] = g
    ref_group_members: set[str] = (
        set(group_of[reference_shot_id]["members"]) if reference_shot_id in group_of else set()
    )

    # Capture plain values before releasing the DB session so ffmpeg/FFT never holds a connection.
    targets: list[tuple[dict[str, Any], int, str, str, float, float, list[dict[str, Any]]]] = []
    fixed_alignments: list[AlignmentOut] = []
    for s in doc["shots"]:
        if s["id"] == reference_shot_id:
            continue
        src = db.get(Source, s["source_id"])
        if src is None:
            continue
        if s["id"] in ref_group_members:
            fixed_alignments.append(
                AlignmentOut(
                    shot_id=s["id"],
                    source_id=src.id,
                    source_name=src.name,
                    offset_s=round(float(mediatime.rational(s["at"]) - ref_at), 3),
                    method="unchanged",
                    confidence=0.0,
                    applied=False,
                    detail="grouped with reference track",
                )
            )
            continue
        st = float(mediatime.rational(s["start"]))
        en = float(mediatime.rational(s["end"]))
        src_clip_off = src.clip_start or 0.0
        targets.append(
            (
                s,
                src.id,
                src.name,
                src.path,
                st + src_clip_off,
                en - st,
                _segments_in(db, src, st, min(en, st + MAX_ANALYSE_S)),
            )
        )

    if not targets and not fixed_alignments:
        raise ValueError("add at least one other clip to align to the reference track")

    results.release(db)

    results_list: list[tuple[dict[str, Any], AlignmentOut, list[list[float]]]] = []
    if targets:
        ref_pcm = decode_audio(ref_path, start=ref_start + ref_clip_off, duration=ref_end - ref_start)
        ref_chroma = _chroma_cens(ref_pcm)

        def _align_one(
            item: tuple[dict[str, Any], int, str, str, float, float, list[dict[str, Any]]],
        ) -> tuple[dict[str, Any], AlignmentOut, list[list[float]]]:
            shot, src_id, src_name, src_path, file_st, dur, segs = item
            try:
                pcm = decode_audio(src_path, start=file_st, duration=dur)
                offset_s, method, conf, applied, detail = align_pair(
                    ref_pcm, pcm, ref_chroma=ref_chroma, ref_segments=ref_segments, clip_segments=segs
                )
                speed, drift_ppm, sync_pts = 1.0, 0.0, []
                if applied:
                    # Slice overlapping ref & clip audio at the coarse offset and measure multi-point sync curve.
                    c_off = max(0, round(-offset_s * SR))
                    r_off = max(0, round(offset_s * SR))
                    if c_off < len(pcm) and r_off < len(ref_pcm):
                        ic, speed, drift_ppm, sync_pts = measure_sync_curve(ref_pcm[r_off:], pcm[c_off:], sr=SR)
                        offset_s = round(offset_s + ic, 3)
            except Exception as exc:
                log.warning("alignment failed for shot %s (%s): %s", shot["id"], src_name, exc)
                return (
                    shot,
                    AlignmentOut(
                        shot_id=shot["id"],
                        source_id=src_id,
                        source_name=src_name,
                        offset_s=0.0,
                        method="unchanged",
                        confidence=0.0,
                        applied=False,
                        detail=str(exc),
                    ),
                    [],
                )
            return (
                shot,
                AlignmentOut(
                    shot_id=shot["id"],
                    source_id=src_id,
                    source_name=src_name,
                    offset_s=offset_s,
                    method=method,
                    confidence=conf,
                    applied=applied,
                    speed=speed,
                    drift_ppm=drift_ppm,
                    sync_points_count=len(sync_pts),
                    detail=detail,
                ),
                sync_pts,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
            results_list = [fut.result() for fut in [pool.submit(_align_one, t) for t in targets]]

    # Compute desired timeline positions (may be negative for pre-roll before the reference track).
    # Keep the reference shot's exact rational position so it never drifts sub-frame on repeated runs.
    desired_at: dict[str, Fraction] = {reference_shot_id: ref_at}
    align_by_shot: dict[str, AlignmentOut] = {a.shot_id: a for a in fixed_alignments}
    sync_by_shot: dict[str, tuple[float, list[list[float]]]] = {}
    for shot in doc["shots"]:
        if shot["id"] in ref_group_members and shot["id"] != reference_shot_id:
            desired_at[shot["id"]] = mediatime.rational(shot["at"])
    for shot, res, sync_pts in results_list:
        align_by_shot[shot["id"]] = res
        if res.applied:
            desired_at[shot["id"]] = ref_at + Fraction(str(round(res.offset_s, 3)))
            sync_by_shot[shot["id"]] = (res.speed, sync_pts)
        else:
            desired_at[shot["id"]] = mediatime.rational(shot["at"])

    # Keep grouped shots together: align each multi-shot group as a unit from its highest-confidence match.
    shot_by_id = {s["id"]: s for s in doc["shots"]}
    for g in doc.get("groups", []):
        members = [m for m in g["members"] if m in shot_by_id]
        if len(members) <= 1 or reference_shot_id in members:
            continue
        matched = [m for m in members if m in align_by_shot and align_by_shot[m].applied]
        if not matched:
            continue
        leader = max(matched, key=lambda m: align_by_shot[m].confidence)
        group_delta = desired_at[leader] - mediatime.rational(shot_by_id[leader]["at"])
        for m in members:
            desired_at[m] = mediatime.rational(shot_by_id[m]["at"]) + group_delta
            if m != leader and m in align_by_shot:
                prev = align_by_shot[m]
                align_by_shot[m] = prev.model_copy(
                    update={
                        "offset_s": round(float(desired_at[m] - ref_at), 3),
                        "applied": True,
                        "detail": f"moved with group {g['name']}",
                    }
                )

    alignments = [align_by_shot[s["id"]] for s in doc["shots"] if s["id"] in align_by_shot]

    min_at = min(desired_at.values())
    shift = -min_at if min_at < 0 else Fraction(0)

    # Apply shifted positions, speed, and multi-point sync anchors to shots.
    shot_deltas: dict[str, Fraction] = {}
    sync_changed = False
    for s in doc["shots"]:
        old_at = mediatime.rational(s["at"])
        new_at = desired_at.get(s["id"], old_at) + shift
        s["at"] = mediatime.text(new_at)
        shot_deltas[s["id"]] = new_at - old_at
        if s["id"] in sync_by_shot:
            spd, pts = sync_by_shot[s["id"]]
            old_spd = float(s.get("speed") or 1.0)
            if abs(spd - 1.0) >= 1e-4:
                s["speed"] = spd
            else:
                s.pop("speed", None)
            if pts:
                s["sync_points"] = pts
            else:
                s.pop("sync_points", None)
            if abs(spd - old_spd) >= 1e-6 or bool(pts):
                sync_changed = True

    filter_changed = _move_filters_after_align(doc, shot_deltas, shift)

    # Ensure no two shots on the same (domain, lane) overlap after alignment.
    occupied: dict[tuple[str, int], list[tuple[Fraction, Fraction]]] = {}
    lane_changed = False
    for s in sorted(doc["shots"], key=lambda x: (mediatime.rational(x["at"]), str(x["id"]))):
        dom = timeline_doc.shot_domain(s)
        orig_lane = timeline_doc.shot_lane(s)
        lane = orig_lane
        a = mediatime.rational(s["at"])
        b = a + mediatime.rational(s["end"]) - mediatime.rational(s["start"])
        while any(a < eb and b > ea for ea, eb in occupied.get((dom, lane), ())):
            lane += 1
        if lane != orig_lane:
            lane_changed = True
        if lane == 0:
            s.pop("lane", None)
        else:
            s["lane"] = lane
        occupied.setdefault((dom, lane), []).append((a, b))

    prev_sub: dict[str, Any] | None = doc.get("subtract_audio")
    any_applied = any(a.applied for a in alignments)
    sub_changed = False
    if any_applied and (prev_sub is None or prev_sub.get("reference_shot_id") != reference_shot_id):
        doc["subtract_audio"] = {"reference_shot_id": reference_shot_id, "amount": 0.0}
        sub_changed = True

    changed = any(d != 0 for d in shot_deltas.values()) or lane_changed or filter_changed or sync_changed or sub_changed
    if changed:
        timeline_doc._tidy(doc)  # pyright: ignore[reportPrivateUsage]
        applied_count = sum(1 for a in alignments if a.applied)
        label = f"Aligned {applied_count} clip{'s' if applied_count != 1 else ''} to {ref_name}"
        timelines.save(db, project, base, doc, label=label, author=author)
        from app import subtract

        subtract.precompute_all(db, doc, reference_shot_id)
    return AlignTimelineOut(
        timeline=timelines.get(db, project),
        reference_shot_id=reference_shot_id,
        reference_source_name=ref_name,
        shift_s=round(float(shift), 3),
        alignments=alignments,
    )
