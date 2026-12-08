"""Adding footage as sources (app/sources.py) against a real database (the plugin's db_session), with ffprobe's answer given instead of run:
tests/integration/test_sources.py runs the real ffprobe."""

import pytest
from probes import AUDIO, STILL, TAPE, answer
from sqlalchemy.orm import Session
from strata_python import media

from app import sources


def test_a_tape_is_added_once_and_found_again_after_a_move(db_session: Session, tmp_path):
    tape = tmp_path / "tape03.mkv"
    tape.write_bytes(b"\0" * 4096)
    source, new = sources.add(db_session, str(tape), probe=answer(TAPE))
    assert new
    j = sources.as_json(source)
    assert j["name"] == "tape03.mkv"
    assert j["size"] == 4096
    assert j["duration"] == 5400.04
    assert j["video"] == {"codec": "h264", "width": 720, "height": 576, "rate": "25/1", "field_order": "tt"}
    assert j["added"].startswith("20")
    again, new = sources.add(
        db_session, str(tape), probe=answer(None)
    )  # known by its content: ffprobe is not asked again
    assert (again.id, new) == (source.id, False)
    moved = tape.rename(tmp_path / "moved.mkv")
    found, new = sources.add(db_session, str(moved), probe=answer(None))
    assert (found.id, new, found.path, found.name) == (source.id, False, str(moved), "moved.mkv")
    assert [s.id for s in sources.all_sources(db_session)] == [source.id]


def test_files_that_cannot_be_sources_are_refused_before_anything_is_stored(db_session: Session, tmp_path):
    empty = tmp_path / "data.bin"
    empty.write_bytes(b"a")
    with pytest.raises(sources.SourceError, match="has no picture or sound"):
        sources.add(db_session, str(empty), probe=answer({"format": {}, "streams": [{"codec_type": "data"}]}))
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"j")
    with pytest.raises(sources.SourceError, match="not footage ffprobe can read: Invalid data"):
        sources.add(db_session, str(junk), probe=answer(None))
    with pytest.raises(sources.SourceError, match="there is no file"):
        sources.add(db_session, str(tmp_path / "missing.mp4"))
    assert sources.all_sources(db_session) == []
    bare = sources.Source(fingerprint="f", path="p", name="n", size=1, duration=None, probe={})
    db_session.add(bare)
    db_session.commit()
    assert sources.as_json(bare)["video"] is None  # a stored source with no video stream described


def test_the_same_tape_added_twice_at_once_is_one_source(db_session: Session, tmp_path):
    """The other request stores the tape while this one is probing; this one's insert then hits the unique fingerprint."""
    tape = tmp_path / "tape04.mkv"
    tape.write_bytes(b"\1" * 4096)

    def probe_while_another_adds(path):
        other, new = sources.add(db_session, path, probe=answer(TAPE))
        assert new
        seen.append(other.id)
        return media.Probe.from_json(path, TAPE)

    seen: list[int] = []
    source, new = sources.add(db_session, str(tape), probe=probe_while_another_adds)
    assert (source.id, new) == (seen[0], False)
    assert [s.id for s in sources.all_sources(db_session)] == seen


def test_a_file_that_cannot_be_read_is_refused(db_session: Session, tmp_path, monkeypatch):
    tape = tmp_path / "locked.mkv"
    tape.write_bytes(b"x")

    def denied(path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(sources.files, "quick_fingerprint", denied)
    with pytest.raises(sources.SourceError, match=r"locked\.mkv cannot be read: Permission denied"):
        sources.add(db_session, str(tape), probe=answer(TAPE))
    assert sources.all_sources(db_session) == []


def test_a_sound_and_a_still_are_sources_of_their_own_kind(db_session: Session, tmp_path):
    """What ffprobe finds decides the kind, never the extension: a still has no length, a sound has no picture."""
    memo = tmp_path / "memo.wav"
    memo.write_bytes(b"s" * 100)
    still = tmp_path / "photo.png"
    still.write_bytes(b"p" * 100)
    clip = tmp_path / "tape.mkv"
    clip.write_bytes(b"v" * 100)
    s, _ = sources.add(db_session, str(memo), probe=answer(AUDIO))
    p, _ = sources.add(db_session, str(still), probe=answer(STILL))
    v, _ = sources.add(db_session, str(clip), probe=answer(TAPE))
    assert [(x["kind"], x["duration"], x["video"] is None) for x in map(sources.as_json, (s, p, v))] == [
        ("audio", 61.5, True),
        ("image", None, False),  # the picture's size is known, its length is not
        ("video", 5400.04, False),
    ]
    jpeg = {"format": {"format_name": "image2"}, "streams": [{"codec_type": "video", "codec_name": "mjpeg"}]}
    gif = {"format": {"format_name": "gif"}, "streams": [{"codec_type": "video", "codec_name": "gif"}]}
    cover = {
        "format": {"format_name": "mp3"},
        "streams": [{"codec_type": "audio"}, {"codec_type": "video", "disposition": {"attached_pic": 1}}],
    }
    kinds = [sources.kind_of(media.Probe.from_json("x", raw)) for raw in (jpeg, gif, cover)]
    assert kinds == ["image", "video", "audio"]  # an animated gif moves; a song with cover art is still a song
    assert sources.kind(s) == "audio"
