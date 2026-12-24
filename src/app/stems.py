"""Multi-track audio decomposition, per-speaker track extraction, and speaker identification (Stage 4C).

Optimal pipeline (validated by Stage 1-3 evals in `strata-models`):
1. Run `separate-audio` (`bandit-v2-multi`) and `diarize` (Nemotron 3) **in parallel on the raw soundtrack**:
   `separate-audio` yields lossless 24-bit 48 kHz mono `speech`, `music`, `sfx`, and `residual` FLACs stored as
   an append-only `Result(kind="audio-stems")`.
2. Build per-speaker tracks (`speaker:S1`, `speaker:S2`, ...) from the Stage-1 `speech` stem using the diarization
   turns, running `separate-speech` (`tiger-speech`) on 2-speaker overlap spans and resolving source permutation
   via `speaker-embedding` (`titanet-large`) whenever solo references exist for both speakers (otherwise preserving
   the time-masked speech). Stored as a separate append-only `Result(kind="speaker-stems")` keyed on the
   `audio-stems` result, turns, and overlap-separation flag so updated turns always produce a new cache key.
3. Identify each speaker track against `strata-models`' shared voice store (`/api/voices/identify`, linked to the
   same `identities` table as `people.py`) and record human confirmations as both a tape `Override`
   (`kind="speaker-identity"`) and a confirmed voice assignment in `strata-models`.
4. Feed the resulting stems (`music`, `sfx`, `residual`, `speaker:S1..Sn`) into `renders.py` for per-clip remixing.
"""

from __future__ import annotations

import array
import dataclasses
import json
import logging
import math
import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any, cast
from urllib.parse import quote

from pydantic import Field
from sqlalchemy.orm import Session
from strata_python import derive, media
from strata_python.clients import models as sm
from strata_python.contracts import ApiModel

from app import derived, overrides, results, settings
from app.models import Override, Result, Source

log = logging.getLogger(__name__)

APP = "strata-reels"
ROLE = "separate-audio"
SPEECH_SEP_ROLE = "separate-speech"
SPEAKER_EMB_ROLE = "speaker-embedding"
KIND = "audio-stems"
SPEAKER_STEMS_KIND = "speaker-stems"
IDENTITY_OVERRIDE = "speaker-identity"
ALL_STEMS = ("speech", "music", "sfx", "residual")
PARAMETERS: dict[str, Any] = {"stems": list(ALL_STEMS)}
SAMPLE_RATE = 48_000
FADE_S = 0.015
MIN_OVERLAP_S = 0.25
MIN_SOLO_REF_S = 0.5
# Fallback `separate-audio` model when the primary 3-stem CASS model drops speech/singing into music/sfx
# (e.g. VHS hiss, child voices, or singing): MossFormer2_SE_48K denoises speech+singing into `speech` and
# puts background/hiss in `sfx` while keeping `speech + music + sfx + residual == mix`.
FALLBACK_SPEECH_MODEL = "mossformer2-sep"
SPEECH_CHECK_RATE = 8_000
SPEECH_CHECK_MIN_RAW_DB = -55.0
SPEECH_DROP_DB = 10.0
SPEECH_DROP_FRACTION = 0.30


def _folder(key: str, sub: str = "stems") -> str:
    return os.path.join(derived.folder(key), sub)


def _all_present(result: Result, expected: Sequence[str] = ALL_STEMS) -> bool:
    if not os.path.isdir(derived.path_of(result)):
        return False
    paths = stem_paths(result)
    return all(k in paths for k in expected)


def current(db: Session, source: Source) -> Result | None:
    """The source's current `audio-stems` result if all expected stems exist on disk, else None."""
    found = next(iter(results.current(db, source, KIND)), None)
    if found is None or not _all_present(found):
        return None
    return found


def current_speaker_stems(db: Session, source: Source) -> Result | None:
    """The source's current `speaker-stems` result if its folder and tracks exist on disk, else None."""
    found = next(iter(results.current(db, source, SPEAKER_STEMS_KIND)), None)
    if found is None or not os.path.isdir(derived.path_of(found)):
        return None
    tracks = cast("dict[str, Any]", found.payload.get("speaker_tracks") or {})
    if not tracks:
        return None
    paths = stem_paths(found)
    return found if all(str(k) in paths for k in tracks) else None


def active_speaker_stems(db: Session, source: Source, *, audio_res: Result | None = None) -> Result | None:
    """The source's current `speaker-stems` result ONLY if it belongs to the current `audio-stems` result."""
    base = audio_res if audio_res is not None else current(db, source)
    if base is None:
        return None
    spk_res = current_speaker_stems(db, source)
    if spk_res is None or base.cache_key not in (spk_res.inputs or ()):
        return None
    return spk_res


def stem_paths(result: Result) -> dict[str, str]:
    """Map stem name (`speech`, `music`, `sfx`, `residual`, `speaker:S1`, ...) to its absolute FLAC path."""
    folder = derived.path_of(result)
    out: dict[str, str] = {}
    stems_map = cast("dict[str, Any]", result.payload.get("stems") or {})
    for key, fname in stems_map.items():
        p = os.path.join(folder, str(fname))
        if os.path.isfile(p):
            out[str(key)] = p
    tracks_map = cast("dict[str, Any]", result.payload.get("speaker_tracks") or {})
    for key, fname in tracks_map.items():
        p = os.path.join(folder, str(fname))
        if os.path.isfile(p):
            out[str(key)] = p
    return out


