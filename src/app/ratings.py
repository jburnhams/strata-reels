"""Per-source moment ratings (1 = worst .. 5 = best) stored as append-only overrides on the tape.

Keeping ratings in `overrides` (`target_kind="tape"`, `kind="rating"`) preserves them across model re-runs and keeps
edits/deletions append-only (`overrides.change` supersedes, `overrides.withdraw` removes).
"""

from __future__ import annotations

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import overrides
from app.models import Override, Source

KIND = "rating"


class RatingOut(BaseModel):
    id: int
    at: float
    rating: int


class RatingIn(BaseModel):
    at: float = Field(ge=0.0)
    rating: int = Field(ge=1, le=5)


class RatingUpdateIn(BaseModel):
    rating: int = Field(ge=1, le=5)


class RatingChangeOut(BaseModel):
    rating: RatingOut
    ratings: list[RatingOut]


def _to_out(o: Override) -> RatingOut:
    return RatingOut(id=o.id, at=float(o.value["at"]), rating=int(o.value["rating"]))


def list_ratings(db: Session, source: Source) -> list[RatingOut]:
    """Return all active ratings on `source`, sorted by timestamp (then id)."""
    rows = [o for o in overrides.active(db, "tape", source.id) if o.kind == KIND]
    out = [_to_out(o) for o in rows]
    out.sort(key=lambda r: (r.at, r.id))
    return out


def _get_active(db: Session, source: Source, rating_id: int) -> Override:
    o = db.get(Override, rating_id)
    if o is None or o.target_kind != "tape" or o.target_id != source.id or o.kind != KIND or not overrides.holds(o):
        raise KeyError(f"rating {rating_id} not found on source {source.id}")
    return o


def add_rating(db: Session, source: Source, at: float, rating: int, *, author: str = "person") -> RatingChangeOut:
    """Record a 1..5 rating at `at` seconds on `source`."""
    clamped = round(max(0.0, float(at)), 3)
    if source.duration is not None and source.duration > 0:
        clamped = min(clamped, float(source.duration))
    o = overrides.add(
        db,
        "tape",
        source.id,
        KIND,
        {"at": clamped, "rating": int(rating)},
        mode="advisory",
        author=author,
    )
    return RatingChangeOut(rating=_to_out(o), ratings=list_ratings(db, source))


def update_rating(
    db: Session, source: Source, rating_id: int, rating: int, *, author: str = "person"
) -> RatingChangeOut:
    """Supersede an active rating with a new 1..5 score at the same timestamp."""
    old = _get_active(db, source, rating_id)
    new = overrides.change(
        db,
        old,
        {"at": float(old.value["at"]), "rating": int(rating)},
        author=author,
    )
    return RatingChangeOut(rating=_to_out(new), ratings=list_ratings(db, source))


def delete_rating(db: Session, source: Source, rating_id: int) -> list[RatingOut]:
    """Withdraw an active rating and return the remaining sorted ratings."""
    old = _get_active(db, source, rating_id)
    overrides.withdraw(db, old)
    return list_ratings(db, source)
