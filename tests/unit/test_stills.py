"""Tests for full-pipeline, full-resolution lossless PNG still export (`app.stills` and `/still` API routes)."""

from datetime import UTC, datetime
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import media, render

from app import jobs, models, projects, sources, stills, timeline_doc, timelines


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def test_filename_and_frame_step() -> None:
    assert stills._filename("My Tape (1994).mp4", 65.125) == "My-Tape-1994-01m05s125.png"  # pyright: ignore[reportPrivateUsage]
    assert stills._filename("!!!.mp4", -2.0) == "still-00m00s000.png"  # pyright: ignore[reportPrivateUsage]
    assert stills._frame_step(media.Probe.from_json("/tmp/x.mp4", TAPE)) > 0  # pyright: ignore[reportPrivateUsage]


def test_source_timeline_and_reel_still_routes(client: TestClient, engine, tmp_path, monkeypatch) -> None:
    audio_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    with Session(engine) as s:
        v1_f = tmp_path / "cam1.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))
        v2_f = tmp_path / "cam2.mp4"
        v2_f.write_bytes(b"v2" * 200)
        v2, _ = sources.add(s, str(v2_f), probe=answer(TAPE))
        a1_f = tmp_path / "song.mp3"
        a1_f.write_bytes(b"a1" * 200)
        a1, _ = sources.add(s, str(a1_f), probe=answer(audio_probe))

        p = projects.create(s, "Family Film")
        projects.add_source(s, p, v1)
        projects.add_source(s, p, v2)
        projects.add_source(s, p, a1)

        doc = timeline_doc.empty()
        doc, _ = timeline_doc.add(doc, v1.id, [("0", "10")], how="source", name="cam1", at="0", lane=0)
        doc, _ = timeline_doc.add(doc, v2.id, [("0", "10")], how="source", name="cam2", at="0", lane=1)
        timelines.save(s, p, None, doc, label="seed", author="test")

        reel = models.Reel(project_id=p.id, source_id=v1.id, name="Highlights", target=10.0)
        s.add(reel)
        s.flush()
        rev = models.Revision(
            reel_id=reel.id,
            base_id=None,
            author="test",
            planner="test",
            inputs=[],
            conflicts=[],
            target=10.0,
            duration=4.0,
            key="k1",
            accepted=None,
            clips=[{"source_id": v1.id, "start": "1", "end": "5", "gain_db": 0.0}],
        )
        s.add(rev)
        s.commit()
        pid, v1_id, v2_id, a1_id, rid, rev_id = p.id, v1.id, v2.id, a1.id, reel.id, rev.id

    rendered: list[tuple[list[render.Cut | render.Gap], render.Output]] = []

    def fake_render(cuts, dest, *, output, **_k):
        rendered.append((list(cuts), output))
        with open(dest, "wb") as f:
            f.write(b"fake-mp4")

    def fake_ffmpeg(args, **_k) -> bytes:
        assert "-c:v" in args
        assert "png" in args
        return b"\x89PNG\r\n\x1a\n-full-res"

    monkeypatch.setattr(render, "render", fake_render)
    monkeypatch.setattr(media, "ffmpeg", fake_ffmpeg)

    # 1. Source still: full resolution (height=None, crf=0)
    rs = client.get(f"/api/sources/{v1_id}/still?at=2.5")
    assert rs.status_code == 200
    assert rs.headers["content-type"] == "image/png"
    assert "cam1-00m02s500.png" in rs.headers["content-disposition"]
    assert rs.content == b"\x89PNG\r\n\x1a\n-full-res"
    assert rendered[-1][1].height is None
    assert rendered[-1][1].crf == 0

    # Audio-only source returns 400
    assert client.get(f"/api/sources/{a1_id}/still?at=1.0").status_code == 400

    # 2. Timeline still: respects `lane=1` to export cam2 instead of cam1
    rt = client.get(f"/api/projects/{pid}/timeline/still?at=3.0&lane=1")
    assert rt.status_code == 200
    assert rt.headers["content-type"] == "image/png"
    assert "Family-Film-00m03s000.png" in rt.headers["content-disposition"]
    cut0 = rendered[-1][0][0]
    assert isinstance(cut0, render.Cut)
    assert cut0.path.endswith("cam2.mp4")

    # 3. Reel still: maps reel time to source cut and honors revision
    rr = client.get(f"/api/reels/{rid}/still?at=1.5&revision={rev_id}")
    assert rr.status_code == 200
    assert rr.headers["content-type"] == "image/png"
    assert "Highlights-00m01s500.png" in rr.headers["content-disposition"]
    rcut = rendered[-1][0][0]
    assert isinstance(rcut, render.Cut)
    assert rcut.span.start == Fraction(5, 2)  # clip starts at 1.0s + 1.5s reel offset

    # Missing revision returns 404
    assert client.get(f"/api/reels/{rid}/still?at=1.0&revision=99999").status_code == 404

    # Empty ffmpeg output returns 400
    monkeypatch.setattr(media, "ffmpeg", lambda *_a, **_k: b"")
    assert client.get(f"/api/sources/{v2_id}/still?at=1.0").status_code == 400


