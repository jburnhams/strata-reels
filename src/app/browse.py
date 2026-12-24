"""What the scene browser reads (R1 step 4): a source's scenes with their pictures, words and faces, its transcript and
its waveform, put together from the stored results for the web app, and the files they point at.

Nothing here asks strata-models or ffmpeg for anything: every value comes from a result a job stored (`derived`,
`shots`, `scenes`, `speech`, `describe`), so the browser shows whatever the jobs have finished, scene by scene, and says
what it is waiting for. A step that has not run is `None` (or `waiting`), never an empty answer that reads as "none".

- **Pictures of a scene** are the thumbnails made every ten seconds that fall inside it, since a strip through the scene
  shows it move on; a scene shorter than the step, which may hold none, gets its shots' keyframes instead.
- **Files are served by name from a result's payload**, never by a path from the request, so a name with `..` in it
  is simply not one of them (404). A picture's URL ends `?v=` and its result's key: the server does not read it, but a
  thumbnail made again by a new recipe has a new URL, so the browser can keep each one for good.
- **The waveform is reduced here** (`peaks`) to the number of slices the page draws: a three-hour tape at fifty slices a
  second is half a million pairs, which no page needs. Each slice keeps the lowest and highest of the ones it covers,
  so a short loud moment is never averaged away. Tape sound is quiet; the page scales the drawing (strata-react's
  `Waveform normalise`), not this, so the numbers stay the recording's own."""

import json
import os
from typing import Any, Literal

from pydantic import Field
from sqlalchemy.orm import Session
from strata_python import media, mediatime
from strata_python.contracts import ApiModel

from app import chapters, dates, derived, describe, people, results, scenes, shots, speech
from app.dates import EffectiveDate
from app.models import Result, Source
from app.sources import Described, is_clipped

PEAK_BUCKETS = 4000  # the default: a slice per pixel of a wide screen, twice over
MAX_BUCKETS = 20000


class Frame(ApiModel):
    """A picture of the scene at `time` seconds; `url` is a path from the app's root, which the page puts its base before
    (`api.url`), as for every request."""

    time: float
    url: str


class Cut(ApiModel):
    """One shot of a scene (a run between two cuts of the camcorder): where it is, its keyframe, and the person's word
    on whether a scene starts at it."""

    shot: int = Field(description="from 0, among all the tape's shots: what a mark names")
    start: float
    end: float
    frame: Frame | None = Field(description="its keyframe; None before the keyframes are made")
    mark: bool | None = Field(
        description="the person's word: True starts a scene at it, False keeps it with the scene before, None leaves "
        "it to the grouping"
    )
    capture_date: EffectiveDate | None = Field(default=None, description="date override set on this cut, if any")
    effective_capture_date: EffectiveDate | None = Field(
        default=None, description="resolved date for this cut (cut -> scene -> chapter -> video)"
    )


class Guess(ApiModel):
    guess: str
    because: str


class Who(ApiModel):
    person: str = Field(description="a name the family gave, or who they are (a woman, a boy of about five)")
    does: str


class Picture(ApiModel):
    quality: Literal["good", "fair", "poor"]
    problems: list[str]


class Description(ApiModel):
    """strata-models' description of a scene (preset `scene-describe-v2`): what is seen kept apart from what is
    guessed, each guess with its evidence."""

    summary: str
    observed: list[str]
    inferred: list[Guess]
    setting: str
    people: int
    children: int
    activity: str
    who: list[Who] = Field(default_factory=lambda: [], description="who does what (preset v3; empty before it)")
    tags: list[str]
    picture: Picture
    model: str | None = Field(description="the model that wrote it")


class InScene(ApiModel):
    """Someone the family named, seen in a scene."""

    id: int
    name: str | None
    seconds: float = Field(description="how long their face is on screen in the scene")


