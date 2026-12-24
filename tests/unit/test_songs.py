"""Songs in a tape's music stem (`app/songs.py`): the service's hits as songs, the result kept against the stem it was
made from, the job and the HTTP routes. The recognition service itself is a true external (strata-models' own tests
cover it); the stem files and the database are real."""

from __future__ import annotations

import array
import math
from typing import Any

import pytest
from probes import TAPE, answer
from sqlalchemy.orm import Session
from strata_python.clients import models as sm

from app import jobs, projects, songs, sources, stems
from app.models import Source


def _pcm(path: str, freq: float) -> str:
    n = 4800
    buf = array.array("f", (0.25 * math.sin(2.0 * math.pi * freq * i / 48000) for i in range(n)))
    with open(path, "wb") as f:
        f.write(buf.tobytes())
    return path


def _tape(engine, tmp_path, name: str = "tape.mkv", sha: str = "ab") -> int:
    f = tmp_path / name
    f.write_bytes(b"tape" * 500 + name.encode())
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        src.sha256 = sha * 32
        s.commit()
        return src.id


def _split(monkeypatch, tmp_path, tag: str = "a") -> None:
    """Make `separate-audio` answer with four real files; `tag` makes another split (other bytes, another key)."""
    files = {k: _pcm(str(tmp_path / f"{tag}-{k}.flac"), 200.0 + 50 * i) for i, k in enumerate(stems.ALL_STEMS)}
    monkeypatch.setattr(sm, "role_settings", lambda role: None)
    monkeypatch.setattr(
        sm,
        "run_with_provenance",
        lambda *a, **kw: (
            {"stems": files, "levels_db": {}, "duration": 100.0, "sample_rate": 48000},
            sm.Provenance(model=f"split-{tag}", options={}, settings_hash=f"h-{tag}", job_id=1),
        ),
    )


def _hits(role: str, params: dict[str, Any], app: str, **kw: Any):
    assert role == "music-recognise"
    assert params["path"] == params["music"]
    assert params["path"].endswith("music.flac")
    assert params["max_queries"] == songs.PARAMETERS["max_queries"]
    return (
        {
            "backend": "shazamio",
            "queried": 4,
            "music_s": 40.0,
            "named_music_s": 30.0,
            "hits": [
                {"start": 18.0, "end": 30.0, "title": "Happy New Year", "artist": "ABBA", "backend": "shazamio"},
                {"start": 30.0, "end": 42.0, "title": "Happy New Year", "artist": "Abba", "url": "https://x/y"},
                {"start": 4.0, "end": 16.0, "title": "Carol", "artist": "Choir", "url": ""},
                {"start": 90.0, "end": 100.0, "title": "Happy New Year", "artist": "ABBA"},
                {"start": 50.0, "end": 60.0, "title": "", "artist": "nobody"},
            ],
        },
        sm.Provenance(model="shazamio", options={}, settings_hash="hs", job_id=7),
    )


def test_merge_joins_a_song_that_touches_and_keeps_a_later_playing_apart():
    hits = [
        {"start": 30, "end": 42, "title": "Happy New Year", "artist": "Abba", "url": "u"},
        {"start": 18, "end": 30, "title": "Happy New Year", "artist": "ABBA", "backend": "audd"},
        {"start": 90, "end": 100, "title": "Happy New Year", "artist": "ABBA"},
        {"start": 4, "end": 16, "title": "Carol", "artist": "Choir"},
        {"start": 50, "end": 60, "title": " ", "artist": "x"},
    ]
    got = songs.merge(hits)
    assert [(s.start, s.end, s.title) for s in got] == [
        (4.0, 16.0, "Carol"),
        (18.0, 42.0, "Happy New Year"),
        (90.0, 100.0, "Happy New Year"),
    ]
    assert got[1].backend == "audd"
    assert got[2].url is None
    assert songs.merge([]) == []


