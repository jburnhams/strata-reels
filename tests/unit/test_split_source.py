"""Splitting a source video into multiple source records sharing one underlying file (`clip_start` / `clip_end`)."""

from __future__ import annotations

import os
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient
from probes import AUDIO, STILL, TAPE, answer
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from strata_python import files

from app import clips, derived, jobs, looks, projects, settings, sources
from app.models import ProjectSource, Source


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _patch_clip_file(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, float, float | None]]:
    """Stand in for ffmpeg clip transcoding in unit tests (real ffmpeg is covered by integration tests)."""
    calls: list[tuple[int, float, float | None]] = []

    def fake_make_clip(source: Source, key: str) -> derived.Made:
        start, end = sources.clip_bounds(source)
        calls.append((source.id, start, end))
        rel = os.path.join(derived.folder(key), "clip.mp4")
        out = os.path.join(settings.SETTINGS.home(), rel)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        body = f"clip:{source.id}:{start}:{end}".encode()
        with open(out, "wb") as f:
            f.write(body)
        dur = (end - start) if end is not None else float(source.duration or 10.0)
        probe = {**TAPE, "format": {**TAPE["format"], "duration": f"{dur:.6f}"}}
        return derived.Made(
            rel,
            {
                "sha256": files.sha256_hex(out),
                "bytes": len(body),
                "duration": dur,
                "probe": probe,
                "clip_start": start,
                "clip_end": end,
            },
        )

    monkeypatch.setattr(derived, "make_clip_file", fake_make_clip)
    return calls


def test_split_video_creates_second_source_updates_projects_and_reanalyses(
    client: TestClient, engine: Engine, tmp_path, tape_models, monkeypatch: pytest.MonkeyPatch
):
    clip_calls = _patch_clip_file(monkeypatch)
    with Session(engine) as s:
        f = tmp_path / "christmas-1996.mkv"
        f.write_bytes(b"vhs" * 2000)
        v1, _ = sources.add(s, str(f), probe=answer(TAPE))
        f2 = tmp_path / "summer-1997.mkv"
        f2.write_bytes(b"sum" * 2000)
        v2, _ = sources.add(s, str(f2), probe=answer(TAPE))
        p = projects.create(s, "Archive")
        projects.add_source(s, p, v1)
        projects.add_source(s, p, v2)
        look_id = looks.catalogue()[0].id
        projects.set_source_look(s, p, v1, look_id, 0.6)
        s.commit()
        pid, v1_id, v2_id = p.id, v1.id, v2.id
        orig_dur = float(v1.duration or 0.0)

    # Split v1 at 1200.5 seconds (snaps to exact 25fps frame 30012 = 1200.48s).
    resp = client.post(f"/api/sources/{v1_id}/split", json={"at": 1200.5})
    assert resp.status_code == 201, resp.text
    out = resp.json()
    first, second = out["first"], out["second"]
    assert first["id"] == v1_id
    assert first["clip_start"] is None
    assert first["clip_start_frame"] is None
    assert first["clip_end"] == 1200.48
    assert first["clip_end_frame"] == 30012
    assert abs(first["duration"] - 1200.48) < 1e-4

    assert second["id"] != v1_id
    assert second["name"] == "christmas-1996 (Part 2).mkv"
    assert second["path"] == first["path"]
    assert second["clip_start"] == 1200.48
    assert second["clip_start_frame"] == 30012
    assert second["clip_end"] is None
    assert second["clip_end_frame"] is None
    assert abs(second["duration"] - (orig_dur - 1200.48)) < 1e-4

    # Second source was inserted directly after first in the project, preserving look and shifting v2 down.
    with Session(engine) as s:
        rows = list(
            s.scalars(select(ProjectSource).where(ProjectSource.project_id == pid).order_by(ProjectSource.position))
        )
        assert [(r.source_id, r.position, r.look, r.look_strength) for r in rows] == [
            (v1_id, 1, look_id, 0.6),
            (second["id"], 2, look_id, 0.6),
            (v2_id, 3, None, 1.0),
        ]

    # Both halves had workflow:tape queued and complete cleanly via the derived `clip` stage.
    q = jobs.queue(engine)
    ran = jobs.work(q)
    assert len(ran) == 2
    assert all(j.state == "done" for j in ran)
    assert sorted(clip_calls) == sorted([(v1_id, 0.0, 1200.48), (second["id"], 1200.48, None)])

    # Browser asset lookup (proxy/peaks/thumbnails) resolves the derived-clip hash for both split parts.
    assert client.get(f"/api/sources/{v1_id}/proxy").status_code == 200
    assert client.get(f"/api/sources/{second['id']}/proxy").status_code == 200

    # Direct clip download from the second source shifts the span by +clip_start_frame on the untouched master file.
    with Session(engine) as s:
        s2 = s.get(Source, second["id"])
        assert s2 is not None
        planned = clips.resolve(s, s2, "shot", 0)
        assert planned.path == str(f)
        assert planned.start_frame == 30012
        assert planned.span.start == Fraction(30012, 25)

    # Recursive split of the second half at 500s (+12500 frames -> frame 42512 = 1700.48s) with custom name.
    resp2 = client.post(f"/api/sources/{second['id']}/split", json={"at": 500.0, "name": "New Years Eve.mkv"})
    assert resp2.status_code == 201, resp2.text
    out2 = resp2.json()
    assert (out2["first"]["clip_start"], out2["first"]["clip_end"]) == (1200.48, 1700.48)
    assert (out2["first"]["clip_start_frame"], out2["first"]["clip_end_frame"]) == (30012, 42512)
    assert out2["first"]["duration"] == 500.0
    assert out2["second"]["name"] == "New Years Eve.mkv"
    assert out2["second"]["clip_start"] == 1700.48
    assert out2["second"]["clip_start_frame"] == 42512
    assert out2["second"]["clip_end"] is None

    # Moving the underlying file and re-adding updates `path` on all split parts without creating a duplicate.
    moved = tmp_path / "moved-christmas.mkv"
    f.rename(moved)
    with Session(engine) as s:
        found, is_new = sources.add(s, str(moved), probe=answer(TAPE))
        assert is_new is False
        assert found.id == v1_id
        all_parts = sources.all_by_fingerprint(s, found.fingerprint)
        assert len(all_parts) == 3
        assert all(part.path == str(moved) for part in all_parts)


