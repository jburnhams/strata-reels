"""Green screen auto-cropping, Spatial IBK keying, despill/unmix, preview, and multi-lane alpha compositing (`greenscreen`).

Designed for real-world home/studio emerald or green screens with uneven lighting, fold lines, and 8-bit H.264 4:2:0
footage:
- **Temporal green-max clean plate (`temporal_green_max`)**: picks the greenest frame at each pixel across sampled
  moments of a shot so a subject standing against the screen edge does not split the detected cloth contour.
- **Largest connected cloth contour (`detect_screen_bounds`)**: excludes disconnected green clutter (e.g. plants or
  Christmas trees) while filling internal holes and returning both the outer garbage-matte bounding box and the
  maximal inscribed pure-green rectangle.
- **Spatial IBK + guided edge refinement (`key_frame`)**: inpaints a smooth local screen model at 1/8 resolution to
  cancel uneven lighting and wall crease grids without needing an empty clean plate, pairs a protected solid core matte
  with a linear soft edge matte for hair and motion blur, snaps transitions to sharp luma contours via a He et al.
  guided filter (eliminating 4x4 chroma compression blocks), and runs spill suppression plus additive screen unmixing
  on semi-transparent edges so bright backdrops do not gain dark halos.
- **Multi-lane compositing (`plan_greenscreen`, `render_greenscreen_timeline`)**: composites the top enabled video lane
  over either a named studio backdrop, a chosen project image/video (`background_source_id`), or the lower video lane
  underneath it, using a 4-worker thread pool that preserves frame order.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from typing import Any, Literal

import cv2
import numpy as np
from numpy.typing import NDArray
from sqlalchemy.orm import Session
from strata_python import files, media, mediatime
from strata_python.contracts import ApiModel

from app import projects, settings, sources, timeline_doc
from app.models import Project, Source

NAME = "greenscreen"
VERSION = 1
BACKGROUNDS: tuple[str, ...] = ("lower_lane", "checker", "sky", "light", "dark", "black", "white", "alpha")
ExportFormat = Literal["rgba_mov", "matte_mp4", "fg_mp4"]
EXPORT_FORMATS: tuple[str, ...] = ("rgba_mov", "matte_mp4", "fg_mp4")
_SLUG = re.compile(r"[^a-zA-Z0-9._-]+")

_cv2: Any = cv2  # cv2 ships partial/dynamic stubs under pyright strict
_np: Any = np  # numpy 2.x overloads have partially-unknown stub signatures under pyright strict

_DEFAULTS: dict[str, Any] = {
    "crop_x": 0.0,
    "crop_y": 0.0,
    "crop_w": 1.0,
    "crop_h": 1.0,
    "use_contour_matte": True,
    "crop_to_box": False,
    "screen_hue": -1.0,
    "softness": 0.5,
    "core_protect": 0.5,
    "edge_choke": 0.0,
    "edge_blur": 4,
    "despill": 1.0,
    "min_blob_px": 350,
    "keep_largest_only": True,
    "background": "lower_lane",
    "background_source_id": 0,
    "scale": 1.0,
    "offset_x": 0.0,
    "offset_y": 0.0,
}

SCHEMA: list[dict[str, object]] = [
    {
        "name": "crop_x",
        "label": "Crop left",
        "kind": "float",
        "default": 0.0,
        "min": 0.0,
        "max": 0.95,
        "step": 0.005,
        "unit": "",
        "choices": [],
        "help": "Left edge of the green screen garbage matte as a fraction of frame width.",
        "group": "Crop",
    },
    {
        "name": "crop_y",
        "label": "Crop top",
        "kind": "float",
        "default": 0.0,
        "min": 0.0,
        "max": 0.95,
        "step": 0.005,
        "unit": "",
        "choices": [],
        "help": "Top edge of the green screen garbage matte as a fraction of frame height.",
        "group": "Crop",
    },
    {
        "name": "crop_w",
        "label": "Crop width",
        "kind": "float",
        "default": 1.0,
        "min": 0.05,
        "max": 1.0,
        "step": 0.005,
        "unit": "",
        "choices": [],
        "help": "Width of the green screen garbage matte as a fraction of frame width.",
        "group": "Crop",
    },
    {
        "name": "crop_h",
        "label": "Crop height",
        "kind": "float",
        "default": 1.0,
        "min": 0.05,
        "max": 1.0,
        "step": 0.005,
        "unit": "",
        "choices": [],
        "help": "Height of the green screen garbage matte as a fraction of frame height.",
        "group": "Crop",
    },
    {
        "name": "use_contour_matte",
        "label": "Follow cloth contour",
        "kind": "bool",
        "default": True,
        "min": None,
        "max": None,
        "step": None,
        "unit": "",
        "choices": [],
        "help": "Mask out room clutter outside the detected green screen cloth polygon.",
        "group": "Crop",
    },
    {
        "name": "crop_to_box",
        "label": "Crop output to box",
        "kind": "bool",
        "default": False,
        "min": None,
        "max": None,
        "step": None,
        "unit": "",
        "choices": [],
        "help": "Zoom and crop the foreground pixels to the crop rectangle before compositing.",
        "group": "Crop",
    },
    {
        "name": "screen_hue",
        "label": "Screen hue",
        "kind": "float",
        "default": -1.0,
        "min": -1.0,
        "max": 180.0,
        "step": 0.5,
        "unit": "",
        "choices": [],
        "help": "OpenCV hue (0..180) of the screen cloth; -1 estimates it automatically per frame.",
        "group": "Key",
    },
    {
        "name": "softness",
        "label": "Edge softness",
        "kind": "float",
        "default": 0.5,
        "min": 0.0,
        "max": 1.0,
        "step": 0.05,
        "unit": "",
        "choices": [],
        "help": "Controls the width of the linear alpha ramp for hair and motion blur.",
        "group": "Key",
    },
    {
        "name": "core_protect",
        "label": "Core protection",
        "kind": "float",
        "default": 0.5,
        "min": 0.0,
        "max": 1.0,
        "step": 0.05,
        "unit": "",
        "choices": [],
        "help": "Higher values protect dark olive, navy and shadowed clothing from holes.",
        "group": "Key",
    },
    {
        "name": "edge_choke",
        "label": "Edge choke",
        "kind": "float",
        "default": 0.0,
        "min": -1.0,
        "max": 1.0,
        "step": 0.05,
        "unit": "",
        "choices": [],
        "help": "Negative expands the matte outward; positive tightens rims to remove dark fringes.",
        "group": "Key",
    },
    {
        "name": "edge_blur",
        "label": "Guided edge radius",
        "kind": "int",
        "default": 4,
        "min": 1,
        "max": 12,
        "step": 1,
        "unit": "px",
        "choices": [],
        "help": "Radius of the luma-guided filter used to snap edges off 4:2:0 compression blocks.",
        "group": "Key",
    },
    {
        "name": "despill",
        "label": "Despill strength",
        "kind": "float",
        "default": 1.0,
        "min": 0.0,
        "max": 1.5,
        "step": 0.05,
        "unit": "",
        "choices": [],
        "help": "Removes green bounce and unmixes residual screen color along semi-transparent edges.",
        "group": "Key",
    },
    {
        "name": "min_blob_px",
        "label": "Speckle threshold",
        "kind": "int",
        "default": 350,
        "min": 0,
        "max": 5000,
        "step": 25,
        "unit": "px",
        "choices": [],
        "help": "Removes isolated foreground islands smaller than this area (scaled relative to 1080p).",
        "group": "Key",
    },
    {
        "name": "keep_largest_only",
        "label": "Keep main subject only",
        "kind": "bool",
        "default": True,
        "min": None,
        "max": None,
        "step": None,
        "unit": "",
        "choices": [],
        "help": "Remove disconnected specks and background slivers not attached to the largest foreground subject.",
        "group": "Key",
    },
    {
        "name": "background",
        "label": "Background",
        "kind": "choice",
        "default": "lower_lane",
        "min": None,
        "max": None,
        "step": None,
        "unit": "",
        "choices": list(BACKGROUNDS),
        "help": "Backdrop placed behind the keyed subject when no background source is chosen.",
        "group": "Composite",
    },
    {
        "name": "background_source_id",
        "label": "Background source",
        "kind": "int",
        "default": 0,
        "min": 0,
        "max": 10_000_000,
        "step": 1,
        "unit": "",
        "choices": [],
        "help": "Optional project still image or video source ID to composite behind the subject (0 for none).",
        "group": "Composite",
    },
    {
        "name": "scale",
        "label": "Subject scale",
        "kind": "float",
        "default": 1.0,
        "min": 0.1,
        "max": 3.0,
        "step": 0.05,
        "unit": "x",
        "choices": [],
        "help": "Scale factor applied to the keyed foreground before compositing.",
        "group": "Composite",
    },
    {
        "name": "offset_x",
        "label": "Horizontal offset",
        "kind": "float",
        "default": 0.0,
        "min": -1.0,
        "max": 1.0,
        "step": 0.02,
        "unit": "",
        "choices": [],
        "help": "Horizontal shift as a fraction of output width.",
        "group": "Composite",
    },
    {
        "name": "offset_y",
        "label": "Vertical offset",
        "kind": "float",
        "default": 0.0,
        "min": -1.0,
        "max": 1.0,
        "step": 0.02,
        "unit": "",
        "choices": [],
        "help": "Vertical shift as a fraction of output height.",
        "group": "Composite",
    },
]

_SCHEMA_BY_NAME: dict[str, dict[str, Any]] = {str(s["name"]): s for s in SCHEMA}


@dataclasses.dataclass(frozen=True)
class ScreenBounds:
    """Detected cloth contour, bounding boxes (normalized `[x, y, w, h]`), and screen colour stats."""

    inscribed_rect: tuple[float, float, float, float]
    outer_rect: tuple[float, float, float, float]
    contour_mask: NDArray[np.uint8]
    screen_hue: float
    screen_rgb: tuple[int, int, int]
    luminance_stops: float
    green_median: float


class DetectScreenOut(ApiModel):
    """Result of auto-detecting the green screen across sampled frames of a shot."""

    inscribed_rect: list[float]
    outer_rect: list[float]
    screen_hue: float
    screen_hex: str
    luminance_stops: float
    green_median: float
    width: int
    height: int


class GreenScreenSegmentOut(ApiModel):
    """One contiguous slice of a timeline render covered by a foreground shot and optional green screen filter."""

    start: float
    end: float
    fg_shot_id: str
    fg_source_id: int
    fg_src_start: float
    bg_shot_id: str | None = None
    bg_source_id: int | None = None
    bg_src_start: float | None = None
    filter_id: str | None = None
    params: dict[str, Any] | None = None


class GreenScreenPlanOut(ApiModel):
    """Ordered compositing plan covering `[origin, origin + total)` of a timeline with active green screen filters."""

    segments: list[GreenScreenSegmentOut]


def validate_params(params: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize `greenscreen` filter params, filling defaults."""
    unknown = sorted(set(params) - set(_DEFAULTS))
    if unknown:
        raise ValueError(f"greenscreen has no setting {unknown[0]!r}")
    out: dict[str, Any] = dict(_DEFAULTS)
    for k, raw in params.items():
        spec = _SCHEMA_BY_NAME[k]
        kind = spec["kind"]
        if kind == "bool":
            if not isinstance(raw, bool):
                raise ValueError(f"greenscreen.{k} must be a boolean")
            out[k] = raw
        elif kind == "choice":
            choices: list[str] = [str(c) for c in spec["choices"]]
            if not isinstance(raw, str) or raw not in choices:
                raise ValueError(f"greenscreen.{k} must be one of {', '.join(choices)}")
            out[k] = raw
        elif kind == "int":
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError(f"greenscreen.{k} must be an integer")
            lo, hi = int(spec["min"]), int(spec["max"])
            if raw < lo or raw > hi:
                raise ValueError(f"greenscreen.{k} must be between {lo} and {hi}")
            out[k] = raw
        else:
            if isinstance(raw, bool) or not isinstance(raw, int | float) or not math.isfinite(float(raw)):
                raise ValueError(f"greenscreen.{k} must be a finite number")
            val = float(raw)
            lo_f, hi_f = float(spec["min"]), float(spec["max"])
            if val < lo_f or val > hi_f:
                raise ValueError(f"greenscreen.{k} must be between {lo_f} and {hi_f}")
            out[k] = val
    cx, cy, cw, ch = float(out["crop_x"]), float(out["crop_y"]), float(out["crop_w"]), float(out["crop_h"])
    if cx + cw > 1.0 + 1e-6:
        raise ValueError("greenscreen.crop_x + greenscreen.crop_w must be at most 1.0")
    if cy + ch > 1.0 + 1e-6:
        raise ValueError("greenscreen.crop_y + greenscreen.crop_h must be at most 1.0")
    out["crop_w"] = min(cw, 1.0 - cx)
    out["crop_h"] = min(ch, 1.0 - cy)
    return out


