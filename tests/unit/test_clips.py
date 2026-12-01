"""Direct clip downloads (app/clips.py and the chapter/scene/shot clip routes): span lookup, naming, error cases,
delegation to `strata_python.render.stream_copy` and HTTP responses."""

from collections.abc import Iterator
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


def test_open_stream_delegates_to_strata_python(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[Any, ...]] = []

    def fake_stream_copy(path: Any, span: Any, *, container: Any = None) -> tuple[Any, Iterator[bytes]]:
        calls.append((path, span, container))
        return container, iter([b"one", b"two"])

    monkeypatch.setattr(render, "stream_copy", fake_stream_copy)
    clip = clips.Clip("/tmp/a.mp4", mediatime.Span(Fraction(0), Fraction(5)), render.MP4, "a.mp4")
    assert list(clips.open_stream(clip)) == [b"one", b"two"]
    assert calls == [("/tmp/a.mp4", mediatime.Span(Fraction(0), Fraction(5)), render.MP4)]


def test_clip_routes_stream_with_attachment_headers(
    client: TestClient, engine: Engine, tmp_path: Any, tape_models: Any, monkeypatch: pytest.MonkeyPatch
):
    sid, _ = _added(engine, tmp_path, raw=H264_AAC, name="tape.mp4")
    _analysed(engine, sid)

    seen: list[clips.Clip] = []

    def fake_stream(clip: clips.Clip) -> Iterator[bytes]:
        seen.append(clip)
        return iter([b"ftyp", b"moof"])

    monkeypatch.setattr(clips, "open_stream", fake_stream)

    for url, kind, expected_file in [
        (f"/api/sources/{sid}/chapters/0/clip", "chapter", "tape-chapter-1-"),
        (f"/api/sources/{sid}/scenes/1/clip", "scene", "tape-scene-2.mp4"),
        (f"/api/sources/{sid}/shots/0/clip", "shot", "tape-shot-1.mp4"),
    ]:
        r = client.get(url)
        assert r.status_code == 200, kind
        assert r.content == b"ftypmoof"
        assert r.headers["content-type"] == "video/mp4"
        assert r.headers["cache-control"] == "no-store"
        assert expected_file in r.headers["content-disposition"]
        assert r.headers["content-disposition"].startswith("attachment; filename=")

    assert len(seen) == 3
    assert client.get("/api/sources/999/shots/0/clip").status_code == 404
    assert client.get(f"/api/sources/{sid}/scenes/99/clip").status_code == 404
