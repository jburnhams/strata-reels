"""Audio alignment of timeline clips (`app/align.py`) using GCC-PHAT, 12-bin chroma, and transcript bigrams."""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import align, jobs, projects, sources, timeline_doc, timelines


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

    # Timeline extended: adam starts at 0, reference audio track and unchanged katie both shifted right by ~4.0s.
    shots_by_src = {sh["source_id"]: float(sh["at"]) for sh in out["timeline"]["doc"]["shots"]}
    assert shots_by_src[v1_id] == 0.0
    assert abs(shots_by_src[a1_id] - 4.0) < 0.05
    assert abs(shots_by_src[v2_id] - 4.0) < 0.05


def test_align_resolves_same_lane_overlap_and_decode_failure(client: TestClient, engine, tmp_path, monkeypatch):
    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "c1.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        v2_f = tmp_path / "c2.mp4"
        v2_f.write_bytes(b"v2" * 200)
        v2, _ = sources.add(s, str(v2_f), probe=answer(TAPE))
        v3_f = tmp_path / "broken.mp4"
        v3_f.write_bytes(b"v3" * 200)
        v3, _ = sources.add(s, str(v3_f), probe=answer(TAPE))
        a1_f = tmp_path / "song.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))
        p = projects.create(s, "Collide")
        for src in (v1, v2, v3, a1):
            projects.add_source(s, p, src)
        # Put v1, v2, v3 sequentially on lane 0 (all video lane 0) and a1 on audio lane 0 at 0s.
        doc = timeline_doc.empty()
        doc, _ = timeline_doc.add(doc, v1.id, [("0", "15")], how="source", name="c1", at="0")
        doc, _ = timeline_doc.add(doc, v2.id, [("0", "15")], how="source", name="c2", at="15")
        doc, _ = timeline_doc.add(doc, v3.id, [("0", "15")], how="source", name="broken", at="30")
        doc, a_ids = timeline_doc.add(doc, a1.id, [("0", "15")], how="source", name="song", at="0", domain="audio")
        step = timelines.save(s, p, None, doc, label="seed", author="test")
        s.commit()
        pid, rev, ref_id = p.id, step.id, a_ids[0]
        v1_id, v2_id, v3_id = v1.id, v2.id, v3.id

    ref_wave = _rng_wave(200, 15.0)
    # Both v1 and v2 match ref at offset ~0s, so aligning pulls both to 0s on video lane 0 -> one must bump to lane 1.
    v1_wave = (ref_wave + _rng_wave(201, 15.0) * 0.3).astype(np.float32)
    v2_wave = (ref_wave + _rng_wave(202, 15.0) * 0.3).astype(np.float32)

    def fake_decode(path: str, **_k) -> np.ndarray:
        if path.endswith("song.mp3"):
            return ref_wave
        if path.endswith("c1.mp4"):
            return v1_wave
        if path.endswith("c2.mp4"):
            return v2_wave
        raise RuntimeError("corrupt audio stream")

    monkeypatch.setattr(align, "decode_audio", fake_decode)

    from app import subtract

    precomputed: list[str] = []

    def fake_precompute(_db, doc_in, ref_shot):
        precomputed.append(ref_shot)
        assert doc_in["subtract_audio"] == {"reference_shot_id": ref_shot, "amount": 0.0}
        return 0

    monkeypatch.setattr(subtract, "precompute_all", fake_precompute)

    resp = client.post(f"/api/projects/{pid}/timeline/align", json={"base": rev, "reference_shot_id": ref_id})
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["timeline"]["doc"]["subtract_audio"] == {"reference_shot_id": ref_id, "amount": 0.0}
    assert precomputed == [ref_id]
    timeline_doc.check(out["timeline"]["doc"])
    by_src = {a["source_id"]: a for a in out["alignments"]}
    assert by_src[v1_id]["applied"] is True
    assert by_src[v2_id]["applied"] is True
    assert by_src[v3_id]["applied"] is False
    assert "corrupt audio stream" in (by_src[v3_id]["detail"] or "")

    # v1 and v2 occupy different video lanes so they do not overlap.
    lanes = {
        sh["source_id"]: sh.get("lane", 0)
        for sh in out["timeline"]["doc"]["shots"]
        if sh["source_id"] in (v1_id, v2_id)
    }
    assert set(lanes.values()) == {0, 1}


