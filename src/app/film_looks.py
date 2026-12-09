"""Analytic OKLab / OKLCh looks for the two flagship targets in strata-reels:

1. **The well-preserved family film look** (late 1980s-1990s, design brief 2026-12-09):
   - `family_film_cinema` (Look C, default): EXR-inspired negative + print rendering, monotonic PCHIP luminance
     curve (40-60 IRE slope 1.25), selective red/blue density, subtle foliage/blue hue shaping, protected skin
     and neutral greys.
   - `family_film_reversal` (Look A): Kodachrome / Ektachrome inspired — denser colours, steeper midtone contrast
     (slope ~1.33), stronger extreme-tone chroma roll-off.
   - `family_film_print` (Look B): consumer colour negative + photographic paper — gentler contrast (slope 1.05),
     lifted black endpoint (~3 IRE), forgiving highlights and skin.

2. **A consistent modern video look** (naturalistic documentary master, design brief 2026-12-09):
   - `modern_documentary` (Look N1, default): clean midtone separation (slope 1.10), defined blacks, gradual
     highlight shoulder from ~80 IRE, neutral shadows, hue-preserving gamut compression.
   - `modern_bright_family` (Look N2): N1 with more open shadows and slightly brighter midtones/faces without
     synthetic HDR or clipped highlights.

All transforms operate in OKLab / OKLCh with hue-preserving gamut bisection, so neutral greys stay neutral,
skin hues stay within 5 degrees, and no channel clips out of [0, 1]. Pure Python, zero external dependencies."""

from __future__ import annotations

import math
from dataclasses import dataclass

RGB = tuple[float, float, float]
OKLab = tuple[float, float, float]

_KNOT_X: tuple[float, ...] = (0.0, 0.10, 0.25, 0.40, 0.50, 0.60, 0.75, 0.90, 1.0)


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else (hi if x > hi else x)


def _srgb_to_lin(c: float) -> float:
    c = _clamp(c)
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _lin_to_srgb(x: float) -> float:
    x = _clamp(x)
    return 12.92 * x if x <= 0.0031308 else 1.055 * (x ** (1.0 / 2.4)) - 0.055


def _cbrt(x: float) -> float:
    return math.copysign(abs(x) ** (1.0 / 3.0), x)


def srgb_to_oklab(rgb: RGB) -> OKLab:
    """Björn Ottosson's sRGB (0..1) to OKLab (L, a, b)."""
    r, g, b = _srgb_to_lin(rgb[0]), _srgb_to_lin(rgb[1]), _srgb_to_lin(rgb[2])
    l_ = _cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m_ = _cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s_ = _cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    return (
        0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
        1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
        0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    )


def _oklab_to_lin_rgb(L: float, a: float, b: float) -> RGB:
    l_ = L + 0.3963377774 * a + 0.2158037573 * b
    m_ = L - 0.1055613458 * a - 0.0638541728 * b
    s_ = L - 0.0894841775 * a - 1.2914855480 * b
    l3, m3, s3 = l_ * l_ * l_, m_ * m_ * m_, s_ * s_ * s_
    return (
        +4.0767416621 * l3 - 3.3077115913 * m3 + 0.2309699292 * s3,
        -1.2684380046 * l3 + 2.6097574011 * m3 - 0.3413193965 * s3,
        -0.0041960863 * l3 - 0.7034186147 * m3 + 1.7076147010 * s3,
    )


def oklab_to_srgb(lightness: float, a: float, b: float) -> RGB:
    """OKLab to sRGB with hue-preserving gamut bisection (reduces chroma at constant L and hue when outside [0, 1])."""
    lv = _clamp(lightness)
    lin = _oklab_to_lin_rgb(lv, a, b)
    if 0.0 <= lin[0] <= 1.0 and 0.0 <= lin[1] <= 1.0 and 0.0 <= lin[2] <= 1.0:
        return (_lin_to_srgb(lin[0]), _lin_to_srgb(lin[1]), _lin_to_srgb(lin[2]))
    lo, hi = 0.0, 1.0
    for _ in range(12):
        mid = 0.5 * (lo + hi)
        cand = _oklab_to_lin_rgb(lv, a * mid, b * mid)
        if 0.0 <= cand[0] <= 1.0 and 0.0 <= cand[1] <= 1.0 and 0.0 <= cand[2] <= 1.0:
            lo = mid
        else:
            hi = mid
    lin = _oklab_to_lin_rgb(lv, a * lo, b * lo)
    return (_lin_to_srgb(lin[0]), _lin_to_srgb(lin[1]), _lin_to_srgb(lin[2]))