class Scene(ApiModel):
    """One scene: its place on the tape, how sure the cut that starts it is, and what step 3 found about it (`None`
    where that job has not run yet)."""

    index: int = Field(description="from 0, in time order")
    start: float
    end: float
    shots: int
    cuts: list[Cut] = Field(description="its shots, in time order")
    confidence: float | None = Field(description="that the cut before it starts a scene; None for the first")
    reasons: list[str] = Field(description="why the cut before it is a boundary, in words")
    frames: list[Frame]
    description: Description | None
    faces: int | None = Field(description="the most faces on any one of its keyframes; None before the faces step")
    people: list[InScene] | None = Field(description="the named people seen in it, longest first; None before the cast")
    speech: str | None = Field(
        description="what is said in it (doubtful segments left out); None before the transcript"
    )
    mark: bool | None = Field(
        description="the person's word on whether a chapter starts at it: True starts one, False keeps it with the "
        "chapter before, None leaves it to the grouping"
    )
    capture_date: EffectiveDate | None = Field(default=None, description="date override set on this scene, if any")
    effective_capture_date: EffectiveDate | None = Field(
        default=None, description="resolved date for this scene (scene -> chapter -> video)"
    )


class ChapterName(ApiModel):
    """strata-models' name for a chapter (preset `chapter-name-v2`): what its scenes show kept apart from what is
    guessed, and whether they look like more than one occasion."""

    title: str
    summary: str
    inferred: list[Guess]
    tags: list[str]
    mixed: bool = Field(description="the scenes look like more than one occasion: the grouping is in doubt")
    model: str | None = Field(description="the model that wrote it")


class Chapter(ApiModel):
    """A run of neighbouring scenes of one occasion (`chapters.group`): its place on the tape, its scenes, how sure the
    boundary that starts it is and why, and its name (`None` before the name step has run for it)."""

    index: int = Field(description="from 0, in time order")
    start: float
    end: float
    scenes: list[int] = Field(description="the indexes of its scenes")
    confidence: float | None = Field(description="that the boundary before it starts a chapter; None for the first")
    reasons: list[str] = Field(description="why the boundary before it is one, in words")
    name: ChapterName | None
    title: str | None = Field(description="the person's title for it, which wins over the name's; None for none")
    capture_date: EffectiveDate | None = Field(default=None, description="date override set on this chapter, if any")
    effective_capture_date: EffectiveDate | None = Field(
        default=None, description="resolved date for this chapter (chapter -> video)"
    )


class Analysis(ApiModel):
    """Which of the source's results exist, for the page's finding and its waiting words."""

    proxy: bool
    thumbnails: bool
    peaks: bool
    shots: int | None
    transcript: bool | None = Field(description="None for a source with no sound")
    faces: bool
    cast: bool = Field(description="who is in each scene is known (the people are named, or skipped)")
    described: int
    chapters: bool
    named: int


class Scenes(ApiModel):
    """A source's scenes as the browser shows them. `waiting` says, in a sentence, what the scenes wait for while there
    are none yet."""

    source: Described
    analysis: Analysis
    waiting: str | None
    scenes: list[Scene]
    chapters: list[Chapter] | None = Field(description="None before the scenes are grouped into chapters")
    regrouping: bool = Field(
        description="the person's marks are newer than the chapters shown: they are being grouped again"
    )
    resplitting: bool = Field(
        description="the person's marks on the cuts are newer than the scenes shown: they are being grouped again"
    )
    capture_date: EffectiveDate | None = Field(default=None, description="video-level capture date override, if any")


class Word(ApiModel):
    start: float
    end: float
    word: str
    probability: float | None


class Segment(ApiModel):
    start: float
    end: float
    text: str
    doubtful: bool = Field(description="Whisper itself doubts it is speech")
    words: list[Word]


class Transcript(ApiModel):
    """The whole source's speech, or no segments with `waiting` set before the transcript step has run."""

    language: str | None
    model: str | None
    waiting: str | None
    segments: list[Segment]


class Peaks(ApiModel):
    """The source's sound as the lowest and highest sample of each slice, -1 to 1, over `seconds`."""

    seconds: float
    min: list[float]
    max: list[float]


