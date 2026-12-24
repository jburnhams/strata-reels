"""Unit tests for Stage 4C audio decomposition, append-only speaker stems, speaker identification,
and multi-track stem-mix rendering (`app/stems.py` and `app/renders.py`)."""

from __future__ import annotations

import array
import math
import os
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

import pytest
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import mediatime, render
from strata_python.clients import models as sm

from app import jobs, projects, renders, sources, stems
from app.models import Reel, Render, Revision, Source


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _make_fake_pcm_file(path: str, freq: float, duration: float = 3.0, sr: int = stems.SAMPLE_RATE) -> str:
    n = round(duration * sr)
    buf = array.array("f", (0.25 * math.sin(2.0 * math.pi * freq * i / sr) for i in range(n)))
    with open(path, "wb") as f:
        f.write(buf.tobytes())
    return path


def _patch_audio_io(monkeypatch) -> None:
    """Stand in for ffmpeg float32le pipes on unit runners without ffmpeg (real ffmpeg is tested in
    tests/integration/test_stems_ffmpeg.py)."""

    def read_f32(path: str, *, sample_rate: int = stems.SAMPLE_RATE) -> array.array[float]:
        buf = array.array("f")
        with open(path, "rb") as f:
            buf.frombytes(f.read())
        return buf

    def write_f32(samples: array.array[float], out_path: str, *, sample_rate: int = stems.SAMPLE_RATE) -> None:
        with open(out_path, "wb") as f:
            f.write(samples.tobytes())

    monkeypatch.setattr(stems, "_read_f32_mono", read_f32)
    monkeypatch.setattr(stems, "_write_flac_mono", write_f32)


def _added(engine: Engine, tmp_path) -> Source:
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        src.sha256 = "ab" * 32
        s.commit()
    return src


def _rev(reel_id: int, key: str, clips: list[dict[str, Any]]) -> Revision:
    return Revision(
        reel_id=reel_id,
        key=key,
        base_id=None,
        author="human",
        planner=None,
        inputs={},
        clips=clips,
        conflicts=[],
        target=60.0,
        duration="2",
    )


