"""Looks (overview §6b): a creative colour treatment for a project's output, chosen once and applied to every render.

Why it is shaped this way (the design is in the colour thread, 2026-12-07; Jonathan's decisions the same day):

- **A look belongs to the output, not the tape.** A project has at most one look and a strength (`Project.look`,
  `Project.look_strength`); the render reads them (`renders.output_for`) and the tape's results are never touched, so
  trying another look re-renders and nothing else. The per-shot fix that makes tape comparable (levels, white balance)
  is a separate step, still to come; a look is judged on whatever the render gives it.
- **A look is a `.cube` file, applied by strata-python's `grade.Look`** (ffmpeg `lut3d`, a strength as a blend, the
  colourspace handled once in `render`). This module only names looks, finds their files and makes the pictures the
  Look page shows.
- **The built-in looks are made here, in code**, as small functions of (r, g, b) written to `.cube` files the first time
  they are asked for. There is nothing third-party in this repository, so there is no licence to carry. Third-party
  packs (CC BY-SA film emulations and the like) are downloaded on demand into the app's home, with their attribution, in a
  later step; the ids reserve a prefix for them (`pack:`), and `resolve` refuses what it does not know yet.
- **The picture is the render's picture.** A preview frame goes through the same graph as a render
  (`grade.look_graph`), from a thumbnail of the project's own footage, so what the page shows is what the render makes
  (up to JPEG), and is cached by what decides it (the frame, the look file's hash, the strength).

A look's id is stable (`builtin:warm-slide`); the file's name carries the recipe's version, so changing a built-in look
makes a new file and a new render key, never a silent change under finished renders."""

import hashlib
import math
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction

from sqlalchemy.orm import Session
from strata_python import files, grade, media, mediatime
from strata_python.contracts import ApiModel

from app import browse, film_looks, settings
from app.models import Project, Source

RGB = tuple[float, float, float]
CUBE_SIZE = 33
PREVIEW_HEIGHT = 360
BUILTIN = "builtin:"
REF = "ref:"
_REF_RE = re.compile(r"^[0-9a-f]{16}$")
RECIPE = 1  # raise it when a built-in look's numbers change: new file names, new render keys


def _clamp(x: float) -> float:
    return min(1.0, max(0.0, x))


def _luma(c: RGB) -> float:
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _mix(a: RGB, b: RGB, t: float) -> RGB:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


def _saturate(c: RGB, amount: float) -> RGB:
    """`amount` 1 leaves it, 0 is grey, above 1 is more colour."""
    y = _luma(c)
    return _mix((y, y, y), c, amount)


def _contrast(c: RGB, amount: float) -> RGB:
    """An S-curve around mid grey: `amount` 0 leaves it, up to 1 is strong. Black and white stay where they are."""

    def one(x: float) -> float:
        s = x * x * (3 - 2 * x)  # smoothstep
        return x + (s - x) * amount

    return (one(_clamp(c[0])), one(_clamp(c[1])), one(_clamp(c[2])))


def _lift(c: RGB, black: RGB, white: RGB = (1.0, 1.0, 1.0)) -> RGB:
    """Black becomes `black` and white becomes `white`, the rest in between (a fade and a tint)."""
    return (
        black[0] + c[0] * (white[0] - black[0]),
        black[1] + c[1] * (white[1] - black[1]),
        black[2] + c[2] * (white[2] - black[2]),
    )


def _split_tone(c: RGB, shadows: RGB, highlights: RGB, amount: float) -> RGB:
    """Push the shadows towards `shadows` and the highlights towards `highlights` (colours as offsets from neutral)."""
    y = _luma(c)
    s, h = (1 - y) ** 2, y**2
    return (
        c[0] + amount * (shadows[0] * s + highlights[0] * h),
        c[1] + amount * (shadows[1] * s + highlights[1] * h),
        c[2] + amount * (shadows[2] * s + highlights[2] * h),
    )


def _warm_slide(c: RGB) -> RGB:
    c = _saturate(_contrast(c, 0.35), 1.2)
    return _split_tone(c, (0.0, 0.0, -0.03), (0.06, 0.02, -0.06), 1.0)


def _cool_day(c: RGB) -> RGB:
    c = _saturate(_contrast(c, 0.2), 1.05)
    return _split_tone(c, (-0.02, 0.0, 0.04), (-0.03, 0.0, 0.06), 1.0)


