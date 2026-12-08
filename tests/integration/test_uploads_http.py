"""Sending real media to the real server (uvicorn on a loopback port, the real ffprobe): a video, a sound and a still go into a
project's folder as sources of it, and a file that is not footage is refused and leaves nothing behind. The files are made by
ffmpeg (installed for these tests, as in test_sources_ffprobe.py)."""

import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from app import settings


@pytest.fixture
def server(live_app: Callable[[FastAPI], AbstractContextManager[str]]) -> Iterator[str]:
    from app.server.app import create_app

    with live_app(create_app(run_jobs="off")) as base:
        yield base


def make(path, *args: str) -> str:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args, str(path)], check=True)
    return str(path)


def call(base: str, method: str, path: str, body: bytes | dict | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    headers = {"Content-Type": "application/json"} if isinstance(body, dict) else {}
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)  # noqa: S310 - loopback
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - loopback
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def upload(base: str, project: int, name: str, content: bytes) -> tuple[int, Any]:
    return call(base, "PUT", f"/api/projects/{project}/uploads?name={urllib.parse.quote(name)}", content)


def test_media_of_every_kind_is_saved_in_the_project_and_added_to_it(server: str, tmp_path):
    _, project = call(server, "POST", "/api/projects", {"name": "Holiday"})
    lavfi = ["-f", "lavfi", "-i"]
    video = Path(
        make(
            tmp_path / "v.mp4",
            *lavfi,
            "testsrc=d=1:s=96x72:r=25",
            *lavfi,
            "sine=d=1",
            "-shortest",
            "-pix_fmt",
            "yuv420p",
        )
    ).read_bytes()
    sound = Path(make(tmp_path / "s.wav", "-f", "lavfi", "-i", "sine=d=2")).read_bytes()
    still = Path(make(tmp_path / "p.png", "-f", "lavfi", "-i", "testsrc=s=64x48", "-frames:v", "1")).read_bytes()
    jpeg = Path(make(tmp_path / "p.jpg", "-f", "lavfi", "-i", "testsrc=s=64x48", "-frames:v", "1")).read_bytes()

    got = {name: upload(server, project["id"], name, body) for name, body in
           {"tape.mp4": video, "memo.wav": sound, "photo.png": still, "photo.jpg": jpeg}.items()}  # fmt: skip
    assert {n: (status, s["kind"]) for n, (status, s) in got.items()} == {
        "tape.mp4": (201, "video"),
        "memo.wav": (201, "audio"),
        "photo.png": (201, "image"),
        "photo.jpg": (201, "image"),
    }
    assert got["memo.wav"][1]["video"] is None
    assert got["memo.wav"][1]["duration"] == pytest.approx(2.0, abs=0.1)
    assert got["photo.png"][1]["duration"] is None
    assert got["photo.png"][1]["video"]["width"] == 64
    folder = os.path.dirname(got["tape.mp4"][1]["path"])
    assert folder.endswith(os.path.join("projects", str(project["id"]), "uploads"))
    assert sorted(os.listdir(folder)) == ["memo.wav", "photo.jpg", "photo.png", "tape.mp4"]
    assert Path(got["tape.mp4"][1]["path"]).read_bytes() == video  # byte for byte

    # the same content again, under another name: the source it already is, with nothing stored twice
    status, again = upload(server, project["id"], "copy.mp4", video)
    assert (status, again["id"]) == (200, got["tape.mp4"][1]["id"])
    assert len(os.listdir(folder)) == 4
    _, detail = call(server, "GET", f"/api/projects/{project['id']}")
    assert [m["name"] for m in detail["members"]] == ["tape.mp4", "memo.wav", "photo.png", "photo.jpg"]


def test_a_file_ffprobe_cannot_read_is_refused_and_removed(server: str):
    _, project = call(server, "POST", "/api/projects", {"name": "Holiday"})
    status, body = upload(server, project["id"], "broken.mp4", b"this is not a video" * 100)
    assert status == 400
    assert "broken.mp4 is not footage ffprobe can read" in body["detail"]
    status, body = upload(server, project["id"], "budget.xlsx", b"x")
    assert status == 400
    assert "not a video, sound or picture file" in body["detail"]
    _, detail = call(server, "GET", f"/api/projects/{project['id']}")
    assert detail["members"] == []
    uploads = os.path.join(settings.SETTINGS.home(), "projects", str(project["id"]), "uploads")
    assert os.listdir(uploads) == []
