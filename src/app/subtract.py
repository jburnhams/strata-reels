# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
"""Reference-guided backing-track splitting for aligned timeline clips and stems.

When multiple videos are aligned to a master audio track (e.g. people singing along to a song playing in the room),
each video (and each of its separated stems) picks up acoustic bleed from the backing track depending on speaker
distance, room reverb, and microphone EQ.

This module decomposes each overlapping track or stem once into two exact additive halves:
- `clean`: the track with the matched backing-track bleed removed (`strength=1.0`), and
- `bleed`: the exact complement (`mic - clean`), so `clean + bleed == mic`.

Because the split does not depend on the user's subtraction percentage `amount` in `[0.0, 1.0]`, both live browser
preview and final timeline renders can mix `clean + (1 - amount) * bleed` in real time with zero reprocessing.

Results are cached as 48 kHz stereo FLAC pairs (`<key>.clean.flac` and `<key>.bleed.flac`) under
`<app-home>/timeline-subtract/`.
"""

import concurrent.futures
import dataclasses
import hashlib
import itertools
import json
import logging
import os
import subprocess
import uuid
from collections.abc import Sequence
from typing import Any

import numpy as np
from numpy.typing import NDArray
from sqlalchemy.orm import Session
from strata_python import media, mediatime

from app import results, settings, stems, timeline_doc
from app.models import Source

SR = 48000
N_FFT = 2048
HOP = 512
VERSION = 2
SUBTRACT_TIMEOUT_S = 180.0
log = logging.getLogger(__name__)