def test_align_preserves_linked_filters_and_nudges_overlapping_cameras(
    client: TestClient, engine, tmp_path, monkeypatch
):
    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "f1.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        v2_f = tmp_path / "f2.mp4"
        v2_f.write_bytes(b"v2" * 200)
        v2, _ = sources.add(s, str(v2_f), probe=answer(TAPE))
        a1_f = tmp_path / "song.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))
        p = projects.create(s, "Filters")
        for src in (v1, v2, a1):
            projects.add_source(s, p, src)
        doc = timeline_doc.empty()
        doc, v1_ids = timeline_doc.add(doc, v1.id, [("0", "15")], how="source", name="f1", at="0")
        doc, v2_ids = timeline_doc.add(doc, v2.id, [("0", "15")], how="source", name="f2", at="20")
        doc, a_ids = timeline_doc.add(doc, a1.id, [("0", "15")], how="source", name="song", at="0", domain="audio")
        # Linked filter pair: f_a attached to v1 (moves), f_b free 3s later (must preserve 3s spacing).
        doc, f_a = timeline_doc.add_filter(doc, "look", at="1", length="4", shot=v1_ids[0])
        doc, f_b = timeline_doc.add_filter(doc, "look", at="4", length="4", link=[f_a])
        # Unlinked free filter: shifts by pre-roll shift.
        doc, f_free = timeline_doc.add_filter(doc, "look", at="2", length="2")
        # Two camera filters attached to v1 and v2 that will be pulled to the same moment -> must be nudged apart.
        doc, cam1 = timeline_doc.add_filter(doc, "camera", at="0", length="5", shot=v1_ids[0])
        doc, cam2 = timeline_doc.add_filter(doc, "camera", at="20", length="5", shot=v2_ids[0])
        step = timelines.save(s, p, None, doc, label="seed", author="test")
        s.commit()
        pid, rev, ref_id = p.id, step.id, a_ids[0]

    ref_wave = _rng_wave(300, 15.0)
    # v1 has 3s pre-roll; v2 aligns to 0s relative to ref (so both cameras land near 3s -> overlap!).
    v1_wave = np.concatenate([_rng_wave(301, 3.0), ref_wave[: int(12.0 * align.SR)]]).astype(np.float32)
    v2_wave = (ref_wave + _rng_wave(302, 15.0) * 0.3).astype(np.float32)

    def fake_decode(path: str, **_k) -> np.ndarray:
        if path.endswith("song.mp3"):
            return ref_wave
        return v1_wave if path.endswith("f1.mp4") else v2_wave

    monkeypatch.setattr(align, "decode_audio", fake_decode)

    resp = client.post(f"/api/projects/{pid}/timeline/align", json={"base": rev, "reference_shot_id": ref_id})
    assert resp.status_code == 200, resp.text
    out_doc = resp.json()["timeline"]["doc"]
    timeline_doc.check(out_doc)
    by_f = {f["id"]: f for f in out_doc["filters"]}
    # Linked pair kept its exact 3s spacing.
    assert abs((float(by_f[f_b]["at"]) - float(by_f[f_a]["at"])) - 3.0) < 0.01
    # Unlinked free filter shifted by the ~3s pre-roll shift.
    assert abs(float(by_f[f_free]["at"]) - 5.0) < 0.05
    # Cameras do not overlap.
    c1_at, c2_at = float(by_f[cam1]["at"]), float(by_f[cam2]["at"])
    assert abs(c2_at - c1_at) >= 5.0 - 1e-6