def test_stills_edge_cases(client: TestClient, engine: Engine, monkeypatch, tmp_path) -> None:
    """Cover edge cases: _frame_step fallback, offset_s seek, empty timeline/reel, multi-clip reel, looks."""
    audio_raw = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "audio"]}
    audio_probe = media.Probe.from_json("/tmp/a.mp3", audio_raw)
    assert stills._frame_step(audio_probe) == Fraction(1, 30)  # pyright: ignore[reportPrivateUsage]

    # _render_frame_png with offset_s > 0.0005 passes -ss
    seen_args: list[list[str]] = []

    def fake_render(_cuts, dest, *, output, **_k):
        with open(dest, "wb") as f:
            f.write(b"fake-mp4")

    def fake_ffmpeg(args, **_k) -> bytes:
        seen_args.append(list(args))
        return b"\x89PNG-ok"

    monkeypatch.setattr(render, "render", fake_render)
    monkeypatch.setattr(media, "ffmpeg", fake_ffmpeg)

    out = render.Output(height=None, crf=0, preset="ultrafast")
    assert stills._render_frame_png([], out, offset_s=0.125) == b"\x89PNG-ok"  # pyright: ignore[reportPrivateUsage]
    assert "-ss" in seen_args[-1]

    zero_raw = {**TAPE, "format": {**TAPE["format"], "duration": "0"}}
    with Session(engine) as s:
        v1_f = tmp_path / "clip1.mp4"
        v1_f.write_bytes(b"v1" * 200)
        v1, _ = sources.add(s, str(v1_f), probe=answer(TAPE))

        v_zero_f = tmp_path / "zero.mp4"
        v_zero_f.write_bytes(b"vz" * 200)
        v_zero, _ = sources.add(s, str(v_zero_f), probe=answer(zero_raw))

        p_empty = projects.create(s, "EmptyProj")
        p_look = projects.create(s, "LookProj")
        p_look.look = "builtin:family-film-cinema"
        p_look.look_strength = 0.5
        projects.add_source(s, p_look, v1)

        # Timeline with a leading gap at 0..2s and a video shot at 2..6s
        doc = timeline_doc.empty()
        doc, _ = timeline_doc.add(doc, v1.id, [("0", "4")], how="source", name="c1", at="2", lane=0)
        timelines.save(s, p_look, None, doc, label="gap", author="test")

        # Reel with 2 clips (0..2s and 5..9s) and an empty reel
        r_multi = models.Reel(project_id=p_look.id, source_id=v1.id, name="Multi", target=6.0)
        r_empty = models.Reel(project_id=p_look.id, source_id=v1.id, name="EmptyReel", target=6.0)
        s.add_all([r_multi, r_empty])
        s.flush()
        rev_m = models.Revision(
            reel_id=r_multi.id,
            base_id=None,
            author="test",
            planner="test",
            inputs=[],
            conflicts=[],
            target=6.0,
            duration=6.0,
            key="km",
            accepted=datetime.now(UTC),
            clips=[
                {"source_id": v1.id, "start": "0", "end": "2", "gain_db": 0.0},
                {"source_id": v1.id, "start": "5", "end": "9", "gain_db": 0.0},
            ],
        )
        rev_e = models.Revision(
            reel_id=r_empty.id,
            base_id=None,
            author="test",
            planner="test",
            inputs=[],
            conflicts=[],
            target=6.0,
            duration=0.0,
            key="ke",
            accepted=datetime.now(UTC),
            clips=[],
        )
        s.add_all([rev_m, rev_e])
        s.commit()
        v1_id, v_zero_id, p_empty_id, p_look_id, r_multi_id, r_empty_id = (
            v1.id,
            v_zero.id,
            p_empty.id,
            p_look.id,
            r_multi.id,
            r_empty.id,
        )

    # Zero-duration source -> 400
    assert client.get(f"/api/sources/{v_zero_id}/still?at=0").status_code == 400
    # Source with explicit project_id and project look
    assert client.get(f"/api/sources/{v1_id}/still?at=1.0&project_id={p_look_id}").status_code == 200
    # Empty timeline -> 400
    assert client.get(f"/api/projects/{p_empty_id}/timeline/still?at=0").status_code == 400
    # Timeline still purely in a gap (at=0.5) -> 400; spanning a gap into a shot (at=1.99) -> 200
    assert client.get(f"/api/projects/{p_look_id}/timeline/still?at=0.5").status_code == 400
    assert client.get(f"/api/projects/{p_look_id}/timeline/still?at=1.99").status_code == 200
    # Multi-clip reel at=3.0 (lands inside 2nd clip)
    assert client.get(f"/api/reels/{r_multi_id}/still?at=3.0").status_code == 200
    # Empty reel -> 400
    assert client.get(f"/api/reels/{r_empty_id}/still?at=0").status_code == 400


