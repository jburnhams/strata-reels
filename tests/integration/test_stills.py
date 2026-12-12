"""Integration tests exercising real strata_python.render + ffmpeg PNG still extraction."""

from pathlib import Path

from sqlalchemy.orm import Session
from strata_python import media

from app import jobs, projects, sources, stills, timeline_doc, timelines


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
