"""Unit and end-to-end tests for green screen auto-crop, Spatial IBK keying, preview, and multi-lane compositing."""

from __future__ import annotations

import os
import subprocess
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import media

from app import filter_kinds, greenscreen, jobs, projects, sources, timeline_render, timelines
from app.models import TimelineRender


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs.records()


def _make_synthetic_screen_frame(
    w: int = 320,
    h: int = 180,
    *,
    subject_x: int | None = 140,
    subject_y: int = 50,
    subject_w: int = 44,
    subject_h: int = 90,
    distractor: bool = True,
) -> np.ndarray:
    """Synthetic emerald green screen (with room clutter on left/right, lighting falloff, optional disconnected green plant, and subject)."""
    rgb = np.full((h, w, 3), (95, 72, 58), dtype=np.uint8)
    # Screen spans x in [60, 260], full height, with a vertical lighting gradient + subtle fold band.
    yy, xx = np.mgrid[0:h, 60:260]
    shade = 0.72 + 0.30 * (1.0 - yy / max(1, h - 1)) - 0.12 * np.exp(-((xx - 130) ** 2) / 180.0)
    rgb[:, 60:260, 0] = np.clip(18.0 * shade, 0, 255).astype(np.uint8)
    rgb[:, 60:260, 1] = np.clip(98.0 * shade, 0, 255).astype(np.uint8)
    rgb[:, 60:260, 2] = np.clip(52.0 * shade, 0, 255).astype(np.uint8)
    if distractor:
        # Disconnected green square on the right (like a Christmas tree) must be ignored by contour detection.
        rgb[20:46, 282:308] = (20, 105, 50)
    if subject_x is not None:
        # Dark olive/navy trousers + warm skin/orange torso inside screen.
        mid_y = subject_y + subject_h // 2
        rgb[subject_y:mid_y, subject_x : subject_x + subject_w] = (195, 118, 42)
        rgb[mid_y : subject_y + subject_h, subject_x : subject_x + subject_w] = (40, 44, 42)
    return rgb