class _PchipCurve:
    """Monotonic cubic (Fritsch-Carlson PCHIP) tone curve on normalized [0, 1] IRE knots."""

    def __init__(self, xs: tuple[float, ...], ys: tuple[float, ...]) -> None:
        n = len(xs)
        h = [xs[i + 1] - xs[i] for i in range(n - 1)]
        d = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]
        m = [0.0] * n

        def end_slope(h0: float, h1: float, d0: float, d1: float) -> float:
            s = ((2.0 * h0 + h1) * d0 - h0 * d1) / (h0 + h1)
            if (s > 0) != (d0 > 0) and d0 != 0.0:
                return 0.0
            if (d0 > 0) != (d1 > 0) and abs(s) > abs(3.0 * d0):
                return 3.0 * d0
            return s

        m[0] = end_slope(h[0], h[1], d[0], d[1])
        m[-1] = end_slope(h[-1], h[-2], d[-1], d[-2])
        for i in range(1, n - 1):
            if d[i - 1] * d[i] > 0.0:
                w1 = 2.0 * h[i] + h[i - 1]
                w2 = h[i] + 2.0 * h[i - 1]
                m[i] = (w1 + w2) / (w1 / d[i - 1] + w2 / d[i])
        self._xs, self._ys, self._h, self._m = xs, ys, h, m

    def __call__(self, x: float) -> float:
        x = _clamp(x)
        xs = self._xs
        if x <= xs[0]:
            return self._ys[0]
        if x >= xs[-1]:
            return self._ys[-1]
        i = 0
        while i < len(xs) - 2 and xs[i + 1] < x:
            i += 1
        hi = self._h[i]
        u = (x - xs[i]) / hi
        u2 = u * u
        u3 = u2 * u
        return _clamp(
            (2.0 * u3 - 3.0 * u2 + 1.0) * self._ys[i]
            + (u3 - 2.0 * u2 + u) * hi * self._m[i]
            + (-2.0 * u3 + 3.0 * u2) * self._ys[i + 1]
            + (u3 - u2) * hi * self._m[i + 1]
        )


def _hue_weight(hue_deg: float, center_deg: float, sigma_deg: float) -> float:
    diff = (hue_deg - center_deg + 180.0) % 360.0 - 180.0
    return math.exp(-0.5 * (diff / sigma_deg) ** 2)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


@dataclass(frozen=True)
class _Spec:
    ys: tuple[float, ...]
    mid_chroma: float
    ext_chroma: float
    foliage_deg: float = 0.0
    blue_deg: float = 0.0
    density: float = 0.0


def _make(spec: _Spec):
    curve = _PchipCurve(_KNOT_X, spec.ys)

    def fn(rgb: RGB) -> RGB:
        L, a, b = srgb_to_oklab(rgb)
        # Map OKLab L via neutral sRGB code (IRE/100) so grey-ramp endpoints and 40-60 IRE slope match the brief's table.
        ire_in = _lin_to_srgb(L * L * L)
        ire_out = curve(ire_in)
        L_out = _cbrt(_srgb_to_lin(ire_out))

        C = math.hypot(a, b)
        if C < 1e-6:
            return oklab_to_srgb(L_out, 0.0, 0.0)

        hue_deg = math.degrees(math.atan2(b, a)) % 360.0

        # Midtone chroma gain with smooth roll-off toward ext_chroma in deep shadows (L < 0.28) and highlights (L > 0.78).
        w_shadow = _smoothstep(0.10, 0.28, L_out)
        w_high = 1.0 - _smoothstep(0.78, 0.94, L_out)
        w_mid = w_shadow * w_high
        c_scale = spec.ext_chroma + (spec.mid_chroma - spec.ext_chroma) * w_mid
        C_out = C * c_scale

        # Selective hue shifts (weighted by chroma so neutrals stay untouched; skin around 45-65 deg is protected).
        sat_w = _smoothstep(0.02, 0.12, C)
        dh = 0.0
        if spec.foliage_deg != 0.0:
            dh += spec.foliage_deg * _hue_weight(hue_deg, 140.0, 22.0) * sat_w
        if spec.blue_deg != 0.0:
            dh += spec.blue_deg * _hue_weight(hue_deg, 235.0, 24.0) * sat_w
        h_rad = math.radians(hue_deg + dh)

        # Selective film density: strongly chromatic reds (~26 deg) and blues (~262 deg) darken slightly in OKLab L.
        if spec.density > 0.0:
            dense_w = max(_hue_weight(hue_deg, 24.0, 18.0), _hue_weight(hue_deg, 262.0, 24.0))
            skin_guard = 1.0 - _hue_weight(hue_deg, 55.0, 16.0)
            L_out = _clamp(L_out - spec.density * dense_w * skin_guard * _smoothstep(0.08, 0.22, C) * w_mid)

        return oklab_to_srgb(L_out, C_out * math.cos(h_rad), C_out * math.sin(h_rad))

    return fn


# Family film looks (late 1980s-1990s brief §03)
family_film_cinema = _make(
    _Spec(
        ys=(0.01, 0.06, 0.20, 0.38, 0.50, 0.63, 0.80, 0.94, 0.99),
        mid_chroma=1.05,
        ext_chroma=0.78,
        foliage_deg=-4.0,
        blue_deg=3.0,
        density=0.03,
    )
)

family_film_reversal = _make(
    _Spec(
        ys=(0.005, 0.05, 0.19, 0.37, 0.50, 0.635, 0.82, 0.95, 0.995),
        mid_chroma=1.12,
        ext_chroma=0.70,
        foliage_deg=-7.0,
        blue_deg=5.0,
        density=0.04,
    )
)

family_film_print = _make(
    _Spec(
        ys=(0.03, 0.10, 0.24, 0.40, 0.505, 0.61, 0.77, 0.91, 0.98),
        mid_chroma=1.02,
        ext_chroma=0.82,
        foliage_deg=-4.0,
        blue_deg=2.0,
        density=0.015,
    )
)

# Consistent modern video looks (documentary master brief §01-02)
modern_documentary = _make(
    _Spec(
        ys=(0.01, 0.085, 0.23, 0.39, 0.50, 0.61, 0.77, 0.91, 0.99),
        mid_chroma=1.02,
        ext_chroma=0.90,
    )
)

modern_bright_family = _make(
    _Spec(
        ys=(0.015, 0.11, 0.27, 0.425, 0.53, 0.635, 0.79, 0.92, 0.99),
        mid_chroma=1.05,
        ext_chroma=0.90,
    )
)
