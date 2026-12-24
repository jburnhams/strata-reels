"""Which songs play in a tape: strata-models' `music-recognise` asked about the tape's music stem (spec §3, an
EvidenceArtifact like the others: `results` row of kind `songs`, with the model that made it).

Why it is a job the person starts and not a stage of the tape's pipeline: recognising a song posts clips of the music
stem to an outside service (AudD, or Shazam through ShazamIO), which is a tape's sound leaving this machine, and AudD
bills each query. So nothing here runs by itself; the Tracks tab (or `./app songs --identify`) asks, and strata-models
bounds the spend (`max_queries`). It finds the music first and asks only about the windows that cover the most of it, so
a tape of speech costs a handful of queries, not hundreds.

- **Input is the music stem** (`stems`, role `separate-audio`), not the soundtrack: speech laid over a song hides it from
  the matcher. A new split of the soundtrack makes the answer stale (`current` returns None; its cache key is in the
  result's `inputs`), and asking again re-uses nothing but the file.
- **Times are seconds in the tape** (the stem is the tape's length), so a hit seeks the tape's player directly.
- **One song is one row** (`merge`): a long song is asked about once a window, so it comes back as several hits; hits of
  the same title and artist that touch (or are a missed window apart) are one stretch.
- **A service that fails fails the job** (strata-models says so instead of answering "no songs"); a tape with no match
  has a result with no songs, which is a real answer and is kept."""

import dataclasses
import logging
from collections.abc import Mapping, Sequence
from typing import Any, cast

from pydantic import Field
from sqlalchemy.orm import Session
from strata_python.clients import models as sm
from strata_python.contracts import ApiModel

from app import results, stems
from app.models import Result, Source

log = logging.getLogger(__name__)

APP = "strata-reels"
ROLE = "music-recognise"
KIND = "songs"
# The most queries one job may spend (strata-models caps it at 30 as well): AudD bills each, Shazam rate limits them.
PARAMETERS: dict[str, Any] = {"max_queries": 30}
# Hits of one song this far apart (seconds) are one stretch: a window that missed between two that hit is not a gap in
# the song. One 12 s window is the service's own size.
MERGE_GAP_S = 12.0


class SongOut(ApiModel):
    """One song and where it plays, in seconds into the tape."""

    start: float
    end: float
    title: str
    artist: str
    url: str | None = None
    backend: str | None = Field(default=None, description="the recognition service that named it (audd or shazamio)")


class SongsOut(ApiModel):
    """The songs found in the tape's music stem, and whether they can be asked for."""

    has_music: bool = Field(description="the soundtrack has been split, so there is a music stem to ask about")
    ready: bool = Field(description="songs were asked for this split of the soundtrack")
    identifying: bool
    model: str | None = None
    queried: int | None = Field(default=None, description="how many clips were sent to the service")
    music_s: float | None = Field(default=None, description="seconds of the music stem that sounded like music")
    named_music_s: float | None = Field(default=None, description="of those, the seconds inside a named song")
    songs: list[SongOut]


def merge(hits: Sequence[Mapping[str, Any]], gap: float = MERGE_GAP_S) -> list[SongOut]:
    """The service's hits as songs: sorted by start, and a hit of the same title and artist within `gap` seconds of the
    one before it (the latest of that song so far) extends it. Comparison ignores case, since two backends spell a
    title differently."""
    songs: list[SongOut] = []
    last: dict[tuple[str, str], int] = {}
    for h in sorted(hits, key=lambda h: (float(h["start"]), float(h["end"]))):
        title, artist = str(h.get("title") or "").strip(), str(h.get("artist") or "").strip()
        if not title:
            continue
        start, end = float(h["start"]), float(h["end"])
        who = (title.casefold(), artist.casefold())
        i = last.get(who)
        if i is not None and start - songs[i].end <= gap:
            kept = songs[i]
            songs[i] = kept.model_copy(
                update={"end": max(kept.end, end), "url": kept.url or (str(h["url"]) if h.get("url") else None)}
            )
            continue
        url = h.get("url")
        backend = h.get("backend")
        songs.append(
            SongOut(
                start=start,
                end=end,
                title=title,
                artist=artist,
                url=str(url) if url else None,
                backend=str(backend) if backend else None,
            )
        )
        last[who] = len(songs) - 1
    return songs


def current(db: Session, source: Source) -> Result | None:
    """The `songs` result that was made from the tape's current music stem, or None (never asked, or the soundtrack was
    split again since)."""
    audio = stems.current(db, source)
    if audio is None:
        return None
    found = next(iter(results.current(db, source, KIND)), None)
    if found is None or audio.cache_key not in (found.inputs or ()):
        return None
    return found