def decompose(
    db: Session, source: Source, *, model: str | None = None, job_id: int | None = None
) -> tuple[Result, bool]:
    """Split `source`'s soundtrack into `speech`, `music`, `sfx`, and lossless `residual` FLAC stems via
    `strata-models`' `separate-audio` role. Raises `OSError` / `ValueError` if any expected stem is missing or
    cannot be copied locally. Returns `(result, is_new)`."""
    from app import speech

    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet: audio separation waits for the hash job")
    if not speech.has_sound(source):
        raise ValueError(f"{source.name} has no sound: nothing to separate")
    src_path, src_sha, _ = derived.media_info(db, source)

    now = sm.role_settings(ROLE)
    if model is None and now is not None:
        planned = results.Provenance(role=ROLE, model=now.model, settings_hash=now.settings_hash)
        found = results.find(db, results.cache_key(KIND, [src_sha], planned, PARAMETERS))
        if found is not None and _all_present(found):
            return found, False
    if model is not None:
        found = current(db, source)
        if found is not None and found.model == model and src_sha in (found.inputs or ()) and _all_present(found):
            return found, False

    ask = {"path": os.path.abspath(src_path), **PARAMETERS}
    results.release(db)
    answer, served = sm.run_with_provenance(ROLE, ask, APP, priority="low", model=model)
    raw_stems = cast("dict[str, Any]", answer.get("stems") or {})
    missing = [k for k in ALL_STEMS if not raw_stems.get(k)]
    if missing:
        raise ValueError(f"{source.name}: separate-audio answer missing stems {missing}")

    provenance = results.Provenance.of(ROLE, dataclasses.asdict(served))
    rel = _folder(results.cache_key(KIND, [src_sha], provenance, PARAMETERS), "stems")
    folder = os.path.join(settings.SETTINGS.home(), rel)
    os.makedirs(folder, exist_ok=True)

    files: dict[str, str] = {}
    for stem_name in ALL_STEMS:
        src_path = str(raw_stems[stem_name])
        ext = os.path.splitext(src_path)[1] or ".flac"
        fname = f"{stem_name}{ext}"
        dest = os.path.join(folder, fname)
        tmp = f"{dest}.part"
        shutil.copyfile(src_path, tmp)
        os.replace(tmp, dest)
        files[stem_name] = fname

    with open(os.path.join(folder, "answer.json"), "w", encoding="utf-8") as f:
        json.dump(answer, f)

    return results.record(
        db,
        source,
        KIND,
        provenance,
        inputs=[src_sha],
        parameters=PARAMETERS,
        payload={
            "stems": files,
            "levels_db": answer.get("levels_db") or {},
            "duration": answer.get("duration"),
            "sample_rate": answer.get("sample_rate") or SAMPLE_RATE,
        },
        file=rel,
        job_id=job_id,
    )


# --- per-speaker track extraction & overlap separation ----------------------------------------------------------------


def _read_f32_mono(path: str, *, sample_rate: int = SAMPLE_RATE) -> array.array[float]:
    cmd = [
        media.tool("ffmpeg"),
        "-v",
        "error",
        "-i",
        path,
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "pipe:1",
    ]
    raw = subprocess.run(cmd, check=True, capture_output=True).stdout  # noqa: S603
    buf = array.array("f")
    buf.frombytes(raw)
    return buf


def _write_flac_mono(samples: array.array[float], out_path: str, *, sample_rate: int = SAMPLE_RATE) -> None:
    tmp = f"{out_path}.part.flac"
    cmd = [
        media.tool("ffmpeg"),
        "-v",
        "error",
        "-y",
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
        tmp,
    ]
    subprocess.run(cmd, input=samples.tobytes(), check=True, capture_output=True)  # noqa: S603
    os.replace(tmp, out_path)


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na > 0.0 and nb > 0.0 else 0.0


def _overlap_spans(turns: Sequence[tuple[float, float, str]]) -> list[tuple[float, float, str, str]]:
    """Find contiguous 2-speaker overlap intervals >= MIN_OVERLAP_S."""
    events: list[tuple[float, int, str]] = []
    for start, end, spk in turns:
        if end > start:
            events.append((start, 1, spk))
            events.append((end, -1, spk))
    events.sort(key=lambda e: (e[0], e[1]))
    active: dict[str, int] = {}
    overlaps: list[tuple[float, float, str, str]] = []
    prev_t: float | None = None
    for t, delta, spk in events:
        if prev_t is not None and t > prev_t:
            present = sorted(s for s, c in active.items() if c > 0)
            if len(present) == 2 and (t - prev_t) >= MIN_OVERLAP_S:
                overlaps.append((prev_t, t, present[0], present[1]))
        active[spk] = active.get(spk, 0) + delta
        prev_t = t
    return overlaps


def _longest_solo_turn(turns: Sequence[tuple[float, float, str]], speaker: str) -> tuple[float, float] | None:
    """Return the longest non-overlapping sub-span of `speaker` (>= MIN_SOLO_REF_S), or None."""
    others = [(s, e) for s, e, spk in turns if spk != speaker and e > s]
    best: tuple[float, float] | None = None
    best_len = 0.0
    for s, e, spk in turns:
        if spk != speaker or e <= s:
            continue
        pieces = [(s, e)]
        for os_, oe in others:
            nxt: list[tuple[float, float]] = []
            for ps, pe in pieces:
                if oe <= ps or os_ >= pe:
                    nxt.append((ps, pe))
                else:
                    if os_ > ps:
                        nxt.append((ps, os_))
                    if oe < pe:
                        nxt.append((oe, pe))
            pieces = nxt
        for ps, pe in pieces:
            dur = pe - ps
            if dur >= MIN_SOLO_REF_S and dur > best_len:
                best_len = dur
                best = (ps, pe)
    return best