def test_align_keeps_groups_together_preserves_exact_ref_and_skips_noop_save(
    client: TestClient, engine, tmp_path, monkeypatch
):
    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "g1.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        v2_f = tmp_path / "g2.mp4"
        v2_f.write_bytes(b"v2" * 200)
        v2, _ = sources.add(s, str(v2_f), probe=answer(TAPE))
        a1_f = tmp_path / "song.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))
        p = projects.create(s, "Groups")
        for src in (v1, v2, a1):
            projects.add_source(s, p, src)
        doc = timeline_doc.empty()
        doc, v1_ids = timeline_doc.add(doc, v1.id, [("0", "15")], how="source", name="g1", at="0")
        doc, v2_ids = timeline_doc.add(doc, v2.id, [("0", "15")], how="source", name="g2", at="20")
        doc, _ = timeline_doc.group(doc, [v1_ids[0], v2_ids[0]], name="Pair")
        # Put reference at a non-millisecond rational (10/3 s) so we verify exact rational preservation,
        # and group a companion audio shot with it so we verify ref-group members stay fixed.
        doc, a_ids = timeline_doc.add(doc, a1.id, [("0", "15")], how="source", name="song", at="10/3", domain="audio")
        doc, a2_ids = timeline_doc.add(
            doc, a1.id, [("0", "15")], how="source", name="song2", at="10/3", lane=1, domain="audio"
        )
        doc, _ = timeline_doc.group(doc, [a_ids[0], a2_ids[0]], name="RefGroup")
        step = timelines.save(s, p, None, doc, label="seed", author="test")
        s.commit()
        pid, rev, ref_id = p.id, step.id, a_ids[0]
        g1_shot, g2_shot, ref_mate = v1_ids[0], v2_ids[0], a2_ids[0]

    # 1. No-op alignment: all noise -> no revision saved, reference keeps exact "10/3".
    monkeypatch.setattr(align, "decode_audio", lambda path, **_k: _rng_wave(hash(path) & 0xFFFF, 15.0))
    noop = client.post(f"/api/projects/{pid}/timeline/align", json={"base": rev, "reference_shot_id": ref_id})
    assert noop.status_code == 200, noop.text
    noop_out = noop.json()
    assert noop_out["timeline"]["revision"] == rev
    ref_after_noop = next(sh for sh in noop_out["timeline"]["doc"]["shots"] if sh["id"] == ref_id)
    assert ref_after_noop["at"] == "10/3"

    # 2. Group alignment: v1 matches ref at +2s; v2 is unmatched noise, yet moves with group Pair keeping 20s spacing.
    ref_wave = _rng_wave(400, 15.0)
    v1_wave = (ref_wave[int(2.0 * align.SR) :] + _rng_wave(401, 13.0) * 0.2).astype(np.float32)
    v2_wave = _rng_wave(402, 15.0)

    def fake_decode(path: str, **_k) -> np.ndarray:
        if path.endswith("song.mp3"):
            return ref_wave
        return v1_wave if path.endswith("g1.mp4") else v2_wave

    monkeypatch.setattr(align, "decode_audio", fake_decode)
    aligned = client.post(f"/api/projects/{pid}/timeline/align", json={"base": rev, "reference_shot_id": ref_id})
    assert aligned.status_code == 200, aligned.text
    out = aligned.json()
    assert out["timeline"]["revision"] > rev
    by_shot = {sh["id"]: sh for sh in out["timeline"]["doc"]["shots"]}
    # Reference stayed at exact "10/3" (shift == 0).
    assert by_shot[ref_id]["at"] == "10/3"
    # Group spacing (20s) was preserved.
    g1_at = float(timeline_doc._t(by_shot[g1_shot]["at"]))  # pyright: ignore[reportPrivateUsage]
    g2_at = float(timeline_doc._t(by_shot[g2_shot]["at"]))  # pyright: ignore[reportPrivateUsage]
    assert abs((g2_at - g1_at) - 20.0) < 0.01
    by_a = {a["shot_id"]: a for a in out["alignments"]}
    assert by_a[g2_shot]["applied"] is True
    assert "group Pair" in (by_a[g2_shot]["detail"] or "")
    assert by_a[ref_mate]["method"] == "unchanged"
    assert by_a[ref_mate]["applied"] is False