def _seconds(t: str) -> float:
    return float(mediatime.rational(t))


def _asset(db: Session, source: Source, kind: str) -> Result | None:
    """The current derived asset of `kind`, or None when it is not made or its file has gone."""
    if source.sha256 is None:
        return None
    try:
        _, src_sha, _ = derived.media_info(db, source)
    except ValueError:
        return None
    found = results.find(db, derived.key_for(source, kind, content_sha=src_sha))
    return found if found is not None and os.path.exists(derived.path_of(found)) else None


def thumbnails(db: Session, source: Source) -> list[tuple[str, float]]:
    """The names of a source's thumbnails and the second each is from, in time order; empty before they are made."""
    r = _asset(db, source, "thumbnails")
    if r is None:
        return []
    return [(str(x["name"]), float(mediatime.rational(x["time"]))) for x in r.payload["thumbnails"]]


def _keyframes(db: Session, source: Source, cut: Result | None) -> Result | None:
    if cut is None:
        return None
    return next(
        (r for r in results.current(db, source, "keyframes") if r.parameters.get("shots") == cut.cache_key), None
    )


def _versioned(name: str, r: Result) -> str:
    return f"{name}?v={r.cache_key[:12]}"


def _description(r: Result | None) -> Description | None:
    if r is None:
        return None
    d: dict[str, Any] = r.payload["description"]
    return Description.model_validate({**d, "model": r.model})