def _apply_faded_slice(
    dest: array.array[float],
    src: array.array[float],
    start_idx: int,
    end_idx: int,
    *,
    src_offset: int = 0,
    fade_samples: int = int(FADE_S * SAMPLE_RATE),
    divisor: array.array[int] | None = None,
) -> None:
    n = min(end_idx - start_idx, len(dest) - start_idx, len(src) - src_offset)
    if n <= 0:
        return
    fade = min(fade_samples, n // 2)
    for i in range(n):
        w = 1.0
        if fade > 0 and i < fade:
            w = 0.5 * (1.0 - math.cos(math.pi * i / fade))
        elif fade > 0 and i >= n - fade:
            w = 0.5 * (1.0 - math.cos(math.pi * (n - 1 - i) / fade))
        idx = start_idx + i
        scale = (1.0 / divisor[idx]) if (divisor is not None and divisor[idx] > 1) else 1.0
        dest[idx] = src[src_offset + i] * w * scale


@dataclasses.dataclass(frozen=True)
class SpeechRetention:
    """How much vocal energy the Stage-1 `speech` stem retained inside diarization turns compared to the raw audio."""

    active_turns: int
    dropped_turns: int
    median_delta_db: float

    @property
    def should_fallback(self) -> bool:
        return self.active_turns > 0 and (
            self.median_delta_db < -SPEECH_DROP_DB or (self.dropped_turns / self.active_turns) >= SPEECH_DROP_FRACTION
        )


def _rms_db(samples: array.array[float], start_i: int, end_i: int) -> float | None:
    """RMS level in dBFS over `samples[start_i:end_i]`, or None if empty or non-finite."""
    n = end_i - start_i
    if n <= 0:
        return None
    acc = 0.0
    for i in range(start_i, end_i):
        x = samples[i]
        if not math.isfinite(x):
            return None
        acc += x * x
    return max(-120.0, 20.0 * math.log10(math.sqrt(acc / n) + 1e-12))


def measure_speech_retention(
    raw_path: str,
    speech_path: str,
    turns: Sequence[tuple[float, float, str]],
    *,
    sample_rate: int = SPEECH_CHECK_RATE,
) -> SpeechRetention | None:
    """Compare RMS energy of `speech_path` vs `raw_path` inside `turns`. Returns None if audio cannot be decoded
    or has no active turns above `SPEECH_CHECK_MIN_RAW_DB`."""
    if not turns:
        return None
    try:
        raw = _read_f32_mono(raw_path, sample_rate=sample_rate)
        speech = _read_f32_mono(speech_path, sample_rate=sample_rate)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        log.warning("speech retention check could not decode %s / %s: %s", raw_path, speech_path, e)
        return None
    limit = min(len(raw), len(speech))
    if limit <= 0:
        return None
    deltas: list[float] = []
    for start, end, _ in turns:
        s_i = max(0, min(limit, round(float(start) * sample_rate)))
        e_i = max(s_i, min(limit, round(float(end) * sample_rate)))
        raw_db = _rms_db(raw, s_i, e_i)
        if raw_db is None or raw_db < SPEECH_CHECK_MIN_RAW_DB:
            continue
        speech_db = _rms_db(speech, s_i, e_i)
        if speech_db is None:
            continue
        deltas.append(speech_db - raw_db)
    if not deltas:
        return None
    deltas.sort()
    mid = len(deltas) // 2
    median_delta = deltas[mid] if len(deltas) % 2 == 1 else 0.5 * (deltas[mid - 1] + deltas[mid])
    dropped = sum(1 for d in deltas if d < -SPEECH_DROP_DB)
    return SpeechRetention(
        active_turns=len(deltas),
        dropped_turns=dropped,
        median_delta_db=round(median_delta, 2),
    )


def ensure_speech_stems(
    db: Session,
    source: Source,
    audio_res: Result,
    turns: Sequence[tuple[float, float, str]],
    *,
    job_id: int | None = None,
) -> Result:
    """If `audio_res`'s `speech` stem dropped too much energy during diarization `turns` (e.g. VHS hiss, child
    voices, or singing misclassified as music/sfx), re-run `separate-audio` with `FALLBACK_SPEECH_MODEL`
    (`mossformer2-sep`) so speaker separation runs on clean denoised speech+singing while preserving the lossless
    4-stem sum. Returns the fallback `Result` (superseding `audio_res`) or `audio_res` unchanged."""
    from strata_python import files

    if not turns or audio_res.model == FALLBACK_SPEECH_MODEL:
        return audio_res
    speech_path = stem_paths(audio_res).get("speech")
    if speech_path is None:
        return audio_res
    if not os.path.isfile(source.path):
        raise FileNotFoundError(f"{source.path} is not there: add the tape again from where it is now")
    if files.quick_fingerprint(source.path) != source.fingerprint:
        raise ValueError(f"{os.path.basename(source.path)} has changed since it was added: it is not the same footage")
    raw_path, _, _ = derived.media_info(db, source)
    source_name = source.name
    orig_model = audio_res.model or ROLE
    results.release(db)
    retention = measure_speech_retention(raw_path, speech_path, turns)
    if retention is None or not retention.should_fallback:
        return audio_res
    log.warning(
        "%s: %s dropped speech energy in %d/%d turns (median %+.1f dB); falling back to %s",
        source_name,
        orig_model,
        retention.dropped_turns,
        retention.active_turns,
        retention.median_delta_db,
        FALLBACK_SPEECH_MODEL,
    )
    try:
        fallback_res, _ = decompose(db, source, model=FALLBACK_SPEECH_MODEL, job_id=job_id)
    except (sm.Unavailable, sm.JobFailed, ValueError, OSError) as e:
        log.warning("%s: %s fallback failed (%s); keeping %s stems", source_name, FALLBACK_SPEECH_MODEL, e, orig_model)
        return audio_res
    return fallback_res


def build_speaker_stems(
    db: Session,
    source: Source,
    *,
    stems_result: Result,
    turns: Sequence[tuple[float, float, str]],
    separate_overlaps: bool = True,
    job_id: int | None = None,
) -> tuple[Result, bool]:
    """Build per-speaker FLAC stems (`speaker:S1`, ...) from the Stage-1 `speech` stem and diarization turns,
    recording them as a new append-only `Result(kind="speaker-stems")` keyed on `stems_result.cache_key`, `turns`,
    and `separate_overlaps`. Never mutates `stems_result`.

    On 2-speaker overlap spans, runs `separate-speech` + `speaker-embedding` permutation assignment only when solo
    references exist for both speakers and all four embeddings are returned; otherwise keeps time-masked speech."""
    paths = stem_paths(stems_result)
    speech_path = paths.get("speech")
    if speech_path is None:
        raise ValueError("audio-stems result has no speech stem")

    stems_cache_key = stems_result.cache_key
    source_name = source.name
    turns = [(round(float(s), 3), round(float(e), 3), str(spk)) for s, e, spk in turns]
    norm_turns = [[s, e, spk] for s, e, spk in turns]
    sep_now = sm.role_settings(SPEECH_SEP_ROLE) if separate_overlaps else None
    emb_now = sm.role_settings(SPEAKER_EMB_ROLE) if separate_overlaps else None
    params: dict[str, Any] = {
        "turns": norm_turns,
        "separate_overlaps": bool(separate_overlaps),
        **(
            {
                "speaker_embedding": {
                    "model": emb_now.model,
                    "settings_hash": emb_now.settings_hash,
                }
            }
            if emb_now is not None
            else {}
        ),
    }
    provenance = (
        results.Provenance(
            role=SPEECH_SEP_ROLE,
            model=None if sep_now is None else sep_now.model,
            settings_hash=None if sep_now is None else sep_now.settings_hash,
        )
        if separate_overlaps
        else results.Provenance(role=SPEAKER_STEMS_KIND)
    )
    cache_key = results.cache_key(SPEAKER_STEMS_KIND, [stems_cache_key], provenance, params)
    existing = results.find(db, cache_key)
    if existing is not None and os.path.isdir(derived.path_of(existing)):
        existing_tracks = cast("dict[str, Any]", existing.payload.get("speaker_tracks") or {})
        existing_paths = stem_paths(existing)
        if existing_tracks and all(str(k) in existing_paths for k in existing_tracks):
            return existing, False

    # Release the DB transaction before audio decoding, remote overlap separation, and FLAC encoding.
    results.release(db)

    speech = _read_f32_mono(speech_path, sample_rate=SAMPLE_RATE)
    total = len(speech)
    speakers_seen = list(dict.fromkeys(spk for _, _, spk in turns))

    # Resolve 2-speaker overlap spans once into per-speaker short clip paths (bounded memory; no full-tape copies).
    overlap_for_speaker: dict[str, list[tuple[float, float, str]]] = {spk: [] for spk in speakers_seen}
    degraded = False
    if separate_overlaps:
        solo_refs = {spk: _longest_solo_turn(turns, spk) for spk in speakers_seen}
        for ov_s, ov_e, spk_a, spk_b in _overlap_spans(turns):
            ref_a, ref_b = solo_refs.get(spk_a), solo_refs.get(spk_b)
            if ref_a is None or ref_b is None:
                continue
            try:
                sep = sm.run(
                    SPEECH_SEP_ROLE,
                    {"path": os.path.abspath(speech_path), "clip": [ov_s, ov_e]},
                    APP,
                    priority="low",
                )
                raw_sources = cast("list[Any]", sep.get("sources") or [])
                src_paths = [str(p) for p in raw_sources]
                if len(src_paths) != 2:
                    continue
                emb_items = [
                    (src_paths[0], None),
                    (src_paths[1], None),
                    (speech_path, ref_a),
                    (speech_path, ref_b),
                ]
                raw_embs = cast(
                    "list[list[float]]",
                    sm.speaker_embeddings(emb_items, APP, priority="low").get("embeddings") or [],
                )
                if len(raw_embs) != 4:
                    continue
                direct = _cosine(raw_embs[0], raw_embs[2]) + _cosine(raw_embs[1], raw_embs[3])
                swapped = _cosine(raw_embs[0], raw_embs[3]) + _cosine(raw_embs[1], raw_embs[2])
                idx_a, idx_b = (1, 0) if swapped > direct else (0, 1)
                overlap_for_speaker[spk_a].append((ov_s, ov_e, src_paths[idx_a]))
                overlap_for_speaker[spk_b].append((ov_s, ov_e, src_paths[idx_b]))
            except (sm.Unavailable, sm.JobFailed, OSError, subprocess.SubprocessError) as e:
                degraded = True
                log.warning(
                    "%s: overlap separation [%.2f, %.2f] fell back to time-masking: %s", source_name, ov_s, ov_e, e
                )

    # Count active speakers per sample so unseparated overlaps split amplitude evenly (preserving unity sum when remixed).
    active_count = array.array("B", [0]) * total
    for start, end, _ in turns:
        s_i = max(0, min(total, round(start * SAMPLE_RATE)))
        e_i = max(s_i, min(total, round(end * SAMPLE_RATE)))
        for idx in range(s_i, e_i):
            if active_count[idx] < 255:
                active_count[idx] += 1

    if degraded:
        params = {**params, "degraded": True}
        cache_key = results.cache_key(SPEAKER_STEMS_KIND, [stems_cache_key], provenance, params)

    rel = _folder(cache_key, "speaker-stems")
    folder = os.path.join(settings.SETTINGS.home(), rel)
    os.makedirs(folder, exist_ok=True)
    speaker_tracks: dict[str, str] = {}
    # Build and write one speaker buffer at a time so peak memory is O(tape_len), independent of speaker count.
    for spk_idx, spk in enumerate(speakers_seen, start=1):
        buf = array.array("f", [0.0]) * total
        for start, end, turn_spk in turns:
            if turn_spk != spk:
                continue
            s_i = max(0, min(total, round(start * SAMPLE_RATE)))
            e_i = max(s_i, min(total, round(end * SAMPLE_RATE)))
            _apply_faded_slice(buf, speech, s_i, e_i, src_offset=s_i, divisor=active_count)
        for ov_s, ov_e, ov_path in overlap_for_speaker[spk]:
            try:
                ov_buf = _read_f32_mono(ov_path, sample_rate=SAMPLE_RATE)
            except (OSError, subprocess.SubprocessError) as e:
                log.warning("%s: overlap clip %s unreadable (%s); keeping time-masking", source_name, ov_path, e)
                continue
            s_i = max(0, min(total, round(ov_s * SAMPLE_RATE)))
            e_i = max(s_i, min(total, round(ov_e * SAMPLE_RATE)))
            _apply_faded_slice(buf, ov_buf, s_i, e_i, src_offset=0)
        # Safe ordinal filename independent of arbitrary speaker labels (e.g. "Mom/Dad" or "S1:alt" on Windows).
        fname = f"speaker_{spk_idx:03d}.flac"
        _write_flac_mono(buf, os.path.join(folder, fname), sample_rate=SAMPLE_RATE)
        speaker_tracks[f"speaker:{spk}"] = fname

    return results.record(
        db,
        source,
        SPEAKER_STEMS_KIND,
        provenance,
        inputs=[stems_cache_key],
        parameters=params,
        payload={"speaker_tracks": speaker_tracks, "sample_rate": SAMPLE_RATE, "degraded": degraded},
        file=rel,
        job_id=job_id,
    )


# --- speaker identification against strata-models shared voice store --------------------------------------------------


def identify_speakers(
    db: Session,
    source: Source,
    *,
    speaker_stems_result: Result | None = None,
    min_similarity: float = 0.35,
    k: int = 3,
) -> dict[str, list[dict[str, Any]]]:
    """Identify each `speaker:*` stem against `strata-models`' shared voice store (`/api/voices/identify`)."""
    res = speaker_stems_result or active_speaker_stems(db, source)
    if res is None:
        return {}
    paths = stem_paths(res)
    results.release(db)
    suggestions: dict[str, list[dict[str, Any]]] = {}
    for stem_key, path in paths.items():
        if not stem_key.startswith("speaker:"):
            continue
        label = stem_key.removeprefix("speaker:")
        ans = sm.request(
            "POST",
            "/api/voices/identify",
            {
                "app": APP,
                "path": os.path.abspath(path),
                "k": int(k),
                "min_similarity": float(min_similarity),
            },
            timeout=120.0,
        )
        suggestions[label] = list(ans.get("matches") or [])
    return suggestions


def _identity_override(db: Session, source: Source) -> Override | None:
    return next((o for o in reversed(overrides.active(db, "tape", source.id)) if o.kind == IDENTITY_OVERRIDE), None)


def speaker_identities(
    db: Session, source: Source, *, speaker_stems_result: Result | None = None
) -> dict[str, dict[str, Any]]:
    """Current human-confirmed speaker -> {identity_id, name} mappings scoped to the active `speaker-stems` result
    (so rebuilding diarization with reordered anonymous labels never silently reuses stale speaker mappings)."""
    cur = _identity_override(db, source)
    if cur is None:
        return {}
    res = speaker_stems_result or current_speaker_stems(db, source)
    active_key = None if res is None else res.cache_key
    val = cast("dict[str, Any]", cur.value or {})
    raw = cast("dict[str, dict[str, Any]]", val.get("speakers") or {})
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        recorded_key = v.get("speaker_stems_key")
        if active_key is not None and recorded_key is not None and recorded_key != active_key:
            continue
        out[str(k)] = {"identity_id": v["identity_id"], "name": v.get("name")}
    return out


def confirm_speaker(
    db: Session,
    source: Source,
    *,
    speaker_label: str,
    identity_id: int,
    name: str | None = None,
    author: str = "human",
    speaker_stems_result: Result | None = None,
    expected_speaker_stems_key: str | None = None,
) -> Override:
    """Confirm that `speaker_label` (e.g. `S1`) on `source` is `identity_id`: records a tape `Override` scoped to
    the active `speaker-stems` result and enrolls + confirms the separated speaker stem in `strata-models`' shared
    voice store."""
    res = speaker_stems_result or active_speaker_stems(db, source)
    active_key = None if res is None else res.cache_key
    if expected_speaker_stems_key is not None and active_key != expected_speaker_stems_key:
        raise ValueError(
            f"{source.name}: speaker stems changed since identification; identify voices again before confirming"
        )
    prev = _identity_override(db, source)
    stored_speakers: dict[str, dict[str, Any]] = {}
    if prev is not None:
        raw_prev = cast("dict[str, dict[str, Any]]", cast("dict[str, Any]", prev.value or {}).get("speakers") or {})
        for k, v in raw_prev.items():
            if active_key is None or v.get("speaker_stems_key") in (None, active_key):
                stored_speakers[str(k)] = dict(v)
    stored_speakers[speaker_label] = {
        "identity_id": int(identity_id),
        "name": name,
        "speaker_stems_key": active_key,
    }
    value: dict[str, Any] = {"speakers": stored_speakers}
    ov = (
        overrides.add(db, "tape", source.id, IDENTITY_OVERRIDE, value, author=author)
        if prev is None
        else overrides.change(db, prev, value, author=author)
    )
    if res is not None and source.sha256:
        track_path = stem_paths(res).get(f"speaker:{speaker_label}")
        if track_path is not None:
            stored = sm.request(
                "POST",
                "/api/voices/clips",
                {
                    "app": APP,
                    "ref": f"{source.sha256[:16]}:{speaker_label}",
                    "path": os.path.abspath(track_path),
                    "source_kind": "separated",
                    "metadata": {"source_id": source.id, "speaker": speaker_label},
                    "priority": "low",
                },
                timeout=120.0,
            )
            sm.request(
                "POST",
                "/api/voices/assign",
                {
                    "clip_ids": [int(stored["id"])],
                    "identity_id": int(identity_id),
                    "app": APP,
                    "status": "confirmed",
                    "source": "human",
                    "note": f"confirmed {speaker_label} on {source.name}",
                },
            )
    return ov


# --- stem mix resolution for multi-track renders ----------------------------------------------------------------------


def resolve_clip_stems(
    db: Session,
    source: Source,
    stem_mix: Mapping[str, Mapping[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Resolve a clip's `stem_mix` (`{stem_name: {gain_db?, mute?}}`) against `source`'s current `audio-stems`
    and (when present) `speaker-stems` results. Returns `(combined_cache_key, [{"name", "path", "gain_db", "mute"}])`.

    When `speaker:*` tracks exist and any speaker key is mentioned (or `speech` is not explicitly included),
    uses `music`, `sfx`, `residual`, and all `speaker:*` tracks so each speaker can be mixed independently;
    otherwise uses the 4 Stage-1 stems (`speech`, `music`, `sfx`, `residual`)."""
    res = current(db, source)
    if res is None:
        raise ValueError(f"{source.name} has no audio stems yet: run separate-audio before stem-mix rendering")
    available = stem_paths(res)
    spk_res = current_speaker_stems(db, source)
    if spk_res is not None and res.cache_key not in (spk_res.inputs or ()):
        spk_res = None
    if spk_res is not None:
        available.update(stem_paths(spk_res))
    speaker_keys = sorted(k for k in available if k.startswith("speaker:"))
    requested_speakers = sorted(k for k in stem_mix if k.startswith("speaker:"))
    missing_speakers = [k for k in requested_speakers if k not in available]
    if missing_speakers:
        raise ValueError(
            f"{source.name}: requested speaker stems {missing_speakers} are unavailable for the current audio-stems; "
            "rebuild speaker stems first"
        )
    use_speakers = bool(speaker_keys) and (bool(requested_speakers) or "speech" not in stem_mix)
    ordered_keys = (
        [*speaker_keys, *(k for k in ("music", "sfx", "residual") if k in available)]
        if use_speakers
        else [k for k in ALL_STEMS if k in available]
    )
    resolved: list[dict[str, Any]] = []
    for key in ordered_keys:
        cfg = stem_mix.get(key) or {}
        resolved.append(
            {
                "name": key,
                "path": available[key],
                "gain_db": float(cfg.get("gain_db", 0.0)),
                "mute": bool(cfg.get("mute", False)),
            }
        )
    combined_key = f"{res.cache_key}+{spk_res.cache_key}" if use_speakers and spk_res is not None else res.cache_key
    return combined_key, resolved


# --- API contracts and view helpers -----------------------------------------------------------------------------------

_STEM_LABELS: dict[str, str] = {
    "speech": "Speech",
    "music": "Music",
    "sfx": "Sound effects",
    "residual": "Residual",
}


class StemFileOut(ApiModel):
    """One downloadable/playable audio stem (`speech`, `music`, `sfx`, `residual`, or `speaker:<label>`)."""

    name: str
    label: str
    url: str
    level_db: float | None = None


class SpeakerIdentityOut(ApiModel):
    """Human-confirmed speaker-to-identity mapping on the active `speaker-stems` result."""

    speaker: str
    identity_id: int
    name: str | None = None


class SpeakerTurnOut(ApiModel):
    """One turn of the turns the current speaker stems were built from (marks when saved, else the diarization
    answer): the Tracks tab uses them to show which voices speak inside a chapter, scene or cut. `level` is the turn's
    loudest sample as a share (0 to 1) of its voice's loudest sample over the whole tape; None when the voice's file
    could not be measured. The Tracks tab leaves out quiet turns (breath, room noise) by this, not by a fixed level."""

    start: float
    end: float
    speaker: str
    level: float | None = None


class VoiceSuggestionOut(ApiModel):
    """One candidate identity match returned by `strata-models`' `/api/voices/identify`."""

    identity_id: int | None = None
    name: str | None = None
    similarity: float
    clip_id: int | None = None
    source_kind: str | None = None


class IdentifyOut(ApiModel):
    """Voice-store match suggestions keyed by speaker label (e.g. `S1`), tied to `speaker_stems_key`."""

    speaker_stems_key: str | None = None
    suggestions: dict[str, list[VoiceSuggestionOut]]


class StemsOut(ApiModel):
    """Current audio decomposition & per-speaker stem state for a tape."""

    has_audio: bool
    ready: bool
    model: str | None = None
    duration: float | None = None
    sample_rate: int | None = None
    stems: list[StemFileOut]
    speakers_ready: bool
    speaker_stems_key: str | None = None
    speakers_degraded: bool
    speaker_tracks: list[StemFileOut]
    identities: list[SpeakerIdentityOut]
    turns: list[SpeakerTurnOut]
    turns_stale: bool = Field(
        default=False,
        description="the person's marks (or the model's answer) changed since these speaker stems were built",
    )
    has_turns: bool
    separating: bool
    extracting_speakers: bool


def current_turns(db: Session, source: Source) -> list[tuple[float, float, str]]:
    """Speaker turns to extract per-speaker stems from: human marks if saved (excluding `?`), otherwise the default
    diarization answer (or first available diarization answer)."""
    from app import speakers

    marks = speakers.marks_of(db, source)
    if marks is not None:
        return [(t.start, t.end, t.speaker) for t in marks.turns if t.speaker != speakers.UNCLEAR]
    ans = speakers.answers(db, source)
    if not ans:
        return []
    primary = next((r for r in ans if r.kind == speakers.KIND), ans[0])
    return [(t.start, t.end, t.speaker) for t in speakers.turns_of(primary) if t.speaker != speakers.UNCLEAR]


def _turns_behind(result: Result) -> list[tuple[float, float, str]]:
    """The turns stored in a `speaker-stems` result's parameters (what its tracks were built from)."""
    raw = cast("list[Any]", (result.parameters or {}).get("turns") or [])
    out: list[tuple[float, float, str]] = []
    for row in raw:
        try:
            a, b, who = row
            out.append((float(a), float(b), str(who)))
        except (TypeError, ValueError):
            continue
    return out


def _normalised_turns(turns: Sequence[tuple[float, float, str]]) -> list[tuple[float, float, str]]:
    return [(round(float(a), 3), round(float(b), 3), str(who)) for a, b, who in turns]


def turn_levels(turns: Sequence[tuple[float, float, str]], files: Mapping[str, str]) -> list[float | None]:
    """Each turn's loudness relative to its voice: the loudest sample in the turn over the loudest sample of that voice's
    file, 0 to 1. Turns of a voice with no file in `files` (keyed by speaker label) get None. The file decode is ffmpeg,
    so call this with the database session released."""
    loudest: dict[str, float] = {}
    slices: dict[str, tuple[list[float], list[float]]] = {}
    for label, path in files.items():
        lo, hi = _peaks_of_file(path, os.stat(path).st_mtime_ns)
        slices[label] = (lo, hi)
        loudest[label] = max(max(hi, default=0.0), -min(lo, default=0.0))
    out: list[float | None] = []
    for start, end, who in turns:
        if who not in slices or loudest[who] <= 0:
            out.append(None)
            continue
        lo, hi = slices[who]
        # Only the slices wholly inside the turn count: a slice that straddles a boundary holds the neighbouring turn's
        # sound, which would lift a quiet turn past the threshold. A turn shorter than a slice takes the slice it is in.
        a = math.ceil(start * STEM_PEAKS_PER_SECOND)
        z = math.floor(end * STEM_PEAKS_PER_SECOND)
        if z <= a:
            a = max(0, int(start * STEM_PEAKS_PER_SECOND))
            z = max(a + 1, math.ceil(end * STEM_PEAKS_PER_SECOND))
        loud = max(max(hi[a:z], default=0.0), -min(lo[a:z], default=0.0))
        out.append(round(min(1.0, loud / loudest[who]), 3))
    return out


def _stem_url(source_id: int, key: str, version: str) -> str:
    return f"/api/sources/{source_id}/stems/file/{quote(key, safe='')}?v={quote(version, safe='')}"


def status(
    db: Session,
    source: Source,
    *,
    separating: bool = False,
    extracting_speakers: bool = False,
) -> StemsOut:
    """Summarize the tape's current `audio-stems` and `speaker-stems` results for the API/UI."""
    from app import speech

    has_audio = speech.has_sound(source)
    audio_res = current(db, source) if has_audio else None
    spk_res = active_speaker_stems(db, source, audio_res=audio_res)

    stems_out: list[StemFileOut] = []
    model: str | None = None
    duration: float | None = None
    sample_rate: int | None = None
    if audio_res is not None:
        model = audio_res.model
        raw_dur = audio_res.payload.get("duration")
        duration = float(raw_dur) if raw_dur is not None else None
        raw_sr = audio_res.payload.get("sample_rate")
        sample_rate = int(raw_sr) if raw_sr is not None else None
        levels = cast("dict[str, Any]", audio_res.payload.get("levels_db") or {})
        paths = stem_paths(audio_res)
        for key in ALL_STEMS:
            if key not in paths:
                continue
            lvl = levels.get(key)
            stems_out.append(
                StemFileOut(
                    name=key,
                    label=_STEM_LABELS.get(key, key),
                    url=_stem_url(source.id, key, audio_res.cache_key),
                    level_db=round(float(lvl), 1) if lvl is not None else None,
                )
            )

    speaker_tracks: list[StemFileOut] = []
    speakers_degraded = False
    identities_out: list[SpeakerIdentityOut] = []
    speaker_files: dict[str, str] = {}
    if spk_res is not None:
        speakers_degraded = bool(spk_res.payload.get("degraded"))
        spk_paths = stem_paths(spk_res)
        speaker_files = {k.removeprefix("speaker:"): v for k, v in spk_paths.items() if k.startswith("speaker:")}
        confirmed = speaker_identities(db, source, speaker_stems_result=spk_res)
        for key in sorted(k for k in spk_paths if k.startswith("speaker:")):
            label = key.removeprefix("speaker:")
            info = confirmed.get(label)
            display = f"{info['name']} ({label})" if info and info.get("name") else label
            speaker_tracks.append(
                StemFileOut(
                    name=key,
                    label=display,
                    url=_stem_url(source.id, key, spk_res.cache_key),
                )
            )
        for spk_label, info in sorted(confirmed.items()):
            identities_out.append(
                SpeakerIdentityOut(
                    speaker=spk_label,
                    identity_id=int(info["identity_id"]),
                    name=str(info["name"]) if info.get("name") is not None else None,
                )
            )

    # The turns the Tracks tab draws are the ones behind the speaker stems (so a track and its turns agree), or the
    # current answer before any stems exist. `turns_stale` says the person changed the marks after the last build.
    live_turns = current_turns(db, source) if has_audio else []
    behind = _turns_behind(spk_res) if spk_res is not None else []
    turns = behind or live_turns
    turns_stale = bool(behind) and _normalised_turns(behind) != _normalised_turns(live_turns)
    # Measuring each turn decodes the speaker files (ffmpeg, cached after the first time). Everything above is read
    # first, then the transaction ends so no connection is held while the files are decoded.
    results.release(db)
    levels = turn_levels(turns, speaker_files) if speaker_files else [None] * len(turns)

    return StemsOut(
        has_audio=has_audio,
        ready=audio_res is not None,
        model=model,
        duration=duration,
        sample_rate=sample_rate,
        stems=stems_out,
        speakers_ready=spk_res is not None,
        speaker_stems_key=None if spk_res is None else spk_res.cache_key,
        speakers_degraded=speakers_degraded,
        speaker_tracks=speaker_tracks,
        identities=identities_out,
        turns=[
            SpeakerTurnOut(start=float(a), end=float(b), speaker=str(who), level=lv)
            for (a, b, who), lv in zip(turns, levels, strict=True)
        ],
        turns_stale=turns_stale,
        has_turns=bool(live_turns),
        separating=separating,
        extracting_speakers=extracting_speakers,
    )


class StemPeaksOut(ApiModel):
    """A stem's sound as the lowest and highest sample of each slice, -1 to 1, over `seconds`: what the Tracks tab draws."""

    seconds: float
    min: list[float]
    max: list[float]


# Peaks of one stem file at this resolution: the tape's whole length is 50 slices a second, which a browser reduces to
# the width it draws. The same rate and slicing as the source's own peaks (derived.PEAKS), so the two agree.
STEM_PEAKS_PER_SECOND = 50
STEM_PEAKS_RATE = 8000


# A tape has a few voices and each page draws each of them: 32 files keep every voice of a long tape decoded once.
@lru_cache(maxsize=32)
def _peaks_of_file(path: str, mtime_ns: int) -> tuple[list[float], list[float]]:
    """The full-length peaks of one stem file. Cached on its path and modification time, so a page that draws the
    same voice again does not decode the whole file again; a file rebuilt in place has a new time and is read afresh.
    `mtime_ns` is only a cache key: the function does not read it."""
    del mtime_ns
    found = derive.peaks(path, per_second=STEM_PEAKS_PER_SECOND, rate=STEM_PEAKS_RATE)
    return found.min, found.max


def stem_peaks(path: str, buckets: int) -> StemPeaksOut:
    """`buckets` slices of the stem file at `path`, each the lowest and highest sample it covers. ffmpeg reads the file,
    so call this with the database session released (`results.release`)."""
    lo, hi = _peaks_of_file(path, os.stat(path).st_mtime_ns)
    n = len(lo)
    seconds = n / STEM_PEAKS_PER_SECOND
    if n > buckets > 0:
        out_lo: list[float] = []
        out_hi: list[float] = []
        for b in range(buckets):
            a, z = b * n // buckets, max((b + 1) * n // buckets, b * n // buckets + 1)
            out_lo.append(min(lo[a:z]))
            out_hi.append(max(hi[a:z]))
        lo, hi = out_lo, out_hi
    return StemPeaksOut(seconds=seconds, min=lo, max=hi)


def file_path(db: Session, source: Source, stem_key: str) -> str:
    """Resolve a stem key (`speech`, `music`, `sfx`, `residual`, or `speaker:<label>`) to its FLAC file on disk.
    Raises `KeyError` if the stem is not available."""
    audio_res = current(db, source)
    if audio_res is None:
        raise KeyError(f"{source.name} has no audio stems yet")
    paths = stem_paths(audio_res)
    if stem_key in paths:
        return paths[stem_key]
    spk_res = active_speaker_stems(db, source, audio_res=audio_res)
    if spk_res is not None:
        spk_paths = stem_paths(spk_res)
        if stem_key in spk_paths:
            return spk_paths[stem_key]
    raise KeyError(f"{source.name} has no stem {stem_key!r}")
