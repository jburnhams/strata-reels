"""Unit tests for smart still extraction (`app.still_extract`): sharpness scoring, 2D FFT phase-correlation net pan
tracking, face-track clarity attachment, simulated annealing (`strata_python.search.anneal_state`), hash-keyed reuse
across clips/projects, and clip-range HTTP filtering."""

from __future__ import annotations

import copy
import io
import os
import shutil
import subprocess

import numpy as np
import pytest
from fastapi.testclient import TestClient
from probes import AUDIO, TAPE, answer
from sqlalchemy.orm import Session
from strata_python import files, media, mediatime

from app import derived, jobs, results, sources, still_extract
from app.models import Source
from app.still_extract import scan_video as _REAL_SCAN_VIDEO


def _textured_frame(h: int = 120, w: int = 160, *, seed: int = 7) -> np.ndarray:
    """High-contrast textured grayscale image suitable for sharpness and phase-correlation tests."""
    rng = np.random.default_rng(seed)
    base = rng.normal(128.0, 45.0, size=(h, w)).astype(np.float32)
    yy, xx = np.mgrid[0:h, 0:w]
    bars = (((xx // 12) + (yy // 12)) % 2).astype(np.float32) * 80.0
    return np.clip(base * 0.5 + bars + 40.0, 0.0, 255.0).astype(np.float32)


def _box_blur(img: np.ndarray, radius: int = 3) -> np.ndarray:
    """Separable horizontal motion blur (pure numpy) to simulate pan blur."""
    k = 2 * radius + 1
    out = np.zeros_like(img)
    for shift in range(-radius, radius + 1):
        out += np.roll(img, shift, axis=1)
    return out / float(k)


def test_sharpness_score_ranks_sharp_above_blurred_and_blank():
    sharp = _textured_frame()
    blurred = _box_blur(sharp, radius=4)
    blank = np.full((120, 160), 5.0, dtype=np.float32)

    s_sharp, mean_s, std_s = still_extract.sharpness_score(sharp)
    s_blur, _, _ = still_extract.sharpness_score(blurred)
    s_blank, mean_b, std_b = still_extract.sharpness_score(blank)

    assert s_sharp > s_blur * 3.0
    assert s_blur > s_blank
    assert s_blank == 0.0
    assert std_s > 10.0
    assert mean_s > 50.0
    assert mean_b == 5.0
    assert std_b == 0.0

    tiny_s, _, _ = still_extract.sharpness_score(np.ones((2, 2), dtype=np.float32))
    assert tiny_s == 0.0


def test_phase_shift_recovers_pan_translation():
    h, w = 120, 160
    img1 = _textured_frame(h, w, seed=11)
    img2 = np.roll(np.roll(img1, 24, axis=1), -10, axis=0)
    win = still_extract._hann_window(h, w)  # pyright: ignore[reportPrivateUsage]
    f1 = np.fft.rfft2(((img1 - float(np.mean(img1))) * win).astype(np.float64))
    f2 = np.fft.rfft2(((img2 - float(np.mean(img2))) * win).astype(np.float64))

    dx, dy, peak = still_extract.phase_shift(f1, f2, (h, w))
    assert dx == pytest.approx(24.0, abs=1.0)
    assert dy == pytest.approx(-10.0, abs=1.0)
    assert peak >= still_extract.PHASE_PEAK_MIN


def test_content_diff_distinguishes_cut_from_identical_and_blank():
    h, w = 90, 120
    a = np.zeros((h, w), dtype=np.float32)
    a[:, : w // 2] = 220.0
    b = np.zeros((h, w), dtype=np.float32)
    b[h // 2 :, :] = 40.0
    b[: h // 2, :] = 10.0
    sa = still_extract._downsample(a)  # pyright: ignore[reportPrivateUsage]
    sb = still_extract._downsample(b)  # pyright: ignore[reportPrivateUsage]
    ha = still_extract._intensity_hist(a)  # pyright: ignore[reportPrivateUsage]
    hb = still_extract._intensity_hist(b)  # pyright: ignore[reportPrivateUsage]

    assert still_extract.content_diff(sa, sa, ha, ha) == 0.0
    assert still_extract.content_diff(sa, sb, ha, hb) > 0.5

    blank = np.zeros((h, w), dtype=np.float32)
    s0 = still_extract._downsample(blank)  # pyright: ignore[reportPrivateUsage]
    h0 = still_extract._intensity_hist(blank)  # pyright: ignore[reportPrivateUsage]
    assert still_extract.content_diff(s0, s0, h0, h0) == 0.0


def test_attach_faces_maps_boxes_stills_bonus_and_span_fallback():
    base = [
        still_extract.FrameAnalysis(frame=i * 5, seconds=i * 0.2, sharpness=100.0, mean_luma=120.0, std_luma=40.0)
        for i in range(15)
    ]
    tracks = {
        "width": 720,
        "height": 576,
        "tracks": [
            {
                "id": 1,
                "start": 0.4,
                "end": 1.0,
                "boxes": [[0.4, 100, 100, 220, 220, 0.9], [0.8, 100, 100, 220, 220, 0.9]],
                "stills": [{"time": 0.8}],
            },
            {
                "id": 2,
                "start": 0.8,
                "end": 1.2,
                "boxes": [],  # exercises span fallback + people.outline float-list stills shape
                "stills": [0.8, 1.0],
            },
        ],
    }
    enriched, total = still_extract.attach_faces(base, tracks)
    assert total == 2
    assert enriched[0].face_count == 0
    assert enriched[2].face_count == 1  # t=0.4
    assert enriched[4].face_count == 2  # t=0.8 (both tracks + still bonus on track 1)
    assert enriched[4].face_score > enriched[2].face_score
    assert enriched[4].face_tracks == frozenset({1, 2})

    # Empty / None tracks returns unchanged.
    same, zero = still_extract.attach_faces(base, None)
    assert zero == 0
    assert len(same) == len(base)


def test_select_stills_edge_cases():
    assert still_extract.select_stills([], 10.0) == []
    one = [still_extract.FrameAnalysis(frame=0, seconds=0.0, sharpness=50.0, mean_luma=100.0, std_luma=30.0)]
    res = still_extract.select_stills(one, 1.0)
    assert len(res) == 1
    assert res[0].frame == 0
    assert res[0].reason == "coverage"


def test_select_stills_annealing_prefers_sharp_frames_during_pan():
    # 60-second video sampled at 5 fps (300 samples) panning smoothly across 4.0 frame-widths.
    # Every 5th sample is sharp (300.0); the other 4 are motion-blurred (20.0).
    n = 300
    samples = [
        still_extract.FrameAnalysis(
            frame=i * 5,
            seconds=i * 0.2,
            sharpness=300.0 if i % 5 == 2 else 20.0,
            mean_luma=120.0,
            std_luma=45.0,
            cum_x=4.0 * i / (n - 1),
        )
        for i in range(n)
    ]
    picked = still_extract.select_stills(samples, 60.0)
    assert 6 <= len(picked) <= 60
    assert any(p.reason == "pan" for p in picked)
    # Annealing should overwhelmingly pick sharp frames over motion-blurred neighbours.
    sharp_share = sum(1 for p in picked if p.sharpness == 300.0) / len(picked)
    assert sharp_share >= 0.85
    assert [p.frame for p in picked] == sorted(p.frame for p in picked)


def test_select_stills_prioritises_clear_faces_without_sacrificing_coverage():
    # 60s video with two halves:
    # - First 30s (samples 0..149): shot 0 with people, peaking at 3 clear faces around samples 50 and 110.
    # - Second 30s (samples 150..299): shot 1 panning across a room with 0 faces (cum_x 0 -> 2.5).
    samples: list[still_extract.FrameAnalysis] = []
    for i in range(300):
        if i < 150:
            peak_face = abs(i - 50) <= 3 or abs(i - 110) <= 3
            fc = 3 if peak_face else 1
            fs = 3.2 if peak_face else 0.4
            tids = frozenset({1, 2, 3}) if peak_face else frozenset({1})
            samples.append(
                still_extract.FrameAnalysis(
                    frame=i * 5,
                    seconds=i * 0.2,
                    sharpness=200.0,
                    mean_luma=120.0,
                    std_luma=40.0,
                    cum_x=0.0,
                    shot_id=0,
                    face_count=fc,
                    face_score=fs,
                    face_tracks=tids,
                )
            )
        else:
            samples.append(
                still_extract.FrameAnalysis(
                    frame=i * 5,
                    seconds=i * 0.2,
                    sharpness=200.0,
                    mean_luma=120.0,
                    std_luma=40.0,
                    cum_x=2.5 * (i - 150) / 149.0,
                    shot_id=1,
                    face_count=0,
                    face_score=0.0,
                )
            )
    picked = still_extract.select_stills(samples, 60.0, total_tracks=3)
    # First half: picks a 3-face clear moment!
    first_half = [p for p in picked if p.seconds < 30.0]
    second_half = [p for p in picked if p.seconds >= 30.0]
    assert any(p.faces == 3 for p in first_half)
    # Second half (0 faces, 2.5 frame-widths pan): still thoroughly covered!
    assert len(second_half) >= 4


def test_select_stills_respects_min_max_bounds_cancels_jitter_and_avoids_black():
    # 1) Static 60s video with handheld jitter (+0.02 / -0.02) and periodic black frames -> stays at or just above min_per_minute (6).
    jitter_samples = [
        still_extract.FrameAnalysis(
            frame=i * 5,
            seconds=i * 0.2,
            sharpness=10.0 if i % 10 == 0 else 80.0,
            mean_luma=2.0 if i % 10 == 0 else 110.0,
            std_luma=1.0 if i % 10 == 0 else 35.0,
            cum_x=0.02 if i % 2 == 0 else -0.02,
        )
        for i in range(300)
    ]
    picked = still_extract.select_stills(jitter_samples, 60.0)
    assert 6 <= len(picked) <= 8  # the minimum, plus at most two the coverage term asks for around the black frames
    assert all(p.sharpness == 80.0 for p in picked)

    # 2) Per-shot bounds guarantee every single shot (even short 1s shots) gets at least one still.
    bounds = [(0, 25), (25, 50), (50, 75), (75, 1500)]
    shot_picked = still_extract.select_stills(jitter_samples, 60.0, shot_bounds=bounds)
    for a, b in bounds:
        assert any(a <= p.frame < b for p in shot_picked)

    # 3) Single-shot high-action 60s video is capped at max_per_minute (120).
    chaotic_samples = [
        still_extract.FrameAnalysis(
            frame=i * 5,
            seconds=i * 0.2,
            sharpness=120.0,
            mean_luma=120.0,
            std_luma=40.0,
            cum_x=25.0 * i / 299.0,
        )
        for i in range(300)
    ]
    chaotic_picked = still_extract.select_stills(chaotic_samples, 60.0)
    assert len(chaotic_picked) <= 120
    assert any(p.reason == "pan" for p in chaotic_picked)


def _noisy_samples(n: int, *, flip_every: int = 1) -> list[still_extract.FrameAnalysis]:
    return [
        still_extract.FrameAnalysis(
            frame=i * 5,
            seconds=i * 0.2,
            sharpness=120.0,
            mean_luma=120.0,
            std_luma=40.0,
            shot_id=i // flip_every,
        )
        for i in range(n)
    ]


def test_scan_noise_that_flips_shot_id_every_sample_still_respects_the_ceiling():
    # 60 s where the scan calls every sample a new shot: without merging, each would be its own shot and its own still.
    noisy = _noisy_samples(300)
    picked = still_extract.select_stills(noisy, 60.0)
    assert len(picked) <= 120
    # Real cuts 5 s apart are kept as shots (each gets a still).
    real = _noisy_samples(300, flip_every=25)
    assert len({p.frame // 125 for p in still_extract.select_stills(real, 60.0)}) == 12


def test_every_shot_keeps_its_still_even_when_that_exceeds_the_per_minute_ceiling():
    samples = _noisy_samples(300)
    bounds = [(i * 5, i * 5 + 5) for i in range(300)]  # 0.2 s shots: 300 shots in 60 s
    picked = still_extract.select_stills(samples, 60.0, shot_bounds=bounds, max_per_minute=45.0)
    assert len(picked) == 300


def test_a_shot_shorter_than_a_sample_interval_gets_no_borrowed_still():
    samples = _noisy_samples(50)
    # Frames 6..8 lie between the samples at 5 and 10: the shot has none of its own, and must not reuse a neighbour's.
    bounds = [(0, 6), (6, 9), (9, 250)]
    picked = still_extract.select_stills(samples, 10.0, shot_bounds=bounds)
    assert len({p.frame for p in picked}) == len(picked)
    assert not any(6 <= p.frame < 9 for p in picked)
    assert any(p.frame < 6 for p in picked)
    assert any(p.frame >= 9 for p in picked)


def test_load_shot_bounds_uses_whole_file_results_of_the_same_file_and_skips_black(db_session: Session, tmp_path):
    video = tmp_path / "tape.mkv"
    video.write_bytes(b"tape-bytes" * 500)
    whole, _ = sources.add(db_session, str(video), probe=answer(TAPE))
    whole.sha256 = files.sha256_hex(str(video))
    db_session.commit()
    assert still_extract._load_shot_bounds(db_session, whole) is None  # pyright: ignore[reportPrivateUsage]

    payload = {
        "shots": [
            {"start_frame": 0, "end_frame": 25, "black": False},
            {"start_frame": 25, "end_frame": 50, "black": True},
            {"start_frame": 50, "end_frame": 50, "black": False},
            {"start_frame": 50, "end_frame": 100, "black": False},
        ]
    }
    results.record(
        db_session, whole, "shots", results.Provenance("shot-boundaries"), inputs=[whole.sha256], payload=payload
    )
    assert still_extract._load_shot_bounds(db_session, whole) == [(0, 25), (50, 100)]  # pyright: ignore[reportPrivateUsage]

    # A clipped source of the same file reads the same whole-file result, in raw-file frames.
    clipped = Source(
        fingerprint=whole.fingerprint,
        path=whole.path,
        name="tape (part).mkv",
        size=whole.size,
        duration=1.0,
        probe=whole.probe,
        sha256=whole.sha256,
        clip_start=1.0,
        clip_end=2.0,
        clip_start_frame=25,
        clip_end_frame=50,
    )
    db_session.add(clipped)
    db_session.commit()
    assert still_extract._load_shot_bounds(db_session, clipped) == [(0, 25), (50, 100)]  # pyright: ignore[reportPrivateUsage]


def test_extract_reuses_by_file_hash_and_filters_by_clip_bounds(
    client: TestClient, tmp_path, made: list[tuple[str, str]]
):
    video = tmp_path / "family.mkv"
    video.write_bytes(b"raw-video-bytes" * 500)
    raw_probe = copy.deepcopy(TAPE)
    raw_probe["format"]["duration"] = "10.0"

    with Session(jobs._records(), expire_on_commit=False) as db_session:  # pyright: ignore[reportPrivateUsage]
        whole, _ = sources.add(db_session, str(video), probe=answer(raw_probe))
        whole.sha256 = files.sha256_hex(str(video))
        db_session.commit()

        before = client.get(f"/api/sources/{whole.id}/stills").json()
        assert before["ready"] is False
        assert before["stills"] == []

        r1, new1 = still_extract.extract(db_session, whole)
        assert new1 is True
        assert sum(1 for _, kind in made if kind == "stills_scan") == 1

        r1_again, new1_again = still_extract.extract(db_session, whole)
        assert new1_again is False
        assert r1_again.id == r1.id
        assert sum(1 for _, kind in made if kind == "stills_scan") == 1

        # Clipped source pointing to the SAME underlying file [1.0s, 3.0s] (frames 25..75 at 25 fps).
        clipped = Source(
            fingerprint=whole.fingerprint,
            path=whole.path,
            name="family (part 2).mkv",
            size=whole.size,
            duration=2.0,
            probe=whole.probe,
            sha256=whole.sha256,
            clip_start=1.0,
            clip_end=3.0,
            clip_start_frame=25,
            clip_end_frame=75,
        )
        db_session.add(clipped)
        db_session.commit()

        pre_clip = client.get(f"/api/sources/{clipped.id}/stills").json()
        assert pre_clip["ready"] is True
        assert pre_clip["total_in_file"] == len(r1.payload["stills"])

        r2, new2 = still_extract.extract(db_session, clipped)
        assert new2 is False
        assert r2.file == r1.file
        assert r2.cache_key == r1.cache_key
        assert sum(1 for _, kind in made if kind == "stills_scan") == 1

        whole_resp = client.get(f"/api/sources/{whole.id}/stills").json()
        clip_resp = client.get(f"/api/sources/{clipped.id}/stills").json()
        assert clip_resp["ready"] is True
        assert clip_resp["clip_start"] == 1.0
        assert clip_resp["clip_end"] == 3.0
        assert clip_resp["total_in_file"] == len(whole_resp["stills"])
        assert 0 < len(clip_resp["stills"]) < len(whole_resp["stills"])
        for st in clip_resp["stills"]:
            assert 25 <= st["frame"] < 75
            assert st["time"] == pytest.approx(st["file_time"] - 1.0, abs=0.002)

        in_range_url = clip_resp["stills"][0]["url"]
        img_ok = client.get(in_range_url)
        assert img_ok.status_code == 200
        assert img_ok.headers["content-type"] == "image/jpeg"

        out_of_range = next(s for s in whole_resp["stills"] if s["frame"] < 25 or s["frame"] >= 75)
        out_name = f"{out_of_range['frame']:06d}.jpg"
        assert client.get(f"/api/sources/{clipped.id}/stills/{out_name}").status_code == 404
        assert client.get(f"/api/sources/{whole.id}/stills/nonexistent.jpg").status_code == 404

        # Deleting a single listed JPEG (while leaving the directory intact) triggers a rebuild restoring the manifest.
        first_still_name = str(r1.payload["stills"][0]["name"])
        first_still_path = os.path.join(derived.path_of(r1), first_still_name)
        os.remove(first_still_path)
        repaired, was_repaired = still_extract.extract(db_session, whole)
        assert was_repaired is True
        assert repaired.id == r1.id
        assert os.path.isfile(first_still_path)

        shutil.rmtree(derived.path_of(r1))
        rebuilt, was_new = still_extract.extract(db_session, whole)
        assert was_new is True
        assert rebuilt.id == r1.id
        assert os.path.isdir(derived.path_of(rebuilt))
        assert os.path.isfile(first_still_path)


def test_extract_refuses_non_video_and_unhashed(db_session: Session, tmp_path):
    audio_file = tmp_path / "song.mp3"
    audio_file.write_bytes(b"mp3" * 200)
    aud, _ = sources.add(db_session, str(audio_file), probe=answer(AUDIO))
    aud.sha256 = files.sha256_hex(str(audio_file))
    db_session.commit()
    with pytest.raises(ValueError, match="not a video"):
        still_extract.extract(db_session, aud)

    vid_file = tmp_path / "unhashed.mkv"
    vid_file.write_bytes(b"mkv" * 200)
    vid, _ = sources.add(db_session, str(vid_file), probe=answer(TAPE))
    with pytest.raises(ValueError, match="no content hash"):
        still_extract.extract(db_session, vid)


def test_scan_dimensions_and_streaming_scan_video(monkeypatch: pytest.MonkeyPatch, tmp_path):
    p_dar = media.Probe.from_json(str(tmp_path / "a.mkv"), TAPE)
    h, w = still_extract._scan_dimensions(p_dar, 240)  # pyright: ignore[reportPrivateUsage]
    assert w == 240
    assert h % 2 == 0
    assert h > 32

    raw_no_dar = copy.deepcopy(TAPE)
    raw_no_dar["streams"][0].pop("display_aspect_ratio", None)
    h2, w2 = still_extract._scan_dimensions(media.Probe.from_json(str(tmp_path / "b.mkv"), raw_no_dar), 160)  # pyright: ignore[reportPrivateUsage]
    assert w2 == 160
    assert h2 % 2 == 0

    raw_bad_dar = copy.deepcopy(TAPE)
    raw_bad_dar["streams"][0]["display_aspect_ratio"] = "bad:val"
    h3, w3 = still_extract._scan_dimensions(media.Probe.from_json(str(tmp_path / "c.mkv"), raw_bad_dar), 160)  # pyright: ignore[reportPrivateUsage]
    assert w3 == 160
    assert h3 % 2 == 0

    p_audio = media.Probe.from_json(str(tmp_path / "a.mp3"), AUDIO)
    assert still_extract._scan_dimensions(p_audio, 240) == (136, 240)  # pyright: ignore[reportPrivateUsage]

    f1 = _textured_frame(h2, w2, seed=3).astype(np.uint8)
    f2 = np.roll(f1, 20, axis=1)
    f3 = np.roll(f2, 20, axis=1)
    # 4th frame is a completely different scene (hard cut).
    f4 = np.zeros((h2, w2), dtype=np.uint8)
    f4[h2 // 2 :, :] = 230
    payload_bytes = f1.tobytes() + f2.tobytes() + f3.tobytes() + f4.tobytes()

    class _FakeProc:
        def __init__(self, data: bytes, rc: int = 0, err: bytes = b"", stderr_file=None) -> None:
            self.stdout = io.BytesIO(data)
            self._rc = rc
            if err and stderr_file is not None:
                stderr_file.write(err)

        def poll(self) -> int | None:
            return self._rc

        def kill(self) -> None:
            self._rc = -9

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return self._rc

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _FakeProc(payload_bytes, 0, stderr_file=kw.get("stderr")))
    info = media.Probe.from_json(str(tmp_path / "b.mkv"), raw_no_dar)
    samples = _REAL_SCAN_VIDEO(
        str(tmp_path / "b.mkv"),
        info,
        mediatime.Rate.parse("25/1"),
        scan_width=160,
        interlace="tff",
    )
    assert len(samples) == 4
    assert [s.frame for s in samples] == [0, 5, 10, 15]
    assert samples[2].cum_x > samples[1].cum_x > samples[0].cum_x
    assert samples[3].shot_id == samples[2].shot_id + 1

    # Exercising select_stills with populated small_norm/hist signatures (both min_k >= n and annealing).
    short_sel = still_extract.select_stills(samples[:2], 60.0)
    assert len(short_sel) == 2
    sig_sel = still_extract.select_stills(samples, 5.0)
    assert len(sig_sel) >= 1

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _FakeProc(b"", 1, b"boom", stderr_file=kw.get("stderr")))
    with pytest.raises(media.MediaError, match="boom"):
        _REAL_SCAN_VIDEO(
            str(tmp_path / "b.mkv"), info, mediatime.Rate.parse("25/1"), scan_width=160, interlace="progressive"
        )


def test_still_file_errors_and_no_rate_clip_fallback(db_session: Session, tmp_path):
    vid_file = tmp_path / "norate.mkv"
    vid_file.write_bytes(b"norate" * 200)
    raw_probe = copy.deepcopy(TAPE)
    raw_probe["format"]["duration"] = "10.0"
    src, _ = sources.add(db_session, str(vid_file), probe=answer(raw_probe))
    src.sha256 = files.sha256_hex(str(vid_file))
    db_session.commit()

    # Before extraction, still_file raises KeyError.
    with pytest.raises(KeyError, match="no stills yet"):
        still_extract.still_file(db_session, src, "000000.jpg")

    res, _ = still_extract.extract(db_session, src)
    first_name = str(res.payload["stills"][0]["name"])
    os.remove(os.path.join(derived.path_of(res), first_name))
    with pytest.raises(KeyError, match="missing on disk"):
        still_extract.still_file(db_session, src, first_name)

    # Clipped source without frame rate falls back to seconds comparison in _in_source_range.
    no_rate_probe = copy.deepcopy(raw_probe)
    no_rate_probe["streams"][0]["r_frame_rate"] = "0/0"
    no_rate_probe["streams"][0]["avg_frame_rate"] = "0/0"
    clipped_no_rate = Source(
        fingerprint=src.fingerprint,
        path=src.path,
        name="norate-clip.mkv",
        size=src.size,
        duration=2.0,
        probe=no_rate_probe,
        sha256=src.sha256,
        clip_start=1.0,
        clip_end=3.0,
    )
    assert still_extract._in_source_range(clipped_no_rate, {"frame": 50, "seconds": 2.0}) is True  # pyright: ignore[reportPrivateUsage]
    assert still_extract._in_source_range(clipped_no_rate, {"frame": 50, "seconds": 4.0}) is False  # pyright: ignore[reportPrivateUsage]