def scenes_of(db: Session, source: Source) -> Scenes:
    """The browser's view of `source`: its scenes with whatever has been found about each."""
    base = f"/api/sources/{source.id}"
    thumbs = _asset(db, source, "thumbnails")
    cut = shots.current(db, source)
    keys = _keyframes(db, source, cut)
    grouped = scenes.current(db, source)
    if grouped is not None and (cut is None or grouped.parameters.get("shots") != cut.cache_key):
        grouped = None  # shots found again since: the old grouping is not of these shots
    sound = speech.has_sound(source)
    said = speech.current(db, source) if sound else None
    faces = describe.current_faces(db, source)
    told = describe.current_descriptions(db, source)
    cast = people.current_cast(db, source) if grouped is not None else None
    grouped_chapters = chapters.current(db, source) if grouped is not None else None
    names = chapters.current_names(db, source) if grouped_chapters is not None else {}
    marks = chapters.marks(db, source)
    analysis = Analysis(
        proxy=_asset(db, source, "proxy") is not None,
        thumbnails=thumbs is not None,
        peaks=_asset(db, source, "peaks") is not None,
        shots=None if cut is None else sum(not s["black"] for s in cut.payload["shots"]),
        transcript=(said is not None) if sound else None,
        faces=faces is not None,
        cast=cast is not None,
        described=len(told),
        chapters=grouped_chapters is not None,
        named=len(names),
    )
    video_cd = dates.video_date(db, source)
    if grouped is None or cut is None:
        return Scenes(
            source=Described.of(source),
            analysis=analysis,
            waiting=_waiting(source, cut),
            scenes=[],
            chapters=None,
            regrouping=False,
            resplitting=False,
            capture_date=video_cd,
        )
    chapter_cds = dates.level_dates(db, source, "chapter")
    scene_cds = dates.level_dates(db, source, "scene")
    cut_cds = dates.level_dates(db, source, "cut")
    chapter_date_for_scene: dict[int, EffectiveDate | None] = {}
    if grouped_chapters is not None:
        for ch in grouped_chapters.payload["chapters"]:
            c_cd = chapter_cds.get(str(ch["start"]))
            for si in ch["scenes"]:
                chapter_date_for_scene[int(si)] = c_cd

    thumb_times = (
        []
        if thumbs is None
        else [(_seconds(t["time"]), _versioned(str(t["name"]), thumbs)) for t in thumbs.payload["thumbnails"]]
    )
    key_names = (
        {} if keys is None else {int(f["frame"]): _versioned(str(f["name"]), keys) for f in keys.payload["frames"]}
    )
    rate = mediatime.Rate.parse(grouped.payload["rate"])
    starts = {b["shot"]: b for b in grouped.payload["boundaries"]}
    cut_marks = scenes.marks(db, source)
    taken = sorted(key_names)
    every_shot: list[dict[str, Any]] = cut.payload["shots"]

    def cut_of(i: int, ch_cd: EffectiveDate | None, sc_cd: EffectiveDate | None) -> Cut:
        shot = every_shot[i]
        keyed = shots.frames_in(shot, taken)
        k_cd = cut_cds.get(str(shot["start"]))
        return Cut(
            shot=i,
            start=_seconds(shot["start"]),
            end=_seconds(shot["end"]),
            frame=Frame(time=float(rate.time_of(keyed[0])), url=f"{base}/keyframes/{key_names[keyed[0]]}")
            if keyed
            else None,
            mark=cut_marks.get(str(shot["start"])),
            capture_date=k_cd,
            effective_capture_date=dates.resolve(video_cd, ch_cd, sc_cd, k_cd),
        )

    out: list[Scene] = []
    for i, sc in enumerate(grouped.payload["scenes"]):
        start, end = _seconds(sc["start"]), _seconds(sc["end"])
        frames = [Frame(time=t, url=f"{base}/thumbnails/{n}") for t, n in thumb_times if start <= t < end]
        if not frames:
            frames = [
                Frame(time=float(rate.time_of(f)), url=f"{base}/keyframes/{key_names[f]}")
                for f in describe.scene_frames(cut.payload, sc, set(key_names))
            ]
        boundary = starts.get(sc["shots"][0])
        ch_cd = chapter_date_for_scene.get(i)
        sc_cd = scene_cds.get(str(sc["start"]))
        out.append(
            Scene(
                index=i,
                start=start,
                end=end,
                shots=len(sc["shots"]),
                cuts=[cut_of(j, ch_cd, sc_cd) for j in sc["shots"]],
                confidence=sc["confidence"],
                reasons=[] if boundary is None else list(boundary["reasons"]),
                frames=frames,
                description=_description(told.get(sc["start"])),
                faces=None if faces is None else describe.people_in(faces.payload, cut.payload, sc),
                people=None
                if cast is None
                else [InScene.model_validate(p) for p in people.in_scene(cast.payload, sc["start"])],
                speech=speech.said_in(said.payload, start, end) if said is not None else ("" if not sound else None),
                mark=marks.get(sc["start"]) if i else None,
                capture_date=sc_cd,
                effective_capture_date=dates.resolve(video_cd, ch_cd, sc_cd),
            )
        )
    return Scenes(
        source=Described.of(source),
        analysis=analysis,
        waiting=None,
        scenes=out,
        chapters=None
        if grouped_chapters is None
        else _chapters(grouped_chapters, names, chapters.titles(db, source), video_cd, chapter_cds),
        regrouping=grouped_chapters is not None and not chapters.follows_marks(db, source, grouped_chapters),
        resplitting=not scenes.follows_marks(db, source, grouped),
        capture_date=video_cd,
    )


def _chapters(
    grouped: Result,
    names: dict[str, Result],
    titles: dict[str, str],
    video_cd: EffectiveDate | None,
    chapter_cds: dict[str, EffectiveDate],
) -> list[Chapter]:
    starts = {b["scene"]: b for b in grouped.payload["boundaries"]}
    out: list[Chapter] = []
    for i, ch in enumerate(grouped.payload["chapters"]):
        boundary = starts.get(ch["scenes"][0])
        named = names.get(ch["start"])
        c_cd = chapter_cds.get(str(ch["start"]))
        out.append(
            Chapter(
                index=i,
                start=_seconds(ch["start"]),
                end=_seconds(ch["end"]),
                scenes=list(ch["scenes"]),
                confidence=ch["confidence"],
                reasons=[] if boundary is None else list(boundary["reasons"]),
                name=None
                if named is None
                else ChapterName.model_validate({**named.payload["name"], "model": named.model}),
                title=titles.get(ch["start"]),
                capture_date=c_cd,
                effective_capture_date=dates.resolve(video_cd, c_cd),
            )
        )
    return out


