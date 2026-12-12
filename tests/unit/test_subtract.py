"""Tests for reference-guided backing-track subtraction (`app.subtract`), API routes, and render planning."""

import subprocess

import numpy as np
import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import media

from app import jobs, projects, sources, subtract, timeline_doc, timeline_render, timelines


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _modulated_tone(sr: int, dur: float, freqs: list[float], mod_hz: float, seed: int) -> np.ndarray:
    t = np.arange(int(sr * dur), dtype=np.float32) / sr
    env = (0.55 + 0.45 * np.sin(2 * np.pi * mod_hz * t + seed)).astype(np.float32)
    sig = sum(np.sin(2 * np.pi * f * t + seed * 0.7) for f in freqs) / max(1, len(freqs))
    return (env * sig).astype(np.float32)


def test_subtract_reference_reduces_backing_bleed_and_handles_stereo_and_lags():
    sr = 16000
    ref = _modulated_tone(sr, 4.0, [300.0, 600.0, 1200.0], mod_hz=1.7, seed=1)
    voice = _modulated_tone(sr, 4.0, [2600.0, 3200.0], mod_hz=2.9, seed=7)

    # Shift ref by +32 ms to exercise positive fine-lag alignment; mix bleed + foreground voice.
    shift = int(0.032 * sr)
    bleed = np.zeros_like(ref)
    bleed[shift:] = 0.5 * ref[:-shift]
    mic = (bleed + 0.3 * voice).astype(np.float32)

    # strength=0 is a no-op
    same, b0 = subtract.subtract_reference(mic, ref, strength=0.0, sr=sr, n_fft=512, hop=128)
    assert b0 == 0.0
    assert np.allclose(same, mic)

    # Short input (< n_fft) and too-few-frames input (< 4 STFT frames) are safe no-ops
    tiny = np.zeros(100, dtype=np.float32)
    out_tiny, bt = subtract.subtract_reference(tiny, tiny, strength=1.0, sr=sr, n_fft=512, hop=128)
    assert bt == 0.0
    assert out_tiny.shape == (100,)
    short = np.zeros(600, dtype=np.float32)
    _, bs = subtract.subtract_reference(short, short, strength=1.0, sr=sr, n_fft=512, hop=128)
    assert bs == 0.0
    assert subtract._stft(tiny, 512, 128).shape == (0, 257)  # pyright: ignore[reportPrivateUsage]

    # Full subtraction reduces bleed band energy substantially and split_reference is an exact additive decomposition
    cleaned, bleed_part, bleed_frac = subtract.split_reference(mic, ref, sr=sr, n_fft=512, hop=128)
    assert bleed_frac > 0.15
    assert float(np.sqrt(np.mean(cleaned**2))) < float(np.sqrt(np.mean(mic**2))) * 0.85
    assert np.allclose(cleaned + bleed_part, mic, atol=1e-5)

    # Stereo (2, N) input and negative fine-lag (-32 ms), plus piecewise sync_points
    bleed_neg = np.zeros_like(ref)
    bleed_neg[:-shift] = 0.5 * ref[shift:]
    stereo = np.stack([bleed_neg + 0.2 * voice, bleed_neg * 0.8 + 0.2 * voice], axis=0).astype(np.float32)
    cleaned_st, bleed_st = subtract.subtract_reference(stereo, ref, strength=0.8, sr=sr, n_fft=512, hop=128)
    assert cleaned_st.shape == stereo.shape
    assert bleed_st > 0.1
    cleaned_sp, bleed_sp = subtract.subtract_reference(
        stereo, ref, strength=0.8, sr=sr, n_fft=512, hop=128, sync_points=[[0.0, 0.032], [4.0, 0.032]]
    )
    assert cleaned_sp.shape == stereo.shape
    assert bleed_sp > 0.1