def test_split_rejects_non_video_and_out_of_range_points(client: TestClient, engine: Engine, tmp_path):
    with Session(engine) as s:
        v_f = tmp_path / "v.mkv"
        v_f.write_bytes(b"v" * 1000)
        v, _ = sources.add(s, str(v_f), probe=answer(TAPE))
        a_f = tmp_path / "a.wav"
        a_f.write_bytes(b"a" * 1000)
        a, _ = sources.add(s, str(a_f), probe=answer(AUDIO))
        i_f = tmp_path / "p.png"
        i_f.write_bytes(b"p" * 1000)
        img, _ = sources.add(s, str(i_f), probe=answer(STILL))
        s.commit()
        vid, aid, iid = v.id, a.id, img.id

    assert client.post(f"/api/sources/{aid}/split", json={"at": 5.0}).status_code == 400
    assert client.post(f"/api/sources/{iid}/split", json={"at": 5.0}).status_code == 400
    assert client.post(f"/api/sources/{vid}/split", json={"at": 0.0}).status_code == 400
    assert client.post(f"/api/sources/{vid}/split", json={"at": 99999.0}).status_code == 400
    assert client.post("/api/sources/99999/split", json={"at": 5.0}).status_code == 404


def test_make_clip_file_and_media_info_coverage(engine: Engine, tmp_path, monkeypatch: pytest.MonkeyPatch):
    import subprocess

    from strata_python import media

    commands: list[list[str]] = []

    def fake_run(cmd: list[str], *, check: bool = False, **_k):
        assert check is True
        commands.append(cmd)
        out = cmd[-1]
        with open(out, "wb") as f:
            f.write(b"mp4bytes")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(media, "tool", lambda name: name)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(media, "probe", answer(TAPE))

    silent_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "video"]}
    with Session(engine) as s:
        v_f = tmp_path / "audio_vid.mkv"
        v_f.write_bytes(b"av" * 500)
        v, _ = sources.add(s, str(v_f), probe=answer(TAPE))
        v.sha256 = "11" * 32
        v.clip_start = 10.0
        v.clip_end = 25.0
        v.duration = 15.0

        sv_f = tmp_path / "silent_vid.mkv"
        sv_f.write_bytes(b"sv" * 500)
        sv, _ = sources.add(s, str(sv_f), probe=answer(silent_probe))
        sv.sha256 = "22" * 32
        sv.clip_end = 12.0
        sv.duration = 12.0
        s.commit()

        # Before clip stage runs, media_info refuses a clipped source.
        with pytest.raises(ValueError, match="no derived clip yet"):
            derived.media_info(s, v)

        # make_clip runs ffmpeg with -ss, -t, and audio encode; second call returns cached row.
        r1, is_new1 = derived.make_clip(s, v)
        assert is_new1 is True
        assert "-ss" in commands[0]
        assert "-t" in commands[0]
        assert "-c:a" in commands[0]
        r2, is_new2 = derived.make_clip(s, v)
        assert (r2.id, is_new2) == (r1.id, False)

        # Deleting the derived file on disk causes make_clip to rebuild at the same path.
        os.remove(derived.path_of(r1))
        r3, is_new3 = derived.make_clip(s, v)
        assert (r3.id, is_new3) == (r1.id, True)

        # Silent video uses -an and omits -ss when clip_start is None.
        r_silent, new_silent = derived.make_clip(s, sv)
        assert new_silent is True
        assert "-an" in commands[-1]
        assert "-ss" not in commands[-1]
        clip_path, clip_sha, _ = derived.media_info(s, sv)
        assert clip_path == derived.path_of(r_silent)
        assert clip_sha == r_silent.payload["sha256"]