def _write_video(path: Path, frames: list[np.ndarray], *, fps: int = 10, with_audio: bool = False) -> None:
    h, w = frames[0].shape[:2]
    cmd = [
        media.tool("ffmpeg"),
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{w}x{h}",
        "-r",
        str(fps),
        "-i",
        "-",
    ]
    if with_audio:
        dur = len(frames) / fps
        cmd += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "sine=frequency=440:sample_rate=48000"]
    cmd += ["-c:v", "libx264", "-crf", "16", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd.append(str(path))
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    for fr in frames:
        proc.stdin.write(fr.tobytes())
    proc.stdin.close()
    assert proc.wait() == 0


def _write_bg_video(
    path: Path, color: tuple[int, int, int], *, w: int = 320, h: int = 180, n: int = 10, fps: int = 10
) -> None:
    fr = np.full((h, w, 3), color, dtype=np.uint8)
    _write_video(path, [fr] * n, fps=fps)


def _write_bg_image(path: Path, color: tuple[int, int, int], *, w: int = 320, h: int = 180) -> None:
    bgr = np.full((h, w, 3), (color[2], color[1], color[0]), dtype=np.uint8)
    assert cv2.imwrite(str(path), bgr)


def test_validate_params_defaults_bounds_and_errors() -> None:
    d = greenscreen.validate_params({})
    assert d["background"] == "lower_lane"
    assert d["use_contour_matte"] is True
    assert d["screen_hue"] == -1.0

    ok = greenscreen.validate_params({"crop_x": 0.2, "crop_w": 0.8, "crop_y": 0.1, "crop_h": 0.9, "edge_blur": 6})
    assert ok["crop_x"] == 0.2
    assert ok["crop_w"] == pytest.approx(0.8)

    with pytest.raises(ValueError, match="no setting"):
        greenscreen.validate_params({"bogus": 1})
    with pytest.raises(ValueError, match="boolean"):
        greenscreen.validate_params({"use_contour_matte": "yes"})
    with pytest.raises(ValueError, match="must be one of"):
        greenscreen.validate_params({"background": "mars"})
    with pytest.raises(ValueError, match="integer"):
        greenscreen.validate_params({"edge_blur": True})
    with pytest.raises(ValueError, match="between"):
        greenscreen.validate_params({"edge_blur": 99})
    with pytest.raises(ValueError, match="finite number"):
        greenscreen.validate_params({"softness": float("nan")})
    with pytest.raises(ValueError, match="between"):
        greenscreen.validate_params({"softness": 2.0})
    with pytest.raises(ValueError, match="crop_x \\+ greenscreen\\.crop_w"):
        greenscreen.validate_params({"crop_x": 0.5, "crop_w": 0.8})
    with pytest.raises(ValueError, match="crop_y \\+ greenscreen\\.crop_h"):
        greenscreen.validate_params({"crop_y": 0.5, "crop_h": 0.8})


def test_filter_kinds_lists_greenscreen() -> None:
    listed = filter_kinds.listing()
    match = [k for k in listed.kinds if k.kind == "greenscreen"]
    assert len(match) == 1
    assert match[0].domain == "picture"
    names = {s["name"] for s in match[0].settings}
    assert {
        "crop_x",
        "crop_y",
        "crop_w",
        "crop_h",
        "use_contour_matte",
        "keep_largest_only",
        "background",
        "background_source_id",
    } <= names


def test_temporal_green_max_and_detect_screen_bounds() -> None:
    with pytest.raises(ValueError, match="at least one frame"):
        greenscreen.temporal_green_max([])

    f1 = _make_synthetic_screen_frame(subject_x=52, subject_w=40)  # touches left cloth edge
    f2 = _make_synthetic_screen_frame(subject_x=180, subject_w=40)
    f3 = cv2.resize(_make_synthetic_screen_frame(subject_x=None), (160, 90))
    assert np.array_equal(greenscreen.temporal_green_max([f1]), f1)
    plate = greenscreen.temporal_green_max([f1, f2, f3])
    assert plate.shape == f1.shape

    bounds = greenscreen.detect_screen_bounds(plate)
    ox, oy, ow, oh = bounds.outer_rect
    assert 0.16 <= ox <= 0.23
    assert 0.55 <= ow <= 0.66
    assert oy <= 0.05
    assert oh >= 0.90
    assert 60.0 <= bounds.screen_hue <= 86.0
    assert bounds.green_median > 0.25
    assert bounds.luminance_stops > 0.2
    # Disconnected green distractor on the right must be excluded from the contour mask.
    assert bounds.contour_mask[30, 295] == 0
    assert bounds.contour_mask[90, 160] == 1

    # No-green frame falls back gracefully to full-frame rect.
    flat = np.full((120, 160, 3), (120, 80, 70), dtype=np.uint8)
    fb = greenscreen.detect_screen_bounds(flat)
    assert fb.outer_rect == (0.0, 0.0, 1.0, 1.0)
    assert fb.inscribed_rect == (0.0, 0.0, 1.0, 1.0)
    assert fb.screen_hue == 73.0


def test_key_frame_despill_backdrops_and_composite() -> None:
    frame = _make_synthetic_screen_frame()
    bounds = greenscreen.detect_screen_bounds(frame)

    # Full-frame keying with contour matte
    fg, alpha = greenscreen.key_frame(
        frame, {"use_contour_matte": True, "despill": 1.0}, contour_mask=bounds.contour_mask
    )
    assert fg.shape == frame.shape
    # Pure green cloth far from subject -> transparent; clutter outside contour -> transparent
    assert float(alpha[90, 90]) < 0.05
    assert float(alpha[90, 20]) == 0.0
    # Subject torso & dark olive trousers -> opaque
    assert float(alpha[75, 162]) > 0.95
    assert float(alpha[115, 162]) > 0.95

    # Crop-to-box shrinks foreground output, explicit screen_hue and min_blob_px=0 exercised
    fg_c, a_c = greenscreen.key_frame(
        frame,
        {
            "crop_x": bounds.outer_rect[0],
            "crop_y": bounds.outer_rect[1],
            "crop_w": bounds.outer_rect[2],
            "crop_h": bounds.outer_rect[3],
            "crop_to_box": True,
            "use_contour_matte": True,
            "screen_hue": 73.0,
            "min_blob_px": 0,
            "edge_choke": 0.1,
            "despill": 0.0,
        },
        contour_mask=cv2.resize(bounds.contour_mask, (160, 90), interpolation=cv2.INTER_NEAREST),
    )
    assert fg_c.shape[1] < frame.shape[1]
    assert a_c.shape[:2] == fg_c.shape[:2]

    # Crop-to-box without contour mask + no-green fallback path
    flat = np.full((80, 120, 3), (80, 60, 50), dtype=np.uint8)
    fg_f, a_f = greenscreen.key_frame(flat, {"crop_to_box": True, "use_contour_matte": False, "crop_w": 0.8})
    assert fg_f.shape == (80, 96, 3)
    assert a_f.shape == (80, 96)

    # Guided filter & despill direct checks
    gf = greenscreen.guided_filter_gray(frame, alpha, radius=3)
    assert gf.shape == alpha.shape
    raw_f = frame.astype(np.float32)
    assert np.array_equal(
        greenscreen.despill_and_unmix(raw_f, alpha, np.full_like(raw_f, 50.0), strength=0.0),
        np.clip(raw_f, 0.0, 255.0),
    )
    desp = greenscreen.despill_and_unmix(
        raw_f, np.full_like(alpha, 0.5), np.full_like(raw_f, (18.0, 98.0, 52.0)), strength=1.0
    )
    assert desp[90, 90, 1] < raw_f[90, 90, 1]

    # All backdrops, fit_cover, and composite_frame modes
    for kind in ("black", "white", "light", "dark", "sky", "checker", "lower_lane"):
        bg = greenscreen.make_backdrop(90, 160, kind)
        assert bg.shape == (90, 160, 3)
    tall_img = np.full((240, 120, 3), (10, 20, 200), dtype=np.uint8)
    covered = greenscreen.fit_cover(tall_img, 90, 160)
    assert covered.shape == (90, 160, 3)

    sky = greenscreen.make_backdrop(180, 320, "sky")
    comp = greenscreen.composite_frame(fg, alpha, sky, scale=0.8, offset_x=0.1, offset_y=-0.05)
    assert comp.shape == (180, 320, 3)
    alpha_img = greenscreen.composite_frame(fg, alpha, sky, alpha_only=True)
    assert np.array_equal(alpha_img[..., 0], alpha_img[..., 1])
    # Off-screen offset clips cleanly without throwing
    off = greenscreen.composite_frame(fg, alpha, sky, scale=0.5, offset_x=1.0, offset_y=1.0)
    assert off.shape == (180, 320, 3)


def test_keep_largest_component_and_key_frame_speck_removal() -> None:
    empty = np.zeros((40, 60), dtype=np.float32)
    assert not np.any(greenscreen.keep_largest_component(empty))

    matte = np.zeros((80, 120), dtype=np.float32)
    matte[20:60, 40:80] = 1.0
    matte[20:60, 39] = 0.45  # attached soft edge must be preserved
    matte[5:12, 5:12] = 0.9  # detached speck
    matte[60:72, 105:115] = 0.7  # detached sliver
    cleaned = greenscreen.keep_largest_component(matte)
    assert float(cleaned[40, 60]) == 1.0
    assert float(cleaned[40, 39]) == pytest.approx(0.45)
    assert float(cleaned[8, 8]) == 0.0
    assert float(cleaned[65, 110]) == 0.0

    # Keying with a detached small subject speck inside the screen
    frame = _make_synthetic_screen_frame()
    frame[15:30, 82:96] = (200, 100, 40)
    bounds = greenscreen.detect_screen_bounds(frame)
    _, a_clean = greenscreen.key_frame(
        frame,
        {"use_contour_matte": True, "min_blob_px": 0, "keep_largest_only": True},
        contour_mask=bounds.contour_mask,
    )
    _, a_keep_all = greenscreen.key_frame(
        frame,
        {"use_contour_matte": True, "min_blob_px": 0, "keep_largest_only": False},
        contour_mask=bounds.contour_mask,
    )
    assert float(a_clean[75, 162]) > 0.95
    assert float(a_clean[22, 89]) == 0.0
    assert float(a_keep_all[22, 89]) > 0.5


def test_shot_for_filter_and_plan_greenscreen(engine: Engine) -> None:
    doc = {
        "shots": [
            {"id": "s1", "source_id": 1, "domain": "video", "lane": 0, "at": "0", "start": "0", "end": "4"},
            {"id": "s2", "source_id": 2, "domain": "video", "lane": 1, "at": "1", "start": "0", "end": "3"},
            {"id": "s3", "source_id": 3, "domain": "audio", "lane": 0, "at": "0", "start": "0", "end": "4"},
        ],
        "filters": [
            {
                "id": "gs1",
                "kind": "greenscreen",
                "domain": "picture",
                "lane": 0,
                "at": "1",
                "length": "2",
                "params": {},
                "attach": None,
            },
            {
                "id": "gs2",
                "kind": "greenscreen",
                "domain": "picture",
                "lane": 0,
                "at": "2",
                "length": "1",
                "params": {},
                "attach": {"shot": "s1", "offset": "2"},
            },
            {
                "id": "vhs1",
                "kind": "vhs",
                "domain": "picture",
                "lane": 0,
                "at": "0",
                "length": "1",
                "params": {},
                "attach": None,
            },
            {
                "id": "gs_gap",
                "kind": "greenscreen",
                "domain": "picture",
                "lane": 0,
                "at": "8",
                "length": "1",
                "params": {},
                "attach": None,
            },
        ],
    }
    assert greenscreen.shot_for_filter(doc, "gs1")[1]["id"] == "s1"
    assert greenscreen.shot_for_filter(doc, "gs2")[1]["id"] == "s1"
    with pytest.raises(KeyError, match="no filter"):
        greenscreen.shot_for_filter(doc, "nope")
    with pytest.raises(ValueError, match="not a greenscreen"):
        greenscreen.shot_for_filter(doc, "vhs1")
    with pytest.raises(ValueError, match="no enabled video shot"):
        greenscreen.shot_for_filter(doc, "gs_gap")

    assert greenscreen.has_active_greenscreen(doc, Fraction(0), Fraction(4)) is True
    assert greenscreen.has_active_greenscreen(doc, Fraction(5), Fraction(7)) is False

    with Session(engine) as s:
        plan = greenscreen.plan_greenscreen(s, doc, lo=Fraction(0), hi=Fraction(4))
    assert len(plan.segments) == 4
    # [0, 1): plain fg s1
    assert plan.segments[0].filter_id is None
    assert plan.segments[0].bg_source_id is None
    # [1, 2): gs1 over lower-lane s2
    assert plan.segments[1].filter_id == "gs1"
    assert plan.segments[1].bg_source_id == 2
    # [3, 4): plain fg s1 over s2
    assert plan.segments[3].filter_id is None
    assert plan.segments[3].bg_source_id == 2


def test_real_ffmpeg_detect_preview_render_and_api(client: TestClient, engine: Engine, tmp_path: Path) -> None:
    fg_path = tmp_path / "fg.mp4"
    bg_path = tmp_path / "bg.mp4"
    img_path = tmp_path / "still_bg.jpg"
    _write_video(
        fg_path,
        [_make_synthetic_screen_frame(subject_x=120 + i * 2) for i in range(20)],
        fps=10,
        with_audio=True,
    )
    _write_bg_video(bg_path, (30, 80, 210), n=20, fps=10)
    _write_bg_image(img_path, (240, 200, 60))

    with Session(engine, expire_on_commit=False) as s:
        fg_src, _ = sources.add(s, str(fg_path))
        bg_src, _ = sources.add(s, str(bg_path))
        img_src, _ = sources.add(s, str(img_path))
        project = projects.create(s, "Green Test")
        projects.add_source(s, project, fg_src)
        projects.add_source(s, project, bg_src)
        projects.add_source(s, project, img_src)
        s.commit()
        pid, fg_id, bg_id, img_id = project.id, fg_src.id, bg_src.id, img_src.id

    # Timeline with fg on lane 0, bg on lane 1, and a greenscreen filter spanning [0, 1.5]
    r_add1 = client.post(
        f"/api/projects/{pid}/timeline/add",
        json={"base": None, "source_id": fg_id, "kind": "source", "at": "0", "lane": 0},
    )
    assert r_add1.status_code == 201, r_add1.text
    r_add2 = client.post(
        f"/api/projects/{pid}/timeline/add",
        json={"base": r_add1.json()["revision"], "source_id": bg_id, "kind": "source", "at": "0", "lane": 1},
    )
    assert r_add2.status_code == 201, r_add2.text
    r_fx = client.post(
        f"/api/projects/{pid}/timeline/edit",
        json={
            "base": r_add2.json()["revision"],
            "op": "filter_add",
            "kind": "greenscreen",
            "at": "0",
            "length": "1.5",
            "lane": 0,
            "shots": [],
            "params": {"background": "lower_lane"},
        },
    )
    assert r_fx.status_code == 200, r_fx.text
    rev_id = r_fx.json()["revision"]
    fid = r_fx.json()["doc"]["filters"][0]["id"]

    # Auto-detect route (runs temporal green-max & writes cache)
    r_det = client.post(f"/api/projects/{pid}/timeline/greenscreen/detect", json={"filter_id": fid})
    assert r_det.status_code == 200, r_det.text
    det = r_det.json()
    assert det["screen_hex"].startswith("#")
    assert 0.14 <= det["outer_rect"][0] <= 0.25
    # Second call hits disk cache
    r_det2 = client.post(f"/api/projects/{pid}/timeline/greenscreen/detect", json={"filter_id": fid})
    assert r_det2.status_code == 200
    assert r_det2.json() == det

    # Preview route (composite over lower lane + alpha matte view)
    r_prev = client.get(
        f"/api/projects/{pid}/timeline/greenscreen/preview", params={"filter_id": fid, "view": "composite"}
    )
    assert r_prev.status_code == 200
    assert r_prev.headers["content-type"] == "image/jpeg"
    prev_arr = cv2.imdecode(np.frombuffer(r_prev.content, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert prev_arr is not None
    # Background blue (lower lane) should show through inside the green screen at (90, 90)
    assert int(prev_arr[90, 90, 0]) > int(prev_arr[90, 90, 1]) + 40

    r_alpha = client.get(
        f"/api/projects/{pid}/timeline/greenscreen/preview", params={"filter_id": fid, "view": "alpha", "at": 0.5}
    )
    assert r_alpha.status_code == 200

    # Preview over still image background_source_id, video background_source_id, named backdrop, and missing source
    with Session(engine) as s:
        proj = projects.get(s, pid)
        timelines.edit(
            s,
            proj,
            rev_id,
            {"op": "filter_set", "shots": [], "filter": fid, "params": {"background_source_id": img_id}},
            author="test",
        )
        jpg_img = greenscreen.preview_frame(s, proj, fid)
        arr_img = cv2.imdecode(np.frombuffer(jpg_img, dtype=np.uint8), cv2.IMREAD_COLOR)
        assert arr_img is not None
        assert int(arr_img[90, 90, 2]) > 180  # yellow still bg (BGR: R high)

        rev_vid_bg = timelines.head(s, proj)
        assert rev_vid_bg is not None
        timelines.edit(
            s,
            proj,
            rev_vid_bg.id,
            {"op": "filter_set", "shots": [], "filter": fid, "params": {"background_source_id": bg_id}},
            author="test",
        )
        assert len(greenscreen.preview_frame(s, proj, fid)) > 100

        rev_sky = timelines.head(s, proj)
        assert rev_sky is not None
        timelines.edit(
            s,
            proj,
            rev_sky.id,
            {
                "op": "filter_set",
                "shots": [],
                "filter": fid,
                "params": {"background": "sky", "background_source_id": 0},
            },
            author="test",
        )
        assert len(greenscreen.preview_frame(s, proj, fid)) > 100

        rev_bad = timelines.head(s, proj)
        assert rev_bad is not None
        timelines.edit(
            s,
            proj,
            rev_bad.id,
            {"op": "filter_set", "shots": [], "filter": fid, "params": {"background_source_id": 99999}},
            author="test",
        )
        with pytest.raises(KeyError, match="not in the project"):
            greenscreen.preview_frame(s, proj, fid)

        # Reset back to lower_lane for render test
        rev_ok = timelines.head(s, proj)
        assert rev_ok is not None
        timelines.edit(
            s,
            proj,
            rev_ok.id,
            {
                "op": "filter_set",
                "shots": [],
                "filter": fid,
                "params": {"background": "lower_lane", "background_source_id": 0},
            },
            author="test",
        )

    # Render key_of refuses unhashed sources, then renders end-to-end once hashed
    with Session(engine) as s:
        proj = projects.get(s, pid)
        head = timelines.head(s, proj)
        assert head is not None
        prof = timeline_render.profile_of("preview")
        p = timeline_render.plan(s, proj, head.doc, prof)
        assert p.greenscreen_plan is not None
        with pytest.raises(ValueError, match="not hashed yet"):
            timeline_render.key_of(s, proj, prof, p, timeline_render.output_of(s, proj, prof, p))

        for sid_hash in (fg_id, bg_id, img_id):
            row = s.get(sources.Source, sid_hash)
            assert row is not None
            row.sha256 = (f"{sid_hash:02x}" * 32)[:64]
        s.commit()
        p = timeline_render.plan(s, proj, head.doc, prof)
        out_cfg = timeline_render.output_of(s, proj, prof, p)
        key = timeline_render.key_of(s, proj, prof, p, out_cfg)
        tr = TimelineRender(
            project_id=pid, revision_id=head.id, profile="preview", skip=list(prof.skip), start=None, end=None, key=key
        )
        s.add(tr)
        s.commit()
        done = timeline_render.make(s, tr)
        assert done.file is not None
        assert done.manifest is not None
        assert done.manifest["command"][:2] == ["ffmpeg", "greenscreen"]
        rendered_path = timeline_render.path_of(done)
        assert os.path.isfile(rendered_path)
        assert media.probe(rendered_path).video is not None

    # Direct render_greenscreen_timeline covering still image bg, alpha mode, empty error, and leading/tail gaps
    with Session(engine, expire_on_commit=False) as s:
        smap = {
            fg_id: s.get(sources.Source, fg_id),
            bg_id: s.get(sources.Source, bg_id),
            img_id: s.get(sources.Source, img_id),
        }
    assert all(v is not None for v in smap.values())
    typed_map = {k: v for k, v in smap.items() if v is not None}

    with pytest.raises(ValueError, match="no segments"):
        greenscreen.render_greenscreen_timeline(
            greenscreen.GreenScreenPlanOut(segments=[]), typed_map, str(tmp_path / "x.mp4"), width=160, height=90
        )

    out_multi = tmp_path / "multi.mp4"
    seen_prog: list[float] = []
    gs_plan = greenscreen.GreenScreenPlanOut(
        segments=[
            greenscreen.GreenScreenSegmentOut(
                start=0.2,
                end=0.5,
                fg_shot_id="s1",
                fg_source_id=fg_id,
                fg_src_start=0.0,
                filter_id="gs1",
                params=greenscreen.validate_params({"background_source_id": img_id, "use_contour_matte": False}),
            ),
            greenscreen.GreenScreenSegmentOut(
                start=0.5,
                end=0.8,
                fg_shot_id="s1",
                fg_source_id=fg_id,
                fg_src_start=0.2,
                filter_id="gs1",
                params=greenscreen.validate_params({"background": "alpha", "use_contour_matte": False}),
            ),
        ]
    )
    greenscreen.render_greenscreen_timeline(
        gs_plan,
        typed_map,
        str(out_multi),
        width=160,
        height=90,
        fps=10.0,
        origin_s=0.0,
        total_s=1.0,
        progress=seen_prog.append,
    )
    assert out_multi.is_file()
    assert len(seen_prog) == 2

    # Export masked clip API & direct helper: ProRes 4444 RGBA (.mov, cached), cropped matte (.mp4), fg without audio (.mp4)
    r_bad_fmt = client.get(f"/api/projects/{pid}/timeline/greenscreen/export", params={"filter_id": fid, "fmt": "avi"})
    assert r_bad_fmt.status_code == 422

    r_mov = client.get(f"/api/projects/{pid}/timeline/greenscreen/export", params={"filter_id": fid, "fmt": "rgba_mov"})
    assert r_mov.status_code == 200, r_mov.text
    assert r_mov.headers["content-type"] == "video/quicktime"
    mov_path = tmp_path / "exported.mov"
    mov_path.write_bytes(r_mov.content)
    mov_probe = media.probe(str(mov_path))
    assert mov_probe.video is not None
    assert mov_probe.video.pix_fmt in {"yuva444p10le", "yuva444p12le"}
    assert mov_probe.audio is not None
    # Repeat hits disk cache identically
    r_mov2 = client.get(
        f"/api/projects/{pid}/timeline/greenscreen/export", params={"filter_id": fid, "fmt": "rgba_mov"}
    )
    assert r_mov2.status_code == 200
    assert r_mov2.content == r_mov.content

    # Cropped alpha matte export
    with Session(engine) as s:
        proj = projects.get(s, pid)
        head_c = timelines.head(s, proj)
        assert head_c is not None
        timelines.edit(
            s,
            proj,
            head_c.id,
            {
                "op": "filter_set",
                "shots": [],
                "filter": fid,
                "params": {
                    "crop_x": 0.15,
                    "crop_y": 0.0,
                    "crop_w": 0.65,
                    "crop_h": 1.0,
                    "crop_to_box": True,
                    "use_contour_matte": True,
                },
            },
            author="test",
        )
    r_matte = client.get(
        f"/api/projects/{pid}/timeline/greenscreen/export", params={"filter_id": fid, "fmt": "matte_mp4"}
    )
    assert r_matte.status_code == 200, r_matte.text
    assert r_matte.headers["content-type"] == "video/mp4"
    matte_path = tmp_path / "exported_matte.mp4"
    matte_path.write_bytes(r_matte.content)
    m_probe = media.probe(str(matte_path))
    assert m_probe.video is not None
    assert m_probe.video.width == 208
    assert m_probe.audio is None

    # Foreground on grey export on a video WITHOUT audio + error cases
    no_aud_path = tmp_path / "fg_no_audio.mp4"
    _write_video(
        no_aud_path, [_make_synthetic_screen_frame(subject_x=130) for _ in range(10)], fps=10, with_audio=False
    )
    with Session(engine, expire_on_commit=False) as s:
        na_src, _ = sources.add(s, str(no_aud_path))
        proj_na = projects.create(s, "Green No Audio")
        projects.add_source(s, proj_na, na_src)
        s.commit()
        pid_na, na_id = proj_na.id, na_src.id
    r_na1 = client.post(
        f"/api/projects/{pid_na}/timeline/add",
        json={"base": None, "source_id": na_id, "kind": "source", "at": "0", "lane": 0},
    )
    assert r_na1.status_code == 201
    r_na2 = client.post(
        f"/api/projects/{pid_na}/timeline/edit",
        json={
            "base": r_na1.json()["revision"],
            "op": "filter_add",
            "kind": "greenscreen",
            "at": "0",
            "length": "0.5",
            "lane": 0,
            "shots": [],
            "params": {"use_contour_matte": False},
        },
    )
    assert r_na2.status_code == 200
    fid_na = r_na2.json()["doc"]["filters"][0]["id"]
    r_fg = client.get(
        f"/api/projects/{pid_na}/timeline/greenscreen/export", params={"filter_id": fid_na, "fmt": "fg_mp4"}
    )
    assert r_fg.status_code == 200, r_fg.text
    assert r_fg.headers["content-type"] == "video/mp4"
    fg_out_path = tmp_path / "exported_fg.mp4"
    fg_out_path.write_bytes(r_fg.content)
    fg_probe = media.probe(str(fg_out_path))
    assert fg_probe.video is not None
    assert fg_probe.audio is None

    with Session(engine) as s:
        proj_na = projects.get(s, pid_na)
        with pytest.raises(ValueError, match="unsupported export format"):
            greenscreen.export_clip(s, proj_na, fid_na, fmt="webm")  # type: ignore[arg-type]