def test_decode_stereo_and_encode_flac_and_cleanup(tmp_path, monkeypatch):
    cmds: list[list[str]] = []

    def fake_out(cmd: list[str], **_k) -> bytes:
        cmds.append(cmd)
        return np.array([0.1, -0.1, 0.2, -0.2], dtype=np.float32).tobytes()

    monkeypatch.setattr(media, "tool", lambda name: name)
    monkeypatch.setattr(subprocess, "check_output", fake_out)
    pcm = subtract.decode_stereo("/tmp/a.mp4", start=1.5, duration=2.0, speed=0.998)
    assert pcm.shape == (2, 2)
    assert "-ss" in cmds[-1]
    assert "atempo=0.998000" in cmds[-1]

    monkeypatch.setattr(subprocess, "check_output", lambda *_a, **_k: b"")
    assert subtract.decode_stereo("/tmp/empty.mp4", start=0.0, duration=1.0).shape == (2, 0)

    def fake_run(cmd: list[str], *, input: bytes = b"", check: bool = False, **_k):
        assert check is True
        assert len(input) > 0
        with open(cmd[-1], "wb") as f:
            f.write(b"fLaC-mock")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    dest = str(tmp_path / "sub" / "out.flac")
    subtract.encode_flac(pcm, dest)
    assert (tmp_path / "sub" / "out.flac").read_bytes() == b"fLaC-mock"

    def fail_run(cmd: list[str], **_k):
        with open(cmd[-1], "wb") as f:
            f.write(b"partial")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(subprocess, "run", fail_run)
    with pytest.raises(subprocess.CalledProcessError):
        subtract.encode_flac(pcm, str(tmp_path / "sub" / "fail.flac"))
    assert not list((tmp_path / "sub").glob("*.tmp.*.flac"))


