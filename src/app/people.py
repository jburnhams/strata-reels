"""Who is on the tape: faces followed through each shot, named by the person, and who is in each scene (R2, spec S2).

Recognition is strata-models' (overview: every face model and every identity lives there, shared with the other apps);
this module asks it, keeps what it answered, and records what the person said. Jonathan asked for it on 2026-11-27: a
stage after ingest that waits until every face on the tape is named or skipped, so the scene descriptions can say who
does what.

- **Tracks** (stage `face_tracks`): strata-models' `face-tracks` on the raw footage, cut at the shots this app found,
  so no track runs across a cut. One track is one person's face through one shot, so the person names a person once
  per track, not once per frame; two tracks seen in one frame are two people. Its whole answer (boxes ten times a
  second, an embedding per track and per still) is a file, `tracks.json`, beside the stills' frames under
  `derived/<cache key>/face-tracks/`; the result's payload is the outline (each track's shot, span and stills).
- **Into the face store** (stage `store_faces`): each still of each track becomes a picture in strata-models' face
  store (app `strata-reels`, tagged with the tape, `TAG:<sha256 prefix>`), with the box and embedding face-tracks found,
  so the person's names are the same people every app knows. The app's tag is opt-in: no other app's search or
  grouping sees these faces unless it names it (family footage, other people's children).
- **Naming** (gate `name_people`, the People tab): the tracks nobody has decided about are grouped into people by
  strata-models (`group-tracks`: never two tracks seen together in one group, a known person suggested when the
  confirmed faces nearest a group agree). The person names a group (a new person or one known already), says it is
  not faces, or skips it (someone not worth a name). Names and "not a face" are decisions in the face store; a skip is
  this app's override on the tape (`face-skip`), since it is about this tape's editing and nobody's identity. Every
  answer given here is also logged as an override (`face-said`), which is the `cast` stage's input, so a name given
  after the gate still reaches the scenes. The gate approves itself once no track is left to decide (`auto`), or the
  person approves it to skip the rest. A track whose stills are all under the face store's bar (tiny or doubtful) is
  the store's to hide and never waits for a name.
- **Cast** (stage `cast`): who is in each scene, from the tracks the person named, and where each named face is on
  each keyframe, which the describer is given (`describe`, preset `scene-describe-v4`)."""

import concurrent.futures
import dataclasses
import datetime
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from strata_python import mediatime
from strata_python.clients import faces as fs
from strata_python.clients import models as sm
from strata_python.contracts import ApiModel
from strata_python.links import Links

from app import dates, derived, overrides, results, scenes, settings, shots
from app.dates import EffectiveDate
from app.models import Override, Result, Source

log = logging.getLogger(__name__)

ROLE = "face-tracks"
APP = shots.APP
TAG = APP  # every picture's app tag, made opt-in: other apps search these faces only when they name it
ASK: dict[str, Any] = {"stills": 3}  # fps and tracker are the role's (eval face-tracks-home)
MAX_SIDE = 1600  # face-tracks decodes stills at most this many pixels across (its default)
STORE = results.Provenance(role="face-store")
FOLDER = results.Provenance(role=ROLE)
VIEW_KIND = "people-view"
VIEW_PROVENANCE = results.Provenance(role=VIEW_KIND)
VIEW_VERSION = 1
PACKS_VIEW_KIND = "cast-packs-view"
PACKS_VIEW_PROVENANCE = results.Provenance(role=PACKS_VIEW_KIND)
PACKS_VIEW_VERSION = 1
SKIP, SAID, CAPTURE_DATE = "face-skip", "face-said", "capture-date"
VERSION = 1  # raise when `cast_of` changes what it gives for the same inputs

Status = Literal["named", "not-face", "skipped", "hidden", "open"]


# --- tracks -----------------------------------------------------------------------------------------------------------


def track(db: Session, source: Source, *, job_id: int | None = None) -> tuple[Result, bool]:
    """The tape's face tracks, asked of strata-models unless the same request is stored, and whether they are new.
    KeyError before the shots are found."""
    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet")
    found = shots.current(db, source)
    if found is None:
        raise KeyError(f"{source.name} has no shots yet: its faces are followed shot by shot")
    params = {**ASK, "shots": found.cache_key}
    now = sm.role_settings(ROLE)
    key: str | None = None
    if now is not None:
        planned = results.Provenance(role=ROLE, model=now.model, settings_hash=now.settings_hash)
        key = results.cache_key("face-tracks", [source.sha256], planned, params)
        stored = results.find(db, key)
        if stored is not None and os.path.isfile(_file(stored)):
            return stored, False
    # Each result keeps its own files (results are append-only): the folder is the planned model and settings' key, so
    # a changed model writes beside the old tracks, not over them; with the plan unknown, a folder of its own.
    folder_key = key or results.cache_key("face-tracks", [source.sha256], FOLDER, {**params, "nonce": uuid.uuid4().hex})
    rel = os.path.join(derived.folder(folder_key), "face-tracks")
    folder = os.path.join(settings.SETTINGS.home(), rel)
    os.makedirs(folder, exist_ok=True)
    cuts = [float(mediatime.rational(s["start"])) for s in found.payload["shots"][1:]]
    ask = {"path": os.path.abspath(source.path), "cuts": cuts, "out_dir": os.path.join(folder, "stills"), **ASK}
    results.release(db)
    answer, served = sm.run_with_provenance(ROLE, ask, APP, priority="low")
    got = sm.FaceTracks.from_json(answer)
    with open(os.path.join(folder, "tracks.json.part"), "w", encoding="utf-8") as f:
        json.dump(answer, f)
    os.replace(os.path.join(folder, "tracks.json.part"), os.path.join(folder, "tracks.json"))
    return results.record(
        db,
        source,
        "face-tracks",
        results.Provenance.of(ROLE, dataclasses.asdict(served)),
        inputs=[source.sha256],
        parameters=params,
        payload=outline(got),
        file=rel,
        job_id=job_id,
    )


def outline(got: sm.FaceTracks) -> dict[str, Any]:
    """What the result's row holds: each track's shot, span, size and stills (no boxes, no embeddings: the file has
    them), and the pairs seen together."""
    return {
        "width": got.width,
        "height": got.height,
        "fps": got.fps,
        "tracks": [
            {
                "id": t.id,
                "shot": t.shot,
                "start": round(t.start, 3),
                "end": round(t.end, 3),
                "faces": t.faces,
                "stills": [round(s.time, 3) for s in t.stills],
            }
            for t in got.tracks
        ],
        "together": [list(p) for p in got.together],
    }


def _file(r: Result) -> str:
    return os.path.join(derived.path_of(r), "tracks.json")


def tracks_of(r: Result) -> sm.FaceTracks:
    """The whole answer a `face-tracks` result was made from."""
    with open(_file(r), encoding="utf-8") as f:
        return sm.FaceTracks.from_json(json.load(f))


def current_tracks(db: Session, source: Source) -> Result | None:
    """The tracks of the current shots, or None before the stage has run for them."""
    found = shots.current(db, source)
    if found is None:
        return None
    return next(
        (r for r in results.current(db, source, "face-tracks") if r.parameters.get("shots") == found.cache_key), None
    )


# --- the face store ---------------------------------------------------------------------------------------------------


def tape_tag(source: Source) -> str:
    assert source.sha256 is not None  # noqa: S101 - its tracks needed it
    return f"{TAG}:{source.sha256[:16]}"


def still_size(width: int, height: int, max_side: int = MAX_SIDE) -> tuple[int, int]:
    """The size face-tracks writes a still's frame at: the video's, scaled to at most `max_side` across, rounded to
    even (its decoder's rule), so a box in the video's pixels can be put in the frame's."""
    k = min(1.0, max_side / max(width, height))
    return max(2, round(width * k / 2) * 2), max(2, round(height * k / 2) * 2)


def ref_of(source: Source, tracking: str, track_id: int, time: float) -> str:
    """A still's reference in the face store: the tape, the tracking it came from (its result's cache key, so a new
    tracking never answers an earlier one's stored picture), the track and the time."""
    assert source.sha256 is not None  # noqa: S101
    return f"{source.sha256[:16]}/{tracking[:16]}/t{track_id}/{time:.3f}"


