"""Per-track perceived loudness (ITU-R BS.1770 integrated LUFS) and post-subtraction normalization gain.

Both live browser preview (via Web Audio `GainNode`) and offline timeline renders (`timeline_render`) use the same
`TARGET_LUFS`, `post_subtract_lufs()`, and `norm_gain_db()` formulas so enabling "Normalise" boosts the post-subtraction
result to the same perceived loudness in preview and export.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import math
import os
import re
import subprocess
from typing import Any, Literal

from pydantic import Field
from sqlalchemy.orm import Session
from strata_python import media, mediatime
from strata_python.contracts import ApiModel

from app import results, settings, stems
from app.models import Source

TARGET_LUFS = -16.0
MAX_NORM_GAIN_DB = 24.0
MEASURE_TIMEOUT_S = 60.0
_INTEGRATED_RE = re.compile(r"\bI:\s*(-?\d+(?:\.\d+)?)\s*LUFS\b")
log = logging.getLogger(__name__)


class TimelineLevelsOut(ApiModel):
    """Per-track perceived loudness (integrated LUFS) for every audio track and stem on the timeline."""

    target_lufs: float = TARGET_LUFS
    levels: dict[str, float]
    clean_levels: dict[str, float] = Field(default_factory=dict)


def post_subtract_lufs(orig_lufs: float | None, clean_lufs: float | None, amount: float) -> float | None:
    """Estimate post-subtraction integrated loudness (LUFS) of `clean + (1 - amount) * bleed`.

    Exact at `amount = 0` (`orig_lufs`) and `amount = 1` (`clean_lufs`), interpolating bleed power by `(1 - amount)^2`.
    """
    a = max(0.0, min(1.0, float(amount)))
    if a <= 0.0 or clean_lufs is None or not math.isfinite(clean_lufs):
        return orig_lufs
    if orig_lufs is None or not math.isfinite(orig_lufs) or a >= 1.0:
        return clean_lufs
    p_orig = 10.0 ** (orig_lufs / 10.0)
    p_clean = 10.0 ** (clean_lufs / 10.0)
    p_post = p_clean + ((1.0 - a) ** 2) * max(0.0, p_orig - p_clean)
    return round(10.0 * math.log10(max(1e-10, p_post)), 2)


def norm_gain_db(measured_lufs: float | None, *, target_lufs: float = TARGET_LUFS) -> float:
    """Gain offset in dB that brings `measured_lufs` to `target_lufs`, clamped to `±MAX_NORM_GAIN_DB`."""
    if measured_lufs is None or not math.isfinite(measured_lufs):
        return 0.0
    delta = target_lufs - measured_lufs
    return round(max(-MAX_NORM_GAIN_DB, min(MAX_NORM_GAIN_DB, delta)), 2)


def _measure_with_status(
    path: str, *, start: float = 0.0, duration: float | None = None
) -> tuple[Literal["ok", "silent", "error"], float | None]:
    """Run ffmpeg `ebur128`, distinguishing genuine silence from transient measurement errors."""
    try:
        exe = media.tool("ffmpeg")
    except media.MediaError as exc:
        log.warning("loudness measurement unavailable for %s: %s", path, exc)
        return "error", None
    cmd: list[str] = [exe, "-nostdin", "-hide_banner", "-v", "info"]
    if start > 0:
        cmd += ["-ss", f"{start:.4f}"]
    if duration is not None and duration > 0:
        cmd += ["-t", f"{duration:.4f}"]
    cmd += ["-i", path, "-vn", "-af", "ebur128=framelog=quiet", "-f", "null", "-"]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed ffmpeg argv
            cmd,
            capture_output=True,
            text=True,
            timeout=MEASURE_TIMEOUT_S,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("loudness measurement failed for %s: %s", path, exc)
        return "error", None
    matches = _INTEGRATED_RE.findall(proc.stderr or "")
    if not matches:
        return "error", None
    val = float(matches[-1])
    if not math.isfinite(val) or val <= -69.5:
        return "silent", None
    return "ok", round(val, 2)


def measure_lufs(path: str, *, start: float = 0.0, duration: float | None = None) -> float | None:
    """Measure ITU-R BS.1770 integrated loudness (LUFS) of `path` via ffmpeg `ebur128`, or `None` if silent/unreadable."""
    _, val = _measure_with_status(path, start=start, duration=duration)
    return val


def _cache_path(path: str, start: float, duration: float | None) -> str | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    payload = {
        "v": 2,
        "path": os.path.abspath(path),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "start": round(start, 3),
        "duration": None if duration is None else round(duration, 3),
    }
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return os.path.join(settings.SETTINGS.home(), "timeline-levels", f"{key}.json")


def cached_lufs(path: str, *, start: float = 0.0, duration: float | None = None) -> float | None:
    """Return cached integrated LUFS for `(path, start, duration)`, measuring and storing on miss (never caching errors)."""
    cp = _cache_path(path, start, duration)
    if cp is not None and os.path.isfile(cp):
        try:
            with open(cp, encoding="utf-8") as f:
                data = json.load(f)
            val = data.get("lufs")
            return float(val) if isinstance(val, (int, float)) else None
        except (OSError, ValueError):
            pass
    status, val = _measure_with_status(path, start=start, duration=duration)
    if status == "error":
        return None
    if cp is not None:
        os.makedirs(os.path.dirname(cp), exist_ok=True)
        tmp = f"{cp}.tmp.{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"lufs": val}, f)
            os.replace(tmp, cp)
        except OSError:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return val


def track_norm_db(
    shot: dict[str, Any],
    source: Source,
    *,
    stem_path: str | None = None,
    clean_path: str | None = None,
    sub_amount: float = 0.0,
) -> float:
    """Compute the post-subtraction normalization gain offset (dB) for one shot's main audio or stem."""
    s_start = float(mediatime.rational(shot["start"]))
    s_end = float(mediatime.rational(shot["end"]))
    dur = max(0.01, s_end - s_start)
    if stem_path is not None:
        orig_lufs = cached_lufs(stem_path, start=s_start, duration=dur)
    else:
        clip_off = source.clip_start or 0.0
        orig_lufs = cached_lufs(source.path, start=s_start + clip_off, duration=dur)
    clean_lufs = cached_lufs(clean_path, start=0.0, duration=dur) if clean_path and sub_amount > 0.0 else None
    return norm_gain_db(post_subtract_lufs(orig_lufs, clean_lufs, sub_amount))


