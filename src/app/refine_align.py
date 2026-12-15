"""Pre-upscale aspect cropping, monotonic 1-to-1 frame alignment for `video-refine`, and 4K mastering scaling helpers.

Practical guards discovered when mastering mixed archival (interlaced 4:3 VHS) and modern (16:9) clips through
`strata-models` (`FlashVSR+ Turbo`, `video-refine`, `video-grain`, `colour-transfer`) and `strata_python.render`:

1. **Pre-upscale aspect crop (`plan_aspect_crop`)**:
   - `strata-models`' FlashVSR+ worker defaults to `engine_size=[1536, 1152]` (4:3). Feeding a 16:9 clip directly
     without changing `engine_size` squishes it horizontally (e.g. face `w/h` jumped `0.713 -> 0.867`) and causes
     horizontal double-exposure in `video-refine`.
   - Raising `engine_size` to `[2048, 1152]` (16:9) OOMs on 12 GB GPUs (RTX 3060) by ~240 MiB.
   - Cropping the 16:9 source to the target 4:3 aspect ratio around the subject's `cx` *before* FlashVSR+ solves all
     three: zero aspect squish, comfortably fits 12 GB VRAM, puts 100% of the upscaler's pixel budget into the kept
     region (~30% more detail on faces), and makes `video-refine` pixel-exact.

2. **Monotonic 1-to-1 frame alignment (`align_frame_indices`, `build_aligned_tape`)**:
   - Long interlaced VHS streams decoded with `bwdif` can drift by 2-6 frames relative to `FlashVSR+ Turbo`'s output
     (e.g. 2,239 raw `bwdif` frames vs 2,230 VSR frames over 44.6 s).
   - Running `video-refine` (`backproject`) in lockstep then projects raw frame `N` onto VSR frame `N+3..N+6`,
     creating offset ghosting/doubling on moving people and pans.
   - Aligning each VSR frame monotonically to its closest raw tape frame produces a lossless CFR tape matched 1-to-1
     to the upscale, eliminating ghosting while keeping full `video-refine` texture recovery.

3. **Resolution scaling for transitions & film grain (`scale_focus_sigma`, `scale_grain_size`)**:
   - `strata_python.render`'s `focus` transition `peak_sigma` is in output pixels, not normalised units: a value that
     reads clearly at 576p (`26.0`) looks 3.75x weaker at 4K (`2160p`) unless scaled linearly with frame height.
   - For 1080p-sized film grain on a 4K master, use `video-grain` `method="shaped"` with `size` scaled by
     `target_h / ref_h` (e.g. `0.8 * (2160 / 1080) = 1.6`, `strength=4.0`). Avoid `method="boolean"` with `size >= 2.0`
     at 4K — `boolean` expects `~0.4` at 1080p and turns `size=2.0` into visible white Poisson polka dots in shadows.

4. **Colour matching & look IDs (reference notes for callers)**:
   - When matching two clips under a strong creative look (e.g. `builtin:family-film-reversal`), neutralise both first
     with `colour-estimate`, then run `colour-transfer` (`method="mkl"`, `max_shift=22.0`) from the outlier clip onto
     the anchor clip *before* applying the shared look — `colour-set-match` alone can leave a cool modern clip visibly
     bluer than warm VHS skin tones.
   - `looks.resolve` requires the `"builtin:"` prefix (`"builtin:family-film-reversal"`, not `"family-film-reversal"`).
   - `strata_python.grade.Grade` is constructed with explicit fields (`Grade(black=..., white=..., gain=..., saturation=...)`),
     not `.from_json()`.
"""

from __future__ import annotations

import dataclasses
import math
import os
import subprocess
import tempfile

import numpy as np
from numpy.typing import NDArray
from strata_python import media

PROBE_W = 96
PROBE_H = 72
ALIGN_TIMEOUT_S = 600.0


@dataclasses.dataclass(frozen=True)
class AspectCropPlan:
    """Horizontal crop box on `(src_w, src_h)` matching a target aspect ratio, plus `cx` coordinate remap."""

    x: int
    y: int
    width: int
    height: int
    src_width: int
    src_height: int

    @property
    def ffmpeg_filter(self) -> str:
        return f"crop={self.width}:{self.height}:{self.x}:{self.y}"

    def remap_cx(self, cx: float) -> float:
        """Map a normalized horizontal center `cx` on the original frame into the cropped frame."""
        px = cx * self.src_width - self.x
        return round(min(1.0, max(0.0, px / self.width)), 4)

    def remap_cy(self, cy: float) -> float:
        """Map a normalized vertical center `cy` on the original frame into the cropped frame."""
        py = cy * self.src_height - self.y
        return round(min(1.0, max(0.0, py / self.height)), 4)