def store(db: Session, source: Source, *, job_id: int | None = None) -> tuple[Result, bool]:
    """Every still of every track into the face store, one picture each, unless it is there (indexing the same ref
    again answers the stored picture). The result maps each track to its stills' faces. KeyError before the tracks."""
    tracked = current_tracks(db, source)
    if tracked is None:
        raise KeyError(f"{source.name} has no face tracks yet")
    got = tracks_of(tracked)
    # the embeddings' model, as the face store keys them: face-tracks runs the faces pack (buffalo_l), so its stills are searched beside
    # every app's photos only under that name; its own registry name (buffalo_l-tracks) matched nothing (2026-11-28, tapes stored before)
    model = str(got.raw.get("embedding_model") or sm.role_model("faces") or "buffalo_l")
    params = {"tracks": tracked.cache_key, "model": model}
    provenance = dataclasses.replace(STORE, model=model)
    stored = results.find(db, results.cache_key("face-store", [source.sha256 or ""], provenance, params))
    if stored is not None:
        return stored, False
    results.release(db)  # a call to the face store per still, hundreds of them: no transaction held across them
    fs.set_tag(TAG, opt_in=True)
    cd = capture_date_of(db, source)
    fallback_taken_at = capture_timestamp(cd)
    shot_dates = dates.effective_by_shot(db, source)
    w, h = still_size(got.width, got.height)
    kx, ky = w / got.width if got.width else 1.0, h / got.height if got.height else 1.0
    folder = os.path.join(derived.path_of(tracked), "stills")
    by_track: dict[str, list[int]] = {}
    for t in got.tracks:
        eff_cd = shot_dates.get(t.shot) if t.shot is not None else None
        t_taken_at = dates.to_timestamp(eff_cd.date) if eff_cd is not None else fallback_taken_at
        t_prec = eff_cd.precision if eff_cd is not None else (cd.precision if cd is not None else None)
        t_source = eff_cd.source if eff_cd is not None else (cd.source if cd is not None else None)
        faces: list[int] = []
        for st in t.stills:
            if not st.image or not st.embedding or len(st.bbox) != 4:
                continue
            x0, y0, x1, y1 = st.bbox
            found = {
                "bbox": [round(x0 * kx, 2), round(y0 * ky, 2), round(x1 * kx, 2), round(y1 * ky, 2)],
                "det_score": st.det_score,
                "kps": [[round(x * kx, 2), round(y * ky, 2)] for x, y in st.kps] if st.kps else None,
                "pose": st.pose or None,
                "embedding": st.embedding,
                "found_by": ROLE,
            }
            img = fs.index(
                APP,
                ref_of(source, tracked.cache_key, t.id, st.time),
                os.path.join(folder, os.path.basename(st.image)),
                tags=[tape_tag(source)],
                faces=[found],
                model=model,
                width=w,
                height=h,
                taken_at=t_taken_at,
                capture_type="video_frame",
                taken_precision=t_prec,
                taken_source=t_source,
            )
            faces += [f.id for f in img.faces[:1]]
        if faces:
            by_track[str(t.id)] = faces
    return results.record(
        db,
        source,
        "face-store",
        provenance,
        inputs=[source.sha256 or ""],
        parameters=params,
        payload={"tag": tape_tag(source), "faces": by_track},
        job_id=job_id,
    )


def current_store(db: Session, source: Source) -> Result | None:
    tracked = current_tracks(db, source)
    if tracked is None:
        return None
    return next(
        (r for r in results.current(db, source, "face-store") if r.parameters.get("tracks") == tracked.cache_key),
        None,
    )


CROPS = "face-crops"  # under the app's home: <source id>/<face id>, the face store's crops kept once fetched


def links() -> Links:
    """Signed links to files under the app's home (`strata_python.links`; the key is `links.key` there)."""
    return Links(settings.SETTINGS.home())


def crop_path(source_id: int, face_id: int) -> str:
    return f"{CROPS}/{source_id}/{face_id}"


def crop_link(source: Source, face_id: int | None) -> str | None:
    """The URL a page shows a face's crop at, or None for a track with no still. The People tab shows a crop per track
    (a long tape, hundreds at once), and each request that looked up the tape's faces held a database connection here
    (and, before the crops were kept, one in the face store too), so a page of them ran Postgres out of connections
    ("No picture", 2026-11-28). The link is written into the People answer, which already read the tape's faces, and
    signed, so the crop is served from disk with no database at all and only for faces this answer named."""
    return None if face_id is None else links().url(crop_path(source.id, face_id))


def fill_crop(path: str) -> bytes | None:
    """A crop the disk does not have yet (`web.add_files`' fill): from the face store, which says what it is in its
    first bytes. The path was signed by `crop_link`, so the face is this tape's; None (404) for any other path."""
    parts = path.split("/")
    if len(parts) != 3 or parts[0] != CROPS or not (parts[1].isdigit() and parts[2].isdigit()):
        return None
    folder = os.path.join(settings.SETTINGS.home(), CROPS, parts[1])
    for ext in _OLD:  # kept by the release before the links, under the face store's type
        if os.path.isfile(old := os.path.join(folder, parts[2] + ext)):
            with open(old, "rb") as f:
                return f.read()
    try:
        with urllib.request.urlopen(fs.crop_url(int(parts[2])), timeout=30) as r:  # noqa: S310 - the service's URL
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


_OLD = (".webp", ".jpg", ".png")


# --- what the person said ---------------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Decided:
    """Where each track of a tape stands: its person (named), not a face, skipped, or open."""

    status: dict[str, Status]
    person: dict[str, int]  # track -> identity, for named ones

    def open(self) -> list[str]:
        return [k for k, s in self.status.items() if s == "open"]


def skipped(db: Session, source: Source, kept: Result) -> set[str]:
    """The tracks the person skipped, of the tracking `kept` (a face-store result) was made from: a track id is only
    the same track within one tracking, so a skip from an earlier one does not hide a new track that has its number."""
    tracking = kept.parameters["tracks"]
    return {
        str(k)
        for o in overrides.active(db, "tape", source.id)
        if o.kind == SKIP and o.value.get("tracking") == tracking
        for k in o.value["tracks"]
    }


def said_key(db: Session, source: Source) -> list[int]:
    """Every answer the person gave about the tape's faces here (the `cast` stage's input): ids, in order."""
    return [o.id for o in overrides.active(db, "tape", source.id) if o.kind in (SKIP, SAID)]


def decisions(
    faces: Mapping[str, Sequence[int]], tag: str, images: Iterable[fs.IndexedImage] | None = None
) -> dict[int, tuple[int | None, str | None]]:
    """face id -> (person, status) for the tape's stills, read from the face store. Asked by the app's own tag, not the
    tape's (`tag`, kept for the callers): the app tag is opt-in, and the face store leaves an opt-in tag's pictures out of
    every list that does not name it, so a read by the tape's tag answered nothing and every answer the person gave
    looked unanswered after a reload (2026-11-28). The app's pictures of every tape, kept to this tape's faces."""
    want = {f for ids in faces.values() for f in ids}
    out: dict[int, tuple[int | None, str | None]] = {}
    for img in fs.images(APP, tag=TAG) if images is None else images:  # `images`: one scan shared by several tapes
        if tag not in img.tags:
            continue
        for f in img.faces:
            if f.id in want:
                out[f.id] = (f.identity_id, f.status)
    return out


# --- what the People tab asked the face store, kept a while ------------------------------------------------------------
# The tab is read on every load and after every answer, and each read asked the face store for the tape's decisions (the
# pictures a page at a time, 1.9 s on the VHS tape), each named person's name (0.6 s each) and the grouping (2.3 s): 8 to
# 10 s a load (2026-11-28). Kept in this process for KEEP_S, an answer given here updates them at once; what is changed
# on strata-models' own pages (a rename, an undo) shows within KEEP_S. Only the tab reads these: the gate and the cast run
# in job processes and always ask, so a name given here is never missed there.
KEEP_S = 300.0
_kept: dict[tuple[str, str, object], tuple[float, Any]] = {}
_kept_locks: dict[tuple[str, str, object], threading.Lock] = {}
_kept_meta_lock = threading.Lock()
_cast_ref_gen: dict[str, int] = {}
_max_view_id: dict[str, int] = {}
_forgotten_upto: dict[str, int] = {}
_revalidating: set[tuple[str, str, int]] = set()
_packs_invalidation_gen: dict[str, int] = {}
_packs_save_lock = threading.Lock()


def _db_url(db: Session) -> str:
    return str(db.get_bind().engine.url)


def _remember_view(url: str, result_id: int) -> None:
    with _kept_meta_lock:
        if result_id > _max_view_id.get(url, 0):
            _max_view_id[url] = result_id


def _is_forgotten_view(url: str, result_id: int) -> bool:
    with _kept_meta_lock:
        return result_id <= _forgotten_upto.get(url, 0)


def _clear_kept_for_refresh(url: str, kept_id: int) -> None:
    """Drop in-memory face-store entries that `people_of` and `cast_ages` read so `?refresh=true` always fetches live."""
    with _kept_meta_lock:
        _kept.pop((url, "said", kept_id), None)
        for k in [
            k
            for k in list(_kept)
            if k[0] == url
            and (
                k[1] in ("identity", "name", "estimate_dob")
                or (k[1] == "groups" and isinstance(k[2], tuple) and k[2][0] == kept_id)
            )
        ]:
            _kept.pop(k, None)


def _is_stale_snapshot(row: Result) -> bool:
    created = row.created
    if created.tzinfo is None:
        created = created.replace(tzinfo=datetime.UTC)
    return (datetime.datetime.now(datetime.UTC) - created).total_seconds() >= KEEP_S


