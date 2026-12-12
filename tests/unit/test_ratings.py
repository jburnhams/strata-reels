"""Unit and API tests for per-source 1-5 moment ratings (`app.ratings`)."""

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import jobs, sources


@pytest.fixture
def engine(db_env: str) -> Engine:
    del db_env
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def test_source_ratings_crud_and_validation(client: TestClient, engine: Engine, tmp_path) -> None:
    with Session(engine) as s:
        f1 = tmp_path / "tape1.mp4"
        f1.write_bytes(b"v1" * 200)
        s1, _ = sources.add(s, str(f1), probe=answer(TAPE))
        f2 = tmp_path / "tape2.mp4"
        f2.write_bytes(b"v2" * 200)
        s2, _ = sources.add(s, str(f2), probe=answer(TAPE))
        s.commit()
        id1, id2 = s1.id, s2.id

    # Initially empty
    r0 = client.get(f"/api/sources/{id1}/ratings")
    assert r0.status_code == 200
    assert r0.json() == []

    # Add two ratings out of chronological order; response returns them sorted by `at`
    r1 = client.post(f"/api/sources/{id1}/ratings", json={"at": 12.3456, "rating": 4})
    assert r1.status_code == 201
    b1 = r1.json()
    assert b1["rating"]["at"] == 12.346
    assert b1["rating"]["rating"] == 4
    first_id = b1["rating"]["id"]

    r2 = client.post(f"/api/sources/{id1}/ratings", json={"at": 3.5, "rating": 2})
    assert r2.status_code == 201
    assert [x["at"] for x in r2.json()["ratings"]] == [3.5, 12.346]

    # Clamps timestamps past source duration
    r_past = client.post(f"/api/sources/{id1}/ratings", json={"at": 999999.0, "rating": 5})
    assert r_past.status_code == 201
    past_id = r_past.json()["rating"]["id"]
    assert r_past.json()["rating"]["at"] <= float(TAPE["format"]["duration"])

    # Update supersedes the override (new id, same `at`, new rating)
    ru = client.patch(f"/api/sources/{id1}/ratings/{first_id}", json={"rating": 5})
    assert ru.status_code == 200
    bu = ru.json()
    assert bu["rating"]["id"] != first_id
    assert bu["rating"]["at"] == 12.346
    assert bu["rating"]["rating"] == 5
    new_id = bu["rating"]["id"]

    # Updating the superseded id or from a different source returns 404
    assert client.patch(f"/api/sources/{id1}/ratings/{first_id}", json={"rating": 1}).status_code == 404
    assert client.patch(f"/api/sources/{id2}/ratings/{new_id}", json={"rating": 1}).status_code == 404

    # Validation rejects rating < 1, > 5, or negative `at`
    assert client.post(f"/api/sources/{id1}/ratings", json={"at": 1.0, "rating": 0}).status_code == 422
    assert client.post(f"/api/sources/{id1}/ratings", json={"at": 1.0, "rating": 6}).status_code == 422
    assert client.post(f"/api/sources/{id1}/ratings", json={"at": -1.0, "rating": 3}).status_code == 422
    assert client.patch(f"/api/sources/{id1}/ratings/{new_id}", json={"rating": 6}).status_code == 422

    # Delete withdraws the rating and returns remaining sorted list
    rd = client.delete(f"/api/sources/{id1}/ratings/{past_id}")
    assert rd.status_code == 200
    assert [x["rating"] for x in rd.json()] == [2, 5]

    # Deleting an already-withdrawn rating returns 404
    assert client.delete(f"/api/sources/{id1}/ratings/{past_id}").status_code == 404

    # Sub-millisecond duration does not round up past source.duration
    sub_ms_probe = {**TAPE, "format": {**TAPE["format"], "duration": "12.3456"}}
    with Session(engine) as s:
        f3 = tmp_path / "tape3.mp4"
        f3.write_bytes(b"v3" * 200)
        s3, _ = sources.add(s, str(f3), probe=answer(sub_ms_probe))
        s.commit()
        id3 = s3.id
    r_sub = client.post(f"/api/sources/{id3}/ratings", json={"at": 20.0, "rating": 3})
    assert r_sub.status_code == 201
    assert r_sub.json()["rating"]["at"] <= 12.3456