def test_decompose_speaker_stems_identify_confirm_and_render(engine, tmp_path, monkeypatch):
    _patch_audio_io(monkeypatch)
    src = _added(engine, tmp_path)
    out_dir = tmp_path / "service_out"
    out_dir.mkdir()
    speech_src = _make_fake_pcm_file(str(out_dir / "speech.flac"), 440, duration=3.0)
    music_src = _make_fake_pcm_file(str(out_dir / "music.flac"), 220, duration=3.0)
    sfx_src = _make_fake_pcm_file(str(out_dir / "sfx.flac"), 880, duration=3.0)
    res_src = _make_fake_pcm_file(str(out_dir / "residual.flac"), 110, duration=3.0)
    sep0 = _make_fake_pcm_file(str(out_dir / "sep0.flac"), 660, duration=0.8)
    sep1 = _make_fake_pcm_file(str(out_dir / "sep1.flac"), 330, duration=0.8)

    monkeypatch.setattr(sm, "role_settings", lambda role: None)

    def fake_run_with_prov(role, params, app, priority="normal", model=None, timeout=None):
        assert role == "separate-audio"
        return (
            {
                "stems": {"speech": speech_src, "music": music_src, "sfx": sfx_src, "residual": res_src},
                "levels_db": {"mix": -14.0, "speech": -16.0, "music": -20.0, "sfx": -24.0, "residual": -48.0},
                "duration": 3.0,
                "sample_rate": 48000,
            },
            sm.Provenance(model="bandit-v2-multi", options={}, settings_hash="h1", job_id=1),
        )

    monkeypatch.setattr(sm, "run_with_provenance", fake_run_with_prov)

    with Session(engine) as s:
        res, is_new = stems.decompose(s, src)
        assert is_new
        assert res.kind == "audio-stems"
        assert res.model == "bandit-v2-multi"
        paths = stems.stem_paths(res)
        assert set(paths) == {"speech", "music", "sfx", "residual"}
        assert all(os.path.isfile(p) for p in paths.values())

        # Build append-only speaker-stems Result with 2-speaker overlap [1.0, 1.8] where sep0~S2, sep1~S1 (swapped!)
        monkeypatch.setattr(
            sm,
            "run",
            lambda role, params, app, **kw: {"sources": [sep0, sep1]} if role == "separate-speech" else {},
        )
        monkeypatch.setattr(
            sm,
            "speaker_embeddings",
            lambda items, app, **kw: {
                "embeddings": [
                    [0.0, 1.0, 0.0],
                    [1.0, 0.0, 0.0],
                    [1.0, 0.0, 0.0],
                    [0.0, 1.0, 0.0],
                ]
            },
        )
        turns = [(0.0, 1.8, "S1"), (1.0, 3.0, "S2")]
        spk_res, spk_new = stems.build_speaker_stems(s, src, stems_result=res, turns=turns)
        assert spk_new
        assert spk_res.kind == "speaker-stems"
        assert spk_res.id != res.id
        # Re-running with the exact same turns hits cache
        spk_res_cached, spk_new_cached = stems.build_speaker_stems(s, src, stems_result=res, turns=turns)
        assert not spk_new_cached
        assert spk_res_cached.id == spk_res.id
        spk_paths = stems.stem_paths(spk_res)
        assert set(spk_paths) == {"speaker:S1", "speaker:S2"}
        assert all(os.path.isfile(p) for p in spk_paths.values())

        # Identify speakers against shared voice store
        http_calls: list[tuple[str, str, Any]] = []

        def fake_request(method: str, path: str, body: Any = None, **_kw: Any) -> dict[str, Any]:
            http_calls.append((method, path, body))
            if path == "/api/voices/identify":
                return {"matches": [{"identity_id": 7, "name": "Alice", "similarity": 0.88, "clips": 3}]}
            if path == "/api/voices/clips":
                return {"id": 42}
            if path == "/api/voices/assign":
                return {"batch": 9}
            raise AssertionError(path)

        monkeypatch.setattr(sm, "request", fake_request)
        suggestions = stems.identify_speakers(s, src, speaker_stems_result=spk_res)
        assert suggestions["S1"][0]["identity_id"] == 7
        assert suggestions["S2"][0]["name"] == "Alice"

        # Confirm speaker identity -> records Override + indexes/assigns in shared voice store
        stems.confirm_speaker(s, src, speaker_label="S1", identity_id=7, name="Alice", speaker_stems_result=spk_res)
        stems.confirm_speaker(s, src, speaker_label="S2", identity_id=8, name="Bob", speaker_stems_result=spk_res)
        ident_map = stems.speaker_identities(s, src)
        assert ident_map == {
            "S1": {"identity_id": 7, "name": "Alice"},
            "S2": {"identity_id": 8, "name": "Bob"},
        }
        assert any(p == "/api/voices/clips" and b["source_kind"] == "separated" for _, p, b in http_calls)
        assert any(p == "/api/voices/assign" and b["identity_id"] == 7 for _, p, b in http_calls)

        # Cached decompose returns existing result without re-running
        monkeypatch.setattr(
            sm,
            "role_settings",
            lambda role: type("RS", (), {"model": "bandit-v2-multi", "settings_hash": "h1"})(),
        )
        res_cached, is_new_cached = stems.decompose(s, src)
        assert not is_new_cached
        assert res_cached.id == res.id

        # Resolve clip stems & verify renders.key_of changes on stem_mix AND on rebuilt speaker-stems
        skey, resolved = stems.resolve_clip_stems(s, src, {"music": {"gain_db": -6.0}, "sfx": {"mute": True}})
        assert skey == f"{res.cache_key}+{spk_res.cache_key}"
        by_name = {r["name"]: r for r in resolved}
        assert set(by_name) == {"speaker:S1", "speaker:S2", "music", "sfx", "residual"}
        assert by_name["music"]["gain_db"] == -6.0
        assert by_name["sfx"]["mute"] is True
        assert by_name["speaker:S1"]["gain_db"] == 0.0

        reel = Reel(project_id=projects.library(s).id, source_id=src.id, name="Test", target="60")
        s.add(reel)
        s.flush()
        rev_plain = _rev(reel.id, "r1", [{"id": "c1", "source_id": src.id, "start": "0", "end": "2"}])
        rev_mix1 = _rev(
            reel.id,
            "r2",
            [{"id": "c1", "source_id": src.id, "start": "0", "end": "2", "stem_mix": {"music": {"mute": True}}}],
        )
        rev_mix2 = _rev(
            reel.id,
            "r3",
            [{"id": "c1", "source_id": src.id, "start": "0", "end": "2", "stem_mix": {"music": {"gain_db": -6.0}}}],
        )
        s.add_all([rev_plain, rev_mix1, rev_mix2])
        s.commit()

        k_plain = renders.key_of(s, rev_plain)
        k_mix1 = renders.key_of(s, rev_mix1)
        k_mix2 = renders.key_of(s, rev_mix2)
        assert len({k_plain, k_mix1, k_mix2}) == 3

        # Rebuilding speaker stems with corrected turns creates a new Result and invalidates renders.key_of
        spk_res2, spk_new2 = stems.build_speaker_stems(
            s, src, stems_result=res, turns=[(0.0, 1.5, "S1"), (1.2, 3.0, "S2")], separate_overlaps=False
        )
        assert spk_new2
        assert spk_res2.cache_key != spk_res.cache_key
        assert renders.key_of(s, rev_mix1) != k_mix1

        # renders.make() refuses if stems changed after the render row was queued
        r_stale = Render(reel_id=reel.id, revision_id=rev_mix1.id, key=k_mix1)
        s.add(r_stale)
        s.commit()
        with pytest.raises(ValueError, match="audio stems, look or colour fix changed"):
            renders.make(s, r_stale)

        # renders.make() raises cleanly if strata-python lacks AudioStem
        r_row = Render(reel_id=reel.id, revision_id=rev_mix1.id, key=renders.key_of(s, rev_mix1))
        s.add(r_row)
        s.commit()
        monkeypatch.delattr(render, "AudioStem", raising=False)
        with pytest.raises(RuntimeError, match="AudioStem"):
            renders.make(s, r_row)

        # renders.make() passes AudioStem objects to render.Cut and scrubs stem paths in manifest
        @dataclass(frozen=True)
        class FakeAudioStem:
            path: str
            gain_db: float = 0.0
            mute: bool = False

        @dataclass(frozen=True)
        class FakeCut:
            path: str
            span: Any
            gain_db: float = 0.0
            audio_stems: tuple[FakeAudioStem, ...] = ()
            grade: Any = None
            look: Any = None

        captured: list[Any] = []

        def fake_render(cuts, target, *, output, progress=None, timeout=None):
            captured.extend(cuts)
            with open(target, "wb") as f:
                f.write(b"mp4")
            return render.Rendered(
                probe=answer(TAPE),
                frames=50,
                duration=Fraction(2, 1),
                rate=mediatime.Rate(Fraction(25)),
                width=320,
                height=240,
                command=["ffmpeg", "-i", cuts[0].path, "-i", cuts[0].audio_stems[0].path, str(target)],
                ffmpeg="test",
                sha256="0" * 64,
                bytes=3,
                cuts=[
                    {
                        "path": cuts[0].path,
                        "audio_stems": [
                            {"path": st.path, "gain_db": st.gain_db, "mute": st.mute} for st in cuts[0].audio_stems
                        ],
                    }
                ],
                output=output.to_json(),
            )

        monkeypatch.setattr(render, "AudioStem", FakeAudioStem, raising=False)
        monkeypatch.setattr(render, "Cut", FakeCut)
        monkeypatch.setattr(render, "render", fake_render)
        made_row = renders.make(s, r_row)
        assert made_row.manifest is not None
        assert len(captured) == 1
        assert len(captured[0].audio_stems) == 5
        assert made_row.manifest["cuts"][0]["path"] == f"source:{src.id}"
        assert all(st["path"].startswith(f"stem:{src.id}:") for st in made_row.manifest["cuts"][0]["audio_stems"])
        assert any(a.startswith(f"stem:{src.id}:") for a in made_row.manifest["command"])