def test_split_and_delete_span_enforce_two_frame_minimum(engine: Engine, tmp_path):
    # 2 fps video (0.5s/frame, 10 frames = 5.0s) so 1 frame = 0.5s > MIN_SPLIT_S (0.1s),
    # isolating the 2-frame minimum from the 0.1s minimum.
    slow_probe = {
        "format": {"duration": "5.0", "size": "1000", "format_name": "matroska,webm"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "width": 720,
                "height": 576,
                "r_frame_rate": "2/1",
                "avg_frame_rate": "2/1",
                "nb_frames": "10",
            }
        ],
    }
    with Session(engine) as s:
        f = tmp_path / "slow.mkv"
        f.write_bytes(b"s" * 500)
        src, _ = sources.add(s, str(f), probe=answer(slow_probe))
        s.commit()

        # Splitting at 0.5s (frame 1) or 4.5s (frame 9) would leave only 1 frame -> rejected.
        with pytest.raises(ValueError, match="at least 2 frames"):
            sources.split(s, src, 0.5)
        with pytest.raises(ValueError, match="at least 2 frames"):
            sources.split(s, src, 4.5)

        # Deleting [0.5s, 4.5s] leaves only 1 frame at each end -> refused as covering entire video.
        with pytest.raises(ValueError, match="covers the entire video"):
            sources.delete_span(s, src, 0.5, 4.5, start_frame=1, end_frame=9, label="chapter")

        # Deleting [0.5s, 2.0s] leaves 1 frame before (< 2) and 6 frames after (>= 2) -> trims start cleanly (no 1-frame stub).
        action, trimmed, second, _ = sources.delete_span(s, src, 0.5, 2.0, start_frame=1, end_frame=4, label="chapter")
        assert action == "trim_start"
        assert second is None
        assert trimmed.clip_start_frame == 4
        assert trimmed.duration == 3.0

        # Deleting [1.0s, 2.5s] on the remaining 6 frames (frames 4..10) leaves 2 frames before and 1 frame after (< 2) -> trims end cleanly.
        action2, trimmed2, second2, _ = sources.delete_span(
            s, trimmed, 1.0, 2.5, start_frame=2, end_frame=5, label="chapter"
        )
        assert action2 == "trim_end"
        assert second2 is None
        assert trimmed2.clip_end_frame == 6
        assert trimmed2.duration == 1.0

        # Deleting the entire remaining 2-frame clip is refused (never leaves a 0-length source).
        with pytest.raises(ValueError, match="covers the entire video"):
            sources.delete_span(s, trimmed2, 0.0, 1.0, start_frame=0, end_frame=2, label="chapter")

        # At 30 fps, 2 frames is ~0.067s (< MIN_SPLIT_S=0.1s), but the frame-based path keeps a valid 2-frame head.
        fast_probe = {
            "format": {"duration": "2.0", "size": "1000", "format_name": "matroska,webm"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 720,
                    "height": 576,
                    "r_frame_rate": "30/1",
                    "avg_frame_rate": "30/1",
                    "nb_frames": "60",
                }
            ],
        }
        ff = tmp_path / "fast30.mkv"
        ff.write_bytes(b"f" * 500)
        fast_src, _ = sources.add(s, str(ff), probe=answer(fast_probe))
        s.commit()
        action3, head3, tail3, _ = sources.delete_span(
            s, fast_src, 2 / 30, 1.0, start_frame=2, end_frame=30, label="shot"
        )
        assert action3 == "split"
        assert head3.clip_end_frame == 2
        assert tail3 is not None
        assert tail3.clip_start_frame == 30


