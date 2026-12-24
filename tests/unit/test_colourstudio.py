"""The colour studio's logic (app/colourstudio.py) and its routes, without a picture: Lab and the spread, tagging, and a project
whose sources have no picture yet. The pictures themselves (real ffmpeg) are tests/integration/test_colourstudio_ffmpeg.py."""

import pytest
from fastapi.testclient import TestClient
from probes import STILL, TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import colour, colourstudio, jobs, looks, projects, sources


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs.records()


def test_lab_puts_white_black_and_a_grey_where_they_belong():
    white, black, grey = colourstudio._lab((1, 1, 1)), colourstudio._lab((0, 0, 0)), colourstudio._lab((0.5, 0.5, 0.5))
    assert white[0] == pytest.approx(100, abs=0.1)
    assert abs(white[1]) < 0.1
    assert abs(white[2]) < 0.1
    assert black[0] == pytest.approx(0, abs=0.1)
    assert grey[0] == pytest.approx(53.4, abs=0.5)  # sRGB mid-grey is L* 53
    red, blue = colourstudio._lab((1, 0, 0)), colourstudio._lab((0, 0, 1))
    assert red[1] > 70  # red is far into +a
    assert blue[2] < -90  # blue far into -b


def test_the_distance_is_from_the_median_so_one_outlier_does_not_pull_the_set():
    far = colourstudio._distances({1: (50, 0, 0), 2: (52, 0, 0), 3: (90, 40, 40)})
    assert far[2] == pytest.approx(0)  # the median is the middle member
    assert far[1] == pytest.approx(2)
    assert far[3] > 50


def test_sources_with_no_picture_are_listed_and_taggable_but_have_no_readout(client: TestClient, engine, tmp_path):
    t = tmp_path / "tape.mkv"
    t.write_bytes(b"t" * 500)
    p = tmp_path / "photo.png"
    p.write_bytes(b"p" * 500)
    sound = tmp_path / "a.wav"
    sound.write_bytes(b"a" * 500)
    from probes import AUDIO as SOUND  # a recording has no picture, so the studio leaves it out

    with Session(engine, expire_on_commit=False) as s:
        pid = projects.create(s, "Studio").id
        ids = []
        for path, probe in ((t, TAPE), (p, STILL), (sound, SOUND)):
            src, _ = sources.add(s, str(path), probe=answer(probe))
            projects.add_source(s, projects.get(s, pid), src)
            ids.append(src.id)
        s.commit()
    r = client.get(f"/api/projects/{pid}/colour-studio", params={"look": "builtin:warm-slide", "strength": 0.5})
    assert r.status_code == 200
    out = r.json()
    assert [(m["name"], m["has_picture"], m["light"]) for m in out["members"]] == [
        ("tape.mkv", False, None),
        ("photo.png", False, None),
    ]
    assert out["spread"] == {"shot": None, "fixed": None, "look": None}
    assert all(m["distance"] == {"shot": None, "fixed": None, "look": None} for m in out["members"])

    assert client.get(f"/api/projects/{pid}/colour-studio/{ids[0]}/look").status_code == 404  # no thumbnails yet
    assert client.get(f"/api/projects/{pid}/colour-studio/{ids[1]}/shot").status_code == 404  # a still not read yet
    assert client.get(f"/api/projects/{pid}/colour-studio/{ids[0]}/sideways").status_code == 404
    assert client.get(f"/api/projects/{pid}/colour-studio", params={"look": "builtin:nope"}).status_code == 404
    assert (
        client.get(
            f"/api/projects/{pid}/colour-studio", params={"look": "builtin:warm-slide", "strength": 3}
        ).status_code
        == 400
    )

    applied = client.put(
        f"/api/projects/{pid}/colour-studio/apply",
        json={"source_ids": [ids[0], ids[1]], "look": "builtin:warm-slide", "strength": 0.5},
    )
    assert applied.status_code == 200
    assert {x["source_id"]: (x["look"], x["look_strength"]) for x in applied.json()["source_looks"]} == {
        ids[0]: ("builtin:warm-slide", 0.5),
        ids[1]: ("builtin:warm-slide", 0.5),
    }
    seen = client.get(f"/api/projects/{pid}/colour-studio").json()["members"]
    assert [(m["look"], m["look_strength"]) for m in seen] == [("builtin:warm-slide", 0.5)] * 2

    other = client.post("/api/projects", json={"name": "Elsewhere"}).json()["id"]
    refused = client.put(f"/api/projects/{other}/colour-studio/apply", json={"source_ids": [ids[0]], "look": None})
    assert refused.status_code == 404
    assert "not in the project" in refused.json()["detail"]
    assert (
        client.put(
            f"/api/projects/{pid}/colour-studio/apply", json={"source_ids": [], "look": None, "x": 1}
        ).status_code
        == 422
    )
    cleared = client.put(f"/api/projects/{pid}/colour-studio/apply", json={"source_ids": [ids[0]], "look": None})
    assert [x["source_id"] for x in cleared.json()["source_looks"]] == [ids[1]]