def test_source_still_applies_both_source_and_project_looks(engine: Engine, monkeypatch, tmp_path) -> None:
    """When both a source look and a project look exist, Cut.look gets the source look and Output.look gets the project look."""
    captured: list[tuple[list[render.Cut | render.Gap], render.Output]] = []

    def fake_render(cuts, dest, *, output, **_k):
        captured.append((list(cuts), output))
        with open(dest, "wb") as f:
            f.write(b"fake-mp4")

    monkeypatch.setattr(render, "render", fake_render)
    monkeypatch.setattr(media, "ffmpeg", lambda *_a, **_k: b"\x89PNG-both")

    with Session(engine) as s:
        f = tmp_path / "tape.mp4"
        f.write_bytes(b"v" * 200)
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        proj = projects.create(s, "BothLooks")
        proj.look = "builtin:family-film-cinema"
        proj.look_strength = 0.7
        projects.add_source(s, proj, src)
        projects.set_source_look(s, proj, src, "builtin:modern-documentary", 0.4)
        s.commit()

        png, _ = stills.source_still(s, src, 1.0, project_id=proj.id)
        assert png == b"\x89PNG-both"
        cut0 = captured[-1][0][0]
        assert isinstance(cut0, render.Cut)
        assert cut0.look is not None
        assert cut0.look.strength == 0.4
        assert "modern-documentary" in str(cut0.look.path)
        out_look = captured[-1][1].look
        assert out_look is not None
        assert out_look.strength == 0.7
        assert "family-film-cinema" in str(out_look.path)


def test_source_still_exact_frame_export(client: TestClient, engine: Engine, monkeypatch, tmp_path) -> None:
    """`GET /api/sources/{id}/still?frame=N` exports exact rational frame time and rejects out-of-range frames."""
    captured: list[Fraction] = []

    def fake_render(cuts, dest, *, output, **_k):
        del output
        captured.append(cuts[0].span.start)
        with open(dest, "wb") as f:
            f.write(b"fake-mp4")

    monkeypatch.setattr(render, "render", fake_render)
    monkeypatch.setattr(media, "ffmpeg", lambda *_a, **_k: b"\x89PNG-frame")

    with Session(engine) as s:
        f = tmp_path / "clipped.mp4"
        f.write_bytes(b"v" * 200)
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        src.clip_start = 1.0
        src.clip_end = 3.0
        src.clip_start_frame = 25
        src.clip_end_frame = 75
        src.duration = 2.0
        s.commit()
        src_id = src.id

    ok = client.get(f"/api/sources/{src_id}/still?frame=40")
    assert ok.status_code == 200
    assert ok.content == b"\x89PNG-frame"
    assert captured[-1] == Fraction(40, 25)

    assert client.get(f"/api/sources/{src_id}/still?frame=-1").status_code == 400
    assert client.get(f"/api/sources/{src_id}/still?frame=10").status_code == 400
    assert client.get(f"/api/sources/{src_id}/still?frame=75").status_code == 400

    # Unclipped source: frame=N exports exact rational time and clamps past-the-end frames cleanly.
    with Session(engine) as s:
        f2 = tmp_path / "whole.mp4"
        f2.write_bytes(b"w" * 200)
        whole, _ = sources.add(s, str(f2), probe=answer(TAPE))
        s.commit()
        whole_id = whole.id

    ok_whole = client.get(f"/api/sources/{whole_id}/still?frame=30")
    assert ok_whole.status_code == 200
    assert captured[-1] == Fraction(30, 25)
    assert client.get(f"/api/sources/{whole_id}/still?frame=9999999").status_code == 200