def _faded_film(c: RGB) -> RGB:
    c = _saturate(_contrast(c, 0.1), 0.85)
    c = _lift(c, (0.07, 0.08, 0.09), (0.96, 0.97, 0.95))
    return _split_tone(c, (-0.01, 0.015, 0.02), (0.02, 0.01, -0.02), 1.0)


def _teal_orange(c: RGB) -> RGB:
    c = _contrast(c, 0.3)
    # Warm the highlights and the skin range, cool the shadows: the colour moves opposite ways either side of grey.
    return _saturate(_split_tone(c, (-0.05, 0.0, 0.07), (0.08, 0.02, -0.07), 1.0), 1.1)


def _bleach_bypass(c: RGB) -> RGB:
    y = _luma(c)
    # Silver left in the print: the picture over its own luma, so it is dark, hard and low in colour.
    over: RGB = (
        (c[0] * y * 2, c[1] * y * 2, c[2] * y * 2)
        if y < 0.5
        else (1 - (1 - c[0]) * (1 - y) * 2, 1 - (1 - c[1]) * (1 - y) * 2, 1 - (1 - c[2]) * (1 - y) * 2)
    )
    return _contrast(_mix(c, over, 0.55), 0.35)


def _black_white(c: RGB) -> RGB:
    g = _luma(_contrast(c, 0.3))
    return (g, g, g)


def _high_contrast(c: RGB) -> RGB:
    return _saturate(_contrast(c, 0.8), 1.1)


def _home_movie(c: RGB) -> RGB:
    c = _saturate(_contrast(c, 0.15), 0.75)
    c = _lift(c, (0.05, 0.035, 0.04), (1.0, 0.96, 0.88))
    return _split_tone(c, (0.02, 0.0, 0.01), (0.04, 0.0, -0.05), 1.0)


@dataclass(frozen=True)
class _Builtin:
    id: str
    name: str
    group: str
    about: str
    fn: Callable[[RGB], RGB]


_BUILTINS = (
    _Builtin(
        "family-film-cinema",
        "Period cinema (1990s EXR)",
        "Family film",
        "Well-preserved 1990s negative and print rendering: tactile midtone separation, forgiving highlights, selective colour density.",
        film_looks.family_film_cinema,
    ),
    _Builtin(
        "family-film-reversal",
        "Period reversal (slide film)",
        "Family film",
        "Kodachrome and Ektachrome inspired: steeper contrast, dense colour and crisp daylight separation.",
        film_looks.family_film_reversal,
    ),
    _Builtin(
        "family-film-print",
        "Consumer print (1990s photo)",
        "Family film",
        "Gentler contrast, lifted blacks and a warm, forgiving palette for domestic interiors and portraits.",
        film_looks.family_film_print,
    ),
    _Builtin(
        "modern-documentary",
        "Modern documentary",
        "Modern",
        "Clean, naturalistic documentary master: defined blacks, gradual highlight shoulder, neutral shadows and stable skin.",
        film_looks.modern_documentary,
    ),
    _Builtin(
        "modern-bright-family",
        "Bright family",
        "Modern",
        "Naturalistic documentary with slightly brighter faces and more open shadows, without synthetic HDR.",
        film_looks.modern_bright_family,
    ),
    _Builtin(
        "warm-slide",
        "Warm slide",
        "Colour",
        "Golden highlights, richer colour, a little punch: a slide shot in late sun.",
        _warm_slide,
    ),
    _Builtin("cool-day", "Cool day", "Colour", "Blue shadows and a clean, cool white: an overcast morning.", _cool_day),
    _Builtin(
        "faded-film",
        "Faded film",
        "Colour",
        "Lifted blacks, softer colour and a green-teal shadow: an old print.",
        _faded_film,
    ),
    _Builtin(
        "teal-orange",
        "Teal and orange",
        "Cinema",
        "Warm skin against cool shadows: the blockbuster split.",
        _teal_orange,
    ),
    _Builtin(
        "bleach-bypass",
        "Bleach bypass",
        "Cinema",
        "Hard, dark and low in colour, as if the silver were left in the print.",
        _bleach_bypass,
    ),
    _Builtin(
        "home-movie",
        "Home movie",
        "Period",
        "Warm, soft and a little faded: Sunday afternoon in the seventies.",
        _home_movie,
    ),
    _Builtin("black-white", "Black and white", "Black and white", "A grey scale with a gentle curve.", _black_white),
    _Builtin(
        "high-contrast",
        "High contrast",
        "Black and white",
        "Deep blacks and bright whites, colour kept.",
        _high_contrast,
    ),
)


