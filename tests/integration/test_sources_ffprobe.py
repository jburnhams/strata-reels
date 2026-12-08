"""Adding footage as sources (app/sources.py) on the real ffprobe and a real database (the strata-python plugin's db_session: SQLite
migrated from migrations/, or Postgres with --pg). ffmpeg is installed in CI for this (integration.yml); a machine without it fails these tests,
never skips them (AGENTS.md: install what the tests need)."""

import os
import shutil
import subprocess

import pytest
from sqlalchemy.orm import Session

from app import sources


def make(path, *inputs):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y"]
    for i in inputs:
        cmd += ["-f", "lavfi", "-i", i]
    subprocess.run([*cmd, "-shortest", "-pix_fmt", "yuv420p", str(path)], check=True)
    return str(path)


def still(path) -> str:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=s=64x48",
            "-frames:v",
            "1",
            str(path),
        ],
        check=True,
    )
    return str(path)


def test_a_file_is_added_once_and_found_again_after_a_move(db_session: Session, tmp_path):
    clip = make(tmp_path / "tape.mp4", "testsrc=d=2:s=96x72:r=25", "sine=d=2")
    source, new = sources.add(db_session, clip)
    assert new
    j = sources.as_json(source)
    assert j["name"] == "tape.mp4"
    assert j["duration"] == pytest.approx(2.0, abs=0.05)
    assert j["video"]["rate"] == "25/1"
    assert j["video"]["width"] == 96
    assert j["size"] == os.path.getsize(clip)
    again, new = sources.add(db_session, clip)
    assert (again.id, new) == (source.id, False)
    moved = shutil.move(clip, tmp_path / "moved.mp4")
    found, new = sources.add(db_session, str(moved))
    assert (found.id, new, found.name) == (source.id, False, "moved.mp4")
    assert [s.id for s in sources.all_sources(db_session)] == [source.id]


def test_a_sound_and_a_still_are_sources_of_their_own_kind(db_session: Session, tmp_path):
    """The kind comes from what the real ffprobe finds, whatever the extension says: a still is a one-frame video in an image container."""
    sound, _ = sources.add(db_session, make(tmp_path / "sound.m4a", "sine=d=1"))
    png, _ = sources.add(db_session, still(tmp_path / "still.png"))
    jpg, _ = sources.add(db_session, still(tmp_path / "still.jpg"))
    clip, _ = sources.add(db_session, make(tmp_path / "clip.mp4", "testsrc=d=1:s=64x48:r=25"))
    assert [sources.as_json(s)["kind"] for s in (sound, png, jpg, clip)] == ["audio", "image", "image", "video"]
    assert sources.as_json(sound)["video"] is None
    assert sources.as_json(png)["duration"] is None


def test_unreadable_files_are_refused(db_session: Session, tmp_path):
    junk = tmp_path / "junk.mp4"
    junk.write_text("not a video")
    with pytest.raises(sources.SourceError, match="not footage ffprobe can read"):
        sources.add(db_session, str(junk))
    with pytest.raises(sources.SourceError, match="there is no file"):
        sources.add(db_session, str(tmp_path / "missing.mp4"))
    assert sources.all_sources(db_session) == []
