"""Audio alignment of timeline clips (`app/align.py`) using GCC-PHAT, 12-bin chroma, and transcript bigrams."""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import align, jobs, projects, sources


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _rng_wave(seed: int, seconds: float, sr: int = align.SR) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_normal(int(seconds * sr)).astype(np.float32) * 0.2


def _melody_wave(notes: list[tuple[float, float]], *, sr: int = align.SR, harmonic: float = 0.0) -> np.ndarray:
    """Synthesize a sequence of `(midi_note, duration_s)` tones; varying `harmonic` changes timbre."""
    parts: list[np.ndarray] = []
    for midi, dur in notes:
        t = np.arange(int(dur * sr), dtype=np.float64) / sr
        f0 = 440.0 * (2.0 ** ((midi - 69.0) / 12.0))
        sig = np.sin(2.0 * np.pi * f0 * t)
        if harmonic:
            sig = 0.4 * np.sin(2.0 * np.pi * f0 * t + 1.2) + harmonic * np.sin(2.0 * np.pi * 2.0 * f0 * t + 0.7)
        parts.append((sig * 0.3).astype(np.float32))
    return np.concatenate(parts)


def test_align_pair_gcc_phat_locks_delayed_and_preroll_signals():
    ref = _rng_wave(1, 20.0)
    # Clip starts 3.25s BEFORE ref (pre-roll), then contains ref[0:16.75] + background noise.
    preroll = _rng_wave(2, 3.25)
    body = ref[: int(16.75 * align.SR)] + _rng_wave(3, 16.75) * 0.4
    clip = np.concatenate([preroll, body]).astype(np.float32)

    offset_s, method, conf, applied, detail = align.align_pair(ref, clip)
    assert applied is True
    assert method == "gcc-phat"
    assert abs(offset_s - (-3.25)) < 0.01
    assert conf >= align.GCC_MIN_SNR
    assert detail is None


def test_align_pair_chroma_fallback_matches_different_timbre_melody():
    # Non-repeating 24-second melody (60 notes x 0.4s) in distinct pitch classes.
    rng = np.random.default_rng(7)
    seq = [(60 + int(rng.integers(0, 12)), 0.4) for _ in range(60)]
    ref = _melody_wave(seq, harmonic=0.0)
    # Clip is an octave higher (disjoint frequencies so GCC-PHAT cannot match) and starts 4.0s (10 notes) into ref.
    clip_body = _melody_wave([(m + 12, d) for m, d in seq[10:50]], harmonic=0.0)
    offset_s, method, conf, applied, detail = align.align_pair(ref, clip_body)
    assert applied is True
    assert method == "chroma"
    assert abs(offset_s - 4.0) < 0.15
    assert conf >= align.CHROMA_MIN_Z
    assert detail is None


def test_align_pair_transcript_fallback_and_unchanged():
    ref = _rng_wave(10, 12.0)
    clip = _rng_wave(11, 12.0)
    # Uncorrelated noise with no transcripts -> unchanged.
    _, method, _, applied, detail = align.align_pair(ref, clip)
    assert (method, applied) == ("unchanged", False)
    assert detail is not None

    # With matching lyric bigrams shifted by -2.5s -> transcript fallback locks to -2.5s.
    words = ["dashing", "through", "the", "snow", "in", "a", "one", "horse", "open", "sleigh"]
    ref_segs = [
        {
            "start": 5.0,
            "end": 10.0,
            "doubtful": False,
            "words": [{"word": w, "start": 5.0 + i * 0.5} for i, w in enumerate(words)],
        }
    ]
    clip_segs = [
        {
            "start": 7.5,
            "end": 12.5,
            "doubtful": False,
            "words": [{"word": w, "start": 7.5 + i * 0.5} for i, w in enumerate(words)],
        }
    ]
    offset_s, method, conf, applied, detail = align.align_pair(
        ref, clip, ref_segments=ref_segs, clip_segments=clip_segs
    )
    assert applied is True
    assert method == "transcript"
    assert abs(offset_s - (-2.5)) < 0.05
    assert conf >= align.TRANSCRIPT_MIN_MATCHES
    assert detail is None


def test_post_timeline_align_shifts_timeline_for_preroll(client: TestClient, engine, tmp_path, monkeypatch):
    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "adam.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        v2_f = tmp_path / "katie.mp4"
        v2_f.write_bytes(b"v2" * 200)
        v2, _ = sources.add(s, str(v2_f), probe=answer(TAPE))
        a1_f = tmp_path / "jingle bells.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))
        p = projects.create(s, "Jingle Bells")
        projects.add_source(s, p, v1)
        projects.add_source(s, p, v2)
        projects.add_source(s, p, a1)
        s.commit()
        pid, v1_id, v2_id, a1_id = p.id, v1.id, v2.id, a1.id

    # Stack all 3 sources at 0:00.
    added = client.post(f"/api/projects/{pid}/timeline/add-all", json={"base": None, "stack": True}).json()
    ref_shot = next(sh for sh in added["doc"]["shots"] if sh["source_id"] == a1_id)

    ref_wave = _rng_wave(100, 15.0)
    # v1 has 4.0s pre-roll before ref; v2 is unrelated noise (stays unchanged).
    v1_wave = np.concatenate([_rng_wave(101, 4.0), ref_wave[: int(11.0 * align.SR)]]).astype(np.float32)
    v2_wave = _rng_wave(102, 15.0)

    def fake_decode(path: str, **_k) -> np.ndarray:
        if path.endswith("jingle bells.mp3"):
            return ref_wave
        if path.endswith("adam.mp4"):
            return v1_wave
        return v2_wave

    monkeypatch.setattr(align, "decode_audio", fake_decode)

    resp = client.post(
        f"/api/projects/{pid}/timeline/align",
        json={"base": added["revision"], "reference_shot_id": ref_shot["id"]},
    )
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert abs(out["shift_s"] - 4.0) < 0.05
    by_src = {a["source_id"]: a for a in out["alignments"]}
    assert by_src[v1_id]["applied"] is True
    assert by_src[v1_id]["method"] == "gcc-phat"
    assert abs(by_src[v1_id]["offset_s"] - (-4.0)) < 0.05
    assert by_src[v2_id]["applied"] is False
    assert by_src[v2_id]["method"] == "unchanged"

    # Timeline extended: adam starts at 0, reference audio track shifted right to ~4.0s.
    shots_by_src = {sh["source_id"]: float(sh["at"]) for sh in out["timeline"]["doc"]["shots"]}
    assert shots_by_src[v1_id] == 0.0
    assert abs(shots_by_src[a1_id] - 4.0) < 0.05