def test_identify_keeps_songs_against_the_stem_and_goes_stale_with_a_new_split(db_env, tmp_path, monkeypatch):
    engine = jobs._records()  # pyright: ignore[reportPrivateUsage]
    sid = _tape(engine, tmp_path)
    _split(monkeypatch, tmp_path)
    with Session(engine, expire_on_commit=False) as s:
        src = s.get(Source, sid)
        assert src is not None
        # nothing to ask about before the soundtrack is split
        assert songs.status(s, src).has_music is False
        with pytest.raises(ValueError, match="separate audio"):
            songs.identify(s, src)
        stems.decompose(s, src)
        assert songs.status(s, src).has_music is True
        assert songs.status(s, src).ready is False

        monkeypatch.setattr(sm, "run_with_provenance", _hits)
        r, new = songs.identify(s, src)
        assert new
        assert r.kind == "songs"
        assert r.model == "shazamio"
        out = songs.status(s, src)
        assert out.ready
        assert out.queried == 4
        assert out.music_s == 40.0
        assert [(x.title, x.start, x.end) for x in out.songs] == [
            ("Carol", 4.0, 16.0),
            ("Happy New Year", 18.0, 42.0),
            ("Happy New Year", 90.0, 100.0),
        ]
        assert out.songs[0].url is None
        assert out.songs[1].url == "https://x/y"

        # the same ask finds the stored answer (no second service call)
        monkeypatch.setattr(sm, "role_settings", lambda role: _Now())
        monkeypatch.setattr(sm, "run_with_provenance", lambda *a, **k: pytest.fail("asked the service twice"))
        again, new = songs.identify(s, src)
        assert not new
        assert again.id == r.id

        # a new split of the soundtrack: the songs were found in the old music
        monkeypatch.setattr(sm, "role_settings", lambda role: None)
        _split(monkeypatch, tmp_path, "b")
        stems.decompose(s, src, model="other")
        assert songs.current(s, src) is None
        assert songs.status(s, src).ready is False


class _Now:
    model = "shazamio"
    settings_hash = "hs"


def test_songs_job_and_routes(client, tmp_path, monkeypatch):
    tape = tmp_path / "tape.mkv"
    tape.write_bytes(b"\0" * 100)
    with Session(jobs.records()) as s:
        src, _ = sources.add(s, str(tape), probe=answer(TAPE))
        src.sha256 = "cd" * 32
        s.commit()
        sid = src.id

    body = client.get(f"/api/sources/{sid}/songs").json()
    assert body["has_music"] is False
    assert body["ready"] is False
    assert body["songs"] == []
    assert client.post(f"/api/sources/{sid}/songs/identify").status_code == 400
    assert client.get("/api/sources/9999/songs").status_code == 404

    _split(monkeypatch, tmp_path)
    with Session(jobs.records(), expire_on_commit=False) as s:
        src = s.get(Source, sid)
        assert src is not None
        stems.decompose(s, src)
    monkeypatch.setattr(sm, "run_with_provenance", _hits)

    queued = client.post(f"/api/sources/{sid}/songs/identify")
    assert queued.status_code == 202
    assert queued.json()["identifying"] is True
    ran = jobs.work(jobs.queue(jobs.records()))
    assert [j.state for j in ran] == ["done"]

    body = client.get(f"/api/sources/{sid}/songs").json()
    assert body["identifying"] is False
    assert body["ready"] is True
    assert [s["title"] for s in body["songs"]] == ["Carol", "Happy New Year", "Happy New Year"]


def test_identify_needs_the_hash_first(db_env, tmp_path):
    engine = jobs._records()  # pyright: ignore[reportPrivateUsage]
    sid = _tape(engine, tmp_path)
    with Session(engine, expire_on_commit=False) as s:
        src = s.get(Source, sid)
        assert src is not None
        src.sha256 = None
        with pytest.raises(ValueError, match="content hash"):
            songs.identify(s, src)


