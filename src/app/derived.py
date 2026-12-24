"""Derived assets of a source: the browser proxy, thumbnails and audio peaks (R1 step 1, overview §6).

Made from the raw footage as it was added. Restoring the picture (strata-models' `video-enhance`) is a later step in
the pipeline and makes its own asset; the proxy here is for watching and seeking in the browser, deinterlaced for the
screen and nothing more. How each is made is strata-python's (`strata_python.derive`); this module says what reels
keeps and where.

- **Each is a result with a file** (`results.record`): kind `proxy`, `thumbnails` or `peaks`, role `ffmpeg`, inputs the
  source's full SHA-256, parameters the recipe's own (its height, step or rate, and strata-python's `RECIPE` version).
  So the cache key changes when any of them does, the new asset supersedes the old, and a job that runs twice finds
  the stored one and makes nothing. The payload says what the file is (its SHA-256 and size, the picture's size, the
  field order found, each thumbnail's exact time).
- **Files live in the app's home**, `derived/<cache key>/`, and the row names that path relative to the home, so a
  moved home (REELS_HOME) keeps its assets. Each is written into place atomically by strata-python; a folder whose row
  was never written (a crash between the two) is made again on the next run, over itself, and a file deleted under a
  row is made again at its path.
- **Nothing runs before the content hash**: the inputs are the hash, so `make` refuses a source that has none."""

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session
from strata_python import derive, files, media, mediatime
from strata_python.tasks import report_progress

from app import results, settings, sources
from app.models import Result, Source

KINDS = ("proxy", "thumbnails", "peaks")
PRODUCER = results.Provenance(role="ffmpeg")

# What each kind is made with. Changing a value here (or strata-python's recipe) is a new request: a new asset.
CLIP = {"crf": 18, "preset": "veryfast", "recipe": 1}
PROXY = {"height": 540, "gop": "1/2", "crf": 23}
THUMBNAILS = {"every": "10", "height": 180}
PEAKS = {"per_second": 50, "rate": 8000}


def parameters(kind: str) -> dict[str, Any]:
    own = {"proxy": PROXY, "thumbnails": THUMBNAILS, "peaks": PEAKS}[kind]
    return {**own, "recipe": derive.RECIPE[kind]}


def wanted(source: Source) -> list[str]:
    """The kinds a source gets: peaks only where there is sound, and the browser copy and thumbnails only for a video (a sound has
    no picture to make them from, and a still is shown as it is)."""
    info = media.Probe.from_json(source.path, source.probe)
    video = sources.kind_of(info) == "video"
    return [k for k in KINDS if (k == "peaks" and info.audio is not None) or (k != "peaks" and video)]


def folder(key: str) -> str:
    return os.path.join("derived", key)


def path_of(r: Result) -> str:
    """The absolute path of a derived asset's file (or folder, for thumbnails)."""
    if r.file is None:
        raise KeyError(f"result {r.id} has no file")
    return os.path.join(settings.SETTINGS.home(), r.file)


@dataclass(frozen=True)
class Made:
    file: str  # relative to the app's home
    payload: dict[str, Any]


def _progress(source: Source, what: str) -> Callable[[float], None]:
    total = int(source.duration or 0) or None

    def report(seconds: float) -> None:
        report_progress(int(seconds), total, f"{what}: {int(seconds)} s")

    return report


def _info(source: Source) -> media.Probe:
    return media.Probe.from_json(source.path, source.probe)


def clip_parameters(source: Source) -> dict[str, Any]:
    start, end = sources.clip_bounds(source)
    sf, ef = sources.clip_frame_bounds(source)
    return {**CLIP, "clip_start": start, "clip_end": end, "clip_start_frame": sf, "clip_end_frame": ef}