def test_subtract_edit_route_streaming_and_render_plan(client: TestClient, engine, tmp_path, monkeypatch):
    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "cam1.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        a1_f = tmp_path / "song.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))
        p = projects.create(s, "Subtract Test")
        projects.add_source(s, p, v1)
        projects.add_source(s, p, a1)
        doc = timeline_doc.empty()
        doc, v_ids = timeline_doc.add(doc, v1.id, [("0", "2")], how="source", name="cam1", at="0")
        doc, a_ids = timeline_doc.add(doc, a1.id, [("0", "1")], how="source", name="song", at="0.5", domain="audio")
        rev = timelines.save(s, p, None, doc, label="seed", author="test")
        s.commit()
        pid, rev_id, v1_id, v_shot, a_shot = p.id, rev.id, v1.id, v_ids[0], a_ids[0]

    base = f"/api/projects/{pid}/timeline"
    # Before subtraction is enabled, streaming returns 404
    assert client.get(f"{base}/subtracted/{v_shot}").status_code == 404

    # Invalid amount is rejected (400)
    bad = client.post(
        f"{base}/edit",
        json={"base": rev_id, "op": "subtract", "reference_shot_id": a_shot, "amount": 1.5},
    )
    assert bad.status_code == 400

    # Mock ffmpeg decode/encode for deterministic fast precompute + streaming + render planning
    calls = {"encode": 0}

    def fake_decode(
        _path: str, *, start: float, duration: float, sr: int = subtract.SR, speed: float = 1.0
    ) -> np.ndarray:
        n = max(1, round(duration * sr))
        t = np.arange(n, dtype=np.float32) / sr
        wave = np.sin(2 * np.pi * 440.0 * t + start).astype(np.float32)
        return np.stack([wave, wave], axis=0)

    def fake_encode(_audio: np.ndarray, dest: str, *, sr: int = subtract.SR) -> None:
        calls["encode"] += 1
        import os

        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(b"fLaC-bleed" if dest.endswith(".bleed.flac") else b"fLaC-clean")

    monkeypatch.setattr(subtract, "decode_stereo", fake_decode)
    monkeypatch.setattr(subtract, "encode_flac", fake_encode)

    # Enable 75% subtraction (pre-splits clean + bleed FLAC pair once)
    r1 = client.post(
        f"{base}/edit",
        json={"base": rev_id, "op": "subtract", "reference_shot_id": a_shot, "amount": 0.75},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["doc"]["subtract_audio"] == {"reference_shot_id": a_shot, "amount": 0.75}
    assert "75%" in r1.json()["label"]
    assert calls["encode"] == 2  # clean + bleed

    # GET streams both clean and bleed directly from the warm cache without re-encoding
    resp_clean = client.get(f"{base}/subtracted/{v_shot}?part=clean")
    assert resp_clean.status_code == 200
    assert resp_clean.headers["content-type"] == "audio/flac"
    assert resp_clean.content == b"fLaC-clean"

    resp_bleed = client.get(f"{base}/subtracted/{v_shot}?part=bleed&sig=test")
    assert resp_bleed.status_code == 200
    assert resp_bleed.content == b"fLaC-bleed"
    assert calls["encode"] == 2

    # Changing subtraction amount to 0.25 or 0.0 reuses the exact same cached split (zero re-encoding!)
    r_mid = client.post(
        f"{base}/edit",
        json={"base": r1.json()["revision"], "op": "subtract", "reference_shot_id": a_shot, "amount": 0.25},
    )
    assert r_mid.status_code == 200
    assert r_mid.json()["doc"]["subtract_audio"] == {"reference_shot_id": a_shot, "amount": 0.25}
    assert calls["encode"] == 2

    # Missing stem returns 404; reference shot itself returns 404
    assert client.get(f"{base}/subtracted/{v_shot}?part=clean&stem=nonexistent").status_code == 404
    assert client.get(f"{base}/subtracted/{a_shot}").status_code == 404

    # Non-overlapping shot, silent video shot, and empty decode return None from ensure_split
    with Session(engine) as s:
        proj = projects.get(s, pid)
        silent_f = tmp_path / "silent_sub.mp4"
        silent_f.write_bytes(b"s" * 200)
        silent_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "video"]}
        silent_src, _ = sources.add(s, str(silent_f), probe=answer(silent_probe))
        projects.add_source(s, proj, silent_src)
        s.commit()
        d_extra = r1.json()["doc"]
        d_extra, late_ids = timeline_doc.add(
            d_extra, silent_src.id, [("0", "2")], how="source", name="sil", at="0", lane=1
        )
        d_extra, far_ids = timeline_doc.add(
            d_extra, silent_src.id, [("0", "2")], how="source", name="far", at="20", lane=1
        )
        assert subtract.ensure_split(s, d_extra, far_ids[0], a_shot) is None
        assert subtract.ensure_split(s, d_extra, late_ids[0], a_shot) is None
        # Empty decode on a fresh shot returns None
        d_extra, empty_ids = timeline_doc.add(
            d_extra, v1_id, [("0", "2")], how="source", name="empty", at="0.1", lane=2
        )
        monkeypatch.setattr(subtract, "decode_stereo", lambda *_a, **_k: np.zeros((2, 0), dtype=np.float32))
        assert subtract.ensure_split(s, d_extra, empty_ids[0], a_shot) is None
        monkeypatch.setattr(subtract, "decode_stereo", fake_decode)

    # Render plan mixes clean + attenuated bleed for v_shot (amount=0.75) and original audio for a_shot
    with Session(engine) as s:
        proj = projects.get(s, pid)
        plan = timeline_render.plan(s, proj, r1.json()["doc"], timeline_render.PREVIEW)
        assert plan.custom_audio is True
        v_tracks = [t for t in plan.mix_audio if t.shot == v_shot]
        a_tracks = [t for t in plan.mix_audio if t.shot == a_shot]
        assert len(v_tracks) == 2
        assert any(t.stem_key.startswith("sub:clean:") for t in v_tracks)
        assert any(t.stem_key.startswith("sub:bleed:") and t.gain_db < -10.0 for t in v_tracks)
        assert len(a_tracks) == 1
        assert a_tracks[0].stem_key == ""

    # Setting amount=0.0 keeps subtract_audio active (so browser doesn't reload audio); reference_shot_id=None clears it
    r2 = client.post(
        f"{base}/edit",
        json={"base": r_mid.json()["revision"], "op": "subtract", "reference_shot_id": a_shot, "amount": 0.0},
    )
    assert r2.status_code == 200
    assert r2.json()["doc"]["subtract_audio"] == {"reference_shot_id": a_shot, "amount": 0.0}

    r2_clear = client.post(
        f"{base}/edit",
        json={"base": r2.json()["revision"], "op": "subtract", "reference_shot_id": None, "amount": 0.0},
    )
    assert r2_clear.status_code == 200
    assert "subtract_audio" not in r2_clear.json()["doc"]

    # Re-enabling then deleting the reference shot clears subtract_audio automatically
    r3 = client.post(
        f"{base}/edit",
        json={"base": r2_clear.json()["revision"], "op": "subtract", "reference_shot_id": a_shot, "amount": 0.5},
    )
    assert r3.status_code == 200
    r4 = client.post(
        f"{base}/edit",
        json={"base": r3.json()["revision"], "op": "delete", "shots": [a_shot]},
    )
    assert r4.status_code == 200
    assert "subtract_audio" not in r4.json()["doc"]