class LookOut(ApiModel):
    """A look the Look page offers."""

    id: str
    name: str
    group: str
    about: str
    source: str  # who made it: "built in", later a pack's name
    licence: str | None  # what it is shared under, None for ours


def catalogue() -> list[LookOut]:
    """Every look that can be chosen, built-in first (no packs are downloadable yet)."""
    return [
        LookOut(id=BUILTIN + b.id, name=b.name, group=b.group, about=b.about, source="built in", licence=None)
        for b in _BUILTINS
    ]


def _find(look_id: str) -> _Builtin:
    if look_id.startswith(BUILTIN):
        for b in _BUILTINS:
            if BUILTIN + b.id == look_id:
                return b
    raise KeyError(f"there is no look {look_id}")


def _ref_path(look_id: str) -> str:
    slug = look_id[len(REF) :]
    if not _REF_RE.fullmatch(slug):
        raise KeyError(f"there is no look {look_id}")
    path = os.path.join(folder(), f"ref-{slug}.cube")
    if not os.path.isfile(path):
        raise KeyError(f"there is no look {look_id}")
    return path


def register_ref(cube_path: str) -> str:
    """Copy a validated 3D `.cube` (made by `colour-transfer`) into the looks folder and return its stable `ref:<hash>` id.
    ValueError if the file is missing or not a valid 3D `.cube`."""
    if not os.path.isfile(cube_path):
        raise ValueError(f"reference cube file does not exist: {cube_path}")
    grade.read_cube_size(cube_path)
    with open(cube_path, "rb") as f:
        data = f.read()
    slug = hashlib.sha256(data).hexdigest()[:16]
    os.makedirs(folder(), exist_ok=True)
    dest = os.path.join(folder(), f"ref-{slug}.cube")
    if not os.path.isfile(dest):
        files.write_bytes_atomic(dest, data)
    return REF + slug


def check(look_id: str) -> str:
    """The id, if it names a look that can be used; KeyError otherwise."""
    if look_id.startswith(REF):
        _ref_path(look_id)
        return look_id
    _find(look_id)
    return look_id


def folder() -> str:
    return os.path.join(settings.SETTINGS.home(), "looks")


def path_of(look_id: str) -> str:
    """The `.cube` of a look, written the first time it is asked for. KeyError for an id that is not a look."""
    if look_id.startswith(REF):
        return _ref_path(look_id)
    b = _find(look_id)
    path = os.path.join(folder(), f"builtin-{b.id}-v{RECIPE}.cube")
    if not os.path.isfile(path):
        os.makedirs(folder(), exist_ok=True)
        grade.write_cube(path, lambda r, g, bl: b.fn((r, g, bl)), size=CUBE_SIZE, title=b.name)
    return path


def resolve(look_id: str | None, strength: float) -> grade.Look | None:
    """The look a render applies: None for no look or strength 0. KeyError for an id that is not a look, ValueError for a
    strength outside 0 to 1."""
    if look_id is None:
        return None
    if not 0.0 <= strength <= 1.0:
        raise ValueError("a look's strength is 0 to 1")
    return grade.Look(path_of(look_id), strength=strength)


def export_cube(look_id: str, strength: float = 1.0) -> tuple[str, str]:
    """Return `(filename, cube_text)` for downloading a look as a `.cube` file (blended toward identity when `strength < 1`).
    KeyError for an unknown look, ValueError for a strength outside 0 to 1."""
    if not 0.0 <= strength <= 1.0:
        raise ValueError("a look's strength is 0 to 1")
    resolved = grade.Look(path_of(look_id), strength=strength)
    base = f"reference-{look_id[len(REF) :]}" if look_id.startswith(REF) else look_id[len(BUILTIN) :]
    suffix = f"-{round(strength * 100)}" if strength < 1.0 else ""
    filename = f"{base}{suffix}.cube"
    if strength == 1.0:
        with open(resolved.path, encoding="utf-8") as f:
            return filename, f.read()
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "out.cube")
        grade.blended_cube(resolved, out)
        with open(out, encoding="utf-8") as f:
            return filename, f.read()