def test_stems_errors_completeness_and_overlap_fallback(engine, tmp_path, monkeypatch):
    _patch_audio_io(monkeypatch)
    src = _added(engine, tmp_path)
    with Session(engine) as s:
        assert stems.current(s, src) is None
        assert stems.current_speaker_stems(s, src) is None
        assert stems.identify_speakers(s, src) == {}
        assert stems.speaker_identities(s, src) == {}
        with pytest.raises(ValueError, match="no audio stems"):
            stems.resolve_clip_stems(s, src, {"music": {"mute": True}})

        # Unhashed source refused
        src.sha256 = None
        with pytest.raises(ValueError, match="no content hash"):
            stems.decompose(s, src)
        src.sha256 = "ab" * 32

        # Incomplete separate-audio answer refused (never cached with missing stems)
        speech_src = _make_fake_pcm_file(str(tmp_path / "sp.flac"), 440, duration=2.0)
        music_src = _make_fake_pcm_file(str(tmp_path / "mu.flac"), 220, duration=2.0)
        sfx_src = _make_fake_pcm_file(str(tmp_path / "sx.flac"), 880, duration=2.0)
        res_src = _make_fake_pcm_file(str(tmp_path / "rs.flac"), 110, duration=2.0)
        monkeypatch.setattr(sm, "role_settings", lambda role: None)
        monkeypatch.setattr(
            sm,
            "run_with_provenance",
            lambda *a, **kw: (
                {"stems": {"speech": speech_src}, "duration": 2.0, "sample_rate": 48000},
                sm.Provenance(model="bandit-v2-multi", options={}, settings_hash="h1", job_id=2),
            ),
        )
        with pytest.raises(ValueError, match="missing stems"):
            stems.decompose(s, src)

        # Complete decompose succeeds
        monkeypatch.setattr(
            sm,
            "run_with_provenance",
            lambda *a, **kw: (
                {
                    "stems": {"speech": speech_src, "music": music_src, "sfx": sfx_src, "residual": res_src},
                    "duration": 2.0,
                    "sample_rate": 48000,
                },
                sm.Provenance(model="bandit-v2-multi", options={}, settings_hash="h1", job_id=3),
            ),
        )
        res, _ = stems.decompose(s, src)

        # Overlap without solo refs for both speakers skips separation (preserves time-masking)
        sep_called = []
        monkeypatch.setattr(sm, "run", lambda *a, **kw: sep_called.append(1) or {})
        stems.build_speaker_stems(s, src, stems_result=res, turns=[(0.0, 2.0, "S1"), (0.0, 2.0, "S2")])
        assert sep_called == []

        # Overlap when separate-speech returns != 2 sources or embeddings != 4 preserves time-masking
        monkeypatch.setattr(sm, "run", lambda *a, **kw: {"sources": [speech_src]})
        stems.build_speaker_stems(s, src, stems_result=res, turns=[(0.0, 1.3, "S1"), (0.6, 2.0, "S2")])
        monkeypatch.setattr(sm, "run", lambda *a, **kw: {"sources": [speech_src, music_src]})
        monkeypatch.setattr(sm, "speaker_embeddings", lambda *a, **kw: {"embeddings": [[1.0]]})
        stems.build_speaker_stems(s, src, stems_result=res, turns=[(0.0, 1.35, "S1"), (0.6, 2.0, "S2")])

        # Overlap when separate-speech is unavailable falls back to time-masking cleanly
        monkeypatch.setattr(sm, "run", lambda *a, **kw: (_ for _ in ()).throw(sm.Unavailable("down")))
        spk_res, _ = stems.build_speaker_stems(s, src, stems_result=res, turns=[(0.0, 1.2, "S1"), (0.5, 2.0, "S2")])
        assert set(stems.stem_paths(spk_res)) == {"speaker:S1", "speaker:S2"}
        assert stems._cosine([], []) == 0.0  # pyright: ignore[reportPrivateUsage]
        assert stems._longest_solo_turn([(0.0, 1.0, "S1"), (1.2, 2.0, "S2")], "S1") == (0.0, 1.0)  # pyright: ignore[reportPrivateUsage]
        assert (
            renders._shown("/tmp/a.flac", {src.id: src}, "/tmp/out.mp4", {"/tmp/a.flac": "stem:1:music"})  # pyright: ignore[reportPrivateUsage]
            == "stem:1:music"
        )
        # Resolve without speaker stems uses Stage-1 stems directly, but rejects explicit speaker:* controls
        os.remove(stems.stem_paths(spk_res)["speaker:S1"])
        assert stems.current_speaker_stems(s, src) is None
        with pytest.raises(ValueError, match="unavailable"):
            stems.resolve_clip_stems(s, src, {"speaker:S1": {"mute": True}})
        _, base_resolved = stems.resolve_clip_stems(s, src, {"speech": {"gain_db": 1.0}})
        assert [r["name"] for r in base_resolved] == ["speech", "music", "sfx", "residual"]

        os.remove(stems.stem_paths(res)["speech"])
        assert stems.current(s, src) is None
        with pytest.raises(ValueError, match="no speech stem"):
            stems.build_speaker_stems(s, src, stems_result=res, turns=[(0.0, 1.0, "S1")])