def test_subtract_splits_stems_and_renders_stem_halves(client: TestClient, engine, tmp_path, monkeypatch):
    import os

    from app import results as results_mod
    from app import settings as settings_mod
    from app import stems as stems_mod

    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "cam1.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        a1_f = tmp_path / "song.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))
        # Seed a separated speech stem for v1
        rel = os.path.join("stems", f"src-{v1.id}")
        folder = os.path.join(settings_mod.SETTINGS.home(), rel)
        os.makedirs(folder, exist_ok=True)
        for name in stems_mod.ALL_STEMS:
            with open(os.path.join(folder, f"{name}.flac"), "wb") as f:
                f.write(b"fLaC-stem")
        results_mod.record(
            s,
            v1,
            stems_mod.KIND,
            results_mod.Provenance(role=stems_mod.ROLE, model="m", settings_hash="h"),
            inputs=[v1.sha256 or ""],
            parameters=stems_mod.PARAMETERS,
            payload={"stems": {n: f"{n}.flac" for n in stems_mod.ALL_STEMS}},
            file=rel,
        )
        p = projects.create(s, "Stem Subtract")
        projects.add_source(s, p, v1)
        projects.add_source(s, p, a1)
        doc = timeline_doc.empty()
        doc, v_ids = timeline_doc.add(doc, v1.id, [("0", "2")], how="source", name="cam1", at="0")
        doc, a_ids = timeline_doc.add(doc, a1.id, [("0", "1")], how="source", name="song", at="0.5", domain="audio")
        doc = timeline_doc.set_audio(
            doc, v_ids[0], mute=True, stems=[{"stem": "speech", "gain_db": 0.0, "mute": False}]
        )
        rev = timelines.save(s, p, None, doc, label="seed", author="test")
        s.commit()
        pid, rev_id, v_shot, a_shot = p.id, rev.id, v_ids[0], a_ids[0]

    def fake_decode(_path: str, *, start: float, duration: float, sr: int = subtract.SR, speed: float = 1.0):
        n = max(1, round(duration * sr))
        t = np.arange(n, dtype=np.float32) / sr
        w = np.sin(2 * np.pi * 440.0 * t + start).astype(np.float32)
        return np.stack([w, w], axis=0)

    def fake_encode(_audio: np.ndarray, dest: str, *, sr: int = subtract.SR) -> None:
        import os

        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(b"fLaC-stem-bleed" if dest.endswith(".bleed.flac") else b"fLaC-stem-clean")

    monkeypatch.setattr(subtract, "decode_stereo", fake_decode)
    monkeypatch.setattr(subtract, "encode_flac", fake_encode)

    base = f"/api/projects/{pid}/timeline"
    r1 = client.post(
        f"{base}/edit",
        json={"base": rev_id, "op": "subtract", "reference_shot_id": a_shot, "amount": 0.5},
    )
    assert r1.status_code == 200, r1.text

    # Stream both clean and bleed halves of the speech stem
    rc = client.get(f"{base}/subtracted/{v_shot}?part=clean&stem=speech")
    rb = client.get(f"{base}/subtracted/{v_shot}?part=bleed&stem=speech")
    assert rc.status_code == 200
    assert rc.content == b"fLaC-stem-clean"
    assert rb.status_code == 200
    assert rb.content == b"fLaC-stem-bleed"

    # Render plan splits the enabled speech stem into clean + attenuated bleed tracks
    with Session(engine) as s:
        proj = projects.get(s, pid)
        plan = timeline_render.plan(s, proj, r1.json()["doc"], timeline_render.FULL)
        v_tracks = [t for t in plan.mix_audio if t.shot == v_shot]
        assert any(t.label == "speech" and "clean:" in t.stem_key for t in v_tracks)
        assert any(t.label == "speech:bleed" and "bleed:" in t.stem_key for t in v_tracks)