def _revalidate_in_background(db: Session, kind: str, source_id: int) -> None:
    """Refresh an aged durable view in the background (stale-while-revalidate) so external strata-models edits surface
    within KEEP_S without blocking the tab."""
    engine = db.get_bind().engine
    if engine.url.database in (None, "", ":memory:"):
        return
    key = (str(engine.url), kind, source_id)
    with _kept_meta_lock:
        if key in _revalidating:
            return
        _revalidating.add(key)

    def _run() -> None:
        try:
            with Session(engine) as s:
                src = s.get(Source, source_id)
                if src is None:
                    return
                if kind == VIEW_KIND:
                    people_of(s, src, done=False, refresh=True)
                elif kind == PACKS_VIEW_KIND:
                    cast_reference_packs(s, src, refresh=True)
        except Exception:
            log.warning("background revalidation of %s failed for source %s", kind, source_id, exc_info=True)
        finally:
            with _kept_meta_lock:
                _revalidating.discard(key)

    threading.Thread(target=_run, name=f"revalidate-{kind}-{source_id}", daemon=True).start()


def _reuse(db: Session, what: str, key: object, make: Callable[[], Any]) -> Any:
    k = (
        _db_url(db),
        what,
        key,
    )  # the database too: tests (and a CLI beside the server) use their own
    with _kept_meta_lock:
        hit = _kept.get(k)
        if hit is not None and time.monotonic() - hit[0] < KEEP_S:
            return hit[1]
        lock = _kept_locks.setdefault(k, threading.Lock())
    with lock:
        with _kept_meta_lock:
            hit = _kept.get(k)
            if hit is not None and time.monotonic() - hit[0] < KEEP_S:
                return hit[1]
        value = make()
        with _kept_meta_lock:
            _kept[k] = (time.monotonic(), value)
        return value


def forget() -> None:
    """Drop everything kept: the next read asks the face store again."""
    with _kept_meta_lock:
        for url, high in _max_view_id.items():
            if high > _forgotten_upto.get(url, 0):
                _forgotten_upto[url] = high
        _kept.clear()
        _cast_ref_gen.clear()


def _forget_old() -> None:
    now = time.monotonic()
    with _kept_meta_lock:
        for k in [k for k, (at, _) in list(_kept.items()) if now - at >= KEEP_S]:
            _kept.pop(k, None)


def known(db: Session, *, q: str | None = None, refresh: bool = False) -> list[fs.Identity]:
    """People the face store knows for this app, cached in memory so the People tab's combobox does not wait on
    strata-models every time it mounts. Filtered in memory unless the full list hit the 200-item cap."""
    _forget_old()
    url = _db_url(db)
    if refresh:
        with _kept_meta_lock:
            _kept.pop((url, "known_identities", None), None)
    items: list[fs.Identity] = _reuse(db, "known_identities", None, lambda: fs.identities(app=APP, limit=200))
    needle = (q or "").strip().lower()
    if not needle:
        return items
    if len(items) >= 200:
        return fs.identities(app=APP, q=q, limit=200)
    return [p for p in items if needle in (p.name or "").lower()]


def _identity_of(db: Session, who: int) -> fs.Identity:
    return _reuse(db, "identity", who, lambda: fs.identity(who, app=APP))