def make_clip_file(source: Source, key: str) -> Made:
    """Cut a frame-accurate sub-clip for a split source (used by analysis & proxies; final renders still read the
    original untouched master file at `clip_start + span`)."""
    start, end = sources.clip_bounds(source)
    sf, ef = sources.clip_frame_bounds(source)
    rate = sources.video_rate(source)
    info = _info(source)
    rel = os.path.join(folder(key), "clip.mp4")
    out = os.path.join(settings.SETTINGS.home(), rel)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = f"{out}.part.mp4"
    cmd: list[str] = [media.tool("ffmpeg"), "-nostdin", "-v", "error", "-y"]
    if rate is not None and sf > 0:
        v_seek = max(0.0, float(rate.time_of(sf) - rate.frame_s / 2))
        cmd += ["-ss", f"{v_seek:.6f}"]
    elif start > 0:
        cmd += ["-ss", f"{start:.6f}"]
    cmd += ["-i", source.path]
    if rate is not None and ef is not None:
        cmd += ["-vf", "setpts=PTS-STARTPTS", "-frames:v", str(max(1, ef - sf))]
        cmd += ["-t", f"{float(rate.time_of(max(1, ef - sf))):.6f}"]
    elif end is not None:
        cmd += ["-t", f"{max(0.0, end - start):.6f}"]
    cmd += ["-c:v", "libx264", "-crf", str(CLIP["crf"]), "-preset", str(CLIP["preset"]), "-pix_fmt", "yuv420p"]
    if info.audio is not None:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", tmp]
    subprocess.run(cmd, check=True)  # noqa: S603 - fixed ffmpeg argv with source path
    os.replace(tmp, out)
    probed = media.probe(out)
    return Made(
        rel,
        {
            "sha256": files.sha256_hex(out),
            "bytes": os.path.getsize(out),
            "duration": probed.duration,
            "probe": probed.raw,
            "clip_start": start,
            "clip_end": end,
            "clip_start_frame": sf,
            "clip_end_frame": ef,
        },
    )


def make_clip(db: Session, source: Source, *, job_id: int | None = None) -> tuple[Result, bool]:
    """Create (or return the cached) frame-accurate derived sub-clip for a clipped source."""
    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet: its clip waits for the hash job")
    params = clip_parameters(source)
    key = results.cache_key("clip", [source.sha256], PRODUCER, params)
    found = results.find(db, key)
    if found is not None and os.path.isfile(path_of(found)):
        return found, False
    source_sha = source.sha256
    results.release(db)
    made = make_clip_file(source, key)
    if found is not None:
        found.payload = made.payload
        db.commit()
        return found, True
    return results.record(
        db,
        source,
        "clip",
        PRODUCER,
        inputs=[source_sha],
        parameters=params,
        payload=made.payload,
        file=made.file,
        job_id=job_id,
    )


def media_info(db: Session, source: Source) -> tuple[str, str, media.Probe]:
    """`(path, content_sha256, probe)` for analysis and derived assets of `source`.

    For an unclipped source this is the original file (`source.path`, `source.sha256`, `source.probe`).
    For a split source (`clip_start` / `clip_end`), this is its frame-accurate derived sub-clip so every downstream
    stage (proxies, shots, transcript, speakers, stems, faces) operates on 0-based clip time with its own cache key."""
    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet")
    if not sources.is_clipped(source):
        return source.path, source.sha256, _info(source)
    key = results.cache_key("clip", [source.sha256], PRODUCER, clip_parameters(source))
    found = results.find(db, key)
    if found is None or not os.path.isfile(path_of(found)):
        raise ValueError(f"{source.name} has no derived clip yet: analysis waits for the clip stage")
    clip_path = path_of(found)
    return clip_path, str(found.payload["sha256"]), media.Probe.from_json(clip_path, found.payload["probe"])