def test_stems_jobs_and_http_api(client, tmp_path, monkeypatch):
    from app import jobs, speakers

    _patch_audio_io(monkeypatch)
    tape = tmp_path / "tape.mkv"
    tape.write_bytes(b"\0" * 100)
    with Session(jobs.records()) as s:
        src, _ = sources.add(s, str(tape), probe=answer(TAPE))
        src.sha256 = "cd" * 32
        s.commit()
        sid = src.id

    # Before separation: not ready, no turns
    r = client.get(f"/api/sources/{sid}/stems")
    assert r.status_code == 200
    body = r.json()
    assert body["has_audio"] is True
    assert body["ready"] is False
    assert body["has_turns"] is False
    assert body["separating"] is False
    assert client.get(f"/api/sources/{sid}/stems/file/speech").status_code == 404
    assert client.post(f"/api/sources/{sid}/stems/speakers").status_code == 400

    # Queue audio-stems job via HTTP and run it through jobs.work()
    speech_src = _make_fake_pcm_file(str(tmp_path / "speech.flac"), 440.0, duration=2.0)
    music_src = _make_fake_pcm_file(str(tmp_path / "music.flac"), 220.0, duration=2.0)
    sfx_src = _make_fake_pcm_file(str(tmp_path / "sfx.flac"), 880.0, duration=2.0)
    res_src = _make_fake_pcm_file(str(tmp_path / "residual.flac"), 110.0, duration=2.0)
    monkeypatch.setattr(sm, "role_settings", lambda role: None)
    monkeypatch.setattr(
        sm,
        "run_with_provenance",
        lambda *a, **kw: (
            {
                "stems": {"speech": speech_src, "music": music_src, "sfx": sfx_src, "residual": res_src},
                "levels_db": {"speech": -12.34, "music": -20.0, "sfx": -30.5, "residual": -40.0},
                "duration": 2.0,
                "sample_rate": 48000,
            },
            sm.Provenance(model="bandit-v2-multi", options={}, settings_hash="h1", job_id=10),
        ),
    )

    r_sep = client.post(f"/api/sources/{sid}/stems/separate")
    assert r_sep.status_code == 202
    assert r_sep.json()["separating"] is True
    q = jobs.queue(jobs.records())
    ran = jobs.work(q)
    assert len(ran) == 1
    assert ran[0].state == "done"

    body = client.get(f"/api/sources/{sid}/stems").json()
    assert body["ready"] is True
    assert body["model"] == "bandit-v2-multi"
    assert [st["name"] for st in body["stems"]] == ["speech", "music", "sfx", "residual"]
    assert body["stems"][0]["level_db"] == -12.3
    assert client.get(f"/api/sources/{sid}/stems/file/speech").status_code == 200
    assert client.get(f"/api/sources/{sid}/stems/file/nope").status_code == 404

    # Still refused for speaker stems until turns exist
    assert client.post(f"/api/sources/{sid}/stems/speakers").status_code == 400

    # Save speaker marks, then queue speaker-stems job
    with Session(jobs.records()) as s:
        src = s.get(Source, sid)
        assert src is not None
        speakers.save_marks(
            s,
            src,
            [speakers.sp.Turn(0.0, 1.0, "S1"), speakers.sp.Turn(1.0, 2.0, "S2")],
            drafted_from=None,
            checked=None,
            author="person",
        )

    marked = client.get(f"/api/sources/{sid}/stems").json()
    assert marked["turns"] == [
        {"start": 0.0, "end": 1.0, "speaker": "S1", "level": None},
        {"start": 1.0, "end": 2.0, "speaker": "S2", "level": None},
    ]
    assert marked["turns_stale"] is False

    r_spk = client.post(f"/api/sources/{sid}/stems/speakers", json={"separate_overlaps": False})
    assert r_spk.status_code == 202
    assert r_spk.json()["extracting_speakers"] is True
    ran2 = jobs.work(q)
    assert len(ran2) == 1
    assert ran2[0].state == "done"

    body2 = client.get(f"/api/sources/{sid}/stems").json()
    assert body2["speakers_ready"] is True
    assert [t["name"] for t in body2["speaker_tracks"]] == ["speaker:S1", "speaker:S2"]
    # The turns are the same; now each has a level measured from the built speaker files (a share, 0 to 1).
    assert [(t["start"], t["end"], t["speaker"]) for t in body2["turns"]] == [
        (t["start"], t["end"], t["speaker"]) for t in marked["turns"]
    ]
    assert all(0.0 <= t["level"] <= 1.0 for t in body2["turns"])
    assert body2["turns_stale"] is False
    assert client.get(f"/api/sources/{sid}/stems/file/speaker:S1").status_code == 200

    # A mark changed after the stems were built: the tracks still answer the old turns, and the page says they are stale.
    with Session(jobs.records()) as s:
        src = s.get(Source, sid)
        assert src is not None
        speakers.save_marks(
            s,
            src,
            [speakers.sp.Turn(0.0, 1.5, "S1"), speakers.sp.Turn(1.5, 2.0, "S2")],
            drafted_from=None,
            checked=None,
            author="person",
        )
    stale = client.get(f"/api/sources/{sid}/stems").json()
    assert stale["turns"] == body2["turns"]
    assert stale["turns_stale"] is True
    assert stale["has_turns"] is True

    # Identify and confirm a speaker via HTTP
    def fake_request(method: str, path: str, payload: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
        if path == "/api/voices/identify":
            return {
                "matches": [
                    {"identity_id": 7, "name": "Mum", "similarity": 0.91, "clip_id": 3, "source_kind": "studio"}
                ]
            }
        if path == "/api/voices/clips":
            return {"id": 99}
        if path == "/api/voices/assign":
            return {"ok": True}
        raise AssertionError(path)

    monkeypatch.setattr(sm, "request", fake_request)
    r_id = client.post(f"/api/sources/{sid}/stems/identify")
    assert r_id.status_code == 200
    id_body = r_id.json()
    assert id_body["speaker_stems_key"] == body2["speaker_stems_key"]
    assert id_body["suggestions"]["S1"][0]["name"] == "Mum"
    assert "?v=" in body2["speaker_tracks"][0]["url"]

    # Stale speaker_stems_key is rejected with 400
    r_stale = client.post(
        f"/api/sources/{sid}/stems/confirm",
        json={"speaker_label": "S1", "identity_id": 7, "name": "Mum", "speaker_stems_key": "stale-key"},
    )
    assert r_stale.status_code == 400

    r_conf = client.post(
        f"/api/sources/{sid}/stems/confirm",
        json={
            "speaker_label": "S1",
            "identity_id": 7,
            "name": "Mum",
            "speaker_stems_key": body2["speaker_stems_key"],
        },
    )
    assert r_conf.status_code == 200
    conf_body = r_conf.json()
    assert conf_body["identities"] == [{"speaker": "S1", "identity_id": 7, "name": "Mum"}]
    assert conf_body["speaker_tracks"][0]["label"] == "Mum (S1)"

    # URL encoding handles speaker names containing '#' and '?'
    assert "%23" in stems._stem_url(sid, "speaker:Mum #1?", "v1")  # pyright: ignore[reportPrivateUsage]
    assert "%3F" in stems._stem_url(sid, "speaker:Mum #1?", "v1")  # pyright: ignore[reportPrivateUsage]


def _make_amp_pcm(path: str, amplitude: float, duration: float = 3.0, sr: int = stems.SPEECH_CHECK_RATE) -> str:
    n = round(duration * sr)
    buf = array.array("f", (amplitude * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(n)))
    with open(path, "wb") as f:
        f.write(buf.tobytes())
    return path


def test_speech_retention_and_mossformer2_fallback(engine, tmp_path, monkeypatch):
    _patch_audio_io(monkeypatch)
    raw_file = tmp_path / "tape.mkv"
    _make_amp_pcm(str(raw_file), 0.25, duration=3.0)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(raw_file), probe=answer(TAPE))
        src.sha256 = "cd" * 32
        s.commit()

    out_dir = tmp_path / "service_out"
    out_dir.mkdir()
    good_speech = _make_amp_pcm(str(out_dir / "good_speech.flac"), 0.20, duration=3.0)
    bad_speech = _make_amp_pcm(str(out_dir / "bad_speech.flac"), 0.005, duration=3.0)
    silent_raw = _make_amp_pcm(str(out_dir / "silent_raw.flac"), 0.0, duration=3.0)
    music_src = _make_amp_pcm(str(out_dir / "music.flac"), 0.25, duration=3.0)
    sfx_src = _make_amp_pcm(str(out_dir / "sfx.flac"), 0.05, duration=3.0)
    res_src = _make_amp_pcm(str(out_dir / "residual.flac"), 0.001, duration=3.0)

    turns = [(0.2, 1.0, "S1"), (1.2, 2.0, "S2"), (2.1, 2.8, "S1")]

    # Good speech retention (~-1.9 dB delta) does not trigger fallback
    good_ret = stems.measure_speech_retention(str(raw_file), good_speech, turns)
    assert good_ret is not None
    assert good_ret.active_turns == 3
    assert good_ret.dropped_turns == 0
    assert not good_ret.should_fallback

    # Dropped speech (~-34 dB delta) triggers fallback
    bad_ret = stems.measure_speech_retention(str(raw_file), bad_speech, turns)
    assert bad_ret is not None
    assert bad_ret.active_turns == 3
    assert bad_ret.dropped_turns == 3
    assert bad_ret.should_fallback

    # Silent raw turns are ignored
    assert stems.measure_speech_retention(silent_raw, bad_speech, turns) is None

    monkeypatch.setattr(sm, "role_settings", lambda role: None)
    calls: list[str | None] = []

    def fake_run_with_prov(role, params, app, priority="normal", model=None, timeout=None):
        assert role == "separate-audio"
        calls.append(model)
        if model == stems.FALLBACK_SPEECH_MODEL:
            return (
                {
                    "stems": {"speech": good_speech, "music": res_src, "sfx": sfx_src, "residual": res_src},
                    "levels_db": {"mix": -15.0, "speech": -17.0, "music": -120.0, "sfx": -29.0, "residual": -120.0},
                    "duration": 3.0,
                    "sample_rate": 48000,
                },
                sm.Provenance(model=stems.FALLBACK_SPEECH_MODEL, options={}, settings_hash="mf1", job_id=2),
            )
        return (
            {
                "stems": {"speech": bad_speech, "music": music_src, "sfx": sfx_src, "residual": res_src},
                "levels_db": {"mix": -15.0, "speech": -49.0, "music": -15.5, "sfx": -29.0, "residual": -60.0},
                "duration": 3.0,
                "sample_rate": 48000,
            },
            sm.Provenance(model="bandit-v2-multi", options={}, settings_hash="b1", job_id=1),
        )

    monkeypatch.setattr(sm, "run_with_provenance", fake_run_with_prov)

    with Session(engine) as s:
        orig, _ = stems.decompose(s, src)
        assert orig.model == "bandit-v2-multi"

        # ensure_speech_stems detects the drop and supersedes audio-stems with mossformer2-sep
        upgraded = stems.ensure_speech_stems(s, src, orig, turns)
        assert upgraded.model == stems.FALLBACK_SPEECH_MODEL
        assert stems.current(s, src).id == upgraded.id
        assert calls == [None, stems.FALLBACK_SPEECH_MODEL]

        # Second call sees FALLBACK_SPEECH_MODEL already active and makes no extra model calls
        again = stems.ensure_speech_stems(s, src, upgraded, turns)
        assert again.id == upgraded.id
        assert calls == [None, stems.FALLBACK_SPEECH_MODEL]

        # Graceful degradation when fallback model is unavailable
        orig2, _ = stems.decompose(s, src, model="bandit-v2-eng")
        monkeypatch.setattr(
            sm,
            "run_with_provenance",
            lambda *a, **kw: (_ for _ in ()).throw(sm.Unavailable("mossformer2 offline")),
        )
        kept = stems.ensure_speech_stems(s, src, orig2, turns)
        assert kept.id == orig2.id

        # Replaced footage is rejected before measuring or falling back
        _make_amp_pcm(str(raw_file), 0.5, duration=3.0)
        with pytest.raises(ValueError, match="has changed since it was added"):
            stems.ensure_speech_stems(s, src, orig2, turns)
