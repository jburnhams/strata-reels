"""Who speaks when on a tape: strata-models' answer, other models' answers to compare, and the person's marks
(overview §6; spec S1's "who did what", diarization's DER in spec §4).

- **From strata-models** (role `diarize`: pyannote community-1 serves it today; DiariZen and Nemotron 3 are its
  candidates, strata-models#185), the whole source at once, with one sound file per voice (`tracks`): the tape's own
  sound silenced outside that voice's turns, so a person (or a later step) can hear one voice alone. The tracks are
  copied out of strata-models' outputs into this app's home, since strata-models keeps its outputs a day. Stored as a
  result of kind `speakers` for the role's model (the pipeline's stage), and `speakers:<model>` for each model the
  person asked to compare (one kind each: a result supersedes the one of its kind, and the answers sit side by side).
- **Voices are anonymous** (S1, S2, ... in order of first speech): a model knows that voices differ, never who they
  are. Who they are is the person's word.
- **The person's marks** are one override on the tape (kind `speaker-marks`): every turn with the name the person gave
  it, a turn of nobody they could make out (`?`, strata-python's `speakers.UNCLEAR`), the answer they started from,
  and the stretch they checked. Each save supersedes the last (`overrides.change`), so the history of corrections is
  kept and a re-run of a model never touches them.
- **Agreement** is strata-python's `speakers.compare`: the diarization error rate of each answer against the marks,
  over the checked stretch only (the rest is still the draft, which would favour the model it came from), without the
  unclear stretches. The same number strata-models' eval reports, so a real tape can say which model to keep.
- **Blind by default**: answers are named A, B, C in an order fixed per tape (from its hash), so a person correcting
  does not lean to the model they expect to win; `reveal` names the models.
- **Label tracks**: the marks inside the checked stretch, as an Audacity label track, are what strata-models' eval
  `diarize-vhs` is built from (its `scripts/evals/marked_speakers.py`)."""

import dataclasses
import hashlib
import json
import logging
import os
import shutil
from collections.abc import Sequence
from typing import Any

from sqlalchemy.orm import Session
from strata_python import speakers as sp
from strata_python.clients import models as sm
from strata_python.contracts import ApiModel

from app import derived, overrides, results, settings
from app.models import Override, Result, Source

ROLE = "diarize"
APP = "strata-reels"
ASK: dict[str, Any] = {"tracks": True}  # part of the cache key: a change here is a new request
PARAMETERS: dict[str, Any] = dict(ASK)
KIND = "speakers"
# The models a person can compare on the speakers screen: strata-models' candidates for the role (strata-models#185).
MODELS = ("pyannote-community-1", "diarizen-large-v2", "nemotron-3-diarization")
log = logging.getLogger(__name__)
MARKS = "speaker-marks"  # the override's kind, on the tape
UNCLEAR = sp.UNCLEAR


def kind_of(model: str | None) -> str:
    """The result kind of one model's answer: `speakers` for the role's own (the pipeline's), `speakers:<model>`."""
    return KIND if model is None else f"{KIND}:{model}"[:40]


def _folder(key: str) -> str:
    return os.path.join(derived.folder(key), "speakers")


def diarize(db: Session, source: Source, *, model: str | None = None, job_id: int | None = None) -> tuple[Result, bool]:
    """Who speaks when on the source, by `model` (None: the role's), asked of strata-models unless the same request is
    stored with its tracks, and whether it is new. ValueError for a source with no hash or no sound;
    strata-models' `Unavailable` and `JobFailed` pass through (the job queue retries them)."""
    from app import speech  # its `has_sound`; imported here so this module does not need the transcript's

    if source.sha256 is None:
        raise ValueError(f"{source.name} has no content hash yet: its speakers wait for the hash job")
    if not speech.has_sound(source):
        raise ValueError(f"{source.name} has no sound: there is nobody to hear")
    src_path, src_sha, _ = derived.media_info(db, source)
    kind = kind_of(model)
    now = sm.role_settings(ROLE)
    if model is None and now is not None:
        planned = results.Provenance(role=ROLE, model=now.model, settings_hash=now.settings_hash)
        found = results.find(db, results.cache_key(kind, [src_sha], planned, PARAMETERS))
        if found is not None and os.path.isdir(derived.path_of(found)):
            return found, False
    if model is not None:  # a named model's settings are not known ahead: the stored answer stands until asked again
        found = next(iter(results.current(db, source, kind)), None)
        if found is not None and src_sha in (found.inputs or ()) and os.path.isdir(derived.path_of(found)):
            return found, False
    ask = {"path": os.path.abspath(src_path), **ASK}
    results.release(db)
    answer, served = sm.run_with_provenance(ROLE, ask, APP, priority="low", model=model)
    got = sm.Diarization.from_json(answer)
    provenance = results.Provenance.of(ROLE, dataclasses.asdict(served))
    rel = _folder(results.cache_key(kind, [src_sha], provenance, PARAMETERS))
    folder = os.path.join(settings.SETTINGS.home(), rel)
    os.makedirs(folder, exist_ok=True)
    files: dict[str, str] = {}
    for t in got.tracks:
        # strata-models writes the tracks on its own disk; one that is not readable from here (the service on another
        # machine) is left out and said, so the turns, which are the answer, are still kept and shown
        name = f"{t.speaker}{os.path.splitext(t.path)[1] or '.flac'}"
        try:
            shutil.copyfile(t.path, os.path.join(folder, name))
        except OSError as e:
            log.warning("%s: %s's track is not readable here (%s); kept without it", source.name, t.speaker, e)
            continue
        files[t.speaker] = name
    with open(os.path.join(folder, "answer.json"), "w", encoding="utf-8") as f:
        json.dump(answer, f)
    return results.record(
        db,
        source,
        kind,
        provenance,
        inputs=[src_sha],
        parameters=PARAMETERS,
        payload={
            "turns": [[round(t.start, 3), round(t.end, 3), t.speaker] for t in got.turns],
            "voices": len(got.voices),
            "speech_s": got.speech_s,
            "tracks": files,
        },
        file=rel,
        job_id=job_id,
    )