def test_sources_frame_rate_and_clip_bounds_edge_cases(engine: Engine, tmp_path):
    from fractions import Fraction

    zero_fps = {
        "format": {"duration": "20.0", "size": "1000", "format_name": "matroska,webm"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "width": 720,
                "height": 576,
                "r_frame_rate": "0/0",
                "avg_frame_rate": "0/0",
            }
        ],
    }
    with Session(engine) as s:
        a_f = tmp_path / "audio.wav"
        a_f.write_bytes(b"a" * 500)
        a_src, _ = sources.add(s, str(a_f), probe=answer(AUDIO))
        assert sources.video_rate(a_src) is None

        z_f = tmp_path / "zero.mkv"
        z_f.write_bytes(b"z" * 500)
        z_src, _ = sources.add(s, str(z_f), probe=answer(zero_fps))
        assert sources.video_rate(z_src) is None

        # clip_exact_bounds without frame rate
        assert sources.clip_exact_bounds(z_src) == (Fraction(0), None)
        z_src.clip_start = 2.5
        z_src.clip_end = 10.0
        assert sources.clip_exact_bounds(z_src) == (Fraction(5, 2), Fraction(10))

        # split without frame rate falls back to float times
        z_src.clip_start = None
        z_src.clip_end = None
        z_src.duration = 20.0
        s.commit()
        p1, p2 = sources.split(s, z_src, 8.0)
        assert p1.clip_end == 8.0
        assert p1.clip_end_frame is None
        assert p2.clip_start == 8.0
        assert p2.clip_start_frame is None

        # delete_span without frame rate falls back to float times
        action, trimmed, _, _ = sources.delete_span(s, p2, 0.0, 2.0, label="shot")
        assert action == "trim_start"
        assert trimmed.clip_start == 10.0
        assert trimmed.clip_start_frame is None

        # clip_exact_bounds with frame rate on clipped video
        v_f = tmp_path / "pal.mkv"
        v_f.write_bytes(b"v" * 500)
        v_src, _ = sources.add(s, str(v_f), probe=answer(TAPE))
        v_src.clip_start = 4.0
        v_src.clip_end = 10.0
        assert sources.clip_exact_bounds(v_src) == (Fraction(4), Fraction(10))

        # Missing duration and missing source errors in split & delete_span
        v_src.duration = None
        s.commit()
        with pytest.raises(ValueError, match="no known duration"):
            sources.split(s, v_src, 5.0)
        with pytest.raises(ValueError, match="no known duration"):
            sources.delete_span(s, v_src, 0.0, 2.0, label="shot")

        ghost = Source(fingerprint="ff", path="/nope", name="nope.mkv", size=1, duration=10.0, probe={})
        ghost.id = 999999
        with pytest.raises(KeyError, match="no source"):
            sources.split(s, ghost, 5.0)
        with pytest.raises(KeyError, match="no source"):
            sources.delete_span(s, ghost, 0.0, 2.0, label="shot")

        # _next_part_name skips existing part numbers; _lock_group raises on missing group
        assert sources._next_part_name(s, z_src).endswith("(Part 3).mkv")  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(KeyError, match="no source group"):
            sources._lock_group(s, 999999)  # pyright: ignore[reportPrivateUsage]

        # projects.contains and _link KeyError when source is not in project
        proj = projects.create(s, "Check")
        assert projects.contains(s, proj, v_src) is False
        with pytest.raises(KeyError, match="not in the project"):
            projects.set_source_look(s, proj, v_src, None, 1.0)