def _estimate_dob(db: Session, who: int) -> str | None:
    """Ask strata-models to infer a circa birth year from dated confirmed faces when a person has no DOB."""

    def _ask() -> str | None:
        endpoint = f"{sm.url().rstrip('/')}/api/identities/{int(who)}/estimate-birth-date"
        req = urllib.request.Request(  # noqa: S310 - the service's URL
            endpoint,
            data=json.dumps({"app": APP, "save": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310 - the service's URL
                data = json.loads(r.read())
        except Exception:
            return None
        dob = data.get("birth_date")
        if isinstance(dob, str) and dob.strip():
            with _kept_meta_lock:
                _kept.pop((_db_url(db), "identity", who), None)
            return dob.strip()
        return None

    return _reuse(db, "estimate_dob", who, _ask)


def name_of(db: Session, who: int) -> str | None:
    return _reuse(db, "name", who, lambda: _identity_of(db, who).name)


def decide(
    faces: Mapping[str, Sequence[int]],
    said: Mapping[int, tuple[int | None, str | None]],
    skips: set[str],
    hidden: Iterable[str] = (),
) -> Decided:
    """Each track's state from its stills' decisions: named when a still is confirmed for someone (the person most of
    its confirmed stills are), not a face when every decided still is rejected with nobody, else skipped when the
    person skipped it, hidden when the store hides all its stills, else open. Pure."""
    status: dict[str, Status] = {}
    person: dict[str, int] = {}
    hide = set(hidden)
    for key, ids in faces.items():
        who = Counter(said[f][0] for f in ids if f in said and said[f][1] == "confirmed" and said[f][0] is not None)
        if who:
            status[key], person[key] = "named", int(who.most_common(1)[0][0] or 0)
        elif any(f in said and said[f][1] == "rejected" and said[f][0] is None for f in ids):
            status[key] = "not-face"
        elif key in skips:
            status[key] = "skipped"
        elif key in hide:
            status[key] = "hidden"
        else:
            status[key] = "open"
    return Decided(status, person)


# --- the People tab ---------------------------------------------------------------------------------------------------


class Suggestion(ApiModel):
    id: int
    name: str | None
    share: float = Field(description="of the confirmed faces nearest the group, the part that are this person's")


class Member(ApiModel):
    """One track of a group, as the person sees it: a still to recognise it by, so a group that holds two people can
    be split (the answer goes to the tracks chosen, the rest stay a group)."""

    track: str
    face: int | None = Field(description="the face store's id of the track's first still")
    crop: str | None = Field(description="that still's crop: a signed link, served from disk (`crop_link`)")
    seconds: float = Field(description="how long the track is on screen")
    start: float = Field(description="when it starts, seconds into the tape")


class Group(ApiModel):
    """Tracks that look like one person, nobody's yet: name it, say it is not faces, or skip it; or any of its
    tracks, when it is more than one person."""

    tracks: list[str]
    members: list[Member] = Field(description="every track of the group, the longest first")
    seconds: float = Field(description="how long its faces are on screen, all its tracks together")
    first: float = Field(description="when its first track starts, seconds into the tape")
    suggested: Suggestion | None


class Person(ApiModel):
    """Someone named on this tape."""

    id: int
    name: str | None
    tracks: int
    seconds: float
    face: int | None = Field(description="one of their stills here")
    crop: str | None = Field(description="that still's crop, as `Member.crop`")


class People(ApiModel):
    """The tape's faces as the People tab shows them. `waiting` says, in a sentence, what they wait for while there are
    none yet; `done` is the person's word that the naming is finished (the gate)."""

    waiting: str | None
    groups: list[Group]
    skipped_groups: list[Group] = Field(description="groups the person skipped, ready to re-answer")
    people: list[Person]
    open: int = Field(description="tracks nobody has decided about")
    named: int
    skipped: int
    not_faces: int
    hidden: int = Field(description="tracks whose faces are all too small or unsure to name")
    done: bool


def _current_snapshot(db: Session, source: Source, kind: str, want: Mapping[str, Any]) -> Result | None:
    for r in results.current(db, source, kind):
        if all(r.parameters.get(k) == v for k, v in want.items()):
            return r
    return None


def _save_snapshot(
    db: Session,
    source: Source,
    kind: str,
    provenance: results.Provenance,
    params: Mapping[str, Any],
    payload: dict[str, Any],
    *,
    job_id: int | None = None,
) -> Result:
    save_params = dict(params)
    existing = _current_snapshot(db, source, kind, params)
    if existing is not None:
        save_params["rev"] = int(existing.parameters.get("rev", 0)) + 1
    row, _ = results.record(
        db,
        source,
        kind,
        provenance,
        inputs=[source.sha256 or ""],
        parameters=save_params,
        payload=payload,
        job_id=job_id,
    )
    _remember_view(_db_url(db), row.id)
    return row


def _view_params(db: Session, source: Source, kept: Result) -> dict[str, Any]:
    return {"store": kept.cache_key, "said": said_key(db, source), "version": VIEW_VERSION}


def _current_view(db: Session, source: Source, kept: Result) -> Result | None:
    return _current_snapshot(db, source, VIEW_KIND, _view_params(db, source, kept))


def _save_view(db: Session, source: Source, kept: Result, view: People, *, job_id: int | None = None) -> Result:
    return _save_snapshot(
        db,
        source,
        VIEW_KIND,
        VIEW_PROVENANCE,
        _view_params(db, source, kept),
        view.model_dump(mode="json"),
        job_id=job_id,
    )


def _names_of(db: Session, ids: Sequence[int]) -> dict[int, str | None]:
    if not ids:
        return {}
    if len(ids) == 1:
        return {ids[0]: name_of(db, ids[0])}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(ids))) as pool:
        return {who: fut.result() for who, fut in [(w, pool.submit(name_of, db, w)) for w in ids]}


def people_of(db: Session, source: Source, *, done: bool, refresh: bool = False) -> People:
    """The People tab: groups of the tracks left to decide, and the people named on the tape."""
    kept = current_store(db, source)
    tracked = current_tracks(db, source)
    if kept is None or tracked is None:
        waiting = "Faces are followed once the shots are found" if tracked is None else "Faces are being stored"
        return People(
            waiting=waiting,
            groups=[],
            skipped_groups=[],
            people=[],
            open=0,
            named=0,
            skipped=0,
            not_faces=0,
            hidden=0,
            done=done,
        )
    _forget_old()
    url = _db_url(db)
    if refresh:
        _clear_kept_for_refresh(url, kept.id)
    else:
        cached = _current_view(db, source, kept)
        if cached is not None and not _is_forgotten_view(url, cached.id):
            _remember_view(url, cached.id)
            if _is_stale_snapshot(cached):
                _revalidate_in_background(db, VIEW_KIND, source.id)
            return People.model_validate({**cached.payload, "done": done})
    faces: dict[str, list[int]] = kept.payload["faces"]
    said: dict[int, tuple[int | None, str | None]] = _reuse(
        db, "said", kept.id, lambda: decisions(faces, kept.payload["tag"])
    )
    first = decide(faces, said, skipped(db, source, kept))
    got = tracks_of(tracked)
    by_id = {str(t.id): t for t in got.tracks}
    open_keys = first.open()
    grouped: fs.TrackGroups = (
        _reuse(
            db,
            "groups",
            (kept.id, tuple(sorted(open_keys))),  # an answer changes what is open, so the tracks are grouped again
            lambda: fs.group_tracks(
                {k: by_id[k].embedding for k in open_keys},
                app=APP,
                faces={k: faces[k] for k in open_keys},
                apart=[(str(a), str(b)) for a, b in got.together],
                include=[TAG],
            ),
        )
        if open_keys
        else fs.TrackGroups([], [])
    )
    state = decide(faces, said, skipped(db, source, kept), grouped.hidden)
    groups = [
        Group(
            tracks=g.tracks,
            members=members(source, g.tracks, faces, by_id),
            seconds=round(sum(by_id[k].end - by_id[k].start for k in g.tracks), 1),
            first=round(min(by_id[k].start for k in g.tracks), 1),
            suggested=None
            if g.suggested is None
            else Suggestion(id=g.suggested.identity_id, name=g.suggested.name, share=g.suggested.share),
        )
        for g in grouped.groups
    ]
    mine: dict[int, list[str]] = defaultdict(list)
    for k, who in state.person.items():
        mine[who].append(k)
    names = _names_of(db, list(mine.keys()))
    people: list[Person] = []
    for who, ks in mine.items():
        shown = members(source, [k for k in ks if k in by_id], faces, by_id)[0]
        people.append(
            Person(
                id=who,
                name=names.get(who),
                tracks=len(ks),
                seconds=round(sum(by_id[k].end - by_id[k].start for k in ks if k in by_id), 1),
                face=shown.face,
                crop=shown.crop,
            )
        )
    people.sort(key=lambda p: (-p.seconds, p.id))
    tracking = kept.parameters["tracks"]
    seen_skipped: set[str] = set()
    skipped_groups: list[Group] = []
    for o in overrides.active(db, "tape", source.id):
        if o.kind != SKIP or o.value.get("tracking") != tracking:
            continue
        ks = [
            str(k)
            for k in o.value["tracks"]
            if str(k) not in seen_skipped and state.status.get(str(k)) == "skipped" and str(k) in by_id
        ]
        if not ks:
            continue
        seen_skipped.update(ks)
        skipped_groups.append(
            Group(
                tracks=ks,
                members=members(source, ks, faces, by_id),
                seconds=round(sum(by_id[k].end - by_id[k].start for k in ks), 1),
                first=round(min(by_id[k].start for k in ks), 1),
                suggested=None,
            )
        )
    skipped_groups.sort(key=lambda g: (-g.seconds, g.first, g.tracks[0]))
    counts = Counter(state.status.values())
    view = People(
        waiting=None,
        groups=groups,
        skipped_groups=skipped_groups,
        people=people,
        open=counts["open"],
        named=counts["named"],
        skipped=counts["skipped"],
        not_faces=counts["not-face"],
        hidden=counts["hidden"],
        done=done,
    )
    _save_view(db, source, kept, view)
    return view


def members(
    source: Source, keys: Sequence[str], faces: Mapping[str, Sequence[int]], by_id: Mapping[str, sm.FaceTrack]
) -> list[Member]:
    """Every track of a group with one still each, the longest first (then the earliest), so the person sees all of
    it and can pick out the ones that are someone else."""
    order = sorted(keys, key=lambda k: (-(by_id[k].end - by_id[k].start), by_id[k].start, k))
    first = {k: next(iter(faces.get(k, ())), None) for k in order}
    return [
        Member(
            track=k,
            face=first[k],
            crop=crop_link(source, first[k]),
            seconds=round(by_id[k].end - by_id[k].start, 1),
            start=round(by_id[k].start, 1),
        )
        for k in order
    ]


class PersonOnTape(ApiModel):
    """How much of one person a tape of the project holds."""

    source_id: int
    source_name: str
    tracks: int
    seconds: float


class ProjectPerson(ApiModel):
    """Someone named on at least one tape of a project: the same face-store identity everywhere, so the tapes add up."""

    id: int
    name: str | None
    tracks: int
    seconds: float
    face: int | None = Field(description="one of their stills, from the tape that shows them longest")
    crop: str | None = Field(description="that still's crop, as `Member.crop`")
    tapes: list[PersonOnTape] = Field(description="where they are, the longest first")


class ProjectPeople(ApiModel):
    """A project's People tab, put together when read from each tape's own answers (no table of its own: a tape's
    names stay its own, and the face store already knows one person across tapes). `waiting` names the tapes whose faces
    are not stored yet, so they are not counted."""

    people: list[ProjectPerson]
    waiting: list[str]


def project_people(db: Session, tapes: Sequence[Source]) -> ProjectPeople:
    """Who is named across `tapes`, merged by the face store's identity. Uses each tape's precomputed `people-view`
    snapshot when current; otherwise reads only what each tape has decided (no grouping of open tracks) with a single
    shared app-image scan."""
    per: dict[int, list[tuple[Source, int, float, int | None, str | None, str | None]]] = defaultdict(list)
    waiting: list[str] = []
    scan: list[fs.IndexedImage] | None = (
        None  # the app's whole picture list, read once however many tapes miss the cache
    )
    url = _db_url(db)

    def decided(faces: dict[str, list[int]], tag: str) -> dict[int, tuple[int | None, str | None]]:
        nonlocal scan
        if scan is None:
            scan = list(fs.images(APP, tag=TAG))
        return decisions(faces, tag, scan)

    for source in tapes:
        kept = current_store(db, source)
        tracked = current_tracks(db, source)
        if kept is None or tracked is None:
            waiting.append(source.name)
            continue
        _forget_old()
        cached = _current_view(db, source, kept)
        if cached is not None and not _is_forgotten_view(url, cached.id):
            _remember_view(url, cached.id)
            if _is_stale_snapshot(cached):
                _revalidate_in_background(db, VIEW_KIND, source.id)
            for p in cached.payload.get("people", ()):
                per[int(p["id"])].append(
                    (source, int(p["tracks"]), float(p["seconds"]), p.get("face"), p.get("crop"), p.get("name"))
                )
            continue
        faces: dict[str, list[int]] = kept.payload["faces"]
        said: dict[int, tuple[int | None, str | None]] = _reuse(
            db, "said", kept.id, lambda f=faces, k=kept: decided(f, k.payload["tag"])
        )
        state = decide(faces, said, skipped(db, source, kept))
        by_id = {str(t.id): t for t in tracks_of(tracked).tracks}
        mine: dict[int, list[str]] = defaultdict(list)
        for k, who in state.person.items():
            if k in by_id:
                mine[who].append(k)
        for who, ks in mine.items():
            shown = members(source, ks, faces, by_id)[0]
            per[who].append(
                (
                    source,
                    len(ks),
                    round(sum(by_id[k].end - by_id[k].start for k in ks), 1),
                    shown.face,
                    shown.crop,
                    None,
                )
            )
    need_names = [who for who, seen in per.items() if all(name is None for _, _, _, _, _, name in seen)]
    fetched_names = _names_of(db, need_names)
    out: list[ProjectPerson] = []
    for who, seen in per.items():
        seen.sort(key=lambda t: (-t[2], t[0].id))
        _, _, _, top_face, top_crop, _ = seen[0]
        resolved_name = next((n for _, _, _, _, _, n in seen if n is not None), None)
        if resolved_name is None:
            resolved_name = fetched_names.get(who)
        out.append(
            ProjectPerson(
                id=who,
                name=resolved_name,
                tracks=sum(n for _, n, _, _, _, _ in seen),
                seconds=round(sum(sec for _, _, sec, _, _, _ in seen), 1),
                face=top_face,
                crop=top_crop,
                tapes=[
                    PersonOnTape(source_id=t.id, source_name=t.name, tracks=n, seconds=sec)
                    for t, n, sec, _, _, _ in seen
                ],
            )
        )
    out.sort(key=lambda p: (-p.seconds, p.id))
    return ProjectPeople(people=out, waiting=waiting)


Answer = Literal["name", "not-faces", "skip"]


def _told(db: Session, kept: Result, ids: Sequence[int], who: int | None, status: str) -> None:
    """An answer given here, into the tab's kept decisions (when it has them), so the next read shows it at once."""
    url = _db_url(db)
    with _kept_meta_lock:
        hit = _kept.get((url, "said", kept.id))
        if hit is not None:
            for f in ids:
                hit[1][f] = (who, status)
        _cast_ref_gen[url] = _cast_ref_gen.get(url, 0) + 1
        for k in [k for k in list(_kept) if k[0] == url and k[1] == "cast_references"]:
            _kept.pop(k, None)


def answer(
    db: Session,
    source: Source,
    tracks: Sequence[str],
    what: Answer,
    *,
    author: str,
    name: str | None = None,
    person: int | None = None,
) -> Override:
    """The person's answer for a group of tracks: `name` them (a new person called `name`, or `person` known
    already), say they are `not-faces`, or `skip` them. Names go to the face store; every answer is logged here, the
    `cast` stage's input. ValueError for tracks not on the tape or a name without a person."""
    kept = current_store(db, source)
    if kept is None:
        raise KeyError(f"{source.name} has no faces to name yet")
    faces: dict[str, list[int]] = kept.payload["faces"]
    unknown = [k for k in tracks if k not in faces]
    if not tracks or unknown:
        raise ValueError(f"no track {', '.join(unknown) or '(none given)'} on {source.name}")
    ids = [f for k in tracks for f in faces[k]]
    if what == "skip":
        return overrides.add(
            db, "tape", source.id, SKIP, {"tracks": list(tracks), "tracking": kept.parameters["tracks"]}, author=author
        )
    if what == "not-faces":
        batch = fs.assign(ids, None, app=APP, status="rejected", note=source.name)
        who = None
        _told(db, kept, ids, None, "rejected")
    else:
        url = _db_url(db)
        if person is None:
            if not (name or "").strip():
                raise ValueError("a new person needs a name")
            made = fs.create_identity(name=(name or "").strip(), app=APP)
            person = made.id
            with _kept_meta_lock:
                _kept[(url, "name", person)] = (time.monotonic(), made.name)
        with _kept_meta_lock:
            _kept.pop((url, "known_identities", None), None)
        batch = fs.assign(ids, person, app=APP, note=source.name)
        who = person
        _told(db, kept, ids, person, "confirmed")
    return overrides.add(
        db, "tape", source.id, SAID, {"tracks": list(tracks), "person": who, "batch": batch}, author=author
    )


def is_open(db: Session, source: Source) -> bool:
    """Whether any track of the tape is left for the person to decide (the gate's policy asks this)."""
    kept = current_store(db, source)
    if kept is None:
        return True
    faces: dict[str, list[int]] = kept.payload["faces"]
    first = decide(faces, decisions(faces, kept.payload["tag"]), skipped(db, source, kept))
    if not first.open():
        return False
    tracked = current_tracks(db, source)
    assert tracked is not None  # noqa: S101 - the store result names it
    got = {str(t.id): t for t in tracks_of(tracked).tracks}
    hidden = fs.group_tracks(
        {k: got[k].embedding for k in first.open()}, app=APP, faces={k: faces[k] for k in first.open()}, include=[TAG]
    ).hidden
    return bool(set(first.open()) - set(hidden))


# --- the cast ---------------------------------------------------------------------------------------------------------


def where(box: Sequence[float], width: int, height: int) -> str:
    """Where a face is in the picture, in words the describer can use: left, middle or right, and near or far."""
    x0, y0, x1, y1 = box[:4]
    cx = (x0 + x1) / 2 / width if width else 0.5
    side = "on the left" if cx < 1 / 3 else "on the right" if cx > 2 / 3 else "in the middle"
    tall = (y1 - y0) / height if height else 0.0
    near = ", close to the camera" if tall > 0.3 else ", far away" if tall < 0.1 else ""
    return side + near


def box_at(t: sm.FaceTrack, time: float, within: float = 0.3) -> list[float] | None:
    """The track's box nearest `time`, if it has one within `within` seconds."""
    best = min(t.boxes, key=lambda b: abs(b[0] - time), default=None)
    return None if best is None or abs(best[0] - time) > within else best[1:5]


def cast_of(
    got: sm.FaceTracks,
    person: Mapping[str, int],
    names: Mapping[int, str | None],
    scenes_payload: Mapping[str, Any],
    keyframes: Sequence[tuple[int, float]],
) -> dict[str, Any]:
    """Who is in each scene, and where each named face is on each keyframe: pure, from the tracks, the person each
    named track is, the people's names, the scenes and the keyframes (frame, seconds). A scene's people are in order
    of their time on screen in it."""
    named = [t for t in got.tracks if str(t.id) in person]
    out_scenes: list[dict[str, Any]] = []
    for sc in scenes_payload["scenes"]:
        start, end = float(mediatime.rational(sc["start"])), float(mediatime.rational(sc["end"]))
        seen: dict[int, float] = defaultdict(float)
        for t in named:
            overlap = min(end, t.end) - max(start, t.start)
            if overlap > 0:
                seen[person[str(t.id)]] += overlap
        out_scenes.append(
            {
                "start": sc["start"],
                "people": [
                    {"id": who, "name": names.get(who), "seconds": round(s, 1)}
                    for who, s in sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))
                ],
            }
        )
    frames: dict[str, list[dict[str, Any]]] = {}
    for frame, at in keyframes:
        here = [
            {"id": person[str(t.id)], "where": where(b, got.width, got.height)}
            for t in named
            if t.start - 0.3 <= at <= t.end + 0.3 and (b := box_at(t, at)) is not None
        ]
        if here:
            frames[str(frame)] = here
    return {"scenes": out_scenes, "frames": frames, "names": {str(k): v for k, v in names.items()}}


