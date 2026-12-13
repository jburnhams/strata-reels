"""The real server: the app under uvicorn on a loopback port (the plugin's `live_app`), answering real HTTP requests,
over the settings file and the SQLite fallback database in the test's home folder, which the CLI shares."""

import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from typing import Any

import pytest
from fastapi import FastAPI
from strata_python.testing import CliResult

Cli = Callable[..., CliResult]  # the `cli` fixture (tests/integration/conftest.py)


@pytest.fixture
def server(live_app: Callable[[FastAPI], AbstractContextManager[str]]) -> Iterator[str]:
    from app.server.app import create_app

    with live_app(create_app()) as base:
        yield base


def call(base: str, method: str, path: str, body: object = None) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})  # noqa: S310 - loopback
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - loopback
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_health_and_errors_answer_over_http(server: str, tmp_path):
    status, health = call(server, "GET", "/api/health")
    assert (status, health["ok"], health["version"]) == (200, True, "0.1.0")
    missing = tmp_path / "tape.mkv"  # a real absolute path on every OS; the server names it absolute
    status, body = call(server, "POST", "/api/sources", {"path": str(missing)})
    assert (status, body["detail"]) == (400, f"there is no file {os.path.abspath(missing)}")
    assert call(server, "PUT", "/api/settings", {"greeting": "Hi"})[0] == 400  # no such setting
    assert call(server, "GET", "/api/system")[1]["sources"] == 0


def test_a_reload_on_any_screen_gets_the_app(server: str):
    with urllib.request.urlopen(server + "/settings?tab=appearance", timeout=10) as r:  # noqa: S310 - loopback
        assert r.status == 200
        assert '<base href="./">' in r.read().decode()


def test_a_tape_added_over_http_is_listed_by_the_cli(server: str, cli: Cli, tmp_path):
    import subprocess

    tape = tmp_path / "tape.mp4"
    subprocess.run(
        [
            *("ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=1:s=64x48:r=25"),
            "-pix_fmt",
            "yuv420p",
            str(tape),
        ],
        check=True,
    )  # ffmpeg is installed for the integration tests (integration.yml); without it this fails, never skips
    status, body = call(server, "POST", "/api/sources", {"path": str(tape)})
    assert (status, body["video"]["rate"]) == (201, "25/1")
    assert call(server, "POST", "/api/sources", {"path": str(tape)})[0] == 200  # already a source
    assert [s["name"] for s in call(server, "GET", "/api/sources")[1]] == ["tape.mp4"]
    assert "tape.mp4" in cli("sources").stdout
    assert "known #1 tape.mp4" in cli("add", str(tape)).stdout


def test_the_server_hashes_a_new_tape_and_derives_its_assets_in_job_processes(server: str, cli: Cli, tmp_path):
    import hashlib
    import subprocess
    import time

    tape = tmp_path / "tape.mp4"
    subprocess.run(
        [
            *("ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=1:s=64x48:r=25"),
            *("-pix_fmt", "yuv420p", str(tape)),
        ],
        check=True,
    )
    assert call(server, "POST", "/api/sources", {"path": str(tape)})[0] == 201
    digest = hashlib.sha256(tape.read_bytes()).hexdigest()
    deadline = time.monotonic() + 60  # the first job process starts and imports the app
    while digest[:12] not in cli("sources").stdout and time.monotonic() < deadline:
        time.sleep(0.2)
    assert digest[:12] in cli("sources").stdout

    def run() -> dict[str, str]:
        _, body = call(server, "GET", "/api/workflows/tape/subjects/source:1")
        return {s["name"]: s["state"] for s in body["stages"]}

    # then the derived assets, in the same job process (the clip has no sound: no peaks), and the shots, which wait for
    # strata-models: it is not running here, so the stage fails, saying so, and the tape's job is queued to try again
    want = {"hash": "done", "proxy": "done", "thumbnails": "done", "shots": "failed"}
    seen = run()
    while {k: seen[k] for k in want} != want and time.monotonic() < deadline:
        time.sleep(0.2)
        seen = run()
    assert {k: seen[k] for k in want} == want

    # The stage's failure is stored by the pipeline as the stage ends; the job's error is written by the queue after
    # the job's run returns, a moment later in the job process, so a read between the two sees the stage failed and
    # the job without its error yet (it failed this way on Windows and macOS runners).
    def job() -> dict[str, Any]:
        (only,) = json.loads(cli("jobs", "--json").stdout)["items"]
        return only

    seen_job = job()
    while not seen_job["error"] and time.monotonic() < deadline:
        time.sleep(0.2)
        seen_job = job()
    assert (seen_job["kind"], seen_job["domain"]) == ("workflow:tape", "tape:source:1")
    assert "strata-models" in (seen_job["error"] or "")