def preview(frame: str, look_id: str | None, strength: float, fix: grade.Grade | None = None) -> str:
    """A JPEG of the thumbnail at `frame` with the look applied through the render's own graph, made once and kept
    under `looks/previews`. With no look (or strength 0) it is the frame as the render would give it, so the page can
    show before and after from one source. `fix` is the shot's colour fix (`colour`), applied before the look as the render
    does. KeyError for an id that is not a look."""
    look = resolve(look_id, strength)
    fix = None if fix is not None and fix.is_identity else fix
    stamp = hashlib.sha256()
    with open(frame, "rb") as f:
        stamp.update(f.read())
    shown = None if look is None or look.strength == 0.0 else (files.sha256_hex(look.path), round(look.strength, 3))
    stamp.update(repr((shown, PREVIEW_HEIGHT, RECIPE, None if fix is None else fix.to_json())).encode())
    out = os.path.join(folder(), "previews", stamp.hexdigest()[:32] + ".jpg")
    if os.path.isfile(out):
        return out
    # A thumbnail is a JPEG: full range, 601 for SD footage as the render's own cut is. Into the render's picture (709,
    # TV range), through the same look graph, and back out as a JPEG the page can show.
    pre = (
        f"scale=w=-2:h={PREVIEW_HEIGHT}:in_range=pc:out_range=tv:in_color_matrix=bt601:out_color_matrix=bt709,"
        "format=yuv420p"
    )
    fixed = grade.fix_filters(fix)
    if fixed:
        pre = ",".join([pre, *fixed, "format=yuv420p"])
    post = "scale=in_color_matrix=bt709:in_range=tv:out_color_matrix=bt601:out_range=pc,format=yuvj420p"
    extra: list[str] = []
    if look is None or look.strength == 0.0:
        graph = f"[0:v]{pre},{post}[out]"
    else:
        lines = grade.look_graph(look, "pre", 1 if look.kind == "haldclut" else None, "graded")
        graph = ";".join([f"[0:v]{pre}[pre]", *lines, f"[graded]{post}[out]"])
        if look.kind == "haldclut":
            extra = ["-i", look.path]
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with files.atomic_path(out) as tmp:
        media.ffmpeg(
            [
                "-i",
                frame,
                *extra,
                "-filter_complex",
                graph,
                "-map",
                "[out]",
                "-frames:v",
                "1",
                "-q:v",
                "3",
                "-f",
                "image2",
                tmp,
            ]
        )
    return out


VIDEO_PREVIEW_HEIGHT = 540
VIDEO_PREVIEW_SECONDS = 5.0
_VIDEO_KEY_RE = re.compile(r"^[0-9a-f]{32}$")


def video_preview_path(key: str) -> str:
    """Return the path to a cached clip preview video, or raise KeyError when unknown or invalid."""
    if not _VIDEO_KEY_RE.fullmatch(key):
        raise KeyError(f"there is no video preview {key}")
    path = os.path.join(folder(), "video-previews", f"{key}.mp4")
    if not os.path.isfile(path):
        raise KeyError(f"there is no video preview {key}")
    return path


def preview_video(
    source_path: str,
    start: float,
    duration: float,
    look_id: str | None,
    strength: float,
    fix: grade.Grade | None = None,
    *,
    source_sha: str | None = None,
    colour_family: str | None = None,
    interlaced: bool = False,
) -> tuple[str, str]:
    """Render (or reuse) a short MP4 clip of `source_path` from `[start, start + duration)` with `fix` and `look_id`
    applied through the same filter graph as renders. Returns `(key, file_path)`."""
    if not os.path.isfile(source_path):
        raise ValueError("source file is missing")
    if not math.isfinite(start) or start < 0.0:
        raise ValueError("start must be 0 or more")
    if not math.isfinite(duration) or not 0.0 < duration <= 30.0:
        raise ValueError("duration must be above 0 and at most 30 seconds")
    look = resolve(look_id, strength)
    fix = None if fix is not None and fix.is_identity else fix
    file_sig = source_sha or files.sha256_hex(source_path)
    shown = None if look is None or look.strength == 0.0 else (files.sha256_hex(look.path), round(look.strength, 3))
    stamp = hashlib.sha256(
        repr(
            (
                file_sig,
                round(start, 2),
                round(duration, 2),
                shown,
                VIDEO_PREVIEW_HEIGHT,
                RECIPE,
                colour_family,
                interlaced,
                None if fix is None else fix.to_json(),
            )
        ).encode()
    )
    key = stamp.hexdigest()[:32]
    out = os.path.join(folder(), "video-previews", f"{key}.mp4")
    if os.path.isfile(out):
        return key, out
    pre_parts: list[str] = []
    if interlaced:
        pre_parts.append("yadif=mode=0:parity=-1:deint=1")
    pre_parts.append(f"scale=w=-2:h='trunc(min(ih,{VIDEO_PREVIEW_HEIGHT})/2)*2'")
    pre_parts.extend(grade.to_709(colour_family))
    pre_parts.append("format=yuv420p")
    fixed = grade.fix_filters(fix)
    if fixed:
        pre_parts.extend([*fixed, "format=yuv420p"])
    pre = ",".join(pre_parts)
    extra: list[str] = []
    if look is None or look.strength == 0.0:
        graph = f"[0:v]{pre}[out]"
    else:
        lines = grade.look_graph(look, "pre", 1 if look.kind == "haldclut" else None, "out")
        graph = ";".join([f"[0:v]{pre}[pre]", *lines])
        if look.kind == "haldclut":
            extra = ["-i", look.path]
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with files.atomic_path(out) as tmp:
        media.ffmpeg(
            [
                "-ss",
                f"{start:.3f}",
                "-t",
                f"{duration:.3f}",
                "-i",
                source_path,
                *extra,
                "-filter_complex",
                graph,
                "-map",
                "[out]",
                "-map",
                "0:a?",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                "-colorspace",
                "bt709",
                "-color_trc",
                "bt709",
                "-color_primaries",
                "bt709",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                tmp,
            ]
        )
    return key, out


