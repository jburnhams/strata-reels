"""Tests for per-track perceived loudness (`app.loudness`), timeline levels API, and normalized render planning."""

import math
import os
import subprocess

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import media

from app import jobs, loudness, projects, results, settings, sources, stems, timeline_doc, timeline_render, timelines


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def test_norm_gain_db_and_measure_lufs(monkeypatch) -> None:
    assert loudness.norm_gain_db(-22.0) == 6.0
    assert loudness.norm_gain_db(-10.0) == -6.0
    assert loudness.norm_gain_db(-60.0) == loudness.MAX_NORM_GAIN_DB
    assert loudness.norm_gain_db(20.0) == -loudness.MAX_NORM_GAIN_DB
    assert loudness.norm_gain_db(None) == 0.0
    assert loudness.norm_gain_db(math.nan) == 0.0

    # Post-subtraction perceived loudness: exact at 0 and 1, monotonic power interpolation in between
    assert loudness.post_subtract_lufs(-20.0, -26.0, 0.0) == -20.0
    assert loudness.post_subtract_lufs(-20.0, -26.0, 1.0) == -26.0
    mid = loudness.post_subtract_lufs(-20.0, -26.0, 0.5)
    assert mid is not None
    assert -26.0 < mid < -20.0
    assert loudness.post_subtract_lufs(-20.0, None, 0.5) == -20.0
    assert loudness.post_subtract_lufs(None, -26.0, 0.5) == -26.0

    monkeypatch.setattr(media, "tool", lambda name: name)
    cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_k):
        cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="Summary:\n  I: -23.4 LUFS\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert loudness.measure_lufs("/tmp/a.mp4", start=1.5, duration=5.0) == -23.4
    assert "-ss" in cmds[-1]
    assert "-t" in cmds[-1]

    # Silent / -inf returns None
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, stdout="", stderr="  I: -70.0 LUFS\n"),
    )
    assert loudness.measure_lufs("/tmp/silent.mp4") is None

    # No matching line or subprocess error returns None
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="invalid"),
    )
    assert loudness.measure_lufs("/tmp/bad.mp4") is None

    def fail_run(*_a, **_k):
        raise OSError("boom")

    monkeypatch.setattr(subprocess, "run", fail_run)
    assert loudness.measure_lufs("/tmp/err.mp4") is None