def test_reset_clip_restores_full_video_and_guards_duplicates(client: TestClient, engine: Engine, tmp_path):
    with Session(engine) as s:
        f = tmp_path / "reset-me.mkv"
        f.write_bytes(b"reset-bytes" * 100)
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        s.commit()
        src_id = src.id
        full_dur = src.duration

    # Unclipped source cannot be reset; missing source is 404.
    assert client.post(f"/api/sources/{src_id}/reset-clip").status_code == 400
    assert client.post("/api/sources/999999/reset-clip").status_code == 404

    split_res = client.post(f"/api/sources/{src_id}/split", json={"at": 30.0})
    assert split_res.status_code == 201
    second_id = split_res.json()["second"]["id"]

    # Group both parts so we verify reset-clip dissolves a 2-member group.
    grp_res = client.post("/api/source-groups", json={"source_ids": [src_id, second_id], "name": "Parts"})
    assert grp_res.status_code == 201
    grp_id = grp_res.json()["id"]

    reset_res = client.post(f"/api/sources/{src_id}/reset-clip")
    assert reset_res.status_code == 200
    body = reset_res.json()
    assert body["clip_start"] is None
    assert body["clip_end"] is None
    assert body["clip_start_frame"] is None
    assert body["clip_end_frame"] is None
    assert body["duration"] == full_dur
    assert body["group_id"] is None

    # The 2-member group was dissolved, and resetting the sibling now fails because the full video exists.
    assert client.get(f"/api/source-groups/{grp_id}").status_code == 404
    dup_res = client.post(f"/api/sources/{second_id}/reset-clip")
    assert dup_res.status_code == 400
    assert "already exists" in dup_res.json()["detail"]

    with Session(engine) as s:
        ghost = Source(fingerprint="ff", path="/nope", name="nope.mkv", size=1, duration=10.0, probe={})
        ghost.id = 999999
        with pytest.raises(KeyError, match="no source"):
            sources.reset_clip(s, ghost)


def test_split_by_frame_number_is_exact(client: TestClient, engine: Engine, tmp_path):
    with Session(engine) as s:
        f = tmp_path / "pal-frames.mkv"
        f.write_bytes(b"frame-bytes" * 100)
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        s.commit()
        src_id = src.id

    # Split at exact frame 251 (10.04s at 25 fps), then split Part 2 at relative frame 100 (14.04s = frame 351).
    res1 = client.post(f"/api/sources/{src_id}/split", json={"at_frame": 251})
    assert res1.status_code == 201
    p1 = res1.json()["first"]
    p2 = res1.json()["second"]
    assert p1["clip_end_frame"] == 251
    assert p1["clip_end"] == 10.04
    assert p2["clip_start_frame"] == 251
    assert p2["clip_start"] == 10.04

    res2 = client.post(f"/api/sources/{p2['id']}/split", json={"at_frame": 100})
    assert res2.status_code == 201
    p2_a = res2.json()["first"]
    p2_b = res2.json()["second"]
    assert p2_a["clip_start_frame"] == 251
    assert p2_a["clip_end_frame"] == 351
    assert p2_b["clip_start_frame"] == 351

    # Out-of-range frame and missing both at/at_frame return 400.
    assert client.post(f"/api/sources/{src_id}/split", json={"at_frame": 1}).status_code == 400
    assert client.post(f"/api/sources/{src_id}/split", json={}).status_code == 400

    # Video without frame rate rejects at_frame.
    no_rate_probe = {
        "format": {"duration": "20.0", "size": "1000", "format_name": "matroska,webm"},
        "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264", "width": 720, "height": 576}],
    }
    with Session(engine) as s:
        f2 = tmp_path / "norate.mkv"
        f2.write_bytes(b"norate" * 100)
        nr, _ = sources.add(s, str(f2), probe=answer(no_rate_probe))
        s.commit()
        nr_id = nr.id
    assert client.post(f"/api/sources/{nr_id}/split", json={"at_frame": 10}).status_code == 400