def answers(db: Session, source: Source) -> list[Result]:
    """Every model's current answer about the source, one per model (the pipeline's first when two are the same
    model's), in a fixed blind order."""
    expected_sha: str | None = None
    if source.sha256 is not None:
        try:
            _, expected_sha, _ = derived.media_info(db, source)
        except ValueError:
            expected_sha = None
    found: dict[str, Result] = {}
    for kind in (KIND, *(kind_of(m) for m in MODELS)):
        for r in results.current(db, source, kind):
            if r.span_start is None and (expected_sha is None or expected_sha in (r.inputs or ())):
                found.setdefault(r.model or kind, r)
    return sorted(found.values(), key=lambda r: _blind_rank(source, r.model or r.kind))


def _blind_rank(source: Source, model: str) -> str:
    return hashlib.sha256(f"{source.sha256}:{model}".encode()).hexdigest()


def turns_of(r: Result) -> list[sp.Turn]:
    return [sp.Turn(float(a), float(b), str(who)) for a, b, who in r.payload["turns"]]


def track_path(r: Result, speaker: str) -> str:
    """A voice's track of one answer. KeyError when the answer has no track for that voice."""
    name = r.payload.get("tracks", {}).get(speaker)
    if name is None:
        raise KeyError(f"the answer has no track for {speaker}")
    path = os.path.join(derived.path_of(r), name)
    if not os.path.isfile(path):
        raise KeyError(f"{speaker}'s track is gone from {derived.path_of(r)}: ask strata-models again")
    return path


# --- the person's marks -------------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Marks:
    turns: list[sp.Turn]
    drafted_from: str | None  # the model whose answer the marks started from
    checked: tuple[float, float] | None  # the stretch the person has been through
    override: Override | None


def marks_of(db: Session, source: Source) -> Marks | None:
    """The person's marks, or None before any are saved."""
    found = [o for o in overrides.active(db, "tape", source.id) if o.kind == MARKS]
    if not found:
        return None
    o = found[-1]
    v: dict[str, Any] = o.value
    checked = v.get("checked")
    return Marks(
        [sp.Turn(float(a), float(b), str(who)) for a, b, who in v["turns"]],
        v.get("drafted_from"),
        None if not checked else (float(checked[0]), float(checked[1])),
        o,
    )


def save_marks(
    db: Session,
    source: Source,
    turns: Sequence[sp.Turn],
    *,
    drafted_from: str | None,
    checked: tuple[float, float] | None,
    author: str,
) -> Marks:
    """Keep the person's marks (superseding the last). ValueError for a turn with no length or no name, or a checked
    stretch that ends before it starts."""
    for t in turns:
        if t.end <= t.start:
            raise ValueError(f"a turn of {t.speaker} at {t.start} s ends before it starts")
        if not t.speaker.strip():
            raise ValueError(f"the turn at {t.start} s needs a name, or {UNCLEAR} for one nobody could make out")
    if checked is not None and checked[1] <= checked[0]:
        raise ValueError("the checked stretch ends before it starts")
    value = {
        "turns": [[t.start, t.end, t.speaker.strip()] for t in sp.tidy(turns)],
        "drafted_from": drafted_from,
        "checked": None if checked is None else [round(checked[0], 3), round(checked[1], 3)],
    }
    old = marks_of(db, source)
    if old is not None and old.override is not None:
        overrides.change(db, old.override, value, author=author)
    else:
        overrides.add(db, "tape", source.id, MARKS, value, author=author)
    found = marks_of(db, source)
    assert found is not None  # just written  # noqa: S101
    return found


def _scored(
    turns: Sequence[sp.Turn], checked: tuple[float, float] | None
) -> tuple[list[sp.Turn], list[tuple[float, float]]]:
    """The marked voices and the stretches to leave out: the unclear ones and everything outside the checked stretch."""
    unclear = [(t.start, t.end) for t in turns if t.speaker == UNCLEAR]
    outside: list[tuple[float, float]] = []
    if checked is not None:
        outside = [(-1e9, checked[0]), (checked[1], 1e9)]
    return [t for t in turns if t.speaker != UNCLEAR], unclear + outside