def plan_aspect_crop(
    src_w: int,
    src_h: int,
    target_w: int,
    target_h: int,
    *,
    center_x: float = 0.5,
    center_y: float = 0.5,
) -> AspectCropPlan:
    """Compute the largest even-pixel crop inside `(src_w, src_h)` matching `target_w:target_h`, centered near `(center_x, center_y)`."""
    if src_w < 2 or src_h < 2:
        raise ValueError("source dimensions must be >= 2 for even-pixel cropping")
    if target_w <= 0 or target_h <= 0:
        raise ValueError("target dimensions must be positive")
    if not (math.isfinite(center_x) and 0.0 <= center_x <= 1.0):
        raise ValueError(f"center_x must be in [0, 1], got {center_x!r}")
    if not (math.isfinite(center_y) and 0.0 <= center_y <= 1.0):
        raise ValueError(f"center_y must be in [0, 1], got {center_y!r}")

    src_ar = src_w / src_h
    tgt_ar = target_w / target_h
    if src_ar >= tgt_ar:
        crop_h = src_h // 2 * 2
        crop_w = min(src_w // 2 * 2, max(2, round(crop_h * tgt_ar / 2) * 2))
    else:
        crop_w = src_w // 2 * 2
        crop_h = min(src_h // 2 * 2, max(2, round(crop_w / tgt_ar / 2) * 2))

    raw_x = round(center_x * src_w - crop_w / 2.0)
    raw_y = round(center_y * src_h - crop_h / 2.0)
    x = max(0, min(src_w - crop_w, raw_x)) // 2 * 2
    y = max(0, min(src_h - crop_h, raw_y)) // 2 * 2
    return AspectCropPlan(x=x, y=y, width=crop_w, height=crop_h, src_width=src_w, src_height=src_h)


def align_frame_indices(
    vsr_frames: NDArray[np.float32],
    raw_frames: NDArray[np.float32],
    *,
    max_step: int = 4,
    repeat_penalty: float = 0.4,
) -> list[int]:
    """Return monotonic raw frame indices `j[i]` minimizing L1 difference against each `vsr_frames[i]`.

    Gotchas:
    - `repeat_penalty` (in 0-255 luma MAE units) breaks ties in favour of advancing `j` by +1 on static shots,
      while still allowing `j` to hold on the same raw frame when VSR genuinely emitted a duplicate or the raw
      stream had a dropped field.
    - `max_step=4` allows catching up over small 1-3 frame decoder skips without ever jumping across a scene cut.
    """
    n_v = int(vsr_frames.shape[0])
    n_r = int(raw_frames.shape[0])
    if n_v == 0 or n_r == 0:
        raise ValueError("vsr_frames and raw_frames must be non-empty")
    if max_step < 1:
        raise ValueError(f"max_step must be >= 1, got {max_step!r}")

    indices: list[int] = []
    j_cur = 0
    for i in range(n_v):
        lo = min(n_r - 1, max(0, j_cur))
        hi = min(n_r, lo + max_step)
        target = vsr_frames[i]
        best_j = lo
        best_score = float("inf")
        for jj in range(lo, hi):
            diff: NDArray[np.float32] = np.abs(target - raw_frames[jj])
            score = float(diff.mean())
            if jj == lo and i > 0:
                score += repeat_penalty
            if score < best_score:
                best_score = score
                best_j = jj
        indices.append(best_j)
        j_cur = best_j
    return indices


def _load_tiny_gray(path: str, vf: str) -> NDArray[np.float32]:
    exe = media.tool("ffmpeg")
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-i",
        path,
        "-vf",
        f"{vf},scale={PROBE_W}:{PROBE_H}",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=ALIGN_TIMEOUT_S, check=True)  # noqa: S603 - fixed argv
    raw_u8 = np.array(bytearray(proc.stdout), dtype=np.uint8)
    n_frames = raw_u8.size // (PROBE_W * PROBE_H)
    return raw_u8[: n_frames * PROBE_W * PROBE_H].reshape(n_frames, PROBE_H, PROBE_W).astype(np.float32)


def build_aligned_tape(
    raw_path: str | os.PathLike[str],
    vsr_path: str | os.PathLike[str],
    dst_path: str | os.PathLike[str],
    *,
    raw_vf: str = "bwdif=mode=1:parity=tff",
    width: int = 788,
    height: int = 576,
    fps: int = 50,
) -> tuple[str, list[int]]:
    """Decode `raw_path` through `raw_vf` and emit a lossless CFR MP4 aligned 1-to-1 with `vsr_path`'s frames."""
    if width <= 0 or height <= 0 or fps <= 0:
        raise ValueError("width, height, and fps must be positive")
    raw_s: str = os.path.abspath(str(os.fspath(raw_path)))
    vsr_s: str = os.path.abspath(str(os.fspath(vsr_path)))
    dst_s: str = os.path.abspath(str(os.fspath(dst_path)))

    raw_tiny = _load_tiny_gray(raw_s, raw_vf)
    vsr_tiny = _load_tiny_gray(vsr_s, "null")
    mapping = align_frame_indices(vsr_tiny, raw_tiny)

    parent = os.path.dirname(dst_s)
    os.makedirs(parent, exist_ok=True)
    exe = media.tool("ffmpeg")
    frame_bytes = width * height * 3

    fd, tmp = tempfile.mkstemp(prefix=".align-", suffix=".mp4", dir=parent)
    os.close(fd)
    dec: subprocess.Popen[bytes] | None = None
    enc: subprocess.Popen[bytes] | None = None
    try:
        dec = subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
            [
                exe,
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-i",
                raw_s,
                "-an",
                "-vf",
                f"{raw_vf},scale={width}:{height}:flags=lanczos",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            stdout=subprocess.PIPE,
        )
        enc = subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
            [
                exe,
                "-y",
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{width}x{height}",
                "-r",
                str(fps),
                "-i",
                "-",
                "-c:v",
                "libx264",
                "-qp",
                "0",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                tmp,
            ],
            stdin=subprocess.PIPE,
        )
        dec_out = dec.stdout
        enc_in = enc.stdin
        if dec_out is None or enc_in is None:  # pragma: no cover - PIPE always attached
            raise RuntimeError("failed to attach ffmpeg pipes")
        raw_idx = -1
        cur_buf = b""
        for target_j in mapping:
            while raw_idx < target_j:
                buf = dec_out.read(frame_bytes)
                if len(buf) < frame_bytes:
                    break
                cur_buf = buf
                raw_idx += 1
            if cur_buf:
                enc_in.write(cur_buf)
        enc_in.close()
        dec_out.close()
        dec.wait(timeout=30.0)
        if enc.wait(timeout=ALIGN_TIMEOUT_S) != 0:
            raise RuntimeError("ffmpeg encode of aligned tape failed")
        os.replace(tmp, dst_s)
    except BaseException:
        for proc in (dec, enc):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return dst_s, mapping