def cast(db: Session, source: Source, *, job_id: int | None = None) -> tuple[Result, bool]:
    """The tape's cast now (`cast_of`), from the tracks, the face store's decisions about them, the scenes and their
    keyframes. Recorded under a key of all of them, so a new name makes a new cast and the same one finds it."""
    kept, tracked = current_store(db, source), current_tracks(db, source)
    grouped, cut = scenes.current(db, source), shots.current(db, source)
    if kept is None or tracked is None or grouped is None or cut is None:
        raise KeyError(f"{source.name} has no stored faces or scenes yet")
    keys = next(
        (r for r in results.current(db, source, "keyframes") if r.parameters.get("shots") == cut.cache_key), None
    )
    if keys is None:
        raise KeyError(f"{source.name} has no keyframes yet")
    faces: dict[str, list[int]] = kept.payload["faces"]
    state = decide(faces, decisions(faces, kept.payload["tag"]), skipped(db, source, kept))
    names = {who: fs.identity(who, app=APP).name for who in sorted(set(state.person.values()))}
    rate = mediatime.Rate.parse(cut.payload["rate"])
    frames = [(int(f["frame"]), float(rate.time_of(int(f["frame"])))) for f in keys.payload["frames"]]
    payload = cast_of(tracks_of(tracked), state.person, names, grouped.payload, frames)
    params = {
        "version": VERSION,
        "store": kept.cache_key,
        "scenes": grouped.cache_key,
        "keyframes": keys.cache_key,
        "people": sorted(state.person.items()),
        "names": sorted((str(k), v or "") for k, v in names.items()),
    }
    return results.record(
        db,
        source,
        "cast",
        results.Provenance(role="reels-cast"),
        inputs=[source.sha256 or ""],
        parameters=params,
        payload=payload,
        job_id=job_id,
    )


def current_cast(db: Session, source: Source) -> Result | None:
    """The cast of the current scenes, or None before the stage has run for them."""
    grouped = scenes.current(db, source)
    if grouped is None:
        return None
    return next(
        (r for r in results.current(db, source, "cast") if r.parameters.get("scenes") == grouped.cache_key), None
    )


def in_scene(cast_payload: Mapping[str, Any] | None, start: str) -> list[dict[str, Any]]:
    """The named people of the scene that starts at `start`: [{id, name, seconds}]."""
    if cast_payload is None:
        return []
    none: list[dict[str, Any]] = []
    return next((list(s["people"]) for s in cast_payload["scenes"] if s["start"] == start), none)