def _emerald_excess(rgb_f: NDArray[np.float32]) -> NDArray[np.float32]:
    """Blue-weighted green excess tuned so emerald screens stay strongly positive while blue socks/olive trousers stay low."""
    r = rgb_f[..., 0]
    g = rgb_f[..., 1]
    b = rgb_f[..., 2]
    ref = _np.maximum(0.65 * r + 0.35 * b, 0.85 * b)
    return g - ref


def temporal_green_max(frames: Sequence[NDArray[np.uint8]]) -> NDArray[np.uint8]:
    """Synthesize a clean screen plate by selecting, per pixel, the frame with highest emerald green excess."""
    if not frames:
        raise ValueError("temporal_green_max needs at least one frame")
    if len(frames) == 1:
        return frames[0].copy()
    h, w = frames[0].shape[:2]
    resized = [f if f.shape[:2] == (h, w) else _cv2.resize(f, (w, h), interpolation=_cv2.INTER_AREA) for f in frames]
    stack = _np.stack(resized, axis=0)
    excess = _emerald_excess(stack.astype(_np.float32))
    best_idx = _np.argmax(excess, axis=0)
    yy, xx = _np.indices((h, w))
    return _np.asarray(stack[best_idx, yy, xx], dtype=_np.uint8)


def _max_inscribed_rect(mask: NDArray[np.uint8]) -> tuple[int, int, int, int]:
    """Largest axis-aligned rectangle wholly inside a binary mask (histogram stack algorithm at 1/4 scale)."""
    h, w = mask.shape[:2]
    sw, sh = max(1, w // 4), max(1, h // 4)
    small = _cv2.resize(mask, (sw, sh), interpolation=_cv2.INTER_NEAREST)
    heights = [0] * sw
    best_area = 0
    best_rect = (0, 0, w, h)
    for y in range(sh):
        row = small[y]
        for x in range(sw):
            heights[x] = heights[x] + 1 if int(row[x]) > 0 else 0
        stack: list[tuple[int, int]] = []
        for x in range(sw + 1):
            cur = heights[x] if x < sw else 0
            start = x
            while stack and stack[-1][1] > cur:
                sx, sh_val = stack.pop()
                area = sh_val * (x - sx)
                if area > best_area:
                    best_area = area
                    x0 = sx * w // sw
                    y0 = (y - sh_val + 1) * h // sh
                    x1 = x * w // sw
                    y1 = (y + 1) * h // sh
                    best_rect = (x0, y0, x1, y1)
                start = sx
            stack.append((start, cur))
    return best_rect


def _rect_norm(x0: int, y0: int, x1: int, y1: int, w: int, h: int) -> tuple[float, float, float, float]:
    """Clamp pixel box `(x0, y0, x1, y1)` into normalized `(x, y, w, h)` rounded to 4 decimals."""
    nx0 = round(max(0.0, min(0.95, x0 / max(1, w))), 4)
    ny0 = round(max(0.0, min(0.95, y0 / max(1, h))), 4)
    nx1 = round(max(nx0 + 0.05, min(1.0, x1 / max(1, w))), 4)
    ny1 = round(max(ny0 + 0.05, min(1.0, y1 / max(1, h))), 4)
    nw = round(min(1.0 - nx0, nx1 - nx0), 4)
    nh = round(min(1.0 - ny0, ny1 - ny0), 4)
    return (nx0, ny0, nw, nh)


def detect_screen_bounds(rgb: NDArray[np.uint8]) -> ScreenBounds:
    """Detect the largest connected green screen cloth contour, inscribed pure-green rect, and colour/lighting stats."""
    h, w = rgb.shape[:2]
    hsv = _cv2.cvtColor(rgb, _cv2.COLOR_RGB2HSV)
    hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    f = rgb.astype(_np.float32)
    simple_ex = f[..., 1] - _np.maximum(f[..., 0], f[..., 2])
    mask = ((hue >= 42) & (hue <= 92) & (sat >= 55) & (val >= 25) & (simple_ex > 12)).astype(_np.uint8)
    k_close = _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (15, 15))
    k_open = _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (9, 9))
    mask = _cv2.morphologyEx(mask, _cv2.MORPH_CLOSE, k_close)
    mask = _cv2.morphologyEx(mask, _cv2.MORPH_OPEN, k_open)
    num, labels, stats, _ = _cv2.connectedComponentsWithStats(mask, connectivity=8)
    if num <= 1 or int(_np.max(stats[1:, _cv2.CC_STAT_AREA])) < max(16, (h * w) // 200):
        return ScreenBounds(
            inscribed_rect=(0.0, 0.0, 1.0, 1.0),
            outer_rect=(0.0, 0.0, 1.0, 1.0),
            contour_mask=_np.ones((h, w), dtype=_np.uint8),
            screen_hue=73.0,
            screen_rgb=(18, 94, 51),
            luminance_stops=0.0,
            green_median=0.0,
        )
    best = 1 + int(_np.argmax(stats[1:, _cv2.CC_STAT_AREA]))
    comp = (labels == best).astype(_np.uint8)
    contours, _ = _cv2.findContours(comp, _cv2.RETR_EXTERNAL, _cv2.CHAIN_APPROX_SIMPLE)
    filled = _np.zeros_like(comp)
    _cv2.drawContours(filled, contours, -1, 1, thickness=_cv2.FILLED)
    filled = _cv2.erode(filled, _np.ones((5, 5), dtype=_np.uint8))
    if not bool(_np.any(filled)):
        filled = comp
    ys, xs = _np.where(filled > 0)
    outer_px = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
    insc_px = _max_inscribed_rect(filled)
    inner = _cv2.erode(filled, _np.ones((11, 11), dtype=_np.uint8))
    sample_mask = inner if bool(_np.any(inner)) else filled
    pts = rgb[sample_mask > 0]
    med_rgb = _np.median(pts, axis=0)
    screen_rgb = (round(float(med_rgb[0])), round(float(med_rgb[1])), round(float(med_rgb[2])))
    screen_hue = round(float(_np.median(hue[sample_mask > 0])), 1)
    green_med = round(float(_np.median(pts[:, 1])) / 255.0, 4)
    lin = (pts.astype(_np.float32) / 255.0) ** 2.2
    luma = 0.2126 * lin[:, 0] + 0.7152 * lin[:, 1] + 0.0722 * lin[:, 2]
    p5 = float(_np.percentile(luma, 5))
    p95 = float(_np.percentile(luma, 95))
    stops = round(math.log2(max(p95, 1e-6) / max(p5, 1e-6)), 2)
    return ScreenBounds(
        inscribed_rect=_rect_norm(*insc_px, w, h),
        outer_rect=_rect_norm(*outer_px, w, h),
        contour_mask=_np.asarray(filled, dtype=_np.uint8),
        screen_hue=screen_hue,
        screen_rgb=screen_rgb,
        luminance_stops=stops,
        green_median=green_med,
    )


def guided_filter_gray(
    guide_rgb: NDArray[np.uint8], src: NDArray[np.float32], radius: int = 4, eps: float = 0.002
) -> NDArray[np.float32]:
    """Fast He et al. box-filter guided filter using grayscale luma to snap alpha edges off 4:2:0 chroma blocks."""
    guide = _cv2.cvtColor(guide_rgb, _cv2.COLOR_RGB2GRAY).astype(_np.float32) / 255.0
    p = src.astype(_np.float32)
    r = max(1, int(radius))
    k = (2 * r + 1, 2 * r + 1)
    mean_i = _cv2.boxFilter(guide, -1, k)
    mean_p = _cv2.boxFilter(p, -1, k)
    mean_ip = _cv2.boxFilter(guide * p, -1, k)
    cov_ip = mean_ip - mean_i * mean_p
    mean_ii = _cv2.boxFilter(guide * guide, -1, k)
    var_i = mean_ii - mean_i * mean_i
    a = cov_ip / (var_i + eps)
    b = mean_p - a * mean_i
    mean_a = _cv2.boxFilter(a, -1, k)
    mean_b = _cv2.boxFilter(b, -1, k)
    return _np.asarray(_np.clip(mean_a * guide + mean_b, 0.0, 1.0), dtype=_np.float32)


def despill_and_unmix(
    rgb_f: NDArray[np.float32],
    alpha: NDArray[np.float32],
    screen_map: NDArray[np.float32],
    strength: float = 1.0,
) -> NDArray[np.float32]:
    """Suppress green bounce without pushing magenta, and unmix residual despilled screen colour on semi-transparent edges."""
    if strength <= 0.0:
        return _np.asarray(_np.clip(rgb_f, 0.0, 255.0), dtype=_np.float32)
    r, g, b = rgb_f[..., 0], rgb_f[..., 1], rgb_f[..., 2]
    lim = 0.60 * _np.maximum(r, b) + 0.40 * (0.5 * r + 0.5 * b)
    spill = _np.maximum(0.0, g - lim)
    fg = rgb_f.copy()
    fg[..., 1] = g - spill * strength
    fg[..., 0] = r + spill * 0.10 * strength
    fg[..., 2] = b + spill * 0.10 * strength

    sr, sg, sb = screen_map[..., 0], screen_map[..., 1], screen_map[..., 2]
    slim = 0.60 * _np.maximum(sr, sb) + 0.40 * (0.5 * sr + 0.5 * sb)
    sspill = _np.maximum(0.0, sg - slim)
    s_desp = screen_map.copy()
    s_desp[..., 1] = sg - sspill * strength
    s_desp[..., 0] = sr + sspill * 0.10 * strength
    s_desp[..., 2] = sb + sspill * 0.10 * strength

    a3 = alpha[..., None]
    a_safe = _np.maximum(a3, 0.25)
    unmixed = (fg - (1.0 - a3) * s_desp) / a_safe
    unmix_w = _np.clip((alpha - 0.08) / 0.20, 0.0, 1.0) * _np.clip((0.99 - alpha) / 0.15, 0.0, 1.0)
    out = fg * (1.0 - unmix_w[..., None]) + _np.clip(unmixed, 0.0, 255.0) * unmix_w[..., None]
    return _np.asarray(_np.clip(out, 0.0, 255.0), dtype=_np.float32)


def keep_largest_component(alpha: NDArray[np.float32], *, threshold: float = 0.02) -> NDArray[np.float32]:
    """Keep only the single largest 8-connected foreground component while preserving soft attached edge alpha."""
    bw = (alpha > threshold).astype(_np.uint8)
    num, labels, stats, _ = _cv2.connectedComponentsWithStats(bw, connectivity=8)
    if num <= 1:
        return _np.zeros_like(alpha, dtype=_np.float32)
    best = 1 + int(_np.argmax(stats[1:, _cv2.CC_STAT_AREA]))
    return _np.asarray(_np.where(labels == best, alpha, 0.0), dtype=_np.float32)


def _crop_pixel_box(w: int, h: int, p: dict[str, Any]) -> tuple[int, int, int, int]:
    cx, cy, cw, ch = float(p["crop_x"]), float(p["crop_y"]), float(p["crop_w"]), float(p["crop_h"])
    x0 = max(0, min(w - 2, round(cx * w)))
    y0 = max(0, min(h - 2, round(cy * h)))
    x1 = max(x0 + 2, min(w, round((cx + cw) * w)))
    y1 = max(y0 + 2, min(h, round((cy + ch) * h)))
    return x0, y0, x1, y1


def key_frame(
    rgb: NDArray[np.uint8],
    params: dict[str, Any] | None = None,
    *,
    contour_mask: NDArray[np.uint8] | None = None,
) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
    """Run Spatial IBK keying, garbage-matte clipping, luma-guided edge refinement, and despill/unmix on one RGB frame."""
    p = validate_params(params or {})
    h_orig, w_orig = rgb.shape[:2]
    x0, y0, x1, y1 = _crop_pixel_box(w_orig, h_orig, p)

    if bool(p["crop_to_box"]):
        work_rgb = rgb[y0:y1, x0:x1]
        if contour_mask is not None:
            cm_full = (
                contour_mask
                if contour_mask.shape[:2] == (h_orig, w_orig)
                else _cv2.resize(contour_mask, (w_orig, h_orig), interpolation=_cv2.INTER_NEAREST)
            )
            gmatte = (cm_full[y0:y1, x0:x1] > 0).astype(_np.uint8) if bool(p["use_contour_matte"]) else None
        else:
            gmatte = None
    else:
        work_rgb = rgb
        box_mask = _np.zeros((h_orig, w_orig), dtype=_np.uint8)
        box_mask[y0:y1, x0:x1] = 1
        if contour_mask is not None and bool(p["use_contour_matte"]):
            cm_full = (
                contour_mask
                if contour_mask.shape[:2] == (h_orig, w_orig)
                else _cv2.resize(contour_mask, (w_orig, h_orig), interpolation=_cv2.INTER_NEAREST)
            )
            gmatte = ((cm_full > 0) & (box_mask > 0)).astype(_np.uint8)
        else:
            gmatte = box_mask

    h, w = work_rgb.shape[:2]
    f = work_rgb.astype(_np.float32)
    g = f[..., 1]
    hsv = _cv2.cvtColor(work_rgb, _cv2.COLOR_RGB2HSV)
    hue = hsv[..., 0].astype(_np.float32)
    sat = hsv[..., 1].astype(_np.float32)
    ex = _emerald_excess(f)
    rel = ex / _np.maximum(g + 10.0, 18.0)

    screen_hue_p = float(p["screen_hue"])
    if screen_hue_p >= 0.0:
        h_med = screen_hue_p
    else:
        green_cand = (hue >= 45.0) & (hue <= 95.0) & (sat >= 100.0) & (rel > 0.30)
        if gmatte is not None:
            green_cand = green_cand & (gmatte > 0)
        h_med = float(_np.median(hue[green_cand])) if bool(_np.any(green_cand)) else 73.0

    hue_dist = _np.abs(hue - h_med)
    sure_bg = (hue_dist < 14.0) & (sat > 110.0) & (rel > 0.35)
    if gmatte is not None:
        sure_bg = sure_bg & (gmatte > 0)

    if bool(_np.any(sure_bg)):
        sw, sh = max(16, w // 8), max(16, h // 8)
        small_rgb = _cv2.resize(work_rgb, (sw, sh), interpolation=_cv2.INTER_AREA)
        small_hole = (_cv2.resize(sure_bg.astype(_np.uint8), (sw, sh), interpolation=_cv2.INTER_NEAREST) == 0).astype(
            _np.uint8
        )
        inpainted = _cv2.inpaint(small_rgb, small_hole, 15, _cv2.INPAINT_TELEA)
        inpainted = _cv2.GaussianBlur(inpainted, (15, 15), 5.0)
        screen_map = _cv2.resize(inpainted, (w, h), interpolation=_cv2.INTER_LINEAR).astype(_np.float32)
    else:
        screen_map = _np.full_like(f, (18.0, 94.0, 51.0), dtype=_np.float32)

    ex_scr = _np.maximum(_emerald_excess(screen_map), 18.0)
    ibk_g = ex / ex_scr

    softness = float(p["softness"])
    core_protect = float(p["core_protect"])
    edge_choke = float(p["edge_choke"])

    # Soft edge ramp: wider with `softness`, shifted linearly by `edge_choke` (positive tightens edges).
    soft_lo = 0.24 - 0.16 * softness - 0.12 * edge_choke
    soft_hi = 0.62 + 0.32 * softness - 0.12 * edge_choke
    soft_span = max(0.08, soft_hi - soft_lo)
    soft_hue = _np.clip(1.0 - _np.maximum(0.0, hue_dist - 18.0) / 22.0, 0.0, 1.0)
    soft_sat = _np.clip((sat - 22.0) / 55.0, 0.0, 1.0)
    soft_score = _np.maximum(ibk_g, rel / 0.54) * soft_hue * soft_sat
    edge_alpha = 1.0 - _np.clip((soft_score - soft_lo) / soft_span, 0.0, 1.0)

    # Core foreground protection: higher `core_protect` raises threshold & tightens hue/sat gates.
    core_thresh = 0.32 + 0.26 * core_protect - 0.08 * edge_choke
    core_hue = _np.clip(1.0 - _np.maximum(0.0, hue_dist - 14.0) / 12.0, 0.0, 1.0)
    core_sat = _np.clip((sat - (35.0 + 30.0 * core_protect)) / 60.0, 0.0, 1.0)
    core_score = _np.maximum(ibk_g * 0.9, rel / 0.48) * core_hue * core_sat
    core_raw = (core_score < core_thresh).astype(_np.uint8)
    if gmatte is not None:
        core_raw = core_raw * gmatte

    area_scale = (w_orig * h_orig) / float(1920 * 1080)
    min_area = round(int(p["min_blob_px"]) * area_scale)
    if min_area > 0:
        num, labels, stats, _ = _cv2.connectedComponentsWithStats(core_raw, connectivity=8)
        keep = _np.zeros_like(core_raw)
        for i in range(1, num):
            if int(stats[i, _cv2.CC_STAT_AREA]) >= min_area:
                keep[labels == i] = 1
    else:
        keep = core_raw
    if bool(p["keep_largest_only"]):
        num_k, labels_k, stats_k, _ = _cv2.connectedComponentsWithStats(keep, connectivity=8)
        if num_k > 1:
            best_k = 1 + int(_np.argmax(stats_k[1:, _cv2.CC_STAT_AREA]))
            keep = (labels_k == best_k).astype(_np.uint8)

    keep = _cv2.morphologyEx(keep, _cv2.MORPH_CLOSE, _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (9, 9)))
    sure_fg = _cv2.erode(keep, _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (7, 7)))
    edge_band = _cv2.dilate(keep, _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (29, 29)))

    alpha = _np.where(sure_fg > 0, 1.0, edge_alpha * edge_band.astype(_np.float32)).astype(_np.float32)
    alpha_gf = guided_filter_gray(work_rgb, alpha, radius=int(p["edge_blur"]), eps=0.002)
    far_bg = _cv2.dilate(keep, _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (33, 33))) == 0
    alpha = _np.where(sure_fg > 0, 1.0, _np.where(far_bg, 0.0, alpha_gf)).astype(_np.float32)
    alpha = _np.clip((alpha - 0.03) / 0.94, 0.0, 1.0).astype(_np.float32)
    if gmatte is not None:
        alpha = alpha * gmatte.astype(_np.float32)
    if bool(p["keep_largest_only"]):
        alpha = keep_largest_component(alpha, threshold=0.02)

    fg = despill_and_unmix(f, alpha, screen_map, strength=float(p["despill"]))
    return _np.asarray(fg, dtype=_np.float32), _np.asarray(alpha, dtype=_np.float32)


