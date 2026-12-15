"""Unit tests for VapourSynth `mvtools` optical-flow interpolation and pan motion blur (`app.video_interp`)."""

from __future__ import annotations

import stat
import subprocess
import sys
from pathlib import Path

import pytest
from strata_python import media

from app import video_interp


def _make_tiny_mp4(path: Path, *, width: int = 32, height: int = 24, frames: int = 4) -> Path:
    exe = media.tool("ffmpeg")
    subprocess.run(
        [
            exe,
            "-y",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size={width}x{height}:rate=25:duration={frames / 25:.3f}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={frames / 25:.3f}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return path


def _make_fake_vs_python(tmp_path: Path, *, mode: str = "ok") -> Path:
    """Create an executable script standing in for a VapourSynth Python binary for real-ffmpeg pipe tests."""
    helper = tmp_path / f"fake_vs_{mode}.py"
    if mode == "ok":
        body = (
            "import sys\n"
            "w, h = 32, 24\n"
            "out = sys.stdout.buffer\n"
            "out.write(f'YUV4MPEG2 W{w} H{h} F60:1 Ip A1:1 C420jpeg\\n'.encode())\n"
            "y = bytes([128] * (w * h))\n"
            "uv = bytes([128] * (w * h // 4))\n"
            "for _ in range(6):\n"
            "    out.write(b'FRAME\\n')\n"
            "    out.write(y + uv + uv)\n"
            "out.flush()\n"
        )
    elif mode == "vs_fail":
        body = "import sys\nsys.stderr.write('simulated vapoursynth failure\\n')\nsys.exit(2)\n"
    else:
        body = "import sys\nsys.stdout.buffer.write(b'not-a-y4m-stream')\nsys.stdout.buffer.flush()\n"
    if sys.platform == "win32":
        helper.write_text(body, encoding="utf-8")
        wrapper = tmp_path / f"fake_vs_{mode}.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{helper}"\r\n', encoding="utf-8")
        return wrapper
    helper.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    helper.chmod(helper.stat().st_mode | stat.S_IXUSR)
    return helper


@pytest.mark.parametrize(
    "params",
    [
        video_interp.InterpParams(fps=0),
        video_interp.InterpParams(blur=-1.0),
        video_interp.InterpParams(blur=201.0),
        video_interp.InterpParams(blur=float("nan")),
        video_interp.InterpParams(crf=-1),
        video_interp.InterpParams(crf=52),
    ],
)
def test_validate_params_rejects_invalid_values(params: video_interp.InterpParams) -> None:
    with pytest.raises(ValueError, match="must be"):
        video_interp.validate_params(params)


def test_build_vapoursynth_script_with_and_without_blur() -> None:
    with_blur = video_interp.build_vapoursynth_script("/tmp/in.mp4", video_interp.InterpParams(fps=60, blur=25.0))
    assert "blksize = 32 if clip.height >= 1440 else 16" in with_blur
    assert "core.mv.FlowBlur(clip, sup, bv, fv, blur=25)" in with_blur
    # Super clip must be recomputed after FlowBlur so FlowFPS interpolates blurred pixels.
    assert with_blur.count("core.mv.Super(") == 2
    assert "core.mv.FlowFPS(clip, sup, bv, fv, num=60, den=1, mask=2, ml=100.0)" in with_blur

    no_blur = video_interp.build_vapoursynth_script("/tmp/in.mp4", video_interp.InterpParams(fps=50, blur=0.0))
    assert "FlowBlur" not in no_blur
    assert no_blur.count("core.mv.Super(") == 1
    assert "num=50, den=1" in no_blur


def test_interpolate_video_pipes_y4m_to_real_ffmpeg(tmp_path: Path) -> None:
    src = _make_tiny_mp4(tmp_path / "src.mp4")
    dst = tmp_path / "out" / "interp.mp4"
    vs_exe = _make_fake_vs_python(tmp_path, mode="ok")

    out = video_interp.interpolate_video(src, dst, vapoursynth_python=vs_exe)
    assert out == str(dst)
    assert dst.is_file()
    info = media.probe(str(dst))
    v = next(s for s in info.streams if s.kind == "video")
    assert v.width == 32
    assert v.height == 24
    assert v.fps == pytest.approx(60.0, abs=0.1)
    assert v.frames == 6
    assert any(s.kind == "audio" for s in info.streams)


def test_interpolate_video_error_paths_and_cleanup(tmp_path: Path) -> None:
    src = _make_tiny_mp4(tmp_path / "src.mp4")
    vs_ok = _make_fake_vs_python(tmp_path, mode="ok")

    with pytest.raises(FileNotFoundError, match="source video"):
        video_interp.interpolate_video(tmp_path / "missing.mp4", tmp_path / "a.mp4", vapoursynth_python=vs_ok)

    with pytest.raises(FileNotFoundError, match="vapoursynth python"):
        video_interp.interpolate_video(src, tmp_path / "b.mp4", vapoursynth_python=tmp_path / "no_vs")

    vs_fail = _make_fake_vs_python(tmp_path, mode="vs_fail")
    dst_fail = tmp_path / "fail.mp4"
    with pytest.raises(RuntimeError, match="vapoursynth failed"):
        video_interp.interpolate_video(src, dst_fail, vapoursynth_python=vs_fail)
    assert not dst_fail.exists()

    vs_bad_y4m = _make_fake_vs_python(tmp_path, mode="bad_y4m")
    dst_bad = tmp_path / "bad.mp4"
    with pytest.raises(RuntimeError, match="ffmpeg encode failed"):
        video_interp.interpolate_video(src, dst_bad, vapoursynth_python=vs_bad_y4m)
    assert not dst_bad.exists()
