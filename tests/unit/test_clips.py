"""Direct clip downloads (app/clips.py and the chapter/scene/shot clip routes): span lookup, naming and error cases
(real ffmpeg streaming over HTTP is tested in tests/integration/test_server_api.py)."""

from fractions import Fraction
from typing import Any

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import mediatime, render

from app import chapters, clips, derived, describe, jobs, results, scenes, shots, sources, speech
from app.models import Source

H264_AAC = {
    "format": {"duration": "60.0", "format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
    "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "r_frame_rate": "25/1"},
        {"codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000"},
    ],
}


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _added(engine: Engine, tmp_path: Any, raw: dict[str, Any] = TAPE, name: str = "tape.mkv") -> tuple[int, Any]:
    f = tmp_path / name
    f.write_bytes(b"tape" * 500)
    with Session(engine, expire_on_commit=False) as s:
        source, _ = sources.add(s, str(f), probe=answer(raw))
        source.sha256 = "ab" * 32
        s.commit()
        return source.id, f


def _analysed(engine: Engine, source_id: int) -> None:
    with Session(engine) as s:
        src = s.get(Source, source_id)
        assert src is not None
        for kind in derived.KINDS:
            derived.make(s, src, kind)
        shots.detect(s, src)
        shots.keyframes(s, src)
        scenes.find_scenes(s, src)
        speech.transcribe(s, src)
        describe.find_faces(s, src)
        describe.describe(s, src)
        chapters.find_chapters(s, src)
        chapters.name(s, src)


def test_resolve_returns_chapter_scene_and_shot_spans(engine: Engine, tmp_path: Any, tape_models: Any):
    sid, _ = _added(engine, tmp_path, raw=H264_AAC, name="holiday 1998.mp4")
    _analysed(engine, sid)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        ch = clips.resolve(s, src, "chapter", 0)
        sc = clips.resolve(s, src, "scene", 1)
        sh = clips.resolve(s, src, "shot", 1)
        assert (ch.span, ch.container) == (mediatime.Span(Fraction(0), Fraction(10)), render.MP4)
        assert ch.filename.startswith("holiday-1998-chapter-1-")
        assert ch.filename.endswith(".mp4")
        assert (sc.span, sc.filename) == (mediatime.Span(Fraction(10), Fraction(16)), "holiday-1998-scene-2.mp4")
        assert (sh.span, sh.filename) == (mediatime.Span(Fraction(4), Fraction(10)), "holiday-1998-shot-2.mp4")

        # Person's custom chapter title wins in the downloaded filename.
        chapters.rename(s, src, 0, "Christmas Morning!", author="person")
        renamed = clips.resolve(s, src, "chapter", 0)
        assert renamed.filename == "holiday-1998-chapter-1-christmas-morning.mp4"


def test_resolve_errors_for_missing_results_bounds_and_footage(engine: Engine, tmp_path: Any, tape_models: Any):
    sid, path = _added(engine, tmp_path)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        with pytest.raises(KeyError, match="no chapters yet"):
            clips.resolve(s, src, "chapter", 0)
        with pytest.raises(KeyError, match="no scenes yet"):
            clips.resolve(s, src, "scene", 0)
        with pytest.raises(KeyError, match="no shots yet"):
            clips.resolve(s, src, "shot", 0)

    _analysed(engine, sid)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        with pytest.raises(KeyError, match="no chapter 99"):
            clips.resolve(s, src, "chapter", 98)
        with pytest.raises(KeyError, match="no scene 99"):
            clips.resolve(s, src, "scene", 98)
        with pytest.raises(KeyError, match="no shot 99"):
            clips.resolve(s, src, "shot", 98)
        with pytest.raises(KeyError, match="no shot 0"):
            clips.resolve(s, src, "shot", -1)

        path.write_bytes(b"different" * 300)
        with pytest.raises(jobs.SourceChanged):
            clips.resolve(s, src, "shot", 0)

        path.unlink()
        with pytest.raises(FileNotFoundError):
            clips.resolve(s, src, "shot", 0)


def test_unnamed_chapter_and_empty_span(engine: Engine, tmp_path: Any, tape_models: Any):
    sid, _ = _added(engine, tmp_path, raw=H264_AAC, name="tape.mp4")
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        shots.detect(s, src)
        shots.keyframes(s, src)
        scenes.find_scenes(s, src)
        chapters.find_chapters(s, src)
        ch = clips.resolve(s, src, "chapter", 0)
        assert ch.filename == "tape-chapter-1.mp4"

        results.record(
            s,
            src,
            "shots",
            results.Provenance(role="test"),
            inputs=["x"],
            payload={"rate": "25/1", "shots": [{"start": "5/1", "end": "5/1", "black": False}]},
        )
        with pytest.raises(ValueError, match="empty span"):
            clips.resolve(s, src, "shot", 0)


def test_clip_routes_answer_404_when_source_or_span_is_missing(
    client: TestClient, engine: Engine, tmp_path: Any, tape_models: Any
):
    sid, _ = _added(engine, tmp_path, raw=H264_AAC, name="tape.mp4")
    _analysed(engine, sid)
    assert client.get("/api/sources/999/shots/0/clip").status_code == 404
    assert client.get(f"/api/sources/{sid}/chapters/99/clip").status_code == 404
    assert client.get(f"/api/sources/{sid}/scenes/99/clip").status_code == 404
    assert client.get(f"/api/sources/{sid}/shots/99/clip").status_code == 404


def test_clipped_source_frame_offset_and_open_stream_uses_smart_cut(
    engine: Engine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
):
    from strata_python import render

    sid, _ = _added(engine, tmp_path, raw=H264_AAC, name="clipped.mp4")
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        src.clip_start = 4.0
        src.clip_start_frame = 100
        results.record(
            s,
            src,
            "shots",
            results.Provenance(role="test"),
            inputs=["x"],
            payload={
                "rate": "25/1",
                "shots": [{"start": "2/1", "end": "5/1", "start_frame": 50, "end_frame": 125, "black": False}],
            },
        )
        s.commit()

        planned = clips.resolve(s, src, "shot", 0)
        assert planned.start_frame == 150
        assert planned.end_frame == 225
        assert planned.rate is not None

        called: list[tuple[Any, ...]] = []

        def fake_stream_smart_cut(path: Any, sf: int, ef: int, *, rate: Any = None, container: Any = None):
            called.append((path, sf, ef, rate, container))
            return render.StreamContainer("mp4", "mp4", "video/mp4"), iter([b"mp4-bytes"])

        monkeypatch.setattr(render, "stream_smart_cut", fake_stream_smart_cut)
        chunks = clips.open_stream(planned)
        assert b"".join(chunks) == b"mp4-bytes"
        assert len(called) == 1
        assert called[0][1:3] == (150, 225)
        assert called[0][3] == planned.rate
        assert called[0][4] == planned.container