def _stft(x: NDArray[np.float32], n_fft: int, hop: int) -> NDArray[np.complex64]:
    win = np.hanning(n_fft).astype(np.float32)
    n_frames = 1 + max(0, (len(x) - n_fft) // hop)
    if n_frames == 0 or len(x) < n_fft:
        return np.zeros((0, n_fft // 2 + 1), dtype=np.complex64)
    frames = np.lib.stride_tricks.sliding_window_view(x, n_fft)[::hop][:n_frames]
    return np.fft.rfft(frames * win[None, :], axis=1).astype(np.complex64)


def _istft(z: NDArray[np.complex64], n_samples: int, n_fft: int, hop: int) -> NDArray[np.float32]:
    win = np.hanning(n_fft).astype(np.float32)
    frames = np.fft.irfft(z, n=n_fft, axis=1).astype(np.float32) * win[None, :]
    out = np.zeros(n_samples, dtype=np.float32)
    wsum = np.zeros(n_samples, dtype=np.float32)
    w2 = win * win
    for i in range(frames.shape[0]):
        pos = i * hop
        end = min(pos + n_fft, n_samples)
        length = end - pos
        out[pos:end] += frames[i, :length]
        wsum[pos:end] += w2[:length]
    return np.where(wsum > 1e-6, out / np.maximum(wsum, 1e-6), 0.0).astype(np.float32)


def _shift_frames(px: NDArray[np.float32], lag: int) -> NDArray[np.float32]:
    if lag == 0:
        return px
    out = np.zeros_like(px)
    if lag > 0:
        out[lag:] = px[:-lag]
    else:
        out[:lag] = px[-lag:]
    return out


def _best_envelope_lag(py: NDArray[np.float32], px: NDArray[np.float32], max_lag: int) -> int:
    t_frames = py.shape[0]
    em = np.log1p(np.sum(py, axis=1) * 1e3)
    er = np.log1p(np.sum(px, axis=1) * 1e3)
    em_c = em - float(em.mean())
    er_c = er - float(er.mean())
    em_n = em_c / (float(np.linalg.norm(em_c)) + 1e-12)
    er_n = er_c / (float(np.linalg.norm(er_c)) + 1e-12)
    best_lag = 0
    best_c = -1.0
    for lag in range(-max_lag, max_lag + 1):
        a_m, b_m = max(0, lag), t_frames + min(0, lag)
        a_r, b_r = max(0, -lag), t_frames - max(0, lag)
        if b_m - a_m < 4:
            continue
        c = float(np.dot(em_n[a_m:b_m], er_n[a_r:b_r]))
        if c > best_c:
            best_c = c
            best_lag = lag
    return best_lag


def subtract_reference(
    mic: NDArray[np.float32],
    ref: NDArray[np.float32],
    *,
    strength: float,
    sr: int = SR,
    n_fft: int = N_FFT,
    hop: int = HOP,
    sync_points: Sequence[Sequence[float]] | None = None,
) -> tuple[NDArray[np.float32], float]:
    """Suppress backing-track bleed from `ref` inside `mic` by `strength` in `[0.0, 1.0]`.

    Accepts 1D mono `(N,)` or 2D multi-channel `(C, N)` float32 arrays. The Wiener gain mask is estimated from the
    mono mix and applied identically to every channel to preserve stereo imaging. Returns `(cleaned, bleed_fraction)`.
    """
    s = float(np.clip(strength, 0.0, 1.0))
    if s <= 0.0:
        return mic.copy(), 0.0

    is_1d = mic.ndim == 1
    mic_2d = mic[None, :] if is_1d else mic
    ref_mono = ref if ref.ndim == 1 else np.mean(ref, axis=0, dtype=np.float32)
    mic_mono = mic_2d[0] if mic_2d.shape[0] == 1 else np.mean(mic_2d, axis=0, dtype=np.float32)

    n = min(mic_mono.shape[0], ref_mono.shape[0])
    if n < n_fft:
        return mic.copy(), 0.0

    y_mono = _stft(mic_mono[:n], n_fft, hop)
    x_mono = _stft(ref_mono[:n], n_fft, hop)
    t_frames = min(y_mono.shape[0], x_mono.shape[0])
    if t_frames < 4:
        return mic.copy(), 0.0
    y_mono, x_mono = y_mono[:t_frames], x_mono[:t_frames]
    f_bins = y_mono.shape[1]

    py = (np.abs(y_mono) ** 2).astype(np.float32)
    px = (np.abs(x_mono) ** 2).astype(np.float32)

    # 1. Align reference STFT frames to mic STFT frames: piecewise-linear from `sync_points` if provided,
    #    followed by broadband log-energy envelope fine-lag alignment (catching acoustic room delay).
    if sync_points and len(sync_points) >= 2:
        pts_t = np.array([float(p[0]) for p in sync_points], dtype=np.float64)
        pts_off = np.array([float(p[1]) for p in sync_points], dtype=np.float64)
        frame_t = np.arange(t_frames, dtype=np.float64) * (hop / sr)
        shift_f = np.round(np.interp(frame_t, pts_t, pts_off) * (sr / hop)).astype(np.int64)
        src_idx = np.clip(np.arange(t_frames, dtype=np.int64) + shift_f, 0, t_frames - 1)
        px_base = px[src_idx]
        fine_lag = _best_envelope_lag(py, px_base, max(1, round(0.08 * sr / hop)))
        px_al = _shift_frames(px_base, fine_lag)
    else:
        best_lag = _best_envelope_lag(py, px, max(1, round(0.15 * sr / hop)))
        px_al = _shift_frames(px, best_lag)

    # 2. Room reverb decay envelope (~90 ms) on aligned reference power.
    decay = float(np.exp(-hop / (sr * 0.09)))
    px_rev = np.empty_like(px_al)
    px_rev[0] = px_al[0]
    for t in range(1, t_frames):
        px_rev[t] = np.maximum(px_al[t], decay * px_rev[t - 1])

    # 3. Estimate bleed transfer gain H^2(f) across ~24 log-spaced critical bands.
    edges = np.unique(np.concatenate([[0, 1], np.geomspace(2, f_bins, 25).astype(int), [f_bins]]))
    band_centers: list[float] = []
    band_h2: list[float] = []
    for a, b in itertools.pairwise(edges):
        a_i, b_i = int(a), int(b)
        if b_i <= a_i:
            continue
        yb = py[:, a_i:b_i].sum(axis=1)
        xb = px_rev[:, a_i:b_i].sum(axis=1)
        thresh = float(np.percentile(xb, 30)) + 1e-12
        active = xb > thresh
        h2 = 0.0
        if int(np.sum(active)) >= 8:
            ly = np.log1p(yb[active] * 1e4)
            lx = np.log1p(xb[active] * 1e4)
            ly = ly - float(ly.mean())
            lx = lx - float(lx.mean())
            r = float(np.dot(ly, lx) / (float(np.linalg.norm(ly)) * float(np.linalg.norm(lx)) + 1e-12))
            if r > 0.12:
                conf = min(1.0, (r - 0.12) / 0.35)
                mic_active = active & (yb > float(np.percentile(yb, 15)))
                if int(np.sum(mic_active)) >= 6:
                    ratio = float(np.median(yb[mic_active] / (xb[mic_active] + 1e-12)))
                    h2 = conf * ratio
        band_centers.append(0.5 * (a_i + b_i - 1))
        band_h2.append(h2)

    h2_bins = np.interp(np.arange(f_bins, dtype=np.float32), band_centers, band_h2).astype(np.float32)

    # 4. Wiener gain mask scaled by user strength (0..1), smoothed in time and frequency.
    p_bleed = h2_bins[None, :] * px_rev
    bleed_frac = float(np.sum(np.minimum(p_bleed, py)) / (float(np.sum(py)) + 1e-12))

    floor = 1.0 - 0.92 * s
    over = 1.5 * s
    gain = np.clip(1.0 - over * p_bleed / (py + 1e-10), floor, 1.0).astype(np.float32)
    if t_frames >= 3:
        gain[1:-1] = 0.25 * gain[:-2] + 0.5 * gain[1:-1] + 0.25 * gain[2:]
    fk = np.array([0.2, 0.6, 0.2], dtype=np.float32)
    gain = np.apply_along_axis(lambda row: np.convolve(row, fk, mode="same"), 1, gain).astype(np.float32)

    # 5. Apply gain mask to every channel, preserving the first/last hop samples outside the Hann window.
    out_2d = mic_2d.copy()
    for ch in range(mic_2d.shape[0]):
        zc = _stft(mic_2d[ch, :n], n_fft, hop)[:t_frames]
        recon = _istft(zc * gain, n, n_fft, hop)
        edge = min(hop // 2, n // 4)
        out_2d[ch, edge : n - edge] = recon[edge : n - edge]
    return (out_2d[0] if is_1d else out_2d), bleed_frac


def split_reference(
    mic: NDArray[np.float32],
    ref: NDArray[np.float32],
    *,
    sr: int = SR,
    n_fft: int = N_FFT,
    hop: int = HOP,
    sync_points: Sequence[Sequence[float]] | None = None,
) -> tuple[NDArray[np.float32], NDArray[np.float32], float]:
    """Decompose `mic` into `(clean, bleed, bleed_fraction)` where `clean + bleed == mic`."""
    clean, bleed_frac = subtract_reference(mic, ref, strength=1.0, sr=sr, n_fft=n_fft, hop=hop, sync_points=sync_points)
    bleed = (mic - clean).astype(np.float32)
    return clean, bleed, bleed_frac


def decode_stereo(path: str, *, start: float, duration: float, sr: int = SR, speed: float = 1.0) -> NDArray[np.float32]:
    """Decode stereo float32 PCM `(2, N)` from `path` via ffmpeg, optionally applying `atempo=speed`."""
    cmd: list[str] = [media.tool("ffmpeg"), "-nostdin", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.6f}"]
    cmd += ["-t", f"{max(0.01, duration):.6f}", "-i", path, "-vn"]
    if abs(speed - 1.0) >= 1e-5:
        cmd += ["-af", f"atempo={speed:.6f}"]
    cmd += ["-ac", "2", "-ar", str(sr), "-f", "f32le", "pipe:1"]
    raw = subprocess.check_output(cmd, timeout=SUBTRACT_TIMEOUT_S)  # noqa: S603 - fixed ffmpeg argv
    interleaved = np.frombuffer(raw, dtype=np.float32)
    n_frames = len(interleaved) // 2
    if n_frames == 0:
        return np.zeros((2, 0), dtype=np.float32)
    return interleaved[: n_frames * 2].reshape(n_frames, 2).T.copy()


def encode_flac(audio: NDArray[np.float32], dest: str, *, sr: int = SR) -> None:
    """Atomically encode stereo float32 PCM `(2, N)` to a FLAC file at `dest`."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = f"{dest}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}.flac"
    clipped = np.clip(audio, -1.0, 1.0).T.astype(np.float32, copy=False)
    cmd = [
        media.tool("ffmpeg"),
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-f",
        "f32le",
        "-ar",
        str(sr),
        "-ac",
        "2",
        "-i",
        "pipe:0",
        "-c:a",
        "flac",
        tmp,
    ]
    try:
        subprocess.run(cmd, input=clipped.tobytes(), check=True, timeout=SUBTRACT_TIMEOUT_S)  # noqa: S603 - fixed ffmpeg argv
        os.replace(tmp, dest)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def cache_key(
    shot: dict[str, Any],
    shot_src: Source,
    ref: dict[str, Any],
    ref_src: Source,
    *,
    stem: str | None = None,
    stem_sig: str | None = None,
) -> str:
    """Deterministic cache key for one shot (or stem) split into `(clean, bleed)` FLAC halves."""
    payload: dict[str, Any] = {
        "v": VERSION,
        "shot": {
            "fp": shot_src.fingerprint,
            "clip_start": shot_src.clip_start,
            "start": shot["start"],
            "end": shot["end"],
            "at": shot["at"],
            "speed": shot.get("speed", 1.0),
            "sync_points": shot.get("sync_points"),
        },
        "ref": {
            "fp": ref_src.fingerprint,
            "clip_start": ref_src.clip_start,
            "start": ref["start"],
            "end": ref["end"],
            "at": ref["at"],
        },
    }
    if stem is not None:
        payload["stem"] = stem
        payload["stem_sig"] = stem_sig or ""
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@dataclasses.dataclass(frozen=True)
class _Job:
    clean_dest: str
    bleed_dest: str
    key: str
    s_path: str
    s_start: float
    s_dur: float
    s_clip_off: float
    s_speed: float
    s_sync_pts: list[list[float]] | None
    s_at: float
    r_path: str
    r_start: float
    r_clip_off: float
    r_at: float
    ov_a: float
    ov_b: float


def _stem_source(db: Session, shot_src: Source, stem: str) -> tuple[str, str] | None:
    """Resolve `(stem_flac_path, stem_sig)` for `stem` on `shot_src`, or `None` if unavailable."""
    try:
        path = stems.file_path(db, shot_src, stem)
    except KeyError:
        return None
    st = os.stat(path)
    return path, f"{st.st_size}:{st.st_mtime_ns}"


def _plan_job(
    db: Session,
    doc: dict[str, Any],
    shot_id: str,
    ref_shot_id: str,
    *,
    stem: str | None = None,
) -> _Job | None:
    if shot_id == ref_shot_id:
        return None
    shot = timeline_doc.by_id(doc, shot_id)
    ref = timeline_doc.by_id(doc, ref_shot_id)

    s_at = float(mediatime.rational(shot["at"]))
    s_start = float(mediatime.rational(shot["start"]))
    s_end = float(mediatime.rational(shot["end"]))
    s_dur = s_end - s_start

    r_at = float(mediatime.rational(ref["at"]))
    r_start = float(mediatime.rational(ref["start"]))
    r_end = float(mediatime.rational(ref["end"]))
    r_dur = r_end - r_start

    ov_a = max(s_at, r_at)
    ov_b = min(s_at + s_dur, r_at + r_dur)
    if ov_b - ov_a < 0.1:
        return None

    shot_src = db.get(Source, int(shot["source_id"]))
    ref_src = db.get(Source, int(ref["source_id"]))
    if shot_src is None or ref_src is None:
        raise KeyError("source for audio subtraction is gone")
    if media.Probe.from_json(ref_src.path, ref_src.probe).audio is None:
        return None

    stem_sig: str | None = None
    if stem is not None:
        found = _stem_source(db, shot_src, stem)
        if found is None:
            return None
        s_path, stem_sig = found
        s_clip_off = 0.0
    else:
        if media.Probe.from_json(shot_src.path, shot_src.probe).audio is None:
            return None
        s_path = shot_src.path
        s_clip_off = shot_src.clip_start or 0.0

    key = cache_key(shot, shot_src, ref, ref_src, stem=stem, stem_sig=stem_sig)
    base = os.path.join(settings.SETTINGS.home(), "timeline-subtract", key)
    return _Job(
        clean_dest=f"{base}.clean.flac",
        bleed_dest=f"{base}.bleed.flac",
        key=key,
        s_path=s_path,
        s_start=s_start,
        s_dur=s_dur,
        s_clip_off=s_clip_off,
        s_speed=float(shot.get("speed") or 1.0),
        s_sync_pts=shot.get("sync_points"),
        s_at=s_at,
        r_path=ref_src.path,
        r_start=r_start,
        r_clip_off=ref_src.clip_start or 0.0,
        r_at=r_at,
        ov_a=ov_a,
        ov_b=ov_b,
    )


def _is_cached(job: _Job) -> bool:
    return os.path.isfile(job.clean_dest) and os.path.isfile(job.bleed_dest)


def _run_job(job: _Job) -> tuple[str, str, str] | None:
    if _is_cached(job):
        return job.clean_dest, job.bleed_dest, job.key
    mic = decode_stereo(job.s_path, start=job.s_start + job.s_clip_off, duration=job.s_dur, sr=SR, speed=job.s_speed)
    if mic.shape[1] == 0:
        return None
    ref_pcm = decode_stereo(
        job.r_path, start=job.r_start + job.r_clip_off + (job.ov_a - job.r_at), duration=job.ov_b - job.ov_a, sr=SR
    )
    clean_full = mic.copy()
    bleed_full = np.zeros_like(mic)
    i0 = max(0, round((job.ov_a - job.s_at) * SR))
    i1 = min(mic.shape[1], i0 + ref_pcm.shape[1])
    if i1 > i0:
        seg_len = i1 - i0
        clean_seg, _, _ = split_reference(mic[:, i0:i1], ref_pcm[:, :seg_len], sr=SR, sync_points=job.s_sync_pts)
        fade = min(int(0.02 * SR), seg_len // 4)
        if fade > 1:
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
            if i0 > 0:
                clean_seg[:, :fade] = mic[:, i0 : i0 + fade] * (1.0 - ramp) + clean_seg[:, :fade] * ramp
            if i1 < mic.shape[1]:
                clean_seg[:, -fade:] = clean_seg[:, -fade:] * (1.0 - ramp) + mic[:, i1 - fade : i1] * ramp
        clean_full[:, i0:i1] = clean_seg
        bleed_full[:, i0:i1] = mic[:, i0:i1] - clean_seg

    encode_flac(clean_full, job.clean_dest, sr=SR)
    encode_flac(bleed_full, job.bleed_dest, sr=SR)
    return job.clean_dest, job.bleed_dest, job.key


def ensure_split(
    db: Session,
    doc: dict[str, Any],
    shot_id: str,
    ref_shot_id: str,
    *,
    stem: str | None = None,
) -> tuple[str, str, str] | None:
    """Return `(clean_flac_path, bleed_flac_path, key)` for `shot_id` (main audio or `stem`), or `None` if no overlap."""
    job = _plan_job(db, doc, shot_id, ref_shot_id, stem=stem)
    if job is None:
        return None
    if _is_cached(job):
        return job.clean_dest, job.bleed_dest, job.key
    results.release(db)
    return _run_job(job)


def _available_stem_keys(db: Session, source: Source) -> list[str]:
    """Every stem key currently separated for `source` (Stage-1 audio stems + active speaker stems)."""
    keys: list[str] = []
    res = stems.current(db, source)
    if res is not None:
        keys.extend(sorted(stems.stem_paths(res).keys()))
    spk = stems.active_speaker_stems(db, source)
    if spk is not None:
        keys.extend(sorted(stems.stem_paths(spk).keys()))
    return keys


def precompute_all(db: Session, doc: dict[str, Any], ref_shot_id: str) -> int:
    """Pre-split main audio and available stems in parallel for every overlapping non-reference shot on `doc`."""
    jobs: list[_Job] = []
    for s in doc.get("shots") or ():
        sid = str(s["id"])
        if sid == ref_shot_id:
            continue
        main_job = _plan_job(db, doc, sid, ref_shot_id)
        if main_job is not None and not _is_cached(main_job):
            jobs.append(main_job)
        src = db.get(Source, int(s["source_id"]))
        if src is not None:
            for sk in _available_stem_keys(db, src):
                st_job = _plan_job(db, doc, sid, ref_shot_id, stem=sk)
                if st_job is not None and not _is_cached(st_job):
                    jobs.append(st_job)
    if not jobs:
        return 0
    results.release(db)

    def _safe_run(j: _Job) -> tuple[str, str, str] | None:
        try:
            return _run_job(j)
        except (subprocess.CalledProcessError, media.MediaError, OSError) as exc:
            log.warning("backing-track split failed for %s: %s", j.s_path, exc)
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
        done = [fut.result() for fut in [pool.submit(_safe_run, j) for j in jobs]]
    return sum(1 for r in done if r is not None)