def make_backdrop(h: int, w: int, kind: str) -> NDArray[np.float32]:
    """Generate a named studio backdrop `(h, w, 3)` float32 RGB in `0..255`."""
    if kind == "black":
        return _np.zeros((h, w, 3), dtype=_np.float32)
    if kind == "white":
        return _np.full((h, w, 3), 255.0, dtype=_np.float32)
    if kind == "light":
        return _np.full((h, w, 3), (235.0, 232.0, 224.0), dtype=_np.float32)
    if kind == "dark":
        return _np.full((h, w, 3), (26.0, 28.0, 34.0), dtype=_np.float32)
    if kind == "sky":
        y = _np.linspace(0.0, 1.0, h, dtype=_np.float32)[:, None]
        bg = _np.zeros((h, w, 3), dtype=_np.float32)
        bg[..., 0] = 115.0 + 115.0 * y
        bg[..., 1] = 170.0 + 60.0 * y
        bg[..., 2] = 235.0 - 30.0 * y
        return bg
    # "checker" (and fallback for "lower_lane" when no lower track exists)
    tile = max(12, min(h, w) // 24)
    cy = (_np.arange(h) // tile)[:, None]
    cx = (_np.arange(w) // tile)[None, :]
    odd = ((cx + cy) % 2 == 0).astype(_np.float32)
    light = _np.array((214.0, 214.0, 218.0), dtype=_np.float32)
    dark = _np.array((170.0, 170.0, 176.0), dtype=_np.float32)
    return _np.asarray(odd[..., None] * light + (1.0 - odd[..., None]) * dark, dtype=_np.float32)


def fit_cover(img: NDArray[np.uint8], h: int, w: int) -> NDArray[np.float32]:
    """Scale and center-crop an RGB image/frame to fill `(h, w)` completely with no distortion."""
    ih, iw = img.shape[:2]
    scale = max(w / max(1, iw), h / max(1, ih))
    rw = max(w, round(iw * scale))
    rh = max(h, round(ih * scale))
    interp = _cv2.INTER_AREA if scale < 1.0 else _cv2.INTER_LINEAR
    resized = _cv2.resize(img, (rw, rh), interpolation=interp)
    sx = max(0, (rw - w) // 2)
    sy = max(0, (rh - h) // 2)
    return _np.asarray(resized[sy : sy + h, sx : sx + w].astype(_np.float32), dtype=_np.float32)


def composite_frame(
    fg: NDArray[np.float32],
    alpha: NDArray[np.float32],
    bg: NDArray[np.float32],
    *,
    scale: float = 1.0,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    alpha_only: bool = False,
) -> NDArray[np.uint8]:
    """Fit keyed `(fg, alpha)` inside `bg`'s shape with `scale` and normalized offset, then alpha-blend or show alpha."""
    bh, bw = bg.shape[:2]
    fh, fw = fg.shape[:2]
    fit_s = min(bw / max(1, fw), bh / max(1, fh)) * max(0.05, float(scale))
    tw = max(1, round(fw * fit_s))
    th = max(1, round(fh * fit_s))
    interp = _cv2.INTER_AREA if fit_s < 1.0 else _cv2.INTER_LINEAR
    fg_r = _cv2.resize(fg, (tw, th), interpolation=interp)
    a_r = _cv2.resize(alpha, (tw, th), interpolation=interp)

    cx = bw / 2.0 + float(offset_x) * bw
    cy = bh / 2.0 + float(offset_y) * bh
    dx0 = round(cx - tw / 2.0)
    dy0 = round(cy - th / 2.0)
    dx1 = dx0 + tw
    dy1 = dy0 + th

    vx0, vy0 = max(0, dx0), max(0, dy0)
    vx1, vy1 = min(bw, dx1), min(bh, dy1)

    full_a = _np.zeros((bh, bw), dtype=_np.float32)
    full_fg = _np.zeros((bh, bw, 3), dtype=_np.float32)
    if vx1 > vx0 and vy1 > vy0:
        sx0, sy0 = vx0 - dx0, vy0 - dy0
        sx1, sy1 = sx0 + (vx1 - vx0), sy0 + (vy1 - vy0)
        full_a[vy0:vy1, vx0:vx1] = _np.clip(a_r[sy0:sy1, sx0:sx1], 0.0, 1.0)
        full_fg[vy0:vy1, vx0:vx1] = fg_r[sy0:sy1, sx0:sx1]

    if alpha_only:
        gray = _np.clip(full_a * 255.0, 0.0, 255.0).astype(_np.uint8)
        return _np.asarray(_np.repeat(gray[..., None], 3, axis=-1), dtype=_np.uint8)
    out = full_fg * full_a[..., None] + bg * (1.0 - full_a[..., None])
    return _np.asarray(_np.clip(out, 0.0, 255.0).astype(_np.uint8), dtype=_np.uint8)


def _sample_video_frame(path: str, ts_s: float, max_width: int = 960) -> NDArray[np.uint8]:
    """Decode one RGB frame from a video at `ts_s` seconds, capped at `max_width`."""
    exe = media.tool("ffmpeg")
    vf = f"scale='min({int(max_width)},iw)':-2:flags=area"
    proc = subprocess.run(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, ts_s):.4f}",
            "-i",
            path,
            "-frames:v",
            "1",
            "-vf",
            vf,
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "pipe:1",
        ],
        check=True,
        capture_output=True,
    )
    arr = _np.frombuffer(proc.stdout, dtype=_np.uint8)
    bgr = _cv2.imdecode(arr, _cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError(f"could not decode a video frame at {ts_s:.2f}s")
    return _np.asarray(_cv2.cvtColor(bgr, _cv2.COLOR_BGR2RGB), dtype=_np.uint8)


def _load_image_rgb(path: str) -> NDArray[np.uint8]:
    bgr = _cv2.imread(path, _cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError(f"could not read image {os.path.basename(path)}")
    return _np.asarray(_cv2.cvtColor(bgr, _cv2.COLOR_BGR2RGB), dtype=_np.uint8)


def _cache_dir() -> str:
    d = os.path.join(settings.SETTINGS.home(), "derived", NAME)
    os.makedirs(d, exist_ok=True)
    return d


def _mask_cache_key(source: Source, start_s: float, end_s: float) -> str:
    ident = source.sha256 or source.fingerprint
    raw = json.dumps({"src": ident, "start": round(start_s, 3), "end": round(end_s, 3), "v": VERSION}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _bounds_out(bounds: ScreenBounds, width: int, height: int) -> DetectScreenOut:
    r, g, b = bounds.screen_rgb
    return DetectScreenOut(
        inscribed_rect=list(bounds.inscribed_rect),
        outer_rect=list(bounds.outer_rect),
        screen_hue=bounds.screen_hue,
        screen_hex=f"#{r:02x}{g:02x}{b:02x}",
        luminance_stops=bounds.luminance_stops,
        green_median=bounds.green_median,
        width=width,
        height=height,
    )


def cached_contour_mask(
    source: Source, start_s: float, end_s: float, *, count: int = 8
) -> tuple[NDArray[np.uint8], DetectScreenOut]:
    """Compute (or load from cache) the temporal green-max contour mask and stats for `[start_s, end_s)` of `source`."""
    key = _mask_cache_key(source, start_s, end_s)
    cdir = _cache_dir()
    png_path = os.path.join(cdir, f"{key}.png")
    json_path = os.path.join(cdir, f"{key}.json")
    if os.path.isfile(png_path) and os.path.isfile(json_path):
        mask = _cv2.imread(png_path, _cv2.IMREAD_GRAYSCALE)
        if mask is not None:
            with open(json_path, encoding="utf-8") as fh:
                meta = json.loads(fh.read())
            return _np.asarray((mask > 127).astype(_np.uint8), dtype=_np.uint8), DetectScreenOut(**meta)

    span = max(0.0, end_s - start_s)
    n = max(1, count) if span > 0.25 else 1
    times = [start_s + span * (i + 0.5) / n for i in range(n)] if n > 1 else [max(0.0, start_s + span * 0.5)]
    frames: list[NDArray[np.uint8]] = []
    for ts in times:
        try:
            frames.append(_sample_video_frame(source.path, ts, max_width=960))
        except ValueError:
            continue
    if not frames:
        raise ValueError(f"could not read any video frames from {source.name}")
    plate = temporal_green_max(frames)
    bounds = detect_screen_bounds(plate)
    probe = media.Probe.from_json(source.path, source.probe)
    w = int(probe.video.width) if probe.video and probe.video.width else int(plate.shape[1])
    h = int(probe.video.height) if probe.video and probe.video.height else int(plate.shape[0])
    out = _bounds_out(bounds, w, h)
    _cv2.imwrite(png_path, (bounds.contour_mask * 255).astype(_np.uint8))
    files.write_json_atomic(json_path, out.model_dump(mode="json"))
    return bounds.contour_mask, out


def shot_for_filter(doc: dict[str, Any], filter_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Find a `greenscreen` filter and the enabled video shot it applies to."""
    flt = next((f for f in doc.get("filters") or () if f["id"] == filter_id), None)
    if flt is None:
        raise KeyError(f"there is no filter {filter_id} on the timeline")
    if flt.get("kind") != NAME:
        raise ValueError(f"filter {filter_id} is a {flt.get('kind')}, not a {NAME} filter")
    attach = flt.get("attach")
    if attach is not None:
        shot = timeline_doc.by_id(doc, str(attach["shot"]))
        return flt, shot
    at = mediatime.rational(flt["at"])
    covering = [
        s
        for s in doc.get("shots") or ()
        if timeline_doc.shot_domain(s) == "video"
        and not s.get("video_mute")
        and mediatime.rational(s["at"])
        <= at
        < mediatime.rational(s["at"]) + mediatime.rational(s["end"]) - mediatime.rational(s["start"])
    ]
    if not covering:
        raise ValueError("there is no enabled video shot under this green screen filter")
    winner = min(covering, key=lambda s: (timeline_doc.shot_lane(s), s["id"]))
    return flt, winner


def _shot_file_span(source: Source, shot: dict[str, Any]) -> tuple[float, float]:
    clip_off, _ = sources.clip_exact_bounds(source)
    start_s = float(mediatime.rational(shot["start"]) + clip_off)
    end_s = float(mediatime.rational(shot["end"]) + clip_off)
    return start_s, end_s


def detect_for_filter(db: Session, project: Project, filter_id: str) -> DetectScreenOut:
    """Detect green screen bounds and lighting diagnostics for the shot under `filter_id`."""
    from app import timelines

    doc = timelines.get(db, project).doc
    _, shot = shot_for_filter(doc, filter_id)
    source = db.get(Source, int(shot["source_id"]))
    if source is None:
        raise KeyError(f"source {shot['source_id']} is gone")
    start_s, end_s = _shot_file_span(source, shot)
    _, out = cached_contour_mask(source, start_s, end_s)
    return out


def _bg_source_for_project(db: Session, project: Project, source_id: int) -> Source | None:
    if source_id <= 0:
        return None
    for m in projects.members(db, project):
        if m.id == source_id:
            return m
    raise KeyError(f"background source {source_id} is not in the project")


def _visible_video_stack(doc: dict[str, Any], t: Fraction) -> list[dict[str, Any]]:
    """Enabled video shots covering timeline instant `t`, ordered from top-most (lowest lane) downward."""
    covering = [
        s
        for s in doc.get("shots") or ()
        if timeline_doc.shot_domain(s) == "video"
        and not s.get("video_mute")
        and mediatime.rational(s["at"])
        <= t
        < mediatime.rational(s["at"]) + mediatime.rational(s["end"]) - mediatime.rational(s["start"])
    ]
    return sorted(covering, key=lambda s: (timeline_doc.shot_lane(s), s["id"]))


def _encode_jpeg(rgb: NDArray[np.uint8], quality: int = 86) -> bytes:
    bgr = _cv2.cvtColor(rgb, _cv2.COLOR_RGB2BGR)
    ok, buf = _cv2.imencode(".jpg", bgr, [_cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError("failed to encode preview JPEG")
    return bytes(buf.tobytes())


def preview_frame(
    db: Session,
    project: Project,
    filter_id: str,
    *,
    at: float | None = None,
    view: Literal["composite", "alpha"] = "composite",
) -> bytes:
    """Render a single keyed JPEG preview frame for `filter_id` at timeline time `at`."""
    from app import timelines

    doc = timelines.get(db, project).doc
    flt, shot = shot_for_filter(doc, filter_id)
    p = validate_params(flt.get("params") or {})
    source = db.get(Source, int(shot["source_id"]))
    if source is None:
        raise KeyError(f"source {shot['source_id']} is gone")

    flt_at = float(mediatime.rational(flt["at"]))
    flt_len = float(mediatime.rational(flt["length"]))
    shot_at = float(mediatime.rational(shot["at"]))
    shot_start = float(mediatime.rational(shot["start"]))
    shot_end = float(mediatime.rational(shot["end"]))
    tl_t = flt_at + flt_len * 0.5 if at is None else at
    tl_t = max(shot_at, min(shot_at + (shot_end - shot_start) - 0.04, tl_t))
    clip_off, _ = sources.clip_exact_bounds(source)
    src_t = shot_start + (tl_t - shot_at) + float(clip_off)

    fg_raw = _sample_video_frame(source.path, src_t, max_width=1280)
    contour: NDArray[np.uint8] | None = None
    if bool(p["use_contour_matte"]):
        s0, s1 = _shot_file_span(source, shot)
        contour, _ = cached_contour_mask(source, s0, s1)
    fg, alpha = key_frame(fg_raw, p, contour_mask=contour)

    bg_kind = str(p["background"])
    alpha_only = view == "alpha" or bg_kind == "alpha"
    out_h, out_w = fg_raw.shape[:2]
    if alpha_only:
        bg = _np.zeros((out_h, out_w, 3), dtype=_np.float32)
    else:
        bg_src = _bg_source_for_project(db, project, int(p["background_source_id"]))
        if bg_src is not None:
            if sources.kind(bg_src) == "image":
                bg = fit_cover(_load_image_rgb(bg_src.path), out_h, out_w)
            else:
                bg_off, _ = sources.clip_exact_bounds(bg_src)
                bg_rel = max(0.0, tl_t - flt_at)
                if bg_src.duration and bg_src.duration > 0:
                    bg_rel = bg_rel % float(bg_src.duration)
                bg = fit_cover(_sample_video_frame(bg_src.path, float(bg_off) + bg_rel, max_width=1280), out_h, out_w)
        elif bg_kind == "lower_lane":
            stack = _visible_video_stack(doc, Fraction(str(round(tl_t, 4))))
            lower = stack[1] if len(stack) >= 2 else None
            if lower is not None:
                l_src = db.get(Source, int(lower["source_id"]))
                if l_src is not None:
                    l_off, _ = sources.clip_exact_bounds(l_src)
                    l_t = (
                        float(mediatime.rational(lower["start"]))
                        + (tl_t - float(mediatime.rational(lower["at"])))
                        + float(l_off)
                    )
                    bg = fit_cover(_sample_video_frame(l_src.path, l_t, max_width=1280), out_h, out_w)
                else:
                    bg = make_backdrop(out_h, out_w, "checker")
            else:
                bg = make_backdrop(out_h, out_w, "checker")
        else:
            bg = make_backdrop(out_h, out_w, bg_kind)

    comp = composite_frame(
        fg,
        alpha,
        bg,
        scale=float(p["scale"]),
        offset_x=float(p["offset_x"]),
        offset_y=float(p["offset_y"]),
        alpha_only=alpha_only,
    )
    return _encode_jpeg(comp)


def _export_cache_key(source: Source, start_s: float, end_s: float, params: dict[str, Any], fmt: str) -> str:
    ident = source.sha256 or source.fingerprint
    raw = json.dumps(
        {
            "src": ident,
            "start": round(start_s, 4),
            "end": round(end_s, 4),
            "params": params,
            "fmt": fmt,
            "v": VERSION,
        },
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _slug(text: str) -> str:
    return _SLUG.sub("-", text).strip("-.") or "clip"


def _encode_export_frame(
    fg_arr: NDArray[np.float32],
    a_arr: NDArray[np.float32],
    *,
    out_w: int,
    out_h: int,
    fmt: ExportFormat,
) -> bytes:
    fg_c = fg_arr[:out_h, :out_w]
    a_c = _np.clip(a_arr[:out_h, :out_w], 0.0, 1.0)
    if fmt == "rgba_mov":
        a_u8 = _np.round(a_c * 255.0).astype(_np.uint8)
        rgb_u8 = _np.clip(fg_c, 0.0, 255.0).astype(_np.uint8)
        rgb_u8[a_u8 == 0] = 0
        return bytes(_np.dstack([rgb_u8, a_u8]).tobytes())
    if fmt == "matte_mp4":
        a_u8 = _np.round(a_c * 255.0).astype(_np.uint8)
        return bytes(_np.repeat(a_u8[..., None], 3, axis=-1).tobytes())
    comp = _np.clip(fg_c * a_c[..., None] + 128.0 * (1.0 - a_c[..., None]), 0.0, 255.0).astype(_np.uint8)
    return bytes(comp.tobytes())


def export_clip(
    db: Session,
    project: Project,
    filter_id: str,
    *,
    fmt: ExportFormat = "rgba_mov",
) -> tuple[str, str, str]:
    """Export the keyed filter span at native resolution as ProRes 4444 RGBA (`.mov`), alpha matte (`.mp4`), or despilled foreground on grey (`.mp4`)."""
    from app import timelines

    if fmt not in EXPORT_FORMATS:
        raise ValueError(f"unsupported export format {fmt!r}; expected one of {', '.join(EXPORT_FORMATS)}")
    doc = timelines.get(db, project).doc
    flt, shot = shot_for_filter(doc, filter_id)
    p = validate_params(flt.get("params") or {})
    source = db.get(Source, int(shot["source_id"]))
    if source is None:
        raise KeyError(f"source {shot['source_id']} is gone")

    probe = media.Probe.from_json(source.path, source.probe)
    if probe.video is None or not probe.video.width or not probe.video.height:
        raise ValueError(f"{source.name} has no video dimensions")
    src_w = max(2, int(probe.video.width) // 2 * 2)
    src_h = max(2, int(probe.video.height) // 2 * 2)
    rate = sources.video_rate(source)
    fps = float(rate.fps) if rate is not None else 25.0

    flt_at = mediatime.rational(flt["at"])
    flt_end = flt_at + mediatime.rational(flt["length"])
    shot_at = mediatime.rational(shot["at"])
    shot_start = mediatime.rational(shot["start"])
    shot_end = mediatime.rational(shot["end"])
    shot_tl_end = shot_at + (shot_end - shot_start)
    tl_lo = max(flt_at, shot_at)
    tl_hi = min(flt_end, shot_tl_end)
    if tl_hi <= tl_lo:
        raise ValueError("green screen filter does not overlap its video shot")

    clip_off, _ = sources.clip_exact_bounds(source)
    src_start = float(shot_start + (tl_lo - shot_at) + clip_off)
    src_end = float(shot_start + (tl_hi - shot_at) + clip_off)
    dur = max(1.0 / fps, src_end - src_start)
    frames = max(1, round(dur * fps))

    if bool(p["crop_to_box"]):
        x0, y0, x1, y1 = _crop_pixel_box(src_w, src_h, p)
        out_w = max(2, (x1 - x0) // 2 * 2)
        out_h = max(2, (y1 - y0) // 2 * 2)
    else:
        out_w, out_h = src_w, src_h

    if fmt == "rgba_mov":
        ext, suffix, media_type = "mov", "rgba", "video/quicktime"
    elif fmt == "matte_mp4":
        ext, suffix, media_type = "mp4", "matte", "video/mp4"
    else:
        ext, suffix, media_type = "mp4", "fg", "video/mp4"

    stem = _slug(os.path.splitext(source.name)[0])
    filename = f"{stem}-{_slug(filter_id)}-{suffix}.{ext}"
    export_dir = os.path.join(_cache_dir(), "exports")
    os.makedirs(export_dir, exist_ok=True)
    cache_key = _export_cache_key(source, src_start, src_end, p, fmt)
    out_path = os.path.join(export_dir, f"{cache_key}.{ext}")
    if os.path.isfile(out_path):
        return out_path, filename, media_type

    contour: NDArray[np.uint8] | None = None
    if bool(p["use_contour_matte"]):
        contour, _ = cached_contour_mask(source, src_start, src_end)

    exe = media.tool("ffmpeg")
    has_audio = probe.audio is not None and fmt in ("rgba_mov", "fg_mp4")
    in_pix = "rgba" if fmt == "rgba_mov" else "rgb24"
    dec_proc = subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, src_start):.6f}",
            "-i",
            source.path,
            "-vf",
            f"scale={src_w}:{src_h}:flags=area",
            "-frames:v",
            str(frames),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        stdout=subprocess.PIPE,
    )

    frame_bytes = src_w * src_h * 3

    def _work(fr_rgb: NDArray[np.uint8]) -> bytes:
        fg_arr, a_arr = key_frame(fr_rgb, p, contour_mask=contour)
        return _encode_export_frame(fg_arr, a_arr, out_w=out_w, out_h=out_h, fmt=fmt)

    with files.atomic_path(out_path) as tmp_out:
        enc_cmd: list[str] = [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            in_pix,
            "-s",
            f"{out_w}x{out_h}",
            "-r",
            f"{fps:.6f}",
            "-i",
            "-",
        ]
        if has_audio:
            enc_cmd += [
                "-ss",
                f"{max(0.0, src_start):.6f}",
                "-t",
                f"{dur:.6f}",
                "-i",
                source.path,
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
            ]
        else:
            enc_cmd += ["-an"]

        if fmt == "rgba_mov":
            enc_cmd += [
                "-c:v",
                "prores_ks",
                "-profile:v",
                "4444",
                "-vendor",
                "apl0",
                "-pix_fmt",
                "yuva444p10le",
                "-f",
                "mov",
                tmp_out,
            ]
        else:
            enc_cmd += [
                "-c:v",
                "libx264",
                "-crf",
                "16",
                "-preset",
                "medium",
                "-pix_fmt",
                "yuv420p",
                "-f",
                "mp4",
                tmp_out,
            ]

        enc_proc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE)  # noqa: S603 - fixed ffmpeg argv
        batch_size = 8
        try:
            if dec_proc.stdout is None or enc_proc.stdin is None:
                raise RuntimeError("ffmpeg pipes failed to open")
            with ThreadPoolExecutor(max_workers=4) as pool:
                batch: list[NDArray[np.uint8]] = []
                for _ in range(frames):
                    raw_fg = _read_exact(dec_proc.stdout, frame_bytes)
                    if raw_fg is None:
                        break
                    batch.append(_np.frombuffer(raw_fg, dtype=_np.uint8).reshape((src_h, src_w, 3)).copy())
                    if len(batch) >= batch_size:
                        for encoded in pool.map(_work, batch):
                            enc_proc.stdin.write(encoded)
                        batch.clear()
                if batch:
                    for encoded in pool.map(_work, batch):
                        enc_proc.stdin.write(encoded)
        finally:
            if dec_proc.stdout is not None:
                dec_proc.stdout.close()
            if enc_proc.stdin is not None:
                enc_proc.stdin.close()
            dec_proc.wait()
            rc = enc_proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg exited {rc} exporting green screen clip")
    return out_path, filename, media_type


def has_active_greenscreen(doc: dict[str, Any], lo: Fraction, hi: Fraction) -> bool:
    """Whether any `greenscreen` filter overlaps `[lo, hi)`."""
    for f in doc.get("filters") or ():
        if f.get("kind") != NAME:
            continue
        a = mediatime.rational(f["at"])
        b = a + mediatime.rational(f["length"])
        if b > lo and a < hi:
            return True
    return False


def plan_greenscreen(db: Session, doc: dict[str, Any], *, lo: Fraction, hi: Fraction) -> GreenScreenPlanOut:
    """Build contiguous compositing segments covering `[lo, hi)` with foreground shot, optional lower-lane shot, and active green screen filter."""
    _ = db  # reserved for future source-level checks
    pts: set[Fraction] = {lo, hi}
    video_shots: list[tuple[dict[str, Any], Fraction, Fraction]] = []
    for s in doc.get("shots") or ():
        if timeline_doc.shot_domain(s) != "video" or s.get("video_mute"):
            continue
        a = mediatime.rational(s["at"])
        b = a + mediatime.rational(s["end"]) - mediatime.rational(s["start"])
        if b <= lo or a >= hi:
            continue
        ca, cb = max(a, lo), min(b, hi)
        video_shots.append((s, ca, cb))
        pts.update((ca, cb))

    gs_filters: list[tuple[dict[str, Any], Fraction, Fraction]] = []
    for f in doc.get("filters") or ():
        if f.get("kind") != NAME:
            continue
        a = mediatime.rational(f["at"])
        b = a + mediatime.rational(f["length"])
        if b <= lo or a >= hi:
            continue
        ca, cb = max(a, lo), min(b, hi)
        gs_filters.append((f, ca, cb))
        pts.update((ca, cb))

    segs: list[GreenScreenSegmentOut] = []
    for t0, t1 in itertools.pairwise(sorted(pts)):
        if t1 <= t0:
            continue
        covering_shots = sorted(
            (s for s, a, b in video_shots if a <= t0 and b >= t1),
            key=lambda s: (timeline_doc.shot_lane(s), s["id"]),
        )
        if not covering_shots:
            continue
        fg = covering_shots[0]
        bg = covering_shots[1] if len(covering_shots) >= 2 else None
        covering_fx = sorted(
            (f for f, a, b in gs_filters if a <= t0 and b >= t1),
            key=lambda f: (int(f.get("lane") or 0), mediatime.rational(f["at"]), f["id"]),
        )
        active_fx = covering_fx[-1] if covering_fx else None
        fg_src_start = float(mediatime.rational(fg["start"]) + (t0 - mediatime.rational(fg["at"])))
        bg_src_start = (
            float(mediatime.rational(bg["start"]) + (t0 - mediatime.rational(bg["at"]))) if bg is not None else None
        )
        params = validate_params(active_fx.get("params") or {}) if active_fx is not None else None
        segs.append(
            GreenScreenSegmentOut(
                start=float(t0),
                end=float(t1),
                fg_shot_id=str(fg["id"]),
                fg_source_id=int(fg["source_id"]),
                fg_src_start=fg_src_start,
                bg_shot_id=None if bg is None else str(bg["id"]),
                bg_source_id=None if bg is None else int(bg["source_id"]),
                bg_src_start=bg_src_start,
                filter_id=None if active_fx is None else str(active_fx["id"]),
                params=params,
            )
        )
    return GreenScreenPlanOut(segments=segs)


def _encode_solid_gap(exe: str, out_path: str, w: int, h: int, fps: float, frames: int, crf: int, preset: str) -> None:
    dur_s = frames / fps + 0.5
    subprocess.run(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-t",
            f"{dur_s:.6f}",
            "-i",
            f"color=c=black:s={w}x{h}:r={fps:.4f}",
            "-an",
            "-c:v",
            "libx264",
            "-crf",
            str(crf),
            "-preset",
            preset,
            "-pix_fmt",
            "yuv420p",
            "-frames:v",
            str(frames),
            out_path,
        ],
        check=True,
    )


def _encode_plain_segment(
    exe: str,
    src_path: str,
    start_s: float,
    out_path: str,
    w: int,
    h: int,
    fps: float,
    frames: int,
    crf: int,
    preset: str,
) -> None:
    vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps:.4f}"
    subprocess.run(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{max(0.0, start_s):.6f}",
            "-i",
            src_path,
            "-vf",
            vf,
            "-an",
            "-c:v",
            "libx264",
            "-crf",
            str(crf),
            "-preset",
            preset,
            "-pix_fmt",
            "yuv420p",
            "-frames:v",
            str(frames),
            out_path,
        ],
        check=True,
    )


def _open_rgb_reader(
    exe: str, src_path: str, start_s: float, w: int, h: int, fps: float, frames: int
) -> subprocess.Popen[bytes]:
    vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps:.4f}"
    return subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, start_s):.6f}",
            "-i",
            src_path,
            "-vf",
            vf,
            "-frames:v",
            str(frames),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        stdout=subprocess.PIPE,
    )


def _open_cover_reader(
    exe: str, src_path: str, start_s: float, w: int, h: int, fps: float, frames: int
) -> subprocess.Popen[bytes]:
    vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={fps:.4f}"
    return subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, start_s):.6f}",
            "-i",
            src_path,
            "-vf",
            vf,
            "-frames:v",
            str(frames),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        stdout=subprocess.PIPE,
    )


def _read_exact(stream: Any, nbytes: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = nbytes
    while remaining > 0:
        data: bytes = stream.read(remaining)
        if not data:
            return None
        chunks.append(data)
        remaining -= len(data)
    return b"".join(chunks)


def _render_keyed_segment(
    exe: str,
    seg: GreenScreenSegmentOut,
    sources_map: dict[int, Source],
    out_path: str,
    *,
    w: int,
    h: int,
    fps: float,
    frames: int,
    crf: int,
    preset: str,
) -> None:
    p = validate_params(seg.params or {})
    fg_src = sources_map[seg.fg_source_id]
    fg_off, _ = sources.clip_exact_bounds(fg_src)
    fg_start = float(fg_off) + seg.fg_src_start
    seg_dur = frames / fps

    contour: NDArray[np.uint8] | None = None
    if bool(p["use_contour_matte"]):
        contour, _ = cached_contour_mask(fg_src, fg_start, fg_start + seg_dur)

    bg_kind = str(p["background"])
    alpha_only = bg_kind == "alpha"
    bg_static: NDArray[np.float32] | None = None
    bg_proc: subprocess.Popen[bytes] | None = None
    if alpha_only:
        bg_static = _np.zeros((h, w, 3), dtype=_np.float32)
    else:
        bg_source_id = int(p["background_source_id"])
        if bg_source_id > 0 and bg_source_id in sources_map:
            bsrc = sources_map[bg_source_id]
            if sources.kind(bsrc) == "image":
                bg_static = fit_cover(_load_image_rgb(bsrc.path), h, w)
            else:
                b_off, _ = sources.clip_exact_bounds(bsrc)
                bg_proc = _open_cover_reader(exe, bsrc.path, float(b_off), w, h, fps, frames)
        elif bg_kind == "lower_lane" and seg.bg_source_id is not None and seg.bg_source_id in sources_map:
            lsrc = sources_map[seg.bg_source_id]
            l_off, _ = sources.clip_exact_bounds(lsrc)
            l_start = float(l_off) + (seg.bg_src_start or 0.0)
            bg_proc = _open_cover_reader(exe, lsrc.path, l_start, w, h, fps, frames)
        else:
            bg_static = make_backdrop(h, w, "black" if bg_kind == "lower_lane" else bg_kind)

    frame_bytes = w * h * 3
    fg_proc = _open_rgb_reader(exe, fg_src.path, fg_start, w, h, fps, frames)
    enc_proc = subprocess.Popen(  # noqa: S603 - fixed ffmpeg argv
        [
            exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{w}x{h}",
            "-r",
            f"{fps:.4f}",
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-crf",
            str(crf),
            "-preset",
            preset,
            "-pix_fmt",
            "yuv420p",
            out_path,
        ],
        stdin=subprocess.PIPE,
    )

    scale = float(p["scale"])
    off_x = float(p["offset_x"])
    off_y = float(p["offset_y"])
    last_bg = bg_static if bg_static is not None else _np.zeros((h, w, 3), dtype=_np.float32)

    def _work(item: tuple[NDArray[np.uint8], NDArray[np.float32]]) -> bytes:
        fr_rgb, bg_arr = item
        fg_arr, a_arr = key_frame(fr_rgb, p, contour_mask=contour)
        comp = composite_frame(
            fg_arr, a_arr, bg_arr, scale=scale, offset_x=off_x, offset_y=off_y, alpha_only=alpha_only
        )
        return bytes(comp.tobytes())

    batch_size = 8
    try:
        if fg_proc.stdout is None or enc_proc.stdin is None:
            raise RuntimeError("ffmpeg pipes failed to open")
        with ThreadPoolExecutor(max_workers=4) as pool:
            batch: list[tuple[NDArray[np.uint8], NDArray[np.float32]]] = []
            for _ in range(frames):
                raw_fg = _read_exact(fg_proc.stdout, frame_bytes)
                if raw_fg is None:
                    break
                fg_rgb = _np.frombuffer(raw_fg, dtype=_np.uint8).reshape((h, w, 3)).copy()
                if bg_proc is not None and bg_proc.stdout is not None:
                    raw_bg = _read_exact(bg_proc.stdout, frame_bytes)
                    if raw_bg is not None:
                        last_bg = _np.frombuffer(raw_bg, dtype=_np.uint8).reshape((h, w, 3)).astype(_np.float32)
                    bg_use = last_bg
                else:
                    bg_use = bg_static if bg_static is not None else last_bg
                batch.append((fg_rgb, bg_use))
                if len(batch) >= batch_size:
                    for encoded in pool.map(_work, batch):
                        enc_proc.stdin.write(encoded)
                    batch.clear()
            if batch:
                for encoded in pool.map(_work, batch):
                    enc_proc.stdin.write(encoded)
    finally:
        if fg_proc.stdout is not None:
            fg_proc.stdout.close()
        if bg_proc is not None and bg_proc.stdout is not None:
            bg_proc.stdout.close()
        if enc_proc.stdin is not None:
            enc_proc.stdin.close()
        fg_proc.wait()
        if bg_proc is not None:
            bg_proc.wait()
        rc = enc_proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg exited {rc} encoding green screen segment")


def render_greenscreen_timeline(
    plan: GreenScreenPlanOut,
    sources_map: dict[int, Source],
    target: str,
    *,
    width: int,
    height: int,
    fps: float = 25.0,
    crf: int = 18,
    preset: str = "medium",
    origin_s: float = 0.0,
    total_s: float = 0.0,
    progress: Callable[[float], None] | None = None,
) -> None:
    """Render a `GreenScreenPlanOut` (gaps, plain shots, and keyed multi-lane composites) atomically to `target`."""
    if not plan.segments:
        raise ValueError("greenscreen plan has no segments to render")
    exe = media.tool("ffmpeg")
    w = max(2, width - (width % 2))
    h = max(2, height - (height % 2))
    with tempfile.TemporaryDirectory(prefix="reels-gs-") as tmp_dir:
        parts: list[str] = []
        emitted = 0
        part_idx = 0
        for seg in plan.segments:
            gap_target = round((seg.start - origin_s) * fps)
            gap_frames = gap_target - emitted
            if gap_frames > 0:
                gap_path = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
                _encode_solid_gap(exe, gap_path, w, h, fps, gap_frames, crf, preset)
                parts.append(gap_path)
                part_idx += 1
                emitted += gap_frames
            seg_target = round((seg.end - origin_s) * fps)
            seg_frames = max(1, seg_target - emitted)
            seg_path = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
            part_idx += 1
            if seg.filter_id is not None and seg.params is not None:
                _render_keyed_segment(
                    exe,
                    seg,
                    sources_map,
                    seg_path,
                    w=w,
                    h=h,
                    fps=fps,
                    frames=seg_frames,
                    crf=crf,
                    preset=preset,
                )
            else:
                fg_src = sources_map[seg.fg_source_id]
                fg_off, _ = sources.clip_exact_bounds(fg_src)
                _encode_plain_segment(
                    exe,
                    fg_src.path,
                    float(fg_off) + seg.fg_src_start,
                    seg_path,
                    w,
                    h,
                    fps,
                    seg_frames,
                    crf,
                    preset,
                )
            parts.append(seg_path)
            emitted += seg_frames
            if progress is not None:
                progress(emitted / fps)

        if total_s > 0.0:
            tail_frames = round(total_s * fps) - emitted
            if tail_frames > 0:
                tail_path = os.path.join(tmp_dir, f"part-{part_idx:04d}.mp4")
                _encode_solid_gap(exe, tail_path, w, h, fps, tail_frames, crf, preset)
                parts.append(tail_path)

        with files.atomic_path(target) as tmp_out:
            if len(parts) == 1:
                subprocess.run(  # noqa: S603 - fixed ffmpeg argv
                    [
                        exe,
                        "-nostdin",
                        "-hide_banner",
                        "-v",
                        "error",
                        "-y",
                        "-i",
                        parts[0],
                        "-c",
                        "copy",
                        "-f",
                        "mp4",
                        tmp_out,
                    ],
                    check=True,
                )
            else:
                list_path = os.path.join(tmp_dir, "concat.txt")
                with open(list_path, "w", encoding="utf-8") as fh:
                    for p_file in parts:
                        escaped = p_file.replace("'", "'\\''")
                        fh.write(f"file '{escaped}'\n")
                subprocess.run(  # noqa: S603 - fixed ffmpeg argv
                    [
                        exe,
                        "-nostdin",
                        "-hide_banner",
                        "-v",
                        "error",
                        "-y",
                        "-f",
                        "concat",
                        "-safe",
                        "0",
                        "-i",
                        list_path,
                        "-c",
                        "copy",
                        "-f",
                        "mp4",
                        tmp_out,
                    ],
                    check=True,
                )
