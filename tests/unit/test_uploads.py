"""Files sent from the browser (app/uploads.py): the name, the project's folder, a name already taken and content already known,
over a real database and real files, with ffprobe's answer given (tests/integration/test_uploads_http.py sends real media to the
real server)."""

import os

import pytest
from fastapi.testclient import TestClient
from probes import AUDIO, TAPE, answer
from sqlalchemy.orm import Session

from app import projects, settings, sources, uploads


def committed(db: Session):
    """A project as the API leaves it: stored, since an upload gives up its transaction before the transfer."""
    project = projects.create(db, "Tapes")
    db.commit()
    return project


def sent(db: Session, project_id: int, name: str, content: bytes, raw=AUDIO):
    """What the route does with a body: begin, write the partial file, finish."""
    clean, part = uploads.begin(db, project_id, name, len(content))
    with open(part, "wb") as f:
        f.write(content)
    return uploads.finish(db, project_id, clean, part, probe=answer(raw))


def test_a_name_is_kept_to_its_last_part_and_must_be_footage():
    assert uploads.check_name("C:\\Users\\ada\\tapes\\1994.MKV") == "1994.MKV"
    assert uploads.check_name("../../etc/memo.wav") == "memo.wav"
    assert uploads.check_name(" holiday\x00.jpg ") == "holiday.jpg"
    assert len(uploads.check_name("x" * 500 + ".mp4").encode()) == 200
    assert (
        len(uploads.check_name("日本語" * 100 + ".mp4").encode()) <= 200
    )  # bytes, not characters, and still whole characters
    with pytest.raises(ValueError, match=r"budget\.xlsx is not a video, sound or picture file"):
        uploads.check_name("budget.xlsx")
    with pytest.raises(ValueError, match="needs a name"):
        uploads.check_name("some/dir/")


def test_an_upload_lands_in_the_project_folder_as_a_source_of_the_project(db_session: Session):
    project = committed(db_session)
    source, new = sent(db_session, project.id, "memo.wav", b"a" * 500)
    assert new
    assert source.path == os.path.join(settings.SETTINGS.home(), "projects", str(project.id), "uploads", "memo.wav")
    assert os.path.getsize(source.path) == 500
    assert [s.id for s in projects.members(db_session, project)] == [source.id]
    assert os.listdir(os.path.dirname(source.path)) == [
        "memo.wav"
    ]  # the partial file took its name: nothing else is left


def test_another_file_with_a_taken_name_is_kept_beside_it_and_the_same_one_is_not_kept_twice(db_session: Session):
    project = committed(db_session)
    first, _ = sent(db_session, project.id, "tape.mkv", b"1" * 500, TAPE)
    second, new = sent(db_session, project.id, "tape.mkv", b"2" * 500, TAPE)
    assert new
    assert os.path.basename(second.path) == "tape (2).mkv"
    again, new = sent(db_session, project.id, "copy of tape.mkv", b"1" * 500, TAPE)
    assert (again.id, new) == (first.id, False)  # the content is the first's
    assert sorted(os.listdir(os.path.dirname(first.path))) == ["tape (2).mkv", "tape.mkv"]
    assert len(projects.members(db_session, project)) == 2


def test_an_upload_of_a_known_source_whose_file_is_gone_takes_its_place(db_session: Session):
    project = committed(db_session)
    first, _ = sent(db_session, project.id, "tape.mkv", b"1" * 500, TAPE)
    os.remove(first.path)
    again, new = sent(db_session, project.id, "tape.mkv", b"1" * 500, TAPE)
    assert (again.id, new) == (first.id, False)
    assert os.path.isfile(again.path)


def test_a_file_that_is_not_footage_is_deleted_again(db_session: Session):
    project = committed(db_session)
    with pytest.raises(sources.SourceError, match="not footage ffprobe can read"):
        sent(db_session, project.id, "broken.mp4", b"x" * 500, None)
    assert os.listdir(os.path.join(settings.SETTINGS.home(), "projects", str(project.id), "uploads")) == []


def test_refusals_before_the_first_byte(db_session: Session, monkeypatch: pytest.MonkeyPatch):
    project = committed(db_session)
    with pytest.raises(KeyError):
        uploads.begin(db_session, 999, "a.mp4", 10)
    with pytest.raises(ValueError, match="is empty"):
        uploads.begin(db_session, project.id, "a.mp4", 0)
    monkeypatch.setattr(uploads, "SPARE", 10**18)  # the disk is never that big
    with pytest.raises(ValueError, match=r"a\.mp4 is .* GB and the disk has"):
        uploads.begin(db_session, project.id, "a.mp4", 10)


def test_the_route_answers_early_for_what_it_cannot_take(client: TestClient):
    assert client.put("/api/projects/999/uploads?name=a.mp4", content=b"x").status_code == 404
    library = client.post("/api/projects", json={"name": "Tapes"}).json()["id"]
    r = client.put(f"/api/projects/{library}/uploads?name=notes.txt", content=b"x")
    assert r.status_code == 400
    assert "notes.txt is not a video, sound or picture file" in r.json()["detail"]
    assert client.put(f"/api/projects/{library}/uploads?name=a.mp4", content=b"").status_code == 400


def test_the_route_streams_the_body_to_the_project_and_queues_the_tape(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """The whole route with ffprobe's answer given: a body in several chunks becomes a source, saved byte for byte; the same
    content sent again is that source (200); a body that is not footage leaves nothing."""
    monkeypatch.setattr(uploads.media, "probe", lambda path: answer(AUDIO)(path))
    project = client.post("/api/projects", json={"name": "Tapes"}).json()["id"]
    body = bytes(range(256)) * 4096  # 1 MiB: more than one chunk

    first = client.put(f"/api/projects/{project}/uploads?name=memo.wav", content=iter([body[:300_000], body[300_000:]]))
    assert first.status_code == 201
    assert (first.json()["kind"], first.json()["size"]) == ("audio", len(body))
    with open(first.json()["path"], "rb") as f:
        assert f.read() == body
    again = client.put(f"/api/projects/{project}/uploads?name=other.wav", content=body)
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert [m["name"] for m in client.get(f"/api/projects/{project}").json()["members"]] == ["memo.wav"]

    def unreadable(path):
        raise uploads.media.MediaError("Invalid data found when processing input")

    monkeypatch.setattr(uploads.media, "probe", unreadable)
    bad = client.put(f"/api/projects/{project}/uploads?name=junk.wav", content=b"junk" * 100)
    assert bad.status_code == 400
    assert "junk.wav is not footage ffprobe can read" in bad.json()["detail"]
    assert sorted(os.listdir(os.path.dirname(first.json()["path"]))) == ["memo.wav"]


def test_a_file_that_shares_a_known_ones_fingerprint_but_not_its_content_is_refused(db_session: Session):
    """The fingerprint is the size and both ends: only an upload that matches byte for byte is dropped as a duplicate."""
    project = committed(db_session)
    first, _ = sent(db_session, project.id, "a.wav", b"s" * 100 + b"\0" * 3_000_000 + b"e" * 100)
    # a 3 MB file with one byte changed in the middle: the first and last MiB, and the size, are the same
    with open(first.path, "rb") as f:
        other = bytearray(f.read())
    other[len(other) // 2] = 1
    with pytest.raises(sources.SourceError, match="contents differ"):
        sent(db_session, project.id, "b.wav", bytes(other))
    assert sorted(os.listdir(os.path.dirname(first.path))) == ["a.wav"]