def identify(
    db: Session, source: Source, *, model: str | None = None, job_id: int | None = None
) -> tuple[Result, bool]:
    """Ask `music-recognise` about the tape's music stem and keep the songs it names. Returns `(result, is_new)`.
    ValueError when the soundtrack has not been split yet (separate it first). The session is released while the
    service runs: a tape's recognition takes minutes (Shazam is paced), and the pool is small."""
    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet: recognising songs waits for the hash job")
    audio = stems.current(db, source)
    if audio is None:
        raise ValueError(f"{source.name} has no audio stems yet: separate audio before looking for songs")
    music = stems.stem_paths(audio).get("music")
    if (
        music is None
    ):  # `current` checks every stem is on disk, so this is a result with a missing key, not a deleted file
        raise ValueError(f"{source.name}: its audio stems have no music stem")
    inputs = [source.sha256, audio.cache_key]

    now = sm.role_settings(ROLE)
    if model is None and now is not None:
        planned = results.Provenance(role=ROLE, model=now.model, settings_hash=now.settings_hash)
        found = results.find(db, results.cache_key(KIND, inputs, planned, PARAMETERS))
        if found is not None:
            return found, False

    results.release(db)
    answer, served = sm.run_with_provenance(
        ROLE, {"path": music, "music": music, **PARAMETERS}, APP, priority="low", model=model
    )
    # The session was released for the minutes the service took: if the soundtrack was split again meanwhile, these
    # songs are about the old music and must not replace what is current for the new stem.
    again = stems.current(db, source)
    if again is None or again.cache_key != audio.cache_key:
        raise ValueError(f"{source.name}: the soundtrack was split again while songs were being looked for; ask again")
    hits = cast("list[Mapping[str, Any]]", answer.get("hits") or [])
    songs = merge(hits)
    log.info("%s: %d songs from %s queries", source.name, len(songs), answer.get("queried"))
    return results.record(
        db,
        source,
        KIND,
        results.Provenance.of(ROLE, dataclasses.asdict(served)),
        inputs=inputs,
        parameters=PARAMETERS,
        payload={
            "songs": [s.model_dump(exclude_none=True) for s in songs],
            "duration": answer.get("duration"),
            "backend": answer.get("backend"),
            "queried": answer.get("queried"),
            "music_s": answer.get("music_s"),
            "named_music_s": answer.get("named_music_s"),
        },
        job_id=job_id,
    )


def status(db: Session, source: Source, *, identifying: bool = False) -> SongsOut:
    """What the API and the Tracks tab show: the songs, if asked, and whether the music stem exists to ask about."""
    found = current(db, source)
    p: Mapping[str, Any] = found.payload if found is not None else {}
    return SongsOut(
        has_music=stems.current(db, source) is not None,
        ready=found is not None,
        identifying=identifying,
        model=None if found is None else found.model,
        queried=p.get("queried"),
        music_s=p.get("music_s"),
        named_music_s=p.get("named_music_s"),
        songs=[SongOut.model_validate(s) for s in cast("list[Any]", p.get("songs") or [])],
    )


class PlayOut(ApiModel):
    """One stretch of a song on one tape, in seconds into that tape."""

    source_id: int
    source_name: str
    start: float
    end: float


class ProjectSongOut(ApiModel):
    """A song as the project's Songs tab shows it: every tape and stretch where it plays."""

    title: str
    artist: str
    url: str | None = None
    seconds: float = Field(description="how long it plays in all, across the tapes")
    plays: list[PlayOut] = Field(description="where it plays: the project's tape order, then time")


class ProjectSongsOut(ApiModel):
    """The songs recognised on a project's tapes, merged by title and artist. Recognition stays a request per tape
    (clips leave this machine and AudD bills each query), so a tape never asked is named here, not asked for."""

    songs: list[ProjectSongOut]
    not_asked: list[str] = Field(
        description="tapes whose current music stem has no recognition result: never asked, or split again since"
    )
    no_music: list[str] = Field(
        description="tapes whose soundtrack is not split yet, so there is no music to ask about"
    )


def project_songs(db: Session, tapes: Sequence[Source]) -> ProjectSongsOut:
    """Each tape's own songs (`status`), merged across `tapes` by title and artist, ignoring case as `merge` does.
    A song is listed once with all its stretches; the order is the one heard longest first. Reads only results already
    kept: nothing here asks the recognition service."""
    found: dict[tuple[str, str], ProjectSongOut] = {}
    not_asked: list[str] = []
    no_music: list[str] = []
    total: dict[tuple[str, str], float] = {}  # full precision; rounded once at the end
    for tape in tapes:
        got = status(db, tape)
        if not got.has_music:
            no_music.append(tape.name)
        elif not got.ready:
            not_asked.append(tape.name)
        for s in got.songs:
            key = (s.title.casefold(), s.artist.casefold())
            kept = found.get(key)
            if kept is None:
                kept = found[key] = ProjectSongOut(title=s.title, artist=s.artist, url=s.url, seconds=0.0, plays=[])
            elif kept.url is None:
                kept.url = s.url
            kept.plays.append(PlayOut(source_id=tape.id, source_name=tape.name, start=s.start, end=s.end))
            total[key] = total.get(key, 0.0) + (s.end - s.start)
    for key, kept in found.items():
        kept.seconds = round(total[key], 1)
    out = sorted(found.values(), key=lambda p: (-p.seconds, p.title.casefold(), p.artist.casefold()))
    return ProjectSongsOut(songs=out, not_asked=not_asked, no_music=no_music)