def labels(marks: Marks) -> str:
    """The marks inside the checked stretch (all of them when none is set) as an Audacity label track."""
    a, b = marks.checked or (float("-inf"), float("inf"))
    inside = [sp.Turn(max(t.start, a), min(t.end, b), t.speaker) for t in marks.turns if t.end > a and t.start < b]
    voices = [t for t in inside if t.speaker != UNCLEAR]
    return sp.write_labels(voices, [(t.start, t.end) for t in inside if t.speaker == UNCLEAR])


# --- what the screen reads ---------------------------------------------------------------------------------------


class TurnOut(ApiModel):
    id: str
    start: float
    end: float
    speaker: str


class VoiceTrack(ApiModel):
    speaker: str
    url: str


class AnswerOut(ApiModel):
    id: str  # A, B, C: a blind name, fixed per tape
    model: str | None  # only with `reveal`
    voices: int
    turns: list[TurnOut]
    tracks: list[VoiceTrack]
    der: float | None  # against the marks over the checked stretch; None before there are marks to score against
    miss: float | None
    false_alarm: float | None
    confusion: float | None


class Speakers(ApiModel):
    """The speakers screen: the person's marks (or, before any, the draft they would start from), every answer, and
    how far each is from the marks."""

    marks: list[TurnOut]
    saved: bool  # False: `marks` is a draft from `drafted_from`, not yet the person's
    drafted_from: str | None  # the answer's blind name
    checked: tuple[float, float] | None
    answers: list[AnswerOut]
    comparing: int  # how many models a queued or running job is still asking
    missing: int  # how many of the candidate models have not answered
    duration: float | None
    waiting: str | None  # why there is nothing yet


def letters(source: Source, found: Sequence[Result]) -> dict[int, str]:
    """Each answer's blind name, by its model's place among every candidate model and every model that has answered,
    so a name never moves when another model answers later (a save names the answer its marks started from)."""
    models = sorted({*MODELS, *(r.model or r.kind for r in found)}, key=lambda m: _blind_rank(source, m))
    return {r.id: _letter(models.index(r.model or r.kind)) for r in found}


def _letter(i: int) -> str:
    return chr(ord("A") + i) if i < 26 else f"A{i}"


def _out(turns: Sequence[sp.Turn], prefix: str) -> list[TurnOut]:
    return [TurnOut(id=f"{prefix}{i}", start=t.start, end=t.end, speaker=t.speaker) for i, t in enumerate(turns)]


def view(db: Session, source: Source, *, reveal: bool = False, comparing: int = 0) -> Speakers:
    """What the speakers screen shows. `comparing`: how many models a queued job is still asking."""
    from app import speech

    found = answers(db, source)
    name = letters(source, found)
    marks = marks_of(db, source)
    draft = next((r for r in found if r.kind == KIND), found[0] if found else None)
    if marks is not None:
        mine, checked = marks.turns, marks.checked
        drafted = next((name[r.id] for r in found if r.model == marks.drafted_from), None)
    else:
        mine, checked = (turns_of(draft) if draft else []), None
        drafted = name[draft.id] if draft else None
    ref, ignore = _scored(mine, checked)
    out: list[AnswerOut] = []
    for r in found:
        theirs = turns_of(r)
        a = sp.compare(ref, theirs, ignore) if marks is not None else None
        out.append(
            AnswerOut(
                id=name[r.id],
                model=r.model if reveal else None,
                voices=int(r.payload.get("voices", 0)),
                turns=_out(theirs, f"{name[r.id]}-"),
                tracks=[
                    VoiceTrack(speaker=who, url=f"/api/sources/{source.id}/speakers/{r.id}/tracks/{who}")
                    for who in r.payload.get("tracks", {})
                ],
                der=None if a is None else round(a.der, 4),
                miss=None if a is None else round(a.miss, 4),
                false_alarm=None if a is None else round(a.false_alarm, 4),
                confusion=None if a is None else round(a.confusion, 4),
            )
        )
    asked = {r.model for r in found}
    waiting = None
    if not found:
        waiting = "no sound on this tape" if not speech.has_sound(source) else "strata-models has not answered yet"
    return Speakers(
        marks=_out(mine, "m"),
        saved=marks is not None,
        drafted_from=drafted,
        checked=checked,
        answers=out,
        comparing=comparing,
        missing=sum(1 for m in MODELS if m not in asked),
        duration=source.duration,
        waiting=waiting,
    )


def model_of(db: Session, source: Source, letter: str) -> str | None:
    """The model behind a blind name, for a save that says which answer the marks were drafted from."""
    found = answers(db, source)
    for r in found:
        if letters(source, found)[r.id] == letter:
            return r.model
    raise KeyError(f"there is no answer {letter}")


def compare_all(db: Session, source: Source, *, job_id: int | None = None) -> list[Result]:
    """Ask each candidate model that has not answered: the `speakers` job's work."""
    asked = {r.model for r in answers(db, source)}
    return [diarize(db, source, model=m, job_id=job_id)[0] for m in MODELS if m not in asked]
