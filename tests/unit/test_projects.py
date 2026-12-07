"""Projects (app/projects.py, its routes and commands): collections of sources, over the test's migrated database. A
source can be in several, each project keeps its own order, and nothing the pipeline found belongs to a project."""

import json

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import cli, jobs, projects, sources


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def tape(s: Session, tmp_path, name: str):
    f = tmp_path / name
    f.write_bytes(name.encode() * 500)
    return sources.add(s, str(f), probe=answer(TAPE))[0]


def test_sources_are_ordered_in_a_project_and_one_can_be_in_several(engine, tmp_path):
    with Session(engine) as s:
        a, b, c = (tape(s, tmp_path, n) for n in ("a.mkv", "b.mkv", "c.mkv"))
        one, two = projects.create(s, "Holidays"), projects.create(s, " Weddings ")
        assert two.name == "Weddings"
        assert [projects.add_source(s, one, x) for x in (a, b, c, b)] == [True, True, True, False]
        projects.add_source(s, two, c)
        assert [x.name for x in projects.members(s, one)] == ["a.mkv", "b.mkv", "c.mkv"]
        assert [p.name for p in projects.projects_of(s, c)] == ["Holidays", "Weddings"]
        projects.remove_source(s, one, a)
        assert [x.name for x in projects.members(s, one)] == ["b.mkv", "c.mkv"]
        assert projects.add_source(s, one, a)  # back, last in the order
        assert [x.name for x in projects.members(s, one)] == ["b.mkv", "c.mkv", "a.mkv"]
        assert projects.out(s, two).sources == 1
        with pytest.raises(KeyError, match="not in the project"):
            projects.remove_source(s, two, a)


def test_names_are_one_line_and_unique(engine):
    with Session(engine) as s:
        p = projects.create(s, "Race")
        for bad in ("", "  ", "x" * 201):
            with pytest.raises(ValueError, match="1 to 200"):
                projects.create(s, bad)
        with pytest.raises(ValueError, match="already a project"):
            projects.create(s, "Race")
        other = projects.create(s, "Family")
        with pytest.raises(ValueError, match="already a project"):
            projects.rename(s, other, "Race")
        assert projects.rename(s, p, "Race 2026").name == "Race 2026"
        assert projects.library(s).name == projects.library(s).name == "Library"
        with pytest.raises(KeyError, match="no project 99"):
            projects.get(s, 99)


def test_the_routes_make_list_fill_and_empty_a_project(client: TestClient, engine, tmp_path):
    with Session(engine) as s:
        a = tape(s, tmp_path, "a.mkv").id
        s.commit()
    made = client.post("/api/projects", json={"name": "Holidays"})
    assert made.status_code == 201
    pid = made.json()["id"]
    assert client.post("/api/projects", json={"name": "Holidays"}).status_code == 400
    assert client.post(f"/api/projects/{pid}/sources", json={"source_id": a}).status_code == 201
    again = client.post(f"/api/projects/{pid}/sources", json={"source_id": a})
    assert again.status_code == 200
    assert [m["name"] for m in again.json()["members"]] == ["a.mkv"]
    assert client.post(f"/api/projects/{pid}/sources", json={"source_id": 99}).status_code == 404
    assert client.put(f"/api/projects/{pid}", json={"name": "Summers"}).json()["name"] == "Summers"
    assert [(p["name"], p["sources"], p["reels"]) for p in client.get("/api/projects").json()] == [("Summers", 1, 0)]
    gone = client.delete(f"/api/projects/{pid}/sources/{a}")
    assert gone.status_code == 200
    assert gone.json()["members"] == []
    assert client.delete(f"/api/projects/{pid}/sources/{a}").status_code == 404
    assert client.get("/api/projects/99").status_code == 404


def test_the_cli_makes_projects_and_adds_footage_to_one(engine, tmp_path, capsys):
    with Session(engine) as s:
        a = tape(s, tmp_path, "a.mkv").id
        s.commit()
    assert cli.main(["projects"]) == 0
    assert "no projects yet" in capsys.readouterr().out
    assert cli.main(["projects", "Holidays", "--add", str(a)]) == 0
    assert cli.main(["projects", "Holidays"]) == 1  # taken
    assert cli.main(["projects", "Odd", "--add", "99"]) == 1  # and nothing half-made
    capsys.readouterr()
    assert cli.main(["projects", "--json"]) == 0
    assert [(p["name"], p["sources"]) for p in json.loads(capsys.readouterr().out)] == [("Holidays", 1)]
    assert cli.main(["add", "/nowhere.mkv", "--project", "7"]) == 1


def test_the_migration_puts_what_existed_into_a_library_and_gives_each_reel_its_project(tmp_path):
    from sqlalchemy import create_engine, text
    from strata_python.db import migrations

    from app import db
    from app.models import Base

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    old = "3a740f8560a6"
    migrations.upgrade(engine, db.PROJECT.migrations_dir, Base.metadata, old)
    with engine.begin() as c:
        for i in (1, 2):
            c.execute(
                text(
                    "INSERT INTO sources (id, fingerprint, path, name, size, duration, probe, added) "
                    "VALUES (:i, :f, :p, :n, 1, 1.0, '{}', '2026-01-01')"
                ),
                {"i": i, "f": f"f{i}", "p": f"/t{i}", "n": f"t{i}"},
            )
        c.execute(
            text("INSERT INTO reels (id, source_id, name, target, created) VALUES (1, 2, 'r', '60', '2026-01-01')")
        )
    migrations.upgrade(engine, db.PROJECT.migrations_dir, Base.metadata)
    with Session(engine) as s:
        library = projects.library(s)
        assert [x.id for x in projects.members(s, library)] == [1, 2]
        assert s.execute(text("SELECT project_id FROM reels")).scalar_one() == library.id
    # an empty database gets no Library until something needs one
    empty = create_engine(f"sqlite:///{tmp_path / 'new.db'}")
    migrations.upgrade(empty, db.PROJECT.migrations_dir, Base.metadata)
    with Session(empty) as s:
        assert projects.all_projects(s) == []


def test_a_reel_from_the_cli_needs_the_project_when_the_source_is_in_several(engine, tmp_path, capsys):
    with Session(engine) as s:
        a = tape(s, tmp_path, "a.mkv")
        for name in ("One", "Two"):
            projects.add_source(s, projects.create(s, name), a)
        sid = a.id
        s.commit()
    assert cli.main(["reel", str(sid)]) == 1
    assert "in 2 projects" in capsys.readouterr().err
