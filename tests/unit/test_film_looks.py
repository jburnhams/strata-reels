"""Quantitative verification of the flagship Family film (A/B/C) and Modern (N1/N2) built-in looks
against the creative target ranges in the 2026-12-09 design briefs."""

from __future__ import annotations

import math

import pytest

from app import film_looks as F
from app import looks


def _hue_diff_deg(a_deg: float, b_deg: float) -> float:
    return (b_deg - a_deg + 180.0) % 360.0 - 180.0


def _oklch(rgb: F.RGB) -> tuple[float, float, float]:
    L, a, b = F.srgb_to_oklab(rgb)
    return L, math.hypot(a, b), math.degrees(math.atan2(b, a)) % 360.0


@pytest.mark.parametrize(
    ("fn", "black_range", "white_range", "slope_range"),
    [
        (F.family_film_reversal, (0.0, 2.0), (97.0, 100.0), (1.20, 1.45)),
        (F.family_film_print, (2.0, 4.0), (96.0, 100.0), (0.95, 1.15)),
        (F.family_film_cinema, (0.0, 3.0), (97.0, 100.0), (1.10, 1.30)),
        (F.modern_documentary, (0.0, 3.0), (97.0, 100.0), (1.05, 1.20)),
        (F.modern_bright_family, (0.0, 3.0), (97.0, 100.0), (1.00, 1.15)),
    ],
)
def test_grey_ramp_endpoints_slope_monotonicity_and_neutrality(fn, black_range, white_range, slope_range):
    # Strictly non-decreasing grey ramp with zero chromatic drift
    prev = -1.0
    for step in range(0, 101, 5):
        v = step / 100.0
        r, g, b = fn((v, v, v))
        assert 0.0 <= r <= 1.0
        assert abs(r - g) < 1e-4
        assert abs(g - b) < 1e-4
        assert r >= prev - 1e-6
        prev = r

    black_ire = fn((0.0, 0.0, 0.0))[0] * 100.0
    white_ire = fn((1.0, 1.0, 1.0))[0] * 100.0
    assert black_range[0] <= black_ire <= black_range[1]
    assert white_range[0] <= white_ire <= white_range[1]

    y40 = fn((0.40, 0.40, 0.40))[0]
    y60 = fn((0.60, 0.60, 0.60))[0]
    slope = (y60 - y40) / 0.20
    assert slope_range[0] <= slope <= slope_range[1]


def test_bright_family_lifts_midtones_and_shadows_relative_to_documentary():
    for v in (0.15, 0.40, 0.50):
        assert F.modern_bright_family((v, v, v))[0] > F.modern_documentary((v, v, v))[0]


@pytest.mark.parametrize(
    "fn",
    [
        F.family_film_reversal,
        F.family_film_print,
        F.family_film_cinema,
        F.modern_documentary,
        F.modern_bright_family,
    ],
)
def test_skin_hue_stays_within_five_degrees_across_complexions(fn):
    # Light, medium, and deep representative skin swatches in sRGB
    swatches = ((0.84, 0.67, 0.57), (0.68, 0.48, 0.37), (0.38, 0.25, 0.19))
    for rgb in swatches:
        _, _, h_in = _oklch(rgb)
        _, _, h_out = _oklch(fn(rgb))
        assert abs(_hue_diff_deg(h_in, h_out)) <= 5.0


def test_foliage_and_blue_hue_shifts_and_selective_density():
    foliage = (0.28, 0.55, 0.24)
    cyan_blue = (0.16, 0.48, 0.68)
    sat_red = (0.82, 0.15, 0.15)

    _, _, h_f0 = _oklch(foliage)
    _, _, h_b0 = _oklch(cyan_blue)
    L_r0, _, _ = _oklch(sat_red)

    # Reversal & Cinema shift foliage slightly negative (toward yellow-green) and cyan-blue slightly positive
    for fn in (F.family_film_reversal, F.family_film_cinema):
        _, _, h_f = _oklch(fn(foliage))
        _, _, h_b = _oklch(fn(cyan_blue))
        assert -12.0 <= _hue_diff_deg(h_f0, h_f) < 0.0
        assert 0.0 < _hue_diff_deg(h_b0, h_b) <= 8.0

    # Modern documentary leaves foliage and blue hues untouched
    _, _, h_fm = _oklch(F.modern_documentary(foliage))
    _, _, h_bm = _oklch(F.modern_documentary(cyan_blue))
    assert abs(_hue_diff_deg(h_f0, h_fm)) < 0.5
    assert abs(_hue_diff_deg(h_b0, h_bm)) < 0.5

    # Selective density darkens saturated red more on reversal than on modern documentary
    L_r_rev, _, _ = _oklch(F.family_film_reversal(sat_red))
    L_r_mod, _, _ = _oklch(F.modern_documentary(sat_red))
    assert L_r_rev < L_r_mod
    assert L_r0 > 0.0


def test_flagship_looks_are_first_in_catalogue_and_write_valid_cubes(db_env):
    ids = [entry.id for entry in looks.catalogue()]
    want = [
        "builtin:family-film-cinema",
        "builtin:family-film-reversal",
        "builtin:family-film-print",
        "builtin:modern-documentary",
        "builtin:modern-bright-family",
    ]
    assert ids[: len(want)] == want
    for lid in want:
        resolved = looks.resolve(lid, 1.0)
        assert resolved is not None
        assert resolved.path.endswith(".cube")
