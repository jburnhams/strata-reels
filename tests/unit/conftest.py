"""Unit-suite only: the hypothesis profile and ffmpeg's stand-in for derived assets (the shared fixtures are in
tests/conftest.py and the strata-python plugin)."""

from __future__ import annotations

import array
import os
from fractions import Fraction

import pytest
from hypothesis import HealthCheck, settings
from probes import (
    COLOUR,
    FACES,
    NO_TRACKS,
    SHOTS,
    SPEECH,
    describe_scene,
    diarize_into,
    embeddings,
    face_tracks,
    name_chapter,
)
from strata_python import derive, files, media, mediatime, render

settings.register_profile(
    "unit", deadline=None, max_examples=50, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
settings.load_profile("unit")


@pytest.fixture(autouse=True)
def made(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """ffmpeg, stood in for at strata-python's edge (`strata_python.derive`), since a unit test starts no processes.
    The app's own makers (`app.derived`) run for real on top; strata-python tests these functions against the real
    ffmpeg, and tests/integration runs the whole path on a real clip. Each stand-in writes what the real one would (an
    MP4 file, a folder of JPEGs, peaks) and records (file name, kind); the list is the fixture's value."""
    calls: list[tuple[str, str]] = []

    def interlacing(path, *, info=None, **_):
        return "tff"

    def proxy(src, out, *, info=None, progress=None, **_):
        calls.append((os.path.basename(src), "proxy"))
        if progress is not None:
            progress(1.0)
        os.makedirs(os.path.dirname(out), exist_ok=True)  # as files.atomic_path does
        with open(out, "wb") as f:
            f.write(b"mp4")
        return media.Probe.from_json(os.fspath(out), PROXY_PROBE)

    def thumbnails(src, folder, *, every=10, **_):
        calls.append((os.path.basename(src), "thumbnails"))
        os.makedirs(folder, exist_ok=True)
        step = mediatime.rational(every)
        out = []
        for i in range(2):
            path = os.path.join(folder, f"{i:06d}.jpg")
            with open(path, "wb") as f:
                f.write(b"jpg")
            out.append(derive.Thumb(i * step, path))
        return out

    def frames(src, folder, numbers, **_):
        calls.append((os.path.basename(src), "keyframes"))
        os.makedirs(folder, exist_ok=True)
        out = []
        for n in sorted(set(numbers)):
            path = os.path.join(folder, f"{n:06d}.jpg")
            with open(path, "wb") as f:
                f.write(b"jpg")
            out.append(derive.Frame(n, path))
        return out

    def peaks(src, *, per_second=50, **_):
        calls.append((os.path.basename(src), "peaks"))
        return derive.Peaks(per_second, [-0.5, -0.25], [0.5, 0.25])

    def rendered(cuts, out, *, output=None, progress=None, **_):
        # strata_python.render's stand-in: a file and the Rendered it would describe (strata-python tests the real one
        # against ffmpeg; tests/integration renders a real clip through the app).
        calls.append(
            ("+".join("gap" if isinstance(c, render.Gap) else os.path.basename(c.path) for c in cuts), "render")
        )
        if progress is not None:
            progress(1.0)
        body = repr(
            [
                ("gap", str(c.length))
                if isinstance(c, render.Gap)
                else (c.path, str(c.span.start), str(c.span.end), c.gain_db, c.grade)
                for c in cuts
            ]
        ).encode()
        with open(out, "wb") as f:
            f.write(body)
        frames = sum(
            round(c.length * 25) if isinstance(c, render.Gap) else len(c.span.frames(mediatime.Rate.parse(25)))
            for c in cuts
        )
        made = render.Rendered(
            probe=media.Probe.from_json(os.fspath(out), PROXY_PROBE),
            frames=frames,
            duration=Fraction(frames, 25),
            rate=mediatime.Rate.parse(25),
            width=768,
            height=576,
            command=["-i", *[c.path for c in cuts if isinstance(c, render.Cut)], "-f", "mp4", os.fspath(out)],
            ffmpeg="test (x264 core 0)",
            sha256=files.sha256_hex(out),
            bytes=len(body),
            cuts=[
                {"gap": True, "length": str(c.length)}
                if isinstance(c, render.Gap)
                else {
                    "path": c.path,
                    "span": c.span.to_json(),
                    **(
                        {"look": c.look.to_json()} if c.look is not None and c.look.strength > 0 else {}
                    ),  # as the real one
                }
                for c in cuts
            ],
            output=(output or render.Output()).to_json(),
        )
        return made

    monkeypatch.setattr(render, "render", rendered)
    for name, fn in [
        ("interlacing", interlacing),
        ("proxy", proxy),
        ("thumbnails", thumbnails),
        ("peaks", peaks),
        ("frames", frames),
    ]:
        monkeypatch.setattr(derive, name, fn)

    from app import still_extract

    def scan_video(src_path, info, rate, **_):
        calls.append((os.path.basename(src_path), "stills_scan"))
        dur = float(info.duration or 10.0)
        step = max(1, round(float(rate.fps) / still_extract.SAMPLE_FPS))
        count = max(2, min(20, int(dur * still_extract.SAMPLE_FPS)))
        return [
            still_extract.FrameAnalysis(
                frame=i * step,
                seconds=float(rate.time_of(i * step)),
                sharpness=100.0 + (i % 5) * 10.0,
                mean_luma=120.0,
                std_luma=40.0,
                cum_x=i * 0.15,
            )
            for i in range(count)
        ]

    monkeypatch.setattr(still_extract, "scan_video", scan_video)
    return calls


PROXY_PROBE = {
    "format": {"duration": "5400.04", "format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
    "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 720, "height": 540},
        {"codec_type": "audio", "codec_name": "aac", "channels": 2},
    ],
}


@pytest.fixture
def tape_models(fake_models, tmp_path_factory, monkeypatch: pytest.MonkeyPatch):
    """strata-models, stood in for over real HTTP (strata-python's `fake_models`), answering shots, vectors, speech,
    faces, descriptions, audio stems, and who speaks when (with voice tracks as real files) for the tape. Its settings
    are set, so each result's provenance has a model and a settings hash."""
    from app import stems

    stems_dir = tmp_path_factory.mktemp("models-stems")

    def separate_audio(_params):
        # Write tiny raw float32 PCM buffers (20s at 48 kHz = small & covers sample diarize turns) as stand-in FLACs.
        pcm = array.array("f", [0.1] * (stems.SAMPLE_RATE * 20)).tobytes()
        out = {}
        for name in stems.ALL_STEMS:
            p = stems_dir / f"{name}.flac"
            if not p.exists():
                p.write_bytes(pcm)
            out[name] = str(p)
        return {
            "stems": out,
            "levels_db": dict.fromkeys(stems.ALL_STEMS, -18.0),
            "duration": 20.0,
            "sample_rate": stems.SAMPLE_RATE,
        }

    def read_f32(path: str, *, sample_rate: int = stems.SAMPLE_RATE) -> array.array[float]:
        buf = array.array("f")
        with open(path, "rb") as f:
            buf.frombytes(f.read())
        return buf

    def write_f32(samples: array.array[float], out_path: str, *, sample_rate: int = stems.SAMPLE_RATE) -> None:
        with open(out_path, "wb") as f:
            f.write(samples.tobytes())

    monkeypatch.setattr(stems, "_read_f32_mono", read_f32)
    monkeypatch.setattr(stems, "_write_flac_mono", write_f32)

    fake_models.results.update(
        {
            "shot-boundaries": SHOTS,
            "image-embed": embeddings,
            "transcribe": SPEECH,
            "faces": FACES,
            "colour-estimate": COLOUR,
            "face-tracks": NO_TRACKS,  # nobody to name: the people gate lets the tape through (`tape_faces` has some)
            "scene-describe": describe_scene,
            "chapter-name": name_chapter,
            "diarize": diarize_into(str(tmp_path_factory.mktemp("models-out"))),
            "separate-audio": separate_audio,
        }
    )
    fake_models.models.update(
        {
            "shot-boundaries": "ffmpeg-scene-score",
            "image-embed": "clip-vit-b-32",
            "transcribe": "whisper-large-v3-turbo",
            "faces": "buffalo_l",
            "face-tracks": "buffalo_l-tracks",
            "scene-describe": "qwen3.5-9b-vl",
            "chapter-name": "qwen3.5-9b-vl",
            "diarize": "pyannote-community-1",
            "separate-audio": "bandit-v2-multi",
        }
    )
    fake_models.options.update({"shot-boundaries": {"threshold": 0.3}, "image-embed": {"half": True}})
    return fake_models


@pytest.fixture
def tape_faces(tape_models):
    """The tape with faces on it (probes.TRACKS: A in two shots, B in two): its people wait to be named."""
    tape_models.results["face-tracks"] = face_tracks
    return tape_models