def timeline_levels(db: Session, doc: dict[str, Any]) -> TimelineLevelsOut:
    """Measure (with disk cache) perceived loudness (LUFS) for every shot's main audio, stems, and cached clean halves."""
    from app import subtract

    sub_cfg: dict[str, Any] | None = doc.get("subtract_audio")
    sub_ref = str(sub_cfg["reference_shot_id"]) if sub_cfg is not None and sub_cfg.get("reference_shot_id") else None

    tasks: list[tuple[bool, str, str, float, float]] = []
    for s in doc.get("shots") or ():
        sid = str(s["id"])
        src = db.get(Source, int(s["source_id"]))
        if src is None:
            continue
        s_start = float(mediatime.rational(s["start"]))
        s_end = float(mediatime.rational(s["end"]))
        dur = max(0.01, s_end - s_start)
        if media.Probe.from_json(src.path, src.probe).audio is not None:
            tasks.append((False, f"{sid}:main", src.path, s_start + (src.clip_start or 0.0), dur))
            if sub_ref is not None and sid != sub_ref:
                job = subtract._plan_job(db, doc, sid, sub_ref)  # pyright: ignore[reportPrivateUsage]
                if job is not None and os.path.isfile(job.clean_dest):
                    tasks.append((True, f"{sid}:main", job.clean_dest, 0.0, dur))
        stem_names: set[str] = {str(st["stem"]) for st in (s.get("stems") or ())}
        res = stems.current(db, src)
        if res is not None:
            stem_names.update(stems.stem_paths(res).keys())
        spk = stems.active_speaker_stems(db, src)
        if spk is not None:
            stem_names.update(stems.stem_paths(spk).keys())
        for sk in sorted(stem_names):
            try:
                sp = stems.file_path(db, src, sk)
            except KeyError:
                continue
            tasks.append((False, f"{sid}:{sk}", sp, s_start, dur))
            if sub_ref is not None and sid != sub_ref:
                job = subtract._plan_job(db, doc, sid, sub_ref, stem=sk)  # pyright: ignore[reportPrivateUsage]
                if job is not None and os.path.isfile(job.clean_dest):
                    tasks.append((True, f"{sid}:{sk}", job.clean_dest, 0.0, dur))

    if not tasks:
        return TimelineLevelsOut(target_lufs=TARGET_LUFS, levels={}, clean_levels={})

    results.release(db)
    levels: dict[str, float] = {}
    clean_levels: dict[str, float] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(tasks))) as pool:
        futs = [
            (is_clean, tid, pool.submit(cached_lufs, path, start=st, duration=dur))
            for is_clean, tid, path, st, dur in tasks
        ]
        for is_clean, tid, fut in futs:
            val = fut.result()
            if val is not None:
                if is_clean:
                    clean_levels[tid] = val
                else:
                    levels[tid] = val
    return TimelineLevelsOut(target_lufs=TARGET_LUFS, levels=levels, clean_levels=clean_levels)
