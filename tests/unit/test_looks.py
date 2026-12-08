"""Looks (app/looks.py, the project's look setting, its routes and its place in a render): the built-in looks are made in
code as `.cube` files, one is chosen for a project, and a render applies it. ffmpeg is stood in for at strata_python.render
as in the other unit tests; tests/integration makes the preview pictures with the real one."""

from fractions import Fraction

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import grade

from app import chapters, describe, jobs, looks, projects, reels, renders, scenes, settings, shots, sources, speech
from app.models import Project, Source


def open_text(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs.records()


def test_every_built_in_look_is_a_valid_cube_that_keeps_black_and_white_in_range():
    seen: set[str] = set()
    for entry in looks.catalogue():
        assert entry.id not in seen
        seen.add(entry.id)
        assert entry.id.startswith(looks.BUILTIN)
        assert (entry.source, entry.licence) == ("built in", None)
        path = looks.path_of(entry.id)
        assert grade.read_cube_size(path) == looks.CUBE_SIZE
        assert path.startswith(settings.SETTINGS.home())
        assert looks.path_of(entry.id) == path  # written once
        text = open_text(path)
        for line in text.splitlines():
            if line and line[0].isdigit():
                assert all(0.0 <= float(x) <= 1.0 for x in line.split())
    assert len(seen) >= 6


def test_the_looks_differ_from_each_other_and_from_nothing():
    probe = (0.55, 0.45, 0.35)  # a skin tone
    outs = {e.id: next(b for b in looks._BUILTINS if looks.BUILTIN + b.id == e.id).fn(probe) for e in looks.catalogue()}  # pyright: ignore[reportPrivateUsage]
    assert len(set(outs.values())) == len(outs)
    assert all(o != probe for o in outs.values())
    black_white = outs["builtin:black-white"]
    assert black_white[0] == black_white[1] == black_white[2]


def test_a_look_is_resolved_for_a_render_or_refused():
    assert looks.resolve(None, 1.0) is None
    r = looks.resolve("builtin:warm-slide", 0.6)
    assert r is not None
    assert (r.strength, r.kind) == (0.6, "lut3d")
    with pytest.raises(KeyError, match="no look"):
        looks.resolve("builtin:nope", 1.0)
    with pytest.raises(KeyError, match="no look"):
        looks.check("pack:somewhere/else")
    with pytest.raises(ValueError, match="0 to 1"):
        looks.resolve("builtin:warm-slide", 1.5)


def test_the_routes_list_the_looks_and_choose_one_for_a_project(client: TestClient, engine):
    listed = client.get("/api/looks").json()
    assert [x["id"] for x in listed] == [e.id for e in looks.catalogue()]
    pid = client.post("/api/projects", json={"name": "Holidays"}).json()["id"]
    shown = client.get(f"/api/projects/{pid}").json()
    assert (shown["look"], shown["look_strength"]) == (None, 1.0)
    chosen = client.put(f"/api/projects/{pid}/look", json={"look": "builtin:faded-film", "strength": 0.7}).json()
    assert (chosen["look"], chosen["look_strength"]) == ("builtin:faded-film", 0.7)
    assert client.get(f"/api/projects/{pid}").json()["look"] == "builtin:faded-film"
    assert [p["look"] for p in client.get("/api/projects").json()] == ["builtin:faded-film"]
    assert client.put(f"/api/projects/{pid}/look", json={"look": "builtin:nope"}).status_code == 404
    assert (
        client.put(f"/api/projects/{pid}/look", json={"look": "builtin:faded-film", "strength": 2}).status_code == 400
    )
    assert client.put("/api/projects/99/look", json={}).status_code == 404
    # a misspelt key is refused, not read as "no look" (which would clear the project's look)
    assert client.put(f"/api/projects/{pid}/look", json={"look_id": "builtin:cool-day"}).status_code == 422
    assert client.get(f"/api/projects/{pid}").json()["look"] == "builtin:faded-film"
    cleared = client.put(f"/api/projects/{pid}/look", json={"look": None}).json()
    assert (cleared["look"], cleared["look_strength"]) == (None, 1.0)


def analysed(engine: Engine, tmp_path) -> int:
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape.mkv" * 500)
    with Session(engine, expire_on_commit=False) as s:
        source, _ = sources.add(s, str(f), probe=answer(TAPE))
        projects.add_source(s, projects.library(s), source)
        source.sha256 = (b"tape.mkv".hex() * 64)[:64]
        s.commit()
        shots.detect(s, source)
        shots.keyframes(s, source)
        scenes.find_scenes(s, source)
        speech.transcribe(s, source)
        describe.describe(s, source)
        chapters.find_chapters(s, source)
        return source.id


def test_the_samples_are_the_projects_own_thumbnails_and_are_named_by_number(
    client: TestClient, engine, tmp_path, made
):
    from app import derived

    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape.mkv" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        projects.add_source(s, projects.library(s), src)
        src.sha256 = "ab" * 32
        s.commit()
        derived.make(s, src, "thumbnails")
        pid = projects.library(s).id
        sid = src.id
    samples = client.get(f"/api/projects/{pid}/look/samples").json()
    assert [x["n"] for x in samples] == [0, 1]
    assert {x["source_id"] for x in samples} == {sid}
    assert [x["time"] for x in samples] == sorted(x["time"] for x in samples)
    assert client.get(f"/api/projects/{pid}/look/samples/5").status_code == 404
    empty = client.post("/api/projects", json={"name": "Empty"}).json()["id"]
    assert client.get(f"/api/projects/{empty}/look/samples").json() == []


def test_a_render_applies_the_projects_look_and_a_new_look_is_a_new_render(engine, tmp_path, tape_models, made):
    sid = analysed(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        library = projects.library(s)
        reel, rev = reels.create(s, library, src, Fraction(12))
        plain = renders.key_of(s, rev)
        assert renders.output_for(s, reel).look is None
        projects.set_look(s, library, "builtin:teal-orange", 0.5)
        s.commit()
        with_look = renders.key_of(s, rev)
        assert with_look != plain
        out = renders.output_for(s, reel)
        assert out.look is not None
        assert (out.look.strength, out.look.kind) == (0.5, "lut3d")
        projects.set_look(s, library, "builtin:teal-orange", 0.6)
        assert renders.key_of(s, rev) != with_look  # the strength is part of what was made
        projects.set_look(s, library, "builtin:teal-orange", 0.5)
        assert renders.key_of(s, rev) == with_look  # and the same choice finds the same render
        row = renders.request(s, q, reel, rev)
        assert row.key == with_look
    jobs.work(q)
    with Session(engine) as s:
        row = s.get(renders.Render, row.id)  # type: ignore[attr-defined]
        assert row is not None
        m = row.manifest
        assert m is not None
        look = m["output"]["look"]
        assert (look["id"], look["strength"]) == ("builtin:teal-orange", 0.5)
        assert len(look["sha256"]) == 64
        assert "path" not in look
        assert looks.path_of("builtin:teal-orange") not in str(m)  # no path on this machine


def test_a_look_changed_while_a_render_waited_is_refused_not_rendered_wrong(engine, tmp_path, tape_models, made):
    sid = analysed(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        reel, rev = reels.create(s, projects.library(s), src, Fraction(12))
        row = renders.request(s, q, reel, rev)
        projects.set_look(s, projects.library(s), "builtin:cool-day", 1.0)  # chosen after the render was asked for
        s.commit()
        job_id = row.job_id
        assert job_id is not None
    jobs.work(q)
    job = q.get(job_id)
    assert job is not None
    assert job.state in ("queued", "failed")  # failed once, waiting for its retry
    assert "look or colour fix changed" in (job.error or "")
    assert not any(c[1] == "render" for c in made)


def test_the_project_has_a_look_column_with_a_default(engine):
    with Session(engine) as s:
        p = Project(name="x")
        s.add(p)
        s.commit()
        assert (p.look, p.look_strength) == (None, 1.0)