@pytest.fixture
def pictures(monkeypatch: pytest.MonkeyPatch):
    """ffmpeg stood in for at strata-python's edge, as `made` does: a picture's colour is its file's first three bytes, a preview
    writes a file of the colour it would give (a look pulls each channel halfway to grey, a fix lifts red), and the one-pixel mean
    reads those bytes back. tests/integration/test_colourstudio_ffmpeg.py makes the same pictures with the real ffmpeg."""

    def fake(args, **_):
        args = [str(a) for a in args]
        if "rawvideo" in args:
            with open(args[args.index("-i") + 1], "rb") as f:
                return f.read(3)
        with open(args[args.index("-i") + 1], "rb") as f:
            r, g, b = f.read(3)
        graph = args[args.index("-filter_complex") + 1] if "-filter_complex" in args else ""
        if "lut3d" in graph or "haldclut" in graph:
            r, g, b = ((c + 128) // 2 for c in (r, g, b))
        with open(args[-1], "wb") as f:
            f.write(bytes([r, g, b]) + b"jpeg")
        return b""

    monkeypatch.setattr(colourstudio.media, "ffmpeg", fake)
    monkeypatch.setattr(looks.media, "ffmpeg", fake)


def test_the_studio_measures_stills_against_their_median_and_a_look_brings_them_closer(
    client: TestClient, engine, tmp_path, pictures, tape_models
):
    ids = []
    with Session(engine, expire_on_commit=False) as s:
        pid = projects.create(s, "Studio").id
        for i, rgb in enumerate(((220, 120, 60), (60, 120, 220), (128, 128, 128))):
            f = tmp_path / f"s{i}.png"
            f.write_bytes(bytes(rgb) + b"x" * 100)
            src, _ = sources.add(s, str(f), probe=answer(STILL))
            src.sha256 = f"{i:02x}" * 32
            projects.add_source(s, projects.get(s, pid), src)
            colour.find_still(s, src)
            ids.append(src.id)
        s.commit()
    plain = client.get(f"/api/projects/{pid}/colour-studio").json()
    assert [m["has_picture"] for m in plain["members"]] == [True] * 3
    assert plain["spread"]["shot"] > 20
    assert plain["spread"]["look"] == plain["spread"]["shot"]
    assert all(m["light"] is not None for m in plain["members"])  # each still's own light, from the colour step
    odd = max(plain["members"], key=lambda m: m["distance"]["shot"])
    assert odd["name"] in {"s0.png", "s1.png"}

    warm = client.get(f"/api/projects/{pid}/colour-studio", params={"look": "builtin:black-white"}).json()
    assert warm["spread"]["shot"] == plain["spread"]["shot"]
    assert 0 < warm["spread"]["look"] < warm["spread"]["shot"]  # the look is a draft that only moves the third way
    for way in ("shot", "fixed", "look"):
        r = client.get(f"/api/projects/{pid}/colour-studio/{ids[0]}/{way}", params={"look": "builtin:black-white"})
        assert r.status_code == 200
        assert r.content.endswith(b"jpeg")
    other = client.post("/api/projects", json={"name": "Elsewhere"}).json()["id"]
    assert client.get(f"/api/projects/{other}/colour-studio/{ids[0]}/shot").status_code == 404  # not in that project


def test_export_cube_at_full_and_partial_strength(client: TestClient, engine):
    full = client.get("/api/looks/export", params={"look": "builtin:warm-slide", "strength": 1.0})
    assert full.status_code == 200
    assert full.headers["content-disposition"] == 'attachment; filename="warm-slide.cube"'
    assert "LUT_3D_SIZE 33" in full.text

    half = client.get("/api/looks/export", params={"look": "builtin:warm-slide", "strength": 0.5})
    assert half.status_code == 200
    assert half.headers["content-disposition"] == 'attachment; filename="warm-slide-50.cube"'
    assert "LUT_3D_SIZE 33" in half.text
    assert half.text != full.text

    assert client.get("/api/looks/export", params={"look": "builtin:nope"}).status_code == 404
    assert client.get("/api/looks/export", params={"look": "ref:nothex"}).status_code == 404
    assert client.get("/api/looks/export", params={"look": "builtin:warm-slide", "strength": 2.0}).status_code == 400


def test_fit_reference_registers_ref_look_and_tags_and_exports(
    client: TestClient, engine, tmp_path, pictures, tape_models, fake_models
):
    from strata_python import grade

    ids = []
    with Session(engine, expire_on_commit=False) as s:
        pid = projects.create(s, "Studio").id
        for i, rgb in enumerate(((220, 120, 60), (60, 120, 220))):
            f = tmp_path / f"s{i}.png"
            f.write_bytes(bytes(rgb) + b"x" * 100)
            src, _ = sources.add(s, str(f), probe=answer(STILL))
            src.sha256 = f"{i:02x}" * 32
            projects.add_source(s, projects.get(s, pid), src)
            colour.find_still(s, src)
            ids.append(src.id)
        s.commit()

    cube_file = tmp_path / "fitted.cube"
    grade.write_cube(str(cube_file), lambda r, g, b: (min(1.0, r * 0.9), g, min(1.0, b * 0.95)), size=4, title="Ref")
    seen_params: list[dict] = []

    def transfer_answer(params):
        seen_params.append(dict(params))
        return {
            "cube": str(cube_file),
            "size": 4,
            "method": params.get("method", "mkl"),
            "luma": params.get("luma", "keep"),
            "shift": {"L": 0.0, "a": 2.5, "b": -3.1},
            "scale": 1.0,
        }

    fake_models.results["colour-transfer"] = transfer_answer

    res = client.post(
        f"/api/projects/{pid}/colour-studio/fit-reference",
        json={"reference_source_id": ids[0], "source_ids": [ids[1]], "method": "mkl", "luma": "keep"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["look_id"].startswith("ref:")
    assert body["reference_source_id"] == ids[0]
    assert body["shift"] == {"L": 0.0, "a": 2.5, "b": -3.1}
    assert len(seen_params) == 1
    assert seen_params[0]["method"] == "mkl"
    assert seen_params[0]["luma"] == "keep"
    assert seen_params[0]["max_shift"] == 12.0
    assert len(seen_params[0]["source"]) == 1
    assert len(seen_params[0]["reference"]) == 1
    # Verify source and reference were not swapped (s0 is warm (220,120,60), s1 is cool (60,120,220))
    with open(seen_params[0]["reference"][0], "rb") as rf, open(seen_params[0]["source"][0], "rb") as sf:
        assert rf.read(3) == bytes((220, 120, 60))
        assert sf.read(3) == bytes((60, 120, 220))

    # The registered ref look works in studio preview, tagging, and .cube export.
    ref_id = body["look_id"]
    assert client.get(f"/api/projects/{pid}/colour-studio", params={"look": ref_id}).status_code == 200
    tagged = client.put(
        f"/api/projects/{pid}/colour-studio/apply",
        json={"source_ids": [ids[1]], "look": ref_id, "strength": 0.8},
    )
    assert tagged.status_code == 200
    assert tagged.json()["source_looks"] == [{"source_id": ids[1], "look": ref_id, "look_strength": 0.8}]

    exported = client.get("/api/looks/export", params={"look": ref_id, "strength": 1.0})
    assert exported.status_code == 200
    assert "LUT_3D_SIZE 4" in exported.text

    # Bad parameters are refused cleanly.
    assert (
        client.post(
            f"/api/projects/{pid}/colour-studio/fit-reference",
            json={"reference_source_id": ids[0], "method": "bogus"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/api/projects/{pid}/colour-studio/fit-reference",
            json={"reference_source_id": ids[0], "luma": "bogus"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/api/projects/{pid}/colour-studio/fit-reference",
            json={"reference_source_id": ids[0], "max_shift": 0},
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/api/projects/{pid}/colour-studio/fit-reference",
            json={"reference_source_id": 9999},
        ).status_code
        == 404
    )


def test_match_set_and_apply_set(client: TestClient, engine, tmp_path, pictures, tape_models, fake_models):
    from strata_python import grade

    ids = []
    with Session(engine, expire_on_commit=False) as s:
        pid = projects.create(s, "Studio").id
        for i, rgb in enumerate(((220, 120, 60), (60, 120, 220))):
            f = tmp_path / f"m{i}.png"
            f.write_bytes(bytes(rgb) + b"x" * 100)
            src, _ = sources.add(s, str(f), probe=answer(STILL))
            src.sha256 = f"{i + 10:02x}" * 32
            projects.add_source(s, projects.get(s, pid), src)
            colour.find_still(s, src)
            ids.append(src.id)
        s.commit()

    seen: list[dict] = []

    def set_match_answer(params):
        seen.append(dict(params))
        out_members = []
        for idx, m in enumerate(params["members"]):
            cube = tmp_path / f"matched-{idx}.cube"
            grade.write_cube(
                str(cube),
                lambda r, g, b, k=idx: (min(1.0, r * (0.9 + 0.05 * k)), g, b),
                size=4,
                title=f"m{idx}",
            )
            out_members.append(
                {
                    "id": m["id"],
                    "cube": str(cube),
                    "stops": 0.2 if idx == 0 else -0.15,
                    "shift": {"L": 0.0, "a": -1.5, "b": 1.2},
                    "scale": 1.0,
                }
            )
        return {
            "members": out_members,
            "target_luma": 0.18,
            "exposure": params["exposure"],
            "match": params["match"],
            "version": 1,
        }

    fake_models.results["colour-set-match"] = set_match_answer

    res = client.post(
        f"/api/projects/{pid}/colour-studio/match-set",
        json={"exposure": 0.7, "match": 0.5, "look": "builtin:warm-slide", "strength": 0.8},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["exposure"] == 0.7
    assert body["match"] == 0.5
    assert body["spread"] is not None
    assert len(body["members"]) == 2
    assert all(m["look_id"].startswith("ref:") for m in body["members"])
    assert seen[0]["base_strength"] == 0.8
    assert seen[0]["base_cube"].endswith(".cube")

    items = [{"source_id": m["source_id"], "look": m["look_id"], "strength": 1.0} for m in body["members"]]
    applied = client.put(f"/api/projects/{pid}/colour-studio/apply-set", json={"items": items})
    assert applied.status_code == 200
    got_looks = {x["source_id"]: x["look"] for x in applied.json()["source_looks"]}
    assert got_looks == {m["source_id"]: m["look_id"] for m in body["members"]}

    # Bad parameters and unknown source are refused cleanly without mutating anything.
    assert client.post(f"/api/projects/{pid}/colour-studio/match-set", json={"exposure": 2.0}).status_code == 400
    assert client.post(f"/api/projects/{pid}/colour-studio/match-set", json={"match": -0.1}).status_code == 400
    assert client.post(f"/api/projects/{pid}/colour-studio/match-set", json={"max_shift": 0}).status_code == 400
    assert client.post(f"/api/projects/{pid}/colour-studio/match-set", json={"source_ids": [9999]}).status_code == 404
    assert (
        client.put(
            f"/api/projects/{pid}/colour-studio/apply-set",
            json={
                "items": [
                    {"source_id": ids[0], "look": None, "strength": 1.0},
                    {"source_id": 9999, "look": None, "strength": 1.0},
                ]
            },
        ).status_code
        == 404
    )
    assert (
        client.put(
            f"/api/projects/{pid}/colour-studio/apply-set",
            json={
                "items": [
                    {"source_id": ids[0], "look": None, "strength": 1.0},
                    {"source_id": ids[1], "look": None, "strength": 2.0},
                ]
            },
        ).status_code
        == 400
    )
    # Neither mixed batch mutated any source's existing tag.
    still_tagged = {x["source_id"]: x["look"] for x in client.get(f"/api/projects/{pid}").json()["source_looks"]}
    assert still_tagged == got_looks


def test_a_tape_is_shown_by_its_middle_thumbnail(client: TestClient, engine, tmp_path, pictures, made):
    from app import derived

    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape.mkv" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        pid = projects.library(s).id
        projects.add_source(s, projects.library(s), src)
        src.sha256 = "ab" * 32
        s.commit()
        derived.make(s, src, "thumbnails")
        shown = colourstudio.studio(s, projects.get(s, pid), None, 1.0)
    assert [(m.name, m.has_picture, m.light) for m in shown.members] == [("tape.mkv", True, None)]
    assert shown.spread == {"shot": None, "fixed": None, "look": None}  # one picture has nothing to be apart from


def test_a_thumbnail_is_the_first_frame_at_or_after_its_nominal_time(engine, tmp_path, tape_models):
    from fractions import Fraction

    from app import shots

    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape.mkv" * 500)
    with Session(engine, expire_on_commit=False) as s:
        src, _ = sources.add(s, str(f), probe=answer(TAPE))
        assert looks.thumb_start(s, src, 4.0) is None  # no shots yet
        src.sha256 = (b"tape.mkv".hex() * 64)[:64]
        s.commit()
        shots.detect(s, src)
        assert looks.thumb_start(s, src, 4.0) == Fraction(4)  # exactly on a frame
        assert looks.thumb_start(s, src, 4.01) == Fraction(101, 25)  # between frames: the later one is the picture


def test_a_still_whose_file_has_gone_has_no_picture_and_does_not_fail_the_others(
    client: TestClient, engine, tmp_path, pictures, tape_models
):
    with Session(engine, expire_on_commit=False) as s:
        pid = projects.create(s, "Studio").id
        for i in range(3):
            f = tmp_path / f"g{i}.png"
            f.write_bytes(bytes((60 * i, 100, 200)) + b"x" * 100)
            src, _ = sources.add(s, str(f), probe=answer(STILL))
            src.sha256 = f"{i + 5:02x}" * 32
            projects.add_source(s, projects.get(s, pid), src)
        s.commit()
    (tmp_path / "g1.png").unlink()
    r = client.get(f"/api/projects/{pid}/colour-studio")
    assert r.status_code == 200
    out = r.json()
    assert [(m["name"], m["has_picture"]) for m in out["members"]] == [
        ("g0.png", True),
        ("g1.png", False),
        ("g2.png", True),
    ]
    assert out["spread"]["shot"] is not None  # the two that remain are still compared


def test_fit_reference_rejects_pictureless_target_and_maps_model_errors(
    client: TestClient, engine, tmp_path, pictures, tape_models, monkeypatch
):
    from strata_python.clients import models as sm

    with Session(engine, expire_on_commit=False) as s:
        pid = projects.create(s, "FitErrors").id
        ids = []
        for i in range(2):
            f = tmp_path / f"fe{i}.png"
            f.write_bytes(bytes((40 * i, 120, 180)) + b"x" * 100)
            src, _ = sources.add(s, str(f), probe=answer(STILL))
            src.sha256 = f"{i + 40:02x}" * 32
            projects.add_source(s, projects.get(s, pid), src)
            ids.append(src.id)
        s.commit()

    # Explicitly naming a picture-less target fails rather than silently dropping it.
    (tmp_path / "fe1.png").unlink()
    r = client.post(
        f"/api/projects/{pid}/colour-studio/fit-reference",
        json={"reference_source_id": ids[0], "source_ids": [ids[0], ids[1]]},
    )
    assert r.status_code == 400
    assert "no picture yet" in r.json()["detail"]

    # Models service unavailable -> 503; malformed answer -> 502.
    def _down(*_a, **_kw):
        raise sm.Unavailable("models down")

    monkeypatch.setattr(sm, "run", _down)
    r = client.post(
        f"/api/projects/{pid}/colour-studio/fit-reference",
        json={"reference_source_id": ids[0], "source_ids": [ids[0]]},
    )
    assert r.status_code == 503

    monkeypatch.setattr(sm, "run", lambda *_a, **_kw: {"cube": "", "shift": "bad"})
    r = client.post(
        f"/api/projects/{pid}/colour-studio/fit-reference",
        json={"reference_source_id": ids[0], "source_ids": [ids[0]]},
    )
    assert r.status_code == 502


def test_preview_video_renders_caches_and_validates(client: TestClient, engine, tmp_path, monkeypatch):
    from strata_python import media

    calls: list[list[str]] = []

    def fake_ffmpeg(args: list[str]) -> bytes:
        calls.append(list(args))
        out_path = args[-1]
        with open(out_path, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42")
        return b""

    monkeypatch.setattr(media, "ffmpeg", fake_ffmpeg)
    with Session(engine, expire_on_commit=False) as s:
        pid = projects.create(s, "PreviewVid").id
        tape = tmp_path / "clip.mkv"
        tape.write_bytes(b"video-bytes" * 200)
        vsrc, _ = sources.add(s, str(tape), probe=answer(TAPE))
        vsrc.sha256 = "cd" * 32
        still = tmp_path / "pic.png"
        still.write_bytes(b"\x89PNG" + b"x" * 100)
        isrc, _ = sources.add(s, str(still), probe=answer(STILL))
        isrc.sha256 = "ef" * 32
        projects.add_source(s, projects.get(s, pid), vsrc)
        projects.add_source(s, projects.get(s, pid), isrc)
        s.commit()
        vid_id, img_id = vsrc.id, isrc.id

    r = client.post(
        f"/api/projects/{pid}/colour-studio/{vid_id}/preview-video",
        json={"look": "builtin:warm-slide", "strength": 0.75, "fix": False, "seconds": 4.0},
    )
    assert r.status_code == 200
    out = r.json()
    assert out["duration"] == 4.0
    assert out["url"] == f"/api/looks/video-previews/{out['key']}.mp4"
    assert len(calls) == 1
    assert any("lut3d=" in a for a in calls[0])

    # Second call with identical parameters reuses the cached MP4 without invoking ffmpeg again.
    r2 = client.post(
        f"/api/projects/{pid}/colour-studio/{vid_id}/preview-video",
        json={"look": "builtin:warm-slide", "strength": 0.75, "fix": False, "seconds": 4.0},
    )
    assert r2.status_code == 200
    assert r2.json()["key"] == out["key"]
    assert len(calls) == 1

    # Serving the cached MP4 succeeds; unknown or malformed key returns 404.
    served = client.get(out["url"])
    assert served.status_code == 200
    assert served.headers["content-type"] == "video/mp4"
    assert client.get("/api/looks/video-previews/not-a-valid-key.mp4").status_code == 404

    # Stills are rejected with 400.
    bad = client.post(
        f"/api/projects/{pid}/colour-studio/{img_id}/preview-video",
        json={"look": None, "strength": 1.0, "fix": True},
    )
    assert bad.status_code == 400