def scale_focus_sigma(ref_sigma: float, target_height: int, *, ref_height: int = 576) -> float:
    """Scale a `focus` transition's pixel `peak_sigma` linearly from `ref_height` (e.g. 576p) to `target_height`.

    `strata_python.render`'s `focus` transition interprets `peak_sigma` in output pixels; leaving a 576p value
    (e.g. 26.0) unchanged on a 2160p render makes the defocus 3.75x too subtle.
    """
    if not math.isfinite(ref_sigma) or ref_sigma <= 0.0:
        raise ValueError(f"ref_sigma must be positive and finite, got {ref_sigma!r}")
    if target_height <= 0 or ref_height <= 0:
        raise ValueError("target_height and ref_height must be positive")
    return round(ref_sigma * (target_height / ref_height), 1)


def scale_grain_size(target_height: int, *, ref_size: float = 0.8, ref_height: int = 1080) -> float:
    """Scale `video-grain` `method="shaped"` grain `size` so grain looks `ref_height`-sized on a `target_height` render.

    For 1080p-sized film grain on a 4K (2160p) render, `ref_size=0.8` yields `1.6` (with `strength=4.0`).
    Do NOT pass this size to `method="boolean"` — `boolean` expects ~0.4 at 1080p and creates white Poisson dots
    in shadows at `size >= 2.0`.
    """
    if not math.isfinite(ref_size) or ref_size <= 0.0:
        raise ValueError(f"ref_size must be positive and finite, got {ref_size!r}")
    if target_height <= 0 or ref_height <= 0:
        raise ValueError("target_height and ref_height must be positive")
    return round(ref_size * (target_height / ref_height), 2)