def _waiting(source: Source, cut: Result | None) -> str:
    if source.sha256 is None:
        return "Reading the whole file first, to know it by its content."
    if cut is None:
        return "Finding where the camera stopped and started (the shots step)."
    return "Grouping the shots into scenes (the keyframes and scenes steps)."


def transcript_of(db: Session, source: Source) -> Transcript:
    if not speech.has_sound(source):
        return Transcript(language=None, model=None, waiting=None, segments=[])
    said = speech.current(db, source)
    if said is None:
        return Transcript(language=None, model=None, waiting="Listening for speech (the transcript step).", segments=[])
    p = said.payload
    return Transcript(
        language=p["language"],
        model=said.model,
        waiting=None,
        segments=[Segment.model_validate(s) for s in p["segments"]],
    )


def reduce(lo: list[float], hi: list[float], buckets: int) -> tuple[list[float], list[float]]:
    """`buckets` slices from the given ones, each the lowest and highest of those it covers (all of them when there
    are no more than `buckets`)."""
    n = min(len(lo), len(hi))
    if n <= buckets:
        return lo[:n], hi[:n]
    out_lo: list[float] = []
    out_hi: list[float] = []
    for b in range(buckets):
        a, z = b * n // buckets, max((b + 1) * n // buckets, b * n // buckets + 1)
        out_lo.append(min(lo[a:z]))
        out_hi.append(max(hi[a:z]))
    return out_lo, out_hi


def peaks_of(db: Session, source: Source, buckets: int = PEAK_BUCKETS) -> Peaks:
    """The source's waveform in `buckets` slices. KeyError before the peaks step has made it (or for a source with no
    sound, which gets none)."""
    found = _asset(db, source, "peaks")
    if found is None:
        raise KeyError(
            f"{source.name} has no waveform yet" if speech.has_sound(source) else f"{source.name} has no sound"
        )
    with open(derived.path_of(found), encoding="utf-8") as f:
        p = json.load(f)
    lo, hi = reduce(p["min"], p["max"], max(1, min(buckets, MAX_BUCKETS)))
    return Peaks(seconds=len(p["min"]) / p["per_second"], min=lo, max=hi)


def _browser_playable_mp4(source: Source) -> bool:
    """True when the raw source is an existing, unclipped H.264 MP4 that browsers can play directly before the proxy step runs."""
    if is_clipped(source) or not os.path.isfile(source.path):
        return False
    probe = media.Probe.from_json(source.path, source.probe)
    parts = {p.strip().lower() for p in (probe.format or "").split(",")}
    return "mp4" in parts and probe.video is not None and probe.video.codec.lower() in {"h264", "avc1"}


def file_of(
    db: Session, source: Source, what: Literal["proxy", "thumbnails", "keyframes"], name: str | None = None
) -> str:
    """The path of a file the browser shows: the proxy (falling back to the source itself when it is already a
    browser-playable H.264 MP4), or a thumbnail or keyframe named in its result's payload. KeyError for anything else."""
    if what == "proxy":
        found = _asset(db, source, "proxy")
        if found is not None:
            return derived.path_of(found)
        if _browser_playable_mp4(source):
            return source.path
        raise KeyError(f"{source.name} has no browser copy yet: the proxy step makes it")
    r = _asset(db, source, "thumbnails") if what == "thumbnails" else _keyframes(db, source, shots.current(db, source))
    listed = (
        [] if r is None else [str(x["name"]) for x in r.payload["thumbnails" if what == "thumbnails" else "frames"]]
    )
    if r is None or name not in listed:
        raise KeyError(f"{source.name} has no {what[:-1]} {name}")
    return os.path.join(derived.path_of(r), name)
