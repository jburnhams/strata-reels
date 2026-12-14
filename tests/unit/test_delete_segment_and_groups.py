"""Deleting chapters, scenes, and shots from a source video, and logical grouping of split sources."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient
from probes import AUDIO, TAPE, answer
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from strata_python import files

from app import derived, jobs, looks, projects, results, settings, sources
from app.models import ProjectSource, Source, SourceGroup


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs._records()  # pyright: ignore[reportPrivateUsage]


def _patch_clip_file(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, float, float | None]]:
    calls: list[tuple[int, float, float | None]] = []

    def fake_make_clip(source: Source, key: str) -> derived.Made:
        start, end = sources.clip_bounds(source)
        calls.append((source.id, start, end))
        rel = os.path.join(derived.folder(key), "clip.mp4")
        out = os.path.join(settings.SETTINGS.home(), rel)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        body = f"clip:{source.id}:{start}:{end}".encode()
        with open(out, "wb") as f:
            f.write(body)
        dur = (end - start) if end is not None else float(source.duration or 10.0)
        probe = {**TAPE, "format": {**TAPE["format"], "duration": f"{dur:.6f}"}}
        return derived.Made(
            rel,
            {
                "sha256": files.sha256_hex(out),
                "bytes": len(body),
                "duration": dur,
                "probe": probe,
                "clip_start": start,
                "clip_end": end,
            },
        )

    monkeypatch.setattr(derived, "make_clip_file", fake_make_clip)
    return calls


def _seed_segments(s: Session, source: Source, *, total: float = 100.0) -> None:
    """Seed three shots, three scenes, and three chapters spanning `[0, total]`."""
    source.duration = total
    source.sha256 = source.sha256 or ("aa" * 32)
    spans = [("0", "25", 0, 625), ("25", "70", 625, 1750), ("70", str(int(total)), 1750, int(total * 25))]
    shots_payload = {"shots": [{"start": a, "end": b, "start_frame": fa, "end_frame": fb} for a, b, fa, fb in spans]}
    scenes_payload = {
        "scenes": [
            {"start": a, "end": b, "start_frame": fa, "end_frame": fb, "shots": [i]}
            for i, (a, b, fa, fb) in enumerate(spans)
        ]
    }
    chapters_payload = {
        "chapters": [
            {"start": a, "end": b, "start_frame": fa, "end_frame": fb, "scenes": [i]}
            for i, (a, b, fa, fb) in enumerate(spans)
        ]
    }
    results.record(
        s,
        source=source,
        kind="shots",
        provenance=results.Provenance("test"),
        inputs=[source.sha256],
        parameters={"seed": "shots"},
        payload=shots_payload,
    )
    sc, _ = results.record(
        s,
        source=source,
        kind="scenes",
        provenance=results.Provenance("test"),
        inputs=[source.sha256],
        parameters={"seed": "scenes"},
        payload=scenes_payload,
    )
    results.record(
        s,
        source=source,
        kind="chapters",
        provenance=results.Provenance("test"),
        inputs=[sc.cache_key],
        parameters={"scenes": sc.cache_key},
        payload=chapters_payload,
    )


def test_delete_start_and_end_segments_trim_bounds(client: TestClient, engine: Engine, tmp_path):
    with Session(engine) as s:
        f = tmp_path / "holiday.mkv"
        f.write_bytes(b"vid" * 1000)
        v, _ = sources.add(s, str(f), probe=answer({**TAPE, "format": {**TAPE["format"], "duration": "100.0"}}))
        _seed_segments(s, v, total=100.0)
        s.commit()
        vid = v.id

    # Delete first chapter [0, 25] -> trims clip_start to 25.0.
    r1 = client.delete(f"/api/sources/{vid}/chapters/0")
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["action"] == "trim_start"
    assert d1["second"] is None
    assert d1["group"] is None
    assert d1["source"]["clip_start"] == 25.0
    assert d1["source"]["clip_start_frame"] == 625
    assert d1["source"]["clip_end"] is None
    assert d1["source"]["clip_end_frame"] is None
    assert d1["source"]["duration"] == 75.0

    # Re-seed relative to the trimmed 75s video and delete the last shot [50, 75] -> trims clip_end to 75.0 (25 + 50).
    with Session(engine) as s:
        v = s.get(Source, vid)
        assert v is not None
        results.record(
            s,
            source=v,
            kind="shots",
            provenance=results.Provenance("test"),
            inputs=[v.sha256 or "aa" * 32],
            parameters={"seed": "after-trim"},
            payload={"shots": [{"start": "0", "end": "50"}, {"start": "50", "end": "75"}]},
        )
        s.commit()

    r2 = client.delete(f"/api/sources/{vid}/shots/1")
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["action"] == "trim_end"
    assert d2["second"] is None
    assert d2["source"]["clip_start"] == 25.0
    assert d2["source"]["clip_start_frame"] == 625
    assert d2["source"]["clip_end"] == 75.0
    assert d2["source"]["clip_end_frame"] == 1875
    assert d2["source"]["duration"] == 50.0


def test_delete_middle_segment_splits_and_groups(
    client: TestClient, engine: Engine, tmp_path, tape_models, monkeypatch: pytest.MonkeyPatch
):
    _patch_clip_file(monkeypatch)
    with Session(engine) as s:
        f = tmp_path / "christmas-1996.mkv"
        f.write_bytes(b"vhs" * 2000)
        v1, _ = sources.add(s, str(f), probe=answer({**TAPE, "format": {**TAPE["format"], "duration": "100.0"}}))
        f2 = tmp_path / "other.mkv"
        f2.write_bytes(b"oth" * 2000)
        v2, _ = sources.add(s, str(f2), probe=answer(TAPE))
        p = projects.create(s, "Family")
        projects.add_source(s, p, v1)
        projects.add_source(s, p, v2)
        look_id = looks.catalogue()[0].id
        projects.set_source_look(s, p, v1, look_id, 0.5)
        _seed_segments(s, v1, total=100.0)
        s.commit()
        pid, vid, v2_id = p.id, v1.id, v2.id

    # Delete middle scene [25, 70] -> splits into [0, 25] and [70, 100] in an auto-created SourceGroup.
    resp = client.delete(f"/api/sources/{vid}/scenes/1")
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["action"] == "split"
    assert out["source"]["clip_start"] is None
    assert out["source"]["clip_end"] == 25.0
    assert out["source"]["clip_end_frame"] == 625
    assert out["source"]["duration"] == 25.0
    assert out["second"]["clip_start"] == 70.0
    assert out["second"]["clip_start_frame"] == 1750
    assert out["second"]["clip_end"] is None
    assert out["second"]["clip_end_frame"] is None
    assert out["second"]["duration"] == 30.0
    assert out["second"]["name"] == "christmas-1996 (Part 2).mkv"

    gid = out["group"]["id"]
    assert out["group"]["name"] == "christmas-1996.mkv"
    assert out["group"]["source_ids"] == [vid, out["second"]["id"]]
    assert out["source"]["group_id"] == gid
    assert out["second"]["group_id"] == gid

    # Project order & looks are preserved, and ProjectDetail exposes source_groups.
    proj = client.get(f"/api/projects/{pid}").json()
    assert [m["id"] for m in proj["members"]] == [vid, out["second"]["id"], v2_id]
    assert proj["source_groups"] == [
        {"id": gid, "name": "christmas-1996.mkv", "source_ids": [vid, out["second"]["id"]]}
    ]
    with Session(engine) as s:
        rows = list(
            s.scalars(select(ProjectSource).where(ProjectSource.project_id == pid).order_by(ProjectSource.position))
        )
        assert [(r.source_id, r.look, r.look_strength) for r in rows] == [
            (vid, look_id, 0.5),
            (out["second"]["id"], look_id, 0.5),
            (v2_id, None, 1.0),
        ]

    # Splitting the second part further inherits the same group_id.
    split_resp = client.post(f"/api/sources/{out['second']['id']}/split", json={"at": 10.0})
    assert split_resp.status_code == 201, split_resp.text
    third_id = split_resp.json()["second"]["id"]
    assert split_resp.json()["second"]["group_id"] == gid

    group_detail = client.get(f"/api/source-groups/{gid}").json()
    assert [m["id"] for m in group_detail["members"]] == [vid, out["second"]["id"], third_id]

    # Deleting a middle segment from an already-clipped source (clip_start=80) offsets by base_start and reuses group.
    with Session(engine) as s:
        third = s.get(Source, third_id)
        assert third is not None
        action2, trimmed_third, fourth, reused = sources.delete_span(s, third, 5.0, 10.0, label="shot 2")
        assert action2 == "split"
        assert fourth is not None
        assert reused is not None
        assert reused.id == gid
        assert fourth.group_id == gid
        assert trimmed_third.clip_start == 80.0
        assert trimmed_third.clip_end == 85.0
        assert trimmed_third.duration == 5.0
        assert fourth.clip_start == 90.0
        assert fourth.clip_end is None
        assert fourth.duration == 10.0


def test_delete_segment_validation_and_errors(client: TestClient, engine: Engine, tmp_path):
    with Session(engine) as s:
        f = tmp_path / "single.mkv"
        f.write_bytes(b"v" * 1000)
        v, _ = sources.add(s, str(f), probe=answer({**TAPE, "format": {**TAPE["format"], "duration": "30.0"}}))
        v.sha256 = "bb" * 32
        sc, _ = results.record(
            s,
            source=v,
            kind="scenes",
            provenance=results.Provenance("test"),
            inputs=[v.sha256],
            parameters={"seed": "one"},
            payload={"scenes": [{"start": "0", "end": "30", "shots": [0]}]},
        )
        results.record(
            s,
            source=v,
            kind="chapters",
            provenance=results.Provenance("test"),
            inputs=[sc.cache_key],
            parameters={"scenes": sc.cache_key},
            payload={"chapters": [{"start": "0", "end": "30", "scenes": [0]}]},
        )
        af = tmp_path / "sound.wav"
        af.write_bytes(b"a" * 1000)
        a, _ = sources.add(s, str(af), probe=answer(AUDIO))
        s.commit()
        vid, aid = v.id, a.id

    # Sole chapter covering whole video is refused.
    assert client.delete(f"/api/sources/{vid}/chapters/0").status_code == 400
    # Out-of-range index or missing analysis -> 404.
    assert client.delete(f"/api/sources/{vid}/chapters/5").status_code == 404
    assert client.delete(f"/api/sources/{vid}/shots/0").status_code == 404
    assert client.delete("/api/sources/99999/shots/0").status_code == 404
    # Audio source has no chapters -> 404, and direct delete_span rejects non-video.
    assert client.delete(f"/api/sources/{aid}/chapters/0").status_code == 404
    with Session(engine) as s:
        audio = s.get(Source, aid)
        assert audio is not None
        with pytest.raises(ValueError, match="not a video"):
            sources.delete_span(s, audio, 0.0, 5.0)
        # Out-of-range span raises ValueError.
        video = s.get(Source, vid)
        assert video is not None
        with pytest.raises(ValueError, match="out of range"):
            sources.delete_span(s, video, -1.0, 5.0)
        with pytest.raises(ValueError, match="out of range"):
            sources.delete_span(s, video, 10.0, 10.0)


def test_source_group_crud_and_dissolution(client: TestClient, engine: Engine, tmp_path):
    with Session(engine) as s:
        f = tmp_path / "tape.mkv"
        f.write_bytes(b"v" * 1000)
        v1, _ = sources.add(s, str(f), probe=answer({**TAPE, "format": {**TAPE["format"], "duration": "60.0"}}))
        af = tmp_path / "audio.wav"
        af.write_bytes(b"a" * 1000)
        a, _ = sources.add(s, str(af), probe=answer(AUDIO))
        s.commit()
        v1_id, aid = v1.id, a.id

    # Split into 3 parts.
    r1 = client.post(f"/api/sources/{v1_id}/split", json={"at": 20.0}).json()
    v2_id = r1["second"]["id"]
    r2 = client.post(f"/api/sources/{v2_id}/split", json={"at": 20.0}).json()
    v3_id = r2["second"]["id"]

    # Validation errors.
    assert client.post("/api/source-groups", json={"source_ids": [v1_id]}).status_code == 400
    assert client.post("/api/source-groups", json={"source_ids": [v1_id, v2_id], "name": "   "}).status_code == 400
    assert client.post("/api/source-groups", json={"source_ids": [v1_id, aid]}).status_code == 400
    assert client.post("/api/source-groups", json={"source_ids": [v1_id, 99999]}).status_code == 404
    assert client.get("/api/source-groups/99999").status_code == 404

    # Group parts 1 & 2.
    created = client.post("/api/source-groups", json={"source_ids": [v1_id, v2_id]})
    assert created.status_code == 201, created.text
    gid = created.json()["id"]
    assert created.json()["name"] == "tape.mkv"
    assert [m["id"] for m in created.json()["members"]] == [v1_id, v2_id]

    # Add part 3 to the existing group by grouping [v1, v3].
    added = client.post("/api/source-groups", json={"source_ids": [v1_id, v3_id], "name": "Holiday Tape"})
    assert added.status_code == 201
    assert added.json()["id"] == gid
    assert added.json()["name"] == "Holiday Tape"
    assert [m["id"] for m in added.json()["members"]] == [v1_id, v2_id, v3_id]

    # Rename group.
    renamed = client.patch(f"/api/source-groups/{gid}", json={"name": "Summer 1996"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Summer 1996"
    assert client.patch(f"/api/source-groups/{gid}", json={"name": "   "}).status_code == 400

    # Remove one member -> 2 remain, group survives.
    rem1 = client.delete(f"/api/source-groups/{gid}/members/{v3_id}")
    assert rem1.status_code == 200
    assert [m["id"] for m in rem1.json()["group"]["members"]] == [v1_id, v2_id]
    # Removing a source not in the group -> 400; missing source -> 404.
    assert client.delete(f"/api/source-groups/{gid}/members/{v3_id}").status_code == 400
    assert client.delete(f"/api/source-groups/{gid}/members/99999").status_code == 404

    # Remove another member -> only 1 remains, group dissolves automatically.
    rem2 = client.delete(f"/api/source-groups/{gid}/members/{v2_id}")
    assert rem2.status_code == 200
    assert rem2.json()["group"] is None
    assert client.get(f"/api/source-groups/{gid}").status_code == 404
    with Session(engine) as s:
        assert s.get(Source, v1_id).group_id is None  # type: ignore[union-attr]
        assert list(s.scalars(select(SourceGroup))) == []

    # Grouping sources from two distinct groups creates a new group and dissolves old singletons.
    r3 = client.post(f"/api/sources/{v3_id}/split", json={"at": 10.0}).json()
    v4_id = r3["second"]["id"]
    ga = client.post("/api/source-groups", json={"source_ids": [v1_id, v2_id]}).json()["id"]
    gb = client.post("/api/source-groups", json={"source_ids": [v3_id, v4_id]}).json()["id"]
    merged = client.post("/api/source-groups", json={"source_ids": [v1_id, v3_id]}).json()
    assert merged["id"] not in (ga, gb)
    assert client.get(f"/api/source-groups/{ga}").status_code == 404
    assert client.get(f"/api/source-groups/{gb}").status_code == 404

    # Ungroup directly.
    assert client.delete(f"/api/source-groups/{merged['id']}").status_code == 204
    assert client.get(f"/api/source-groups/{merged['id']}").status_code == 404