def test_songs_command(capsys: pytest.CaptureFixture[str], db_env, tmp_path, monkeypatch):
    from app import cli

    engine = jobs._records()  # pyright: ignore[reportPrivateUsage]
    sid = _tape(engine, tmp_path)
    assert cli.main(["songs", "9999"]) == 1
    assert "no source 9999" in capsys.readouterr().err
    assert cli.main(["songs", str(sid)]) == 1
    assert "no music stem" in capsys.readouterr().out

    _split(monkeypatch, tmp_path)
    with Session(engine, expire_on_commit=False) as s:
        src = s.get(Source, sid)
        assert src is not None
        stems.decompose(s, src)
    assert cli.main(["songs", str(sid)]) == 1
    assert "--identify" in capsys.readouterr().out

    monkeypatch.setattr(sm, "run_with_provenance", _hits)
    assert cli.main(["songs", str(sid), "--identify"]) == 0
    out = capsys.readouterr().out
    assert "ABBA - Happy New Year" in out
    assert "3 songs; 4 clips asked about" in out
    assert cli.main(["songs", str(sid), "--json"]) == 0
    assert '"title": "Carol"' in capsys.readouterr().out


def test_a_split_during_the_ask_does_not_keep_songs_about_the_old_music(db_env, tmp_path, monkeypatch):
    engine = jobs._records()  # pyright: ignore[reportPrivateUsage]
    sid = _tape(engine, tmp_path)
    _split(monkeypatch, tmp_path)
    with Session(engine, expire_on_commit=False) as s:
        src = s.get(Source, sid)
        assert src is not None
        stems.decompose(s, src)

        def split_meanwhile(*a: Any, **kw: Any):
            _split(monkeypatch, tmp_path, "b")
            stems.decompose(s, src, model="other")
            return _hits(*a, **kw)

        monkeypatch.setattr(sm, "run_with_provenance", split_meanwhile)
        with pytest.raises(ValueError, match="split again"):
            songs.identify(s, src)
        assert songs.status(s, src).ready is False


def test_songs_command_says_why_it_cannot_identify(capsys: pytest.CaptureFixture[str], db_env, tmp_path):
    from app import cli

    sid = _tape(jobs._records(), tmp_path)  # pyright: ignore[reportPrivateUsage]
    assert cli.main(["songs", str(sid), "--identify"]) == 1
    assert "separate audio" in capsys.readouterr().err


def test_a_project_merges_its_tapes_songs_and_names_the_tapes_not_asked(db_env, client, tmp_path, monkeypatch):
    engine = jobs._records()  # pyright: ignore[reportPrivateUsage]
    ids = [_tape(engine, tmp_path, f"{n}.mkv", sha) for n, sha in (("a", "ab"), ("b", "cd"), ("c", "ef"), ("d", "01"))]
    with Session(engine, expire_on_commit=False) as s:
        project = projects.create(s, "Both")
        tapes = [s.get(Source, i) for i in ids]
        for t in tapes:
            assert t is not None
            projects.add_source(s, project, t)
        s.commit()
        a, b, c, d = (t for t in tapes if t is not None)
        _split(monkeypatch, tmp_path, "x")
        stems.decompose(s, a)
        stems.decompose(s, b)
        stems.decompose(s, d)  # c is never split
        monkeypatch.setattr(sm, "run_with_provenance", _hits)
        songs.identify(s, a)
        songs.identify(s, b)  # d has music but was never asked
        got = songs.project_songs(s, [a, b, c, d])
        assert (got.not_asked, got.no_music) == (["d.mkv"], ["c.mkv"])
        assert [(x.title, x.seconds) for x in got.songs] == [("Happy New Year", 68.0), ("Carol", 24.0)]
        year = got.songs[0]
        assert year.url == "https://x/y"
        assert [(p.source_name, p.start, p.end) for p in year.plays] == [
            ("a.mkv", 18.0, 42.0),
            ("a.mkv", 90.0, 100.0),
            ("b.mkv", 18.0, 42.0),
            ("b.mkv", 90.0, 100.0),
        ]
        pid = project.id
    body = client.get(f"/api/projects/{pid}/songs").json()
    assert [x["title"] for x in body["songs"]] == ["Happy New Year", "Carol"]
    assert client.get("/api/projects/999/songs").status_code == 404
    assert songs.project_songs(s, []) == songs.ProjectSongsOut(songs=[], not_asked=[], no_music=[])
