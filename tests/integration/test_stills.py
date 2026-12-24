"""Integration tests exercising real strata_python.render + ffmpeg PNG still extraction."""

from pathlib import Path

from sqlalchemy.orm import Session
from strata_python import files, media

from app import jobs, projects, sources, still_extract, stills, timeline_doc, timelines
from app.models import Source


def test_real_ffmpeg_still_and_timeline_end(db_env: str, tmp_path: Path) -> None:
    """Exercise real strata_python.render + ffmpeg PNG extraction, including `at` at/past timeline end."""
    del db_env
    clip_path = tmp_path / "tiny.mp4"
    media.ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=64x48:rate=10",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(clip_path),
        ],
        timeout=30.0,
    )
    engine = jobs._records()  # pyright: ignore[reportPrivateUsage]
    with Session(engine) as s:
        src, _ = sources.add(s, str(clip_path))
        proj = projects.create(s, "RealFF")
        projects.add_source(s, proj, src)
        doc = timeline_doc.empty()
        doc, _ = timeline_doc.add(doc, src.id, [("0", "1")], how="source", name="c1", at="0", lane=0)
        timelines.save(s, proj, None, doc, label="seed", author="test")
        s.commit()

        png_src, name_src = stills.source_still(s, src, 0.5, project_id=proj.id)
        assert png_src.startswith(b"\x89PNG\r\n\x1a\n")
        assert name_src == "tiny-00m00s500.png"

        # Request at and beyond the end of the timeline — must clamp to the last frame, not fail
        png_end, _ = stills.timeline_still(s, proj, 1.0)
        assert png_end.startswith(b"\x89PNG\r\n\x1a\n")
        png_past, _ = stills.timeline_still(s, proj, 9.9)
        assert png_past.startswith(b"\x89PNG\r\n\x1a\n")


def test_real_ffmpeg_pan_still_extraction_and_hash_reuse(db_env: str, tmp_path: Path) -> None:
    """Real ffmpeg scan + pan phase correlation + JPEG extraction + hash reuse across a clipped source."""
    del db_env
    clip_path = tmp_path / "pan.mp4"
    # 6-second 10 fps video panning smoothly horizontally (0.4 screen-widths/sec -> ~2.4 widths total -> ~5 stills).
    media.ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "smptehdbars=duration=6:size=320x180:rate=10",
            "-vf",
            "scroll=horizontal=0.04:vertical=0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(clip_path),
        ],
        timeout=30.0,
    )
    engine = jobs._records()  # pyright: ignore[reportPrivateUsage]
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(clip_path))
        src.sha256 = files.sha256_hex(str(clip_path))
        s.commit()

        r1, new1 = still_extract.extract(s, src)
        assert new1 is True
        stills_all = still_extract.for_source(s, src)
        assert stills_all.ready is True
        assert len(stills_all.stills) >= 2
        assert any(st.reason == "pan" for st in stills_all.stills)
        # Every extracted JPEG exists on disk and starts with the JPEG SOI marker.
        for st in stills_all.stills:
            path = still_extract.still_file(s, src, f"{st.frame:06d}.jpg")
            assert Path(path).read_bytes().startswith(b"\xff\xd8")

        # Clipped source [1.5s, 4.5s] reuses the same hash-keyed files without re-extracting.
        clipped = Source(
            fingerprint=src.fingerprint,
            path=src.path,
            name="pan-mid.mp4",
            size=src.size,
            duration=3.0,
            probe=src.probe,
            sha256=src.sha256,
            clip_start=1.5,
            clip_end=4.5,
            clip_start_frame=15,
            clip_end_frame=45,
        )
        s.add(clipped)
        s.commit()

        r2, new2 = still_extract.extract(s, clipped)
        assert new2 is False
        assert r2.file == r1.file
        stills_clip = still_extract.for_source(s, clipped)
        assert stills_clip.ready is True
        assert stills_clip.total_in_file == len(stills_all.stills)
        assert all(15 <= st.frame < 45 for st in stills_clip.stills)
