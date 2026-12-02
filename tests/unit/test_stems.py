"""Unit tests for Stage 4C audio decomposition, per-speaker track extraction, speaker identification,
and multi-track stem-mix rendering cache keys (`app/stems.py` and `app/renders.py`)."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any

import pytest
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python.clients import models as sm

from app import jobs, renders, sources, stems
from app.models import Revision, Source


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _make_flac(path: str, freq: int, duration: float = 3.0) -> str:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:sample_rate=48000:duration={duration}",
            "-c:a",
            "flac",
            path,
        ],
        check=True,
    )
    return path


def _added(engine: Engine, tmp_path) -> Source:
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        src.sha256 = "ab" * 32
        s.commit()
    return src


def test_decompose_speaker_stems_identify_confirm_and_render_key(engine, tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    src = _added(engine, tmp_path)
    out_dir = tmp_path / "service_out"
    out_dir.mkdir()
    speech_src = _make_flac(str(out_dir / "speech.flac"), 440, duration=3.0)
    music_src = _make_flac(str(out_dir / "music.flac"), 220, duration=3.0)
    sfx_src = _make_flac(str(out_dir / "sfx.flac"), 880, duration=3.0)
    res_src = _make_flac(str(out_dir / "residual.flac"), 110, duration=3.0)
    sep0 = _make_flac(str(out_dir / "sep0.flac"), 660, duration=0.8)
    sep1 = _make_flac(str(out_dir / "sep1.flac"), 330, duration=0.8)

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

        # Build speaker stems with 2-speaker overlap [1.0, 1.8] where sep0 matches S2 and sep1 matches S1 (swapped!)
        monkeypatch.setattr(
            sm,
            "run",
            lambda role, params, app, **kw: {"sources": [sep0, sep1]} if role == "separate-speech" else {},
        )
        monkeypatch.setattr(
            sm,
            "speaker_embeddings",
            lambda items, app, **kw: {
                # items: [sep0, sep1, ref_S1, ref_S2] -> sep0~S2, sep1~S1 (tests permutation swap!)
                "embeddings": [
                    [0.0, 1.0, 0.0],
                    [1.0, 0.0, 0.0],
                    [1.0, 0.0, 0.0],
                    [0.0, 1.0, 0.0],
                ]
            },
        )
        turns = [(0.0, 1.8, "S1"), (1.0, 3.0, "S2")]
        tracks = stems.build_speaker_stems(s, src, stems_result=res, turns=turns)
        assert set(tracks) == {"speaker:S1", "speaker:S2"}
        all_paths = stems.stem_paths(res)
        assert os.path.isfile(all_paths["speaker:S1"])
        assert os.path.isfile(all_paths["speaker:S2"])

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
        suggestions = stems.identify_speakers(s, src, stems_result=res)
        assert suggestions["S1"][0]["identity_id"] == 7
        assert suggestions["S2"][0]["name"] == "Alice"

        # Confirm speaker identity -> records Override + indexes/assigns in shared voice store
        stems.confirm_speaker(s, src, speaker_label="S1", identity_id=7, name="Alice", stems_result=res)
        stems.confirm_speaker(s, src, speaker_label="S2", identity_id=8, name="Bob", stems_result=res)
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
            lambda role: (
                sm.RoleSettings(model="bandit-v2-multi", settings_hash="h1")
                if hasattr(sm, "RoleSettings")
                else type("RS", (), {"model": "bandit-v2-multi", "settings_hash": "h1"})()
            ),
        )
        res_cached, is_new_cached = stems.decompose(s, src)
        assert not is_new_cached
        assert res_cached.id == res.id

        # Resolve clip stems & verify renders.key_of changes when stem_mix changes
        skey, resolved = stems.resolve_clip_stems(s, src, {"music": {"gain_db": -6.0}, "sfx": {"mute": True}})
        assert skey == res.cache_key
        by_name = {r["name"]: r for r in resolved}
        assert set(by_name) == {"speaker:S1", "speaker:S2", "music", "sfx", "residual"}
        assert by_name["music"]["gain_db"] == -6.0
        assert by_name["sfx"]["mute"] is True
        assert by_name["speaker:S1"]["gain_db"] == 0.0

        def _rev(key: str, clips: list[dict[str, Any]]) -> Revision:
            return Revision(
                reel_id=1,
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

        rev_plain = _rev("r1", [{"id": "c1", "source_id": src.id, "start": "0", "end": "2"}])
        rev_mix1 = _rev(
            "r2", [{"id": "c1", "source_id": src.id, "start": "0", "end": "2", "stem_mix": {"music": {"mute": True}}}]
        )
        rev_mix2 = _rev(
            "r3",
            [{"id": "c1", "source_id": src.id, "start": "0", "end": "2", "stem_mix": {"music": {"gain_db": -6.0}}}],
        )
        k_plain = renders.key_of(s, rev_plain)
        k_mix1 = renders.key_of(s, rev_mix1)
        k_mix2 = renders.key_of(s, rev_mix2)
        assert len({k_plain, k_mix1, k_mix2}) == 3


def test_stems_errors_and_overlap_fallback(engine, tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    src = _added(engine, tmp_path)
    with Session(engine) as s:
        assert stems.current(s, src) is None
        assert stems.identify_speakers(s, src) == {}
        assert stems.speaker_identities(s, src) == {}
        with pytest.raises(ValueError, match="no audio stems"):
            stems.resolve_clip_stems(s, src, {"music": {"mute": True}})

        # Unhashed source refused
        src.sha256 = None
        with pytest.raises(ValueError, match="no content hash"):
            stems.decompose(s, src)
        src.sha256 = "ab" * 32

        # Decompose (including one unreadable stem path) then test overlap fallback & separate_overlaps=False
        speech_src = _make_flac(str(tmp_path / "sp.flac"), 440, duration=2.0)
        monkeypatch.setattr(sm, "role_settings", lambda role: None)
        monkeypatch.setattr(
            sm,
            "run_with_provenance",
            lambda *a, **kw: (
                {
                    "stems": {"speech": speech_src, "music": "/no/such/music.flac"},
                    "duration": 2.0,
                    "sample_rate": 48000,
                },
                sm.Provenance(model="bandit-v2-multi", options={}, settings_hash="h1", job_id=2),
            ),
        )
        res, _ = stems.decompose(s, src)
        monkeypatch.setattr(sm, "run", lambda *a, **kw: (_ for _ in ()).throw(sm.Unavailable("down")))
        tracks = stems.build_speaker_stems(s, src, stems_result=res, turns=[(0.0, 1.2, "S1"), (0.5, 2.0, "S2")])
        assert set(tracks) == {"speaker:S1", "speaker:S2"}
        stems.build_speaker_stems(
            s, src, stems_result=res, turns=[(0.0, 0.8, "S1"), (1.2, 2.0, "S2")], separate_overlaps=False
        )
        assert stems._cosine([], []) == 0.0  # pyright: ignore[reportPrivateUsage]
        assert stems._longest_solo_turn([(0.0, 1.0, "S1"), (1.2, 2.0, "S2")], "S1") == (0.0, 1.0)  # pyright: ignore[reportPrivateUsage]
        assert os.path.isfile(stems.stem_paths(res)["speaker:S1"])
        assert (
            renders._shown("/tmp/a.flac", {src.id: src}, "/tmp/out.mp4", {"/tmp/a.flac": "stem:1:music"})  # pyright: ignore[reportPrivateUsage]
            == "stem:1:music"
        )
        os.remove(stems.stem_paths(res)["speech"])
        with pytest.raises(ValueError, match="no speech stem"):
            stems.build_speaker_stems(s, src, stems_result=res, turns=[(0.0, 1.0, "S1")])