def test_clip_downloads_stream_stream_copy_over_http(server: str, tmp_path):
    import subprocess

    from app import db, results
    from app.models import Source

    # Real 6-second H.264+AAC MP4 with keyframes every 2s so stream copy cuts cleanly with preserved A/V sync.
    mp4 = tmp_path / "holiday.mp4"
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
            "testsrc2=d=6:s=160x120:r=25",
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:d=6:r=48000",
            "-c:v",
            "libx264",
            "-g",
            "50",
            "-keyint_min",
            "50",
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(mp4),
        ],
        check=True,
    )
    status, body = call(server, "POST", "/api/sources", {"path": str(mp4)})
    assert status == 201
    sid = body["id"]

    with db.session() as s:
        src = s.get(Source, sid)
        assert src is not None
        prov = results.Provenance(role="test")
        shots_res, _ = results.record(
            s,
            src,
            "shots",
            prov,
            inputs=["a"],
            payload={
                "rate": "25/1",
                "shots": [
                    {"start": "0/1", "end": "2/1", "black": False},
                    {"start": "2/1", "end": "5/1", "black": False},
                ],
            },
        )
        scenes_res, _ = results.record(
            s,
            src,
            "scenes",
            prov,
            inputs=["a"],
            parameters={"shots": shots_res.cache_key},
            payload={
                "rate": "25/1",
                "scenes": [{"start": "0/1", "end": "5/1", "shots": [0, 1], "confidence": None}],
                "boundaries": [],
            },
        )
        results.record(
            s,
            src,
            "chapters",
            prov,
            inputs=["a"],
            parameters={"scenes": scenes_res.cache_key},
            payload={
                "chapters": [{"start": "0/1", "end": "5/1", "scenes": [0], "confidence": None}],
                "boundaries": [],
            },
        )

    for path, expect_name, expect_frames in [
        (f"/api/sources/{sid}/chapters/0/clip", "holiday-chapter-1.mp4", 125),
        (f"/api/sources/{sid}/scenes/0/clip", "holiday-scene-1.mp4", 125),
        (f"/api/sources/{sid}/shots/1/clip", "holiday-shot-2.mp4", 75),
    ]:
        with urllib.request.urlopen(server + path, timeout=15) as r:  # noqa: S310 - loopback
            assert r.status == 200
            assert r.headers["Content-Type"] == "video/mp4"
            assert f'filename="{expect_name}"' in r.headers["Content-Disposition"]
            assert r.headers["Cache-Control"] == "no-store"
            data = r.read()
        out = tmp_path / expect_name
        out.write_bytes(data)
        probed = json.loads(
            subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(out)]
            )
        )
        codecs = {st["codec_type"]: st["codec_name"] for st in probed["streams"]}
        assert codecs == {"video": "h264", "audio": "aac"}
        video_st = next(st for st in probed["streams"] if st["codec_type"] == "video")
        assert int(video_st["nb_frames"]) == expect_frames
        dur = float(probed["format"]["duration"])
        assert dur >= 2.8  # shot 2 is 3s; chapter/scene are 5s


def test_songs_routes_answer_over_http(server: str, cli: Cli, tmp_path):
    import subprocess

    assert call(server, "GET", "/api/sources/9/songs")[0] == 404
    tape = tmp_path / "tape.mp4"
    subprocess.run(
        [
            *("ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=1:s=64x48:r=25"),
            *("-pix_fmt", "yuv420p", str(tape)),
        ],
        check=True,
    )
    cli("add", str(tape))
    status, body = call(server, "GET", "/api/sources/1/songs")
    assert (status, body["has_music"], body["ready"], body["songs"]) == (200, False, False, [])
    status, body = call(server, "POST", "/api/sources/1/songs/identify")
    assert (status, "separate audio" in body["detail"]) == (400, True)
