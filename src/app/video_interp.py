"""Optical-flow frame interpolation and pan motion blur via VapourSynth `mvtools`.

Converts 25/30/50 fps archival or phone clips cleanly to 60 fps (`mv.FlowFPS`) with optional motion-vector-guided
shutter blur (`mv.FlowBlur`) that softens fast camera pans while keeping static faces and backgrounds sharp.

Gotchas & production notes:
- **Run per-cut, never across an already-joined edit**: optical flow across a hard cut creates warped morph frames
  on the transition boundary. Interpolate each source cut first, then hand the 60 fps cuts to `strata_python.render`.
- **Recompute `mv.Super` after `mv.FlowBlur`**: `FlowFPS` reads pixels from the `Super` pyramid. If you reuse the
  pre-blur `Super` clip, `FlowFPS` silently discards the motion blur on interpolated frames and creates strobing
  between blurred originals and sharp synthetic frames.
- **Scale `blksize` with resolution (`32` at >= 1440p, `16` below)**: 16 px blocks at 4K shatter on fast camera pans
  and produce edge haloing around moving people; 32 px with 50% overlap keeps pan vectors coherent.
- **Keep `mask=2, ml=100.0` on `mv.FlowFPS`**: occlusion-aware masking prevents foreground subjects moving across
  textured backgrounds from tearing.
- **If you see offset doubling of people on a pan, check upstream `video-refine` first**: `mvtools` itself rarely
  produces crisp double-exposures; temporal drift between raw tape and FlashVSR+ before `video-refine` is the usual
  culprit (see `app.refine_align.build_aligned_tape`).
"""

from __future__ import annotations

import dataclasses
import math
import os
import subprocess
import tempfile

from strata_python import media

DEFAULT_TIMEOUT_S = 3600.0


@dataclasses.dataclass(frozen=True)
class InterpParams:
    """Parameters for VapourSynth `mvtools` optical-flow interpolation and motion blur."""

    fps: int = 60
    blur: float = 25.0  # mv.FlowBlur shutter percentage (0 = disabled; 20-35 = subtle pan blur)
    crf: int = 14
    preset: str = "fast"


def validate_params(params: InterpParams) -> None:
    if params.fps <= 0:
        raise ValueError(f"fps must be positive, got {params.fps!r}")
    if not math.isfinite(params.blur) or params.blur < 0.0 or params.blur > 200.0:
        raise ValueError(f"blur must be in [0, 200], got {params.blur!r}")
    if params.crf < 0 or params.crf > 51:
        raise ValueError(f"crf must be in [0, 51], got {params.crf!r}")


def build_vapoursynth_script(src_path: str, params: InterpParams = InterpParams()) -> str:
    """Generate a self-contained VapourSynth Python script that outputs Y4M frames to stdout."""
    validate_params(params)
    return "\n".join(
        [
            "import sys",
            "import vapoursynth as vs",
            "core = vs.core",
            f"clip = core.bs.VideoSource(source={src_path!r})",
            "blksize = 32 if clip.height >= 1440 else 16",
            "overlap = blksize // 2",
            "sup = core.mv.Super(clip, pel=2, hpad=blksize, vpad=blksize)",
            "bv = core.mv.Analyse(sup, blksize=blksize, overlap=overlap, isb=True, search=3, truemotion=True)",
            "fv = core.mv.Analyse(sup, blksize=blksize, overlap=overlap, isb=False, search=3, truemotion=True)",
            *(
                [
                    f"clip = core.mv.FlowBlur(clip, sup, bv, fv, blur={params.blur:g})",
                    "sup = core.mv.Super(clip, pel=2, hpad=blksize, vpad=blksize)",
                ]
                if params.blur > 0.0
                else []
            ),
            f"interp = core.mv.FlowFPS(clip, sup, bv, fv, num={params.fps}, den=1, mask=2, ml=100.0)",
            "interp.output(sys.stdout.buffer, y4m=True)",
            "",
        ]
    )


def interpolate_video(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    vapoursynth_python: str | os.PathLike[str],
    params: InterpParams = InterpParams(),
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> str:
    """Run VapourSynth `mvtools` interpolation on `src` and write an H.264 MP4 atomically to `dst`."""
    validate_params(params)
    src_path: str = os.path.abspath(str(os.fspath(src)))
    dst_path: str = os.path.abspath(str(os.fspath(dst)))
    vs_exe: str = str(os.fspath(vapoursynth_python))
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"source video does not exist: {src_path}")
    if not os.path.isfile(vs_exe):
        raise FileNotFoundError(f"vapoursynth python executable not found: {vs_exe}")

    parent = os.path.dirname(dst_path)
    os.makedirs(parent, exist_ok=True)
    ffmpeg = media.tool("ffmpeg")
    script = build_vapoursynth_script(src_path, params)

    fd, tmp = tempfile.mkstemp(prefix=".interp-", suffix=".mp4", dir=parent)
    os.close(fd)
    vs_proc: subprocess.Popen[bytes] | None = None
    ff_proc: subprocess.Popen[bytes] | None = None
    # Spill VapourSynth stderr to a temp file rather than PIPE so verbose warnings on long clips can never
    # fill the ~64 KiB OS pipe buffer and deadlock `vs_proc` while `ff_proc.communicate()` is running.
    with tempfile.TemporaryFile() as vs_stderr_file:
        try:
            vs_proc = subprocess.Popen(  # noqa: S603 - controlled executable & generated script
                [vs_exe, "-c", script],
                stdout=subprocess.PIPE,
                stderr=vs_stderr_file,
            )
            vs_out = vs_proc.stdout
            if vs_out is None:  # pragma: no cover - PIPE always attached
                raise RuntimeError("failed to attach vapoursynth stdout pipe")
            ff_proc = subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
                [
                    ffmpeg,
                    "-y",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "yuv4mpegpipe",
                    "-i",
                    "-",
                    "-i",
                    src_path,
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0?",
                    "-c:v",
                    "libx264",
                    "-crf",
                    str(params.crf),
                    "-preset",
                    params.preset,
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "copy",
                    tmp,
                ],
                stdin=vs_out,
                stderr=subprocess.PIPE,
            )
            vs_out.close()
            _, ff_err = ff_proc.communicate(timeout=timeout_s)
            vs_rc = vs_proc.wait(timeout=30.0)
            vs_stderr_file.seek(0)
            vs_err = vs_stderr_file.read()
            if vs_rc != 0:
                raise RuntimeError(f"vapoursynth failed ({vs_rc}): {vs_err.decode(errors='replace').strip()[-300:]}")
            if ff_proc.returncode != 0:
                raise RuntimeError(
                    f"ffmpeg encode failed ({ff_proc.returncode}): {ff_err.decode(errors='replace').strip()[-300:]}"
                )
            os.replace(tmp, dst_path)
        except BaseException:
            for proc in (vs_proc, ff_proc):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    return dst_path