def make_proxy(source: Source, key: str, *, path: str | None = None, info: media.Probe | None = None) -> Made:
    p = PROXY
    src_path = source.path if path is None else path
    src_info = _info(source) if info is None else info
    fields = derive.interlacing(src_path, info=src_info)
    rel = os.path.join(folder(key), "proxy.mp4")
    out = os.path.join(settings.SETTINGS.home(), rel)
    made = derive.proxy(
        src_path,
        out,
        height=int(p["height"]),
        gop=mediatime.rational(str(p["gop"])),
        crf=int(p["crf"]),
        interlace=fields,
        info=src_info,
        progress=_progress(source, "proxy"),
    )
    v = made.video
    return Made(
        rel,
        {
            "sha256": files.sha256_hex(out),
            "bytes": os.path.getsize(out),
            "width": None if v is None else v.width,
            "height": None if v is None else v.height,
            "interlace": fields,
            "audio": made.audio is not None,
        },
    )


def make_thumbnails(source: Source, key: str, *, path: str | None = None, info: media.Probe | None = None) -> Made:
    p = THUMBNAILS
    src_path = source.path if path is None else path
    src_info = _info(source) if info is None else info
    rel = os.path.join(folder(key), "thumbnails")
    target = os.path.join(settings.SETTINGS.home(), rel)
    thumbs = derive.thumbnails(
        src_path,
        target,
        every=mediatime.rational(str(p["every"])),
        height=int(p["height"]),
        info=src_info,
        progress=_progress(source, "thumbnails"),
    )
    return Made(
        rel,
        {"thumbnails": [{"time": mediatime.text(t.time), "name": os.path.basename(t.path)} for t in thumbs]},
    )


def make_peaks(source: Source, key: str, *, path: str | None = None, info: media.Probe | None = None) -> Made:
    del info
    p = PEAKS
    src_path = source.path if path is None else path
    rel = os.path.join(folder(key), "peaks.json")
    out = os.path.join(settings.SETTINGS.home(), rel)
    found = derive.peaks(
        src_path, per_second=int(p["per_second"]), rate=int(p["rate"]), progress=_progress(source, "peaks")
    )
    files.write_json_atomic(out, found.to_json(), indent=None)
    return Made(
        rel,
        {
            "sha256": files.sha256_hex(out),
            "per_second": found.per_second,
            "slices": len(found.min),
            "seconds": mediatime.text(found.seconds),
        },
    )


# Module level, so a unit test can stand in for ffmpeg (tests/unit/test_derived.py); the integration tests run these.
MAKERS: dict[str, Callable[..., Made]] = {
    "proxy": make_proxy,
    "thumbnails": make_thumbnails,
    "peaks": make_peaks,
}


def key_for(source: Source, kind: str, *, content_sha: str | None = None) -> str:
    sha = source.sha256 if content_sha is None else content_sha
    if sha is None:
        raise ValueError(f"{source.name} has no content hash yet: its {kind} waits for the hash job")
    return results.cache_key(kind, [sha], PRODUCER, parameters(kind))


def make(db: Session, source: Source, kind: str, *, job_id: int | None = None) -> tuple[Result, bool]:
    """The current `kind` asset of `source`, made if it is not there (or its file has gone), and whether it is new.
    ValueError for a source with no content hash or a kind reels does not make."""
    if kind not in MAKERS:
        raise ValueError(f"reels makes no {kind!r}: it makes {', '.join(KINDS)}")
    src_path, src_sha, src_info = media_info(db, source)
    key = key_for(source, kind, content_sha=src_sha)
    found = results.find(db, key)
    if found is not None and os.path.exists(path_of(found)):
        return found, False
    results.release(db)  # ffmpeg runs for minutes: the makers read only `source`'s columns, kept by the job's session
    maker = MAKERS[kind]
    made = maker(source, key, path=src_path, info=src_info) if sources.is_clipped(source) else maker(source, key)
    if found is not None:
        # The row is there but its file was deleted (a cleared cache): the same request, made again at the same path.
        # The row is not rewritten (results are append-only), so its payload describes the first file made.
        return found, True
    return results.record(
        db,
        source,
        kind,
        PRODUCER,
        inputs=[src_sha],
        parameters=parameters(kind),
        payload=made.payload,
        file=made.file,
        job_id=job_id,
    )