def test_decode_audio_and_segments_in_helpers(engine, tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from strata_python import media

    from app import speech

    cmds: list[list[str]] = []

    def fake_out(cmd: list[str], **_k) -> bytes:
        cmds.append(cmd)
        return np.array([0.25, -0.5], dtype=np.float32).tobytes()

    monkeypatch.setattr(media, "tool", lambda name: name)
    monkeypatch.setattr(subprocess, "check_output", fake_out)
    pcm = align.decode_audio("/tmp/a.mp4", start=2.0, duration=10.0)
    assert pcm.shape == (2,)
    assert "-ss" in cmds[-1]
    assert "-t" in cmds[-1]
    assert align._gcc_phat(pcm, pcm) == (0.0, 0.0, 0.0)  # pyright: ignore[reportPrivateUsage]

    fake_res = SimpleNamespace(
        payload={
            "segments": [
                {"start": 0.0, "end": 1.0, "text": "early", "words": []},
                {"start": 2.0, "end": 5.0, "text": "doubtful", "doubtful": True, "words": []},
                {
                    "start": 2.5,
                    "end": 4.5,
                    "text": "jingle bells",
                    "words": [
                        {"start": 1.0, "end": 1.5, "word": "pre"},
                        {"start": 2.5, "end": 3.5, "word": "jingle"},
                        {"start": 3.5, "end": 4.5, "word": "bells"},
                    ],
                },
            ]
        }
    )
    monkeypatch.setattr(speech, "current", lambda _db, _src: fake_res)
    with Session(engine) as s:
        f = tmp_path / "seg.mp4"
        f.write_bytes(b"v" * 200)
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        s.commit()
        segs = align._segments_in(s, src, 2.0, 6.0)  # pyright: ignore[reportPrivateUsage]
        assert len(segs) == 1
        assert segs[0]["start"] == 0.5
        assert [w["word"] for w in segs[0]["words"]] == ["jingle", "bells"]


def test_measure_sync_curve_detects_global_drift_and_sync_points():
    sr = align.SR
    dur = 45.0
    t_all = np.arange(int(dur * sr), dtype=np.float32) / sr
    mod = (0.55 + 0.45 * np.sin(2 * np.pi * 1.1 * t_all)).astype(np.float32)
    ref = (_rng_wave(777, dur, sr=sr) * mod).astype(np.float32)
    # Resample ref to simulate a clip running 0.15% fast (+1500 ppm)
    t_clip = np.arange(int(dur * sr), dtype=np.float64) * 1.0015
    valid = t_clip < len(ref) - 1
    clip = np.interp(t_clip[valid], np.arange(len(ref), dtype=np.float64), ref).astype(np.float32)

    ic, speed, drift_ppm, sync_pts = align.measure_sync_curve(ref, clip, sr=sr)
    assert abs(ic) < 0.05
    assert 1000.0 <= drift_ppm <= 2000.0
    assert 0.997 <= speed <= 0.9995
    assert len(sync_pts) >= 5

    # Short clips return no-op defaults
    assert align.measure_sync_curve(ref[: sr * 5], clip[: sr * 5], sr=sr) == (0.0, 1.0, 0.0, [])
    # Envelope lag helper handles short input and detects known lag
    assert align._env_lag_local(ref[:100], ref[:100], sr=sr) == (0.0, 0.0)  # pyright: ignore[reportPrivateUsage]
    t = np.arange(sr * 6, dtype=np.float32) / sr
    env = (0.5 + 0.5 * np.sin(2 * np.pi * 1.3 * t)).astype(np.float32)
    a_sig = (env * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)
    lag_samples = int(0.08 * sr)
    b_sig = np.zeros_like(a_sig)
    b_sig[:-lag_samples] = a_sig[lag_samples:]
    e_off, corr = align._env_lag_local(a_sig, b_sig, sr=sr)  # pyright: ignore[reportPrivateUsage]
    assert corr > 0.7
    assert abs(e_off - 0.08) < 0.03