def test_cached_lufs_levels_route_and_normalized_render_plan(client: TestClient, engine, tmp_path, monkeypatch) -> None:
    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "cam1.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        a1_f = tmp_path / "song.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))
        rel = os.path.join("stems", f"src-{v1.id}")
        folder = os.path.join(settings.SETTINGS.home(), rel)
        os.makedirs(folder, exist_ok=True)
        for name in stems.ALL_STEMS:
            with open(os.path.join(folder, f"{name}.flac"), "wb") as f:
                f.write(b"fLaC-stem")
        results.record(
            s,
            v1,
            stems.KIND,
            results.Provenance(role=stems.ROLE, model="m", settings_hash="h"),
            inputs=[v1.sha256 or ""],
            parameters=stems.PARAMETERS,
            payload={"stems": {n: f"{n}.flac" for n in stems.ALL_STEMS}},
            file=rel,
        )
        p = projects.create(s, "Loudness Test")
        projects.add_source(s, p, v1)
        projects.add_source(s, p, a1)
        doc = timeline_doc.empty()
        doc, v_ids = timeline_doc.add(doc, v1.id, [("0", "2")], how="source", name="cam1", at="0")
        doc, a_ids = timeline_doc.add(doc, a1.id, [("0", "2")], how="source", name="song", at="0", domain="audio")
        rev = timelines.save(s, p, None, doc, label="seed", author="test")
        s.commit()
        pid, rev_id, v_shot, a_shot = p.id, rev.id, v_ids[0], a_ids[0]

    # Defaults: video shot normalize=True, audio shot normalize=False
    assert timeline_doc.shot_normalize(doc["shots"][0]) is True
    assert timeline_doc.shot_normalize(doc["shots"][1]) is False
    assert timeline_doc.stem_normalize({"stem": "speech", "gain_db": 0.0, "mute": False}) is False

    calls = {"measure": 0}

    def fake_measure_status(path: str, *, start: float = 0.0, duration: float | None = None):
        del start, duration
        calls["measure"] += 1
        if path.endswith(".clean.flac"):
            return "ok", -28.0
        if path.endswith("song.mp3"):
            return "ok", -12.0
        if path.endswith("speech.flac"):
            return "ok", -26.0
        return "ok", -24.0

    monkeypatch.setattr(loudness, "_measure_with_status", fake_measure_status)

    # Empty timeline levels returns empty dict
    r_levels = client.get(f"/api/projects/{pid}/timeline/levels")
    assert r_levels.status_code == 200
    body = r_levels.json()
    assert body["target_lufs"] == loudness.TARGET_LUFS
    assert body["levels"][f"{v_shot}:main"] == -24.0
    assert body["levels"][f"{v_shot}:speech"] == -26.0
    assert body["levels"][f"{a_shot}:main"] == -12.0
    first_count = calls["measure"]
    assert first_count >= 3

    # Second call serves entirely from disk cache
    r_levels2 = client.get(f"/api/projects/{pid}/timeline/levels")
    assert r_levels2.status_code == 200
    assert calls["measure"] == first_count

    # Render plan applies +8 dB norm to video (default normalize=True) and 0 dB norm to audio (default normalize=False)
    with Session(engine) as s:
        proj = projects.get(s, pid)
        plan = timeline_render.plan(s, proj, timelines.get(s, proj).doc, timeline_render.PREVIEW)
        by_shot = {t.shot: t for t in plan.mix_audio}
        assert by_shot[v_shot].gain_db == pytest.approx(8.0)
        assert by_shot[a_shot].gain_db == pytest.approx(0.0)

    # Toggle normalize=False on video, enable speech stem with normalize=True, and normalize=True on audio
    r_v = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={
            "base": rev_id,
            "op": "audio",
            "shots": [v_shot],
            "gain_db": -2.0,
            "normalize": False,
            "mute": False,
            "stems": [{"stem": "speech", "gain_db": 1.0, "mute": False, "normalize": True}],
        },
    )
    assert r_v.status_code == 200
    r_a = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={"base": r_v.json()["revision"], "op": "audio", "shots": [a_shot], "normalize": True},
    )
    assert r_a.status_code == 200

    with Session(engine) as s:
        proj = projects.get(s, pid)
        plan2 = timeline_render.plan(s, proj, r_a.json()["doc"], timeline_render.FULL)
        tracks = {(t.shot, t.label): t.gain_db for t in plan2.mix_audio}
        assert tracks[(v_shot, "main")] == pytest.approx(-2.0)  # normalize=False
        assert tracks[(v_shot, "speech")] == pytest.approx(11.0)  # 1.0 + (-16 - -26) = +11 dB
        assert tracks[(a_shot, "main")] == pytest.approx(-4.0)  # 0.0 + (-16 - -12) = -4 dB

    # Simple single-lane (non-custom-audio) timeline still applies video normalization in Piece.gain_db
    with Session(engine) as s:
        proj = projects.get(s, pid)
        simple_doc = timeline_doc.empty()
        simple_doc, _ = timeline_doc.add(
            simple_doc, int(doc["shots"][0]["source_id"]), [("0", "2")], how="source", name="cam1", at="0"
        )
        simple_plan = timeline_render.plan(s, proj, simple_doc, timeline_render.PREVIEW)
        assert simple_plan.custom_audio is False
        assert simple_plan.items[0].gain_db == pytest.approx(8.0)

    # Transient errors are NOT cached (next call retries)
    err_file = tmp_path / "transient.mp4"
    err_file.write_bytes(b"transient")
    attempts = {"n": 0}

    def fail_then_ok(*_a, **_k):
        attempts["n"] += 1
        return ("error", None) if attempts["n"] == 1 else ("ok", -19.0)

    monkeypatch.setattr(loudness, "_measure_with_status", fail_then_ok)
    assert loudness.cached_lufs(str(err_file)) is None
    assert loudness.cached_lufs(str(err_file)) == -19.0
    assert attempts["n"] == 2
