"""The Look page's pictures against the real ffmpeg (installed by integration.yml): a thumbnail goes through the render's
own look graph and comes back as a JPEG, so the black-and-white look has no colour left, a half-strength look is
between, and no look gives the picture back."""

import os
import re
import subprocess

import pytest
from strata_python import media

from app import looks

pytestmark = pytest.mark.integration


def _ffmpeg(*args: str) -> str:
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True, text=True).stdout


def _uv(path: str) -> tuple[float, float]:
    """The mean U and V of a picture as the file stores them (signalstats)."""
    out = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", path, "-frames:v", "1", "-vf",
            "format=yuv444p,signalstats,metadata=print:key=lavfi.signalstats.UAVG:file=-,"
            "metadata=print:key=lavfi.signalstats.VAVG:file=-",
            "-f", "null", "-",
        ],
        check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip
    got = {m.group(1): float(m.group(2)) for m in re.finditer(r"signalstats\.([UV]AVG)=([0-9.]+)", out)}
    return got["UAVG"], got["VAVG"]


def test_a_preview_applies_the_look_through_the_renders_graph(tmp_path):
    frame = str(tmp_path / "thumb.jpg")
    _ffmpeg("-f", "lavfi", "-i", "color=c=0xC03020:size=640x480", "-frames:v", "1", "-pix_fmt", "yuvj420p", frame)
    base = _uv(frame)
    assert abs(base[1] - 128) > 30  # a saturated red: there is colour to take away

    plain = looks.preview(frame, None, 1.0)
    assert media.probe(plain).video is not None
    assert media.probe(plain).video.height == looks.PREVIEW_HEIGHT  # type: ignore[union-attr]
    p = _uv(plain)
    assert abs(p[0] - base[0]) < 4
    assert abs(p[1] - base[1]) < 4  # a round trip through the render's colourspace gives the picture back

    grey = looks.preview(frame, "builtin:black-white", 1.0)
    g = _uv(grey)
    assert abs(g[0] - 128) < 4
    assert abs(g[1] - 128) < 4
    half = _uv(looks.preview(frame, "builtin:black-white", 0.5))
    assert abs(half[1] - 128) < abs(p[1] - 128)  # less colour than the picture
    assert abs(half[1] - 128) > abs(g[1] - 128) + 10  # more than none: the strength is a blend

    again = looks.preview(frame, "builtin:black-white", 1.0)
    assert again == grey  # found, not made again
    assert os.path.getsize(grey) > 0
    assert looks.preview(frame, "builtin:warm-slide", 1.0) != grey
    with pytest.raises(KeyError, match="no look"):
        looks.preview(frame, "builtin:nope", 1.0)


def test_a_preview_with_a_colour_fix_lays_it_before_the_look(tmp_path):
    from strata_python import grade

    frame = str(tmp_path / "thumb.jpg")
    _ffmpeg("-f", "lavfi", "-i", "color=c=0x806040:size=640x480", "-frames:v", "1", "-pix_fmt", "yuvj420p", frame)
    plain = _uv(looks.preview(frame, None, 1.0))
    cooler = grade.Grade(gain=(0.85, 1.0, 1.15))  # less red, more blue: the warm cast of this colour pulled back
    fixed = looks.preview(frame, None, 1.0, cooler)
    f = _uv(fixed)
    assert f[0] > plain[0] + 3  # more blue (U)
    assert f[1] < plain[1] - 3  # less red (V)
    assert looks.preview(frame, None, 1.0, cooler) == fixed  # found, not made again
    assert looks.preview(frame, None, 1.0, grade.Grade()) == looks.preview(frame, None, 1.0)  # the identity is no fix