def for_describer(cast_payload: Mapping[str, Any] | None, frames: Sequence[int]) -> list[dict[str, Any]]:
    """The describer's `people`: each named person in these keyframes (in the order given), with the frames they are
    seen in, counted from 1, and where. Empty when nobody is named."""
    if cast_payload is None:
        return []
    names: Mapping[str, Any] = cast_payload["names"]
    seen: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for i, f in enumerate(frames, 1):
        for p in cast_payload["frames"].get(str(f), []):
            seen[int(p["id"])].append({"frame": i, "where": p["where"]})
    return [{"name": names.get(str(who)) or "someone named", "seen": s} for who, s in sorted(seen.items())]


# --- capture date & restoration references (visual-research D12, D17) ------------------------------------------------


class CaptureDate(ApiModel):
    """When a tape was recorded (partial ISO `YYYY`, `YYYY-MM`, or `YYYY-MM-DD`, with precision)."""

    date: str
    precision: str
    source: str = "human"


class CastReference(ApiModel):
    """One selected reference face for restoring a cast member on this tape."""

    face_id: int
    image_id: int
    crop: str
    taken_at: float | None = None
    age_gap_years: float | None = None
    iod_px: float | None = None
    norm: float | None = None
    weight: float = 1.0


class CastPersonReferences(ApiModel):
    """One named cast member's consent state and ranked reference bundle from strata-models."""

    identity_id: int
    name: str | None = None
    allowed: bool = True
    reason: str | None = None
    references: list[CastReference] = Field(default_factory=lambda: [])


class CastReferences(ApiModel):
    """Restoration reference bundles for every named person on the tape, targeted to the tape's capture date."""

    capture_date: CaptureDate | None = None
    people: list[CastPersonReferences] = Field(default_factory=lambda: [])


def capture_date_of(db: Session, source: Source) -> CaptureDate | None:
    """The tape's active capture date override, or None if not entered yet."""
    active = [o for o in overrides.active(db, "tape", source.id) if o.kind == CAPTURE_DATE]
    if not active:
        return None
    raw = active[-1].value
    if not isinstance(raw, dict):
        return None
    v: dict[str, Any] = raw  # pyright: ignore[reportUnknownVariableType]
    if not isinstance(v.get("date"), str):
        return None
    return CaptureDate(
        date=str(v["date"]),
        precision=str(v.get("precision") or "year"),
        source=str(v.get("source") or "human"),
    )


def _sync_capture_date_to_store(db: Session, source: Source, cd: CaptureDate | None) -> int:
    """Propagate updated capture-date metadata (including hierarchical chapter/scene/cut dates) to indexed stills in one bulk call."""
    tracked = current_tracks(db, source)
    if tracked is None or tracked.file is None or current_store(db, source) is None:
        return 0
    if not os.path.isfile(_file(tracked)):
        return 0
    got = tracks_of(tracked)
    by_shot = dates.effective_by_shot(db, source)
    fallback_ts = capture_timestamp(cd)
    items: list[dict[str, Any]] = []
    for t in got.tracks:
        eff = by_shot.get(t.shot) if t.shot is not None else None
        taken_at = dates.to_timestamp(eff.date) if eff is not None else fallback_ts
        prec = eff.precision if eff is not None else (cd.precision if cd else None)
        src_kind = eff.source if eff is not None else (cd.source if cd else None)
        for st in t.stills:
            if not st.image or not st.embedding or len(st.bbox) != 4:
                continue
            items.append(
                {
                    "ref": ref_of(source, tracked.cache_key, t.id, st.time),
                    "taken_at": taken_at,
                    "taken_precision": prec,
                    "taken_source": src_kind,
                    "capture_type": "video_frame",
                }
            )
    if not items:
        return 0
    resp = _models_json("PATCH", "/api/faces/images/dates", {"app": APP, "items": items})
    return int(resp.get("updated", 0))


def set_capture_date(
    db: Session,
    source: Source,
    *,
    date: str | None,
    precision: str | None = None,
    author: str,
) -> CaptureDate | None:
    """Set, supersede, or clear (when `date is None`) the tape's capture date override."""
    existing = [o for o in overrides.active(db, "tape", source.id) if o.kind == CAPTURE_DATE]
    if date is None or not str(date).strip():
        for o in existing:
            overrides.withdraw(db, o)
        _sync_capture_date_to_store(db, source, None)
        return None
    clean_date, clean_prec = fs.validate_partial_date(str(date), precision)
    val = {"date": clean_date, "precision": clean_prec, "source": "human"}
    if existing:
        overrides.change(db, existing[-1], val, author=author)
        for o in existing[:-1]:
            overrides.withdraw(db, o)
    else:
        overrides.add(db, "tape", source.id, CAPTURE_DATE, val, author=author)
    cd = CaptureDate(date=clean_date, precision=clean_prec, source="human")
    _sync_capture_date_to_store(db, source, cd)
    return cd


def capture_timestamp(cd: CaptureDate | None) -> float | None:
    """Convert a partial `CaptureDate` into a UTC Unix timestamp (mid-year for `YYYY`, mid-month for `YYYY-MM`)."""
    if cd is None:
        return None
    parts = [int(x) for x in cd.date.split("-")]
    year = parts[0]
    month = parts[1] if len(parts) > 1 else 7
    day = parts[2] if len(parts) > 2 else (15 if len(parts) > 1 else 1)
    return datetime.datetime(year, month, day, tzinfo=datetime.UTC).timestamp()


def cast_references(
    db: Session,
    source: Source,
    *,
    k: int = 5,
) -> CastReferences:
    """Fetch C4 reference bundles from strata-models for every named person on `source`, targeted to its capture date."""
    cd = capture_date_of(db, source)
    target_ts = capture_timestamp(cd)
    kept = current_store(db, source)
    if kept is None:
        return CastReferences(capture_date=cd, people=[])

    def _build() -> CastReferences:
        faces: dict[str, list[int]] = kept.payload["faces"]
        said: dict[int, tuple[int | None, str | None]] = _reuse(
            db, "said", kept.id, lambda: decisions(faces, kept.payload["tag"])
        )
        state = decide(faces, said, skipped(db, source, kept))
        ident_ids = sorted(set(state.person.values()))
        if not ident_ids:
            return CastReferences(capture_date=cd, people=[])

        def _one_ref(pid: int) -> CastPersonReferences:
            ident = _identity_of(db, pid)
            bundle = fs.select_references(
                pid,
                target_taken_at=target_ts,
                k=k,
            )
            refs = [
                CastReference(
                    face_id=r.face_id,
                    image_id=r.image_id,
                    crop=crop_link(source, r.face_id) or "",
                    taken_at=r.taken_at,
                    age_gap_years=r.age_gap_years,
                    iod_px=r.iod_px,
                    norm=r.norm,
                    weight=r.weight,
                )
                for r in bundle.references
            ]
            return CastPersonReferences(
                identity_id=pid,
                name=ident.name,
                allowed=bundle.allowed,
                reason=bundle.reason,
                references=refs,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(ident_ids))) as pool:
            out_people = list(pool.map(_one_ref, ident_ids))
        return CastReferences(capture_date=cd, people=out_people)

    url = str(db.get_bind().engine.url)
    with _kept_meta_lock:
        gen = _cast_ref_gen.get(url, 0)
    cache_key = (kept.id, cd.date if cd else None, cd.precision if cd else None, k, gen)
    return _reuse(db, "cast_references", cache_key, _build)


class MissingDob(ApiModel):
    """A named cast member on this tape who does not yet have a birth date recorded in strata-models."""

    id: int
    name: str | None


class PersonAgeAt(ApiModel):
    """A cast member's computed age at one chapter or scene of the tape."""

    id: int
    name: str | None
    age_years: float | None = None
    age_band: str | None = None
    missing_dob: bool = False
    effective_date: EffectiveDate | None = None


class PersonAgeSummary(ApiModel):
    """A cast member's DOB status and age range across all dated levels of the tape."""

    id: int
    name: str | None
    birth_date: str | None = None
    missing_dob: bool = False
    min_age_years: float | None = None
    max_age_years: float | None = None
    age_band: str | None = None


class CastAges(ApiModel):
    """Computed ages for named cast members across video, chapters and scenes, plus everyone missing a DOB."""

    missing_dob: list[MissingDob]
    people: list[PersonAgeSummary]
    by_chapter: dict[str, list[PersonAgeAt]]
    by_scene: dict[str, list[PersonAgeAt]]


def _age_at_effective(birth_date: str | None, eff: EffectiveDate | None) -> tuple[float | None, str | None]:
    if not birth_date or eff is None:
        return None, None
    ts = dates.to_timestamp(eff.date)
    years = fs.age_at(birth_date, ts)
    if years is None:
        return None, None
    return round(years, 1), fs.age_band(years)


