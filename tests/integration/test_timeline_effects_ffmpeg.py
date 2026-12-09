"""A planned timeline rendered by the real ffmpeg (installed for these tests): the effects the plan places are the ones
the render makes, and two filters meeting at a cut blend so that the cut cannot be found frame to frame."""

import itertools
import subprocess
from fractions import Fraction

from strata_python import mediatime, render

from app import timeline_effects as fx

W, H = 192, 144


def tape(path, source: str) -> str:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", source, "-t", "5", "-c:v", "libx264",
           "-preset", "ultrafast", "-crf", "0", "-pix_fmt", "yuv420p", str(path)]  # fmt: skip
    subprocess.run(cmd, check=True)
    return str(path)


def steps(path: str) -> list[float]:
    """How much the picture changes into each frame."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    frames = [raw[i : i + W * H] for i in range(0, len(raw), W * H)]
    pairs = itertools.pairwise(frames)
    return [sum(abs(a - b) for a, b in zip(x, y, strict=True)) / (W * H) for x, y in pairs]


def test_a_focus_pair_on_the_timeline_renders_as_one_transition(tmp_path):
    a = tape(tmp_path / "a.mp4", f"testsrc2=size={W}x{H}:rate=25")
    b = tape(tmp_path / "b.mp4", f"mandelbrot=size={W}x{H}:rate=25")
    filters = [
        {"id": "out", "kind": "focus", "at": "1", "length": "3", "lane": 0, "params": {}},
        {"id": "in", "kind": "focus", "at": "4", "length": "4", "lane": 0, "params": {"side": "in"}},
    ]
    cuts = [fx.Placed(Fraction(0), Fraction(4)), fx.Placed(Fraction(4), Fraction(4))]
    planned = fx.plan(filters, cuts, mediatime.Rate.parse(25))
    assert [t.at for t in planned.transitions] == [4]

    def made(name: str, on: tuple) -> str:
        out = str(tmp_path / name)
        render.render(
            [
                render.Cut(a, mediatime.Span.of(0, 4), effects=on[0]),
                render.Cut(b, mediatime.Span.of(0, 4), effects=on[1]),
            ],
            out,
            output=render.Output(preset="ultrafast"),
        )
        return out

    plain, blended = steps(made("plain.mp4", ((), ()))), steps(made("fx.mp4", planned.on_cuts))
    into_cut = 99  # steps[99] is from frame 99 to frame 100, the second shot's first
    assert max(blended[into_cut - 10 : into_cut + 10]) < 0.25 * plain[into_cut]