class SampleOut(ApiModel):
    """A picture of the project's own footage the Look page shows each look on."""

    n: int
    source_id: int
    source_name: str
    time: float


SAMPLES = 6


def _pool(db: Session, project: Project) -> list[tuple[SampleOut, str]]:
    """Up to `SAMPLES` thumbnails spread evenly over everything the project's tapes have so far (the same ones, in the
    same order, until a tape gains thumbnails), each with its file."""
    from app import projects  # it imports this module for its look check

    every: list[tuple[SampleOut, str]] = []
    for source in projects.members(db, project):
        for name, at in browse.thumbnails(db, source):
            every.append(
                (
                    SampleOut(n=0, source_id=source.id, source_name=source.name, time=at),
                    browse.file_of(db, source, "thumbnails", name),
                )
            )
    # The middle of each of SAMPLES equal parts: one frame from the start of a tape to the end, never the first or last.
    picked = every if len(every) <= SAMPLES else [every[int((i + 0.5) * len(every) / SAMPLES)] for i in range(SAMPLES)]
    return [
        (SampleOut(n=i, source_id=o.source_id, source_name=o.source_name, time=o.time), path)
        for i, (o, path) in enumerate(picked)
    ]


def samples(db: Session, project: Project) -> list[SampleOut]:
    return [o for o, _ in _pool(db, project)]


def sample_fix(db: Session, project: Project, n: int) -> grade.Grade | None:
    """The colour fix of the shot sample `n` was taken from (None where there is none, or the person left that shot)."""
    return pick(db, project, n, fix=True)[1]


def pick(db: Session, project: Project, n: int, *, fix: bool) -> tuple[str, grade.Grade | None]:
    """Sample `n`'s picture and (with `fix`) its shot's colour fix, from one reading of the pool, so a thumbnail finishing
    between two reads cannot pair one tape's picture with another's grade."""
    for o, path in _pool(db, project):
        if o.n != n:
            continue
        source = db.get(Source, o.source_id) if fix else None
        if source is None:
            return path, None
        return path, fix_at(db, source, o.time)
    raise KeyError(f"{project.name} has no sample {n}: its tapes have no thumbnails yet")


def thumb_start(db: Session, source: Source, time: float) -> Fraction | None:
    """The second of the first frame at or after a thumbnail's nominal `time` (the frame it actually shows), None where the tape has no
    shots yet. strata-python records the nominal time, which at 30000/1001 fps is up to a frame before the picture."""
    from app import shots

    found = shots.current(db, source)
    if found is None:
        return None
    rate = mediatime.Rate.parse(found.payload["rate"])
    at = mediatime.rational(time)
    frame = rate.frame_at(at)
    if rate.time_of(frame) < at:
        frame += 1
    return rate.time_of(frame)


def fix_at(db: Session, source: Source, time: float) -> grade.Grade | None:
    """The colour fix of the shot a thumbnail `time` seconds into the tape was taken from (None where there is none, or the
    person left that shot)."""
    from app import colour

    start = thumb_start(db, source, time)
    if start is None:
        return None
    return colour.spans(db, source, start, start + Fraction(1, 25), fix=True)[0].grade


def sample_path(db: Session, project: Project, n: int) -> str:
    """The thumbnail file of sample `n`. KeyError for a number the project has no sample for."""
    for o, path in _pool(db, project):
        if o.n == n:
            return path
    raise KeyError(f"{project.name} has no sample {n}: its tapes have no thumbnails yet")