def cast_ages(db: Session, source: Source) -> CastAges:
    """Compute ages for every named cast member across video, chapters and scenes, flagging anyone without a DOB."""
    kept = current_store(db, source)
    if kept is None:
        return CastAges(missing_dob=[], people=[], by_chapter={}, by_scene={})
    faces: dict[str, list[int]] = kept.payload["faces"]
    said: dict[int, tuple[int | None, str | None]] = _reuse(
        db, "said", kept.id, lambda: decisions(faces, kept.payload["tag"])
    )
    state = decide(faces, said, skipped(db, source, kept))
    ident_ids = sorted(set(state.person.values()))
    if not ident_ids:
        return CastAges(missing_dob=[], people=[], by_chapter={}, by_scene={})

    dob_by_id: dict[int, str | None] = {}
    name_by_id: dict[int, str | None] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(ident_ids))) as pool:
        idents = [fut.result() for fut in [pool.submit(_identity_of, db, pid) for pid in ident_ids]]
    missing_pids: list[int] = []
    for pid, ident in zip(ident_ids, idents, strict=True):
        name_by_id[pid] = ident.name
        raw_dob = ident.fields.get("birth_date")
        dob = str(raw_dob).strip() if isinstance(raw_dob, str) and raw_dob.strip() else None
        dob_by_id[pid] = dob
        if dob is None:
            missing_pids.append(pid)
    if missing_pids:
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(missing_pids)))
        try:
            futs = {pool.submit(_estimate_dob, db, pid): pid for pid in missing_pids}
            done, _ = concurrent.futures.wait(futs, timeout=15.0)
            for fut in done:
                if not fut.cancelled() and fut.exception() is None:
                    dob_by_id[futs[fut]] = fut.result()
        finally:
            pool.shutdown(wait=False)

    vdate = dates.video_date(db, source)
    c_dates = dates.level_dates(db, source, "chapter")
    s_dates = dates.level_dates(db, source, "scene")
    grouped_scenes = scenes.current(db, source)
    from app import chapters

    grouped_chapters = chapters.current(db, source)
    cast_res = current_cast(db, source)

    chapter_date_for_scene: dict[int, EffectiveDate | None] = {}
    by_chapter: dict[str, list[PersonAgeAt]] = {}
    by_scene: dict[str, list[PersonAgeAt]] = {}
    ages_seen: dict[int, list[float]] = {pid: [] for pid in ident_ids}

    if grouped_chapters is not None:
        for ch in grouped_chapters.payload["chapters"]:
            c_cd = c_dates.get(str(ch["start"]))
            for si in ch["scenes"]:
                chapter_date_for_scene[int(si)] = c_cd

    # Per-scene ages
    scene_people_ids: dict[int, list[int]] = {}
    if grouped_scenes is not None and cast_res is not None:
        for si, sc in enumerate(grouped_scenes.payload["scenes"]):
            eff_sc = dates.resolve(vdate, chapter_date_for_scene.get(si), s_dates.get(str(sc["start"])))
            in_sc = in_scene(cast_res.payload, sc["start"])
            pids = [int(p["id"]) for p in in_sc if int(p["id"]) in name_by_id]
            scene_people_ids[si] = pids
            entries: list[PersonAgeAt] = []
            for pid in pids:
                dob = dob_by_id[pid]
                years, band = _age_at_effective(dob, eff_sc)
                if years is not None:
                    ages_seen[pid].append(years)
                entries.append(
                    PersonAgeAt(
                        id=pid,
                        name=name_by_id[pid],
                        age_years=years,
                        age_band=band,
                        missing_dob=dob is None,
                        effective_date=eff_sc,
                    )
                )
            by_scene[str(si)] = entries

    # Per-chapter ages (union of people seen in that chapter's scenes)
    if grouped_chapters is not None:
        for ci, ch in enumerate(grouped_chapters.payload["chapters"]):
            eff_ch = dates.resolve(vdate, c_dates.get(str(ch["start"])))
            seen_ch: list[int] = []
            for si in ch["scenes"]:
                for pid in scene_people_ids.get(int(si), []):
                    if pid not in seen_ch:
                        seen_ch.append(pid)
            entries_ch: list[PersonAgeAt] = []
            for pid in seen_ch:
                dob = dob_by_id[pid]
                years, band = _age_at_effective(dob, eff_ch)
                if years is not None:
                    ages_seen[pid].append(years)
                entries_ch.append(
                    PersonAgeAt(
                        id=pid,
                        name=name_by_id[pid],
                        age_years=years,
                        age_band=band,
                        missing_dob=dob is None,
                        effective_date=eff_ch,
                    )
                )
            by_chapter[str(ci)] = entries_ch

    # Per-cut (shot) dates: restrict each cut-level date override to people with a named track in that shot
    by_shot = dates.effective_by_shot(db, source)
    tracks_res = current_tracks(db, source)
    if tracks_res is not None and by_shot:
        pids_by_shot: dict[int, set[int]] = {}
        for tr in tracks_res.payload.get("tracks", []):
            pid = state.person.get(str(tr["id"]))
            if pid is not None and pid in name_by_id:
                pids_by_shot.setdefault(int(tr["shot"]), set()).add(pid)
        for sh_idx, eff_cut in by_shot.items():
            if eff_cut is None or eff_cut.inherited_from != "cut":
                continue
            for pid in sorted(pids_by_shot.get(sh_idx, ())):
                y_cut, _ = _age_at_effective(dob_by_id[pid], eff_cut)
                if y_cut is not None:
                    ages_seen[pid].append(y_cut)

    # Tape-level summary + missing DOB list
    missing: list[MissingDob] = []
    summaries: list[PersonAgeSummary] = []
    for pid in ident_ids:
        dob = dob_by_id[pid]
        if dob is None:
            missing.append(MissingDob(id=pid, name=name_by_id[pid]))
        vals = ages_seen[pid]
        if not vals and vdate is not None:
            y, _ = _age_at_effective(dob, vdate)
            if y is not None:
                vals = [y]
        min_a = min(vals) if vals else None
        max_a = max(vals) if vals else None
        summaries.append(
            PersonAgeSummary(
                id=pid,
                name=name_by_id[pid],
                birth_date=dob,
                missing_dob=dob is None,
                min_age_years=min_a,
                max_age_years=max_a,
                age_band=fs.age_band(min_a) if min_a is not None else None,
            )
        )
    return CastAges(missing_dob=missing, people=summaries, by_chapter=by_chapter, by_scene=by_scene)


class ReferencePackSlot(ApiModel):
    """One pose angle in a target-age multi-pose reference pack from strata-models."""

    pose: str
    target_yaw: float | None = None
    status: str
    image_url: str | None = None
    detected_yaw: float | None = None
    error: str | None = None


class ReferencePack(ApiModel):
    """A 5-angle target-age reference pack for one identity in strata-models."""

    id: str
    identity_id: int
    target_age: float
    gender: str | None = None
    pinned: bool = False
    slots: list[ReferencePackSlot]


class CastPersonPacks(ApiModel):
    """Target ages needed on this tape and existing/generating reference packs for one named person."""

    identity_id: int
    name: str | None = None
    missing_dob: bool = False
    target_ages: list[int]
    missing_ages: list[int]
    packs: list[ReferencePack]


class CastReferencePacks(ApiModel):
    """Target-age multi-pose reference packs for every named person on this tape."""

    people: list[CastPersonPacks]
    running: bool = False


def _models_url(path: str) -> str:
    url = sm.url().rstrip("/") + path
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"invalid strata-models URL: {url!r}")
    return url


def _models_json(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    url = _models_url(path)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
        return json.loads(resp.read())


def _models_bytes(path: str) -> tuple[bytes, str]:
    url = _models_url(path)
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310
        ct = resp.headers.get("Content-Type") or "image/png"
        return resp.read(), ct


def _parse_pack(raw: Mapping[str, Any]) -> ReferencePack:
    iid = int(raw["identity_id"])
    pid = str(raw["id"])
    slots: list[ReferencePackSlot] = []
    raw_slots: list[Mapping[str, Any]] = list(raw.get("slots") or [])
    for sl in raw_slots:
        pose = str(sl["pose"])
        has_img = sl.get("status") == "done" and bool(sl.get("portrait_url") or sl.get("crop_url"))
        slots.append(
            ReferencePackSlot(
                pose=pose,
                target_yaw=float(sl["target_yaw"]) if sl.get("target_yaw") is not None else None,
                status=str(sl.get("status") or "queued"),
                image_url=f"/api/people/{iid}/reference-packs/{pid}/images/{pose}" if has_img else None,
                detected_yaw=float(sl["detected_yaw"]) if sl.get("detected_yaw") is not None else None,
                error=str(sl["error"]) if sl.get("error") else None,
            )
        )
    return ReferencePack(
        id=pid,
        identity_id=iid,
        target_age=float(raw.get("target_age") or 0.0),
        gender=str(raw["gender"]) if raw.get("gender") else None,
        pinned=bool(raw.get("pinned", False)),
        slots=slots,
    )


def list_identity_packs(identity_id: int) -> list[ReferencePack]:
    data = _models_json("GET", f"/api/identities/{int(identity_id)}/reference-packs")
    raw_items: list[Mapping[str, Any]] = list(data.get("items") or [])
    return [_parse_pack(item) for item in raw_items]


def create_identity_pack(
    identity_id: int,
    *,
    target_age: float,
    gender: str | None = None,
) -> ReferencePack:
    body: dict[str, Any] = {"target_age": float(target_age)}
    if gender:
        body["gender"] = gender
    return _parse_pack(_models_json("POST", f"/api/identities/{int(identity_id)}/reference-packs", body))


def regenerate_reference_pack_slot(identity_id: int, pack_id: str, *, pose: str) -> ReferencePack:
    raw = _models_json(
        "POST",
        f"/api/identities/{int(identity_id)}/reference-packs/{pack_id}/regenerate",
        {"pose": pose},
    )
    return _parse_pack(raw)


def reference_pack_image(identity_id: int, pack_id: str, pose: str, *, variant: str = "portrait") -> tuple[bytes, str]:
    return _models_bytes(
        f"/api/identities/{int(identity_id)}/reference-packs/{pack_id}/images/{pose}?variant={variant}"
    )


def _target_ages_for(ages: CastAges, pid: int, summary: PersonAgeSummary) -> list[int]:
    vals: set[int] = set()
    for group in (*ages.by_scene.values(), *ages.by_chapter.values()):
        for entry in group:
            if entry.id == pid and entry.age_years is not None:
                vals.add(max(1, round(entry.age_years)))
    if summary.min_age_years is not None:
        vals.add(max(1, round(summary.min_age_years)))
    if summary.max_age_years is not None:
        vals.add(max(1, round(summary.max_age_years)))
    return sorted(vals)


def _dates_key(db: Session, source: Source) -> list[int]:
    kinds = set(dates.LEVEL_KIND.values())
    return [o.id for o in overrides.active(db, "tape", source.id) if o.kind in kinds]


def _packs_view_params(db: Session, source: Source, kept: Result) -> dict[str, Any]:
    from app import chapters

    cast_res = current_cast(db, source)
    ch_res = chapters.current(db, source)
    return {
        "store": kept.cache_key,
        "said": said_key(db, source),
        "dates": _dates_key(db, source),
        "cast": None if cast_res is None else cast_res.cache_key,
        "chapters": None if ch_res is None else ch_res.cache_key,
        "version": PACKS_VIEW_VERSION,
    }


def _current_packs_view(db: Session, source: Source, kept: Result) -> Result | None:
    return _current_snapshot(db, source, PACKS_VIEW_KIND, _packs_view_params(db, source, kept))


def _save_packs_view(
    db: Session,
    source: Source,
    kept: Result,
    payload: dict[str, Any],
    *,
    job_id: int | None = None,
) -> Result:
    return _save_snapshot(
        db,
        source,
        PACKS_VIEW_KIND,
        PACKS_VIEW_PROVENANCE,
        _packs_view_params(db, source, kept),
        payload,
        job_id=job_id,
    )


def invalidate_cast_packs(
    db: Session,
    *,
    source: Source | None = None,
    identity_id: int | None = None,
    identity_ids: Iterable[int] | None = None,
) -> None:
    """Mark cached `cast-packs-view` rows stale so the next read asks strata-models again."""
    url = _db_url(db)
    wanted: set[int] | None = None
    if identity_ids is not None:
        wanted = {int(i) for i in identity_ids}
    elif identity_id is not None:
        wanted = {int(identity_id)}
    with _packs_save_lock:
        _packs_invalidation_gen[url] = _packs_invalidation_gen.get(url, 0) + 1
        sources_list = [source] if source is not None else list(db.scalars(select(Source).order_by(Source.id)))
        for src in sources_list:
            kept = current_store(db, src)
            if kept is None:
                continue
            cur = _current_packs_view(db, src, kept)
            if cur is None or cur.payload.get("stale"):
                continue
            if wanted is not None and not any(
                int(p.get("identity_id", -1)) in wanted for p in cur.payload.get("people", ())
            ):
                continue
            _save_packs_view(db, src, kept, {"stale": True, "people": [], "running": False})


def cast_reference_packs(
    db: Session, source: Source, *, refresh: bool = False, job_id: int | None = None
) -> CastReferencePacks:
    """For every named person on this tape, compute needed target ages and fetch matching 5-pose packs from strata-models.
    Settled (`running=False`) answers are persisted as a `cast-packs-view` result so opening the People tab does not wait
    on strata-models every time."""
    kept = current_store(db, source)
    if kept is None:
        return CastReferencePacks(people=[], running=False)
    url = _db_url(db)
    with _packs_save_lock:
        gen_before = _packs_invalidation_gen.get(url, 0)
        cached = _current_packs_view(db, source, kept)
        before_id = None if cached is None else cached.id
    if refresh:
        _clear_kept_for_refresh(url, kept.id)
    elif (
        cached is not None
        and not _is_forgotten_view(url, cached.id)
        and not cached.payload.get("stale")
        and not cached.payload.get("running")
    ):
        _remember_view(url, cached.id)
        if _is_stale_snapshot(cached):
            _revalidate_in_background(db, PACKS_VIEW_KIND, source.id)
        return CastReferencePacks.model_validate(cached.payload)
    ages = cast_ages(db, source)
    out_people: list[CastPersonPacks] = []
    running = False
    if ages.people:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(ages.people))) as pool:
            packs_by_person = [fut.result() for fut in [pool.submit(list_identity_packs, s.id) for s in ages.people]]
    else:
        packs_by_person = []
    for summary, packs in zip(ages.people, packs_by_person, strict=True):
        targets = _target_ages_for(ages, summary.id, summary)
        for pack in packs:
            if any(sl.status in ("queued", "running") for sl in pack.slots):
                running = True
        missing = [age for age in targets if not any(abs(p.target_age - age) <= 0.6 for p in packs)]
        out_people.append(
            CastPersonPacks(
                identity_id=summary.id,
                name=summary.name,
                missing_dob=summary.missing_dob,
                target_ages=targets,
                missing_ages=missing,
                packs=packs,
            )
        )
    result = CastReferencePacks(people=out_people, running=running)
    with _packs_save_lock:
        if not running:
            gen_after = _packs_invalidation_gen.get(url, 0)
            latest = _current_packs_view(db, source, kept)
            latest_id = None if latest is None else latest.id
            if gen_after == gen_before and latest_id == before_id:
                _save_packs_view(db, source, kept, result.model_dump(mode="json"), job_id=job_id)
        elif cached is not None and not cached.payload.get("stale"):
            # Clear any previously settled snapshot once without writing on every subsequent running poll.
            _save_packs_view(db, source, kept, {"stale": True, "people": [], "running": False}, job_id=job_id)
    return result


def generate_cast_reference_packs(
    db: Session,
    source: Source,
    *,
    identity_id: int | None = None,
    target_age: float | None = None,
    gender: str | None = None,
) -> CastReferencePacks:
    """Queue 5-pose target-age reference packs in strata-models for one person/age, or for all missing cast ages."""
    if identity_id is not None and target_age is not None:
        create_identity_pack(identity_id, target_age=target_age, gender=gender)
        invalidate_cast_packs(db, identity_id=identity_id)
        return cast_reference_packs(db, source, refresh=True)
    current = cast_reference_packs(db, source, refresh=True)
    touched: set[int] = set()
    try:
        for person in current.people:
            if identity_id is not None and person.identity_id != identity_id:
                continue
            for age in person.missing_ages:
                create_identity_pack(person.identity_id, target_age=float(age), gender=gender)
                touched.add(person.identity_id)
    finally:
        if touched:
            invalidate_cast_packs(db, identity_ids=touched)
    return cast_reference_packs(db, source, refresh=True)


def precompute(db: Session, source: Source, *, job_id: int | None = None) -> Result | None:
    """Precompute and persist the People tab's views (`people-view`, `cast-packs-view`) and warm known identities so
    opening the People tab does not wait on strata-models."""
    kept = current_store(db, source)
    tracked = current_tracks(db, source)
    if kept is None or tracked is None:
        return None
    url = _db_url(db)
    cur = _current_view(db, source, kept)
    # Refresh when no matching snapshot exists so a worker process that cached `said` during `store_faces` never
    # persists pre-answer decisions under a newer `said_key` during `cast`.
    need_refresh = cur is None or _is_forgotten_view(url, cur.id) or _is_stale_snapshot(cur)
    people_of(db, source, done=False, refresh=need_refresh)
    try:
        cast_reference_packs(db, source, refresh=need_refresh, job_id=job_id)
    except Exception:
        log.warning("precompute cast_reference_packs failed for source %s", source.id, exc_info=True)
    try:
        known(db)
    except Exception:
        log.warning("precompute known identities failed", exc_info=True)
    return _current_view(db, source, kept)


def warm_all(engine: Engine) -> None:
    """Background startup warmer: warm known identities and precompute any tape missing a current People view."""
    with Session(engine) as s:
        try:
            known(s)
        except Exception:
            log.warning("startup warm of known identities failed", exc_info=True)
        for src in list(s.scalars(select(Source).order_by(Source.id))):
            try:
                precompute(s, src)
            except Exception:
                log.warning("startup precompute failed for source %s", src.id, exc_info=True)
