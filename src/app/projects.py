"""Projects (overview §6a): a named collection of sources worked on together. A project owns which sources are in it and
in what order, and the reels made from them; it owns none of what the per-source pipeline found, so a tape in two
projects is analysed once and both see the same results. The "Library" is where footage goes when the person does not
say a project, and where the migration put everything that existed before projects."""

import datetime
import math
from typing import Any

from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from strata_python.contracts import ApiModel

from app import looks, sources
from app.models import Project, ProjectSource, Reel, Source, SourceGroup

LIBRARY = "Library"
NAME_CHARS = 200
MIN_OUTPUT_HEIGHT = 144
MAX_OUTPUT_HEIGHT = 4320
GRAIN_METHODS = ("shaped", "gauss", "boolean")


class ProjectOut(ApiModel):
    """A project in the list."""

    id: int
    name: str
    created: datetime.datetime
    sources: int
    reels: int
    look: str | None = Field(description="the id of the look applied to every render, None for none (`looks`)")
    look_strength: float = Field(description="how much of the look, 0 to 1")
    neutralise: bool = Field(description="whether renders get each shot's colour fix (`colour`)")
    aspect_ratio: str | None = Field(
        default=None,
        description='target output aspect ratio as "W:H" (e.g. "16:9", "9:16"), or None to match source',
    )
    output_height: int | None = Field(
        default=None,
        description="target output resolution in vertical lines (e.g. 720, 1080, 2160), or None to match source",
    )
    grain_method: str | None = Field(
        default=None,
        description='film grain renderer applied to exports ("shaped", "gauss", "boolean"), or None for off',
    )
    grain_strength: float = Field(default=4.0, description="film grain strength (0 to 25, default 4)")
    grain_size: float = Field(default=1.0, description="film grain size/radius (0.25 to 4, default 1)")


class SourceLookOut(ApiModel):
    """The look a source has in a project (none for the sources with none)."""

    source_id: int
    look: str = Field(description="the id of the look laid on this source's cuts in this project (`looks`)")
    look_strength: float = Field(description="how much of it, 0 to 1")


class ProjectDetail(ProjectOut):
    """A project with its sources, in the order it plays them."""

    members: list[sources.Described]
    source_looks: list[SourceLookOut] = Field(description="the sources that have a look of their own in this project")
    source_groups: list[sources.SourceGroupOut] = Field(
        description="logical groups of split sources represented in this project, in project order",
    )


def _utc(t: datetime.datetime) -> datetime.datetime:
    return t.replace(tzinfo=datetime.UTC) if t.tzinfo is None else t.astimezone(datetime.UTC)  # SQLite keeps no zone


def _clean(name: str) -> str:
    named = " ".join(name.split())
    if not named or len(named) > NAME_CHARS:
        raise ValueError(f"a project's name is 1 to {NAME_CHARS} characters")
    return named


def create(db: Session, name: str) -> Project:
    """A new, empty project. ValueError for a name that is empty, too long or already a project's."""
    named = _clean(name)
    if db.scalars(select(Project).where(Project.name == named)).first() is not None:
        raise ValueError(f"there is already a project called {named}")
    project = Project(name=named)
    db.add(project)
    db.flush()
    return project


def library(db: Session) -> Project:
    """The Library, made when it is first needed."""
    found = db.scalars(select(Project).where(Project.name == LIBRARY)).first()
    return found if found is not None else create(db, LIBRARY)


def get(db: Session, project_id: int) -> Project:
    found = db.get(Project, project_id)
    if found is None:
        raise KeyError(f"there is no project {project_id}")
    return found


def all_projects(db: Session) -> list[Project]:
    """Every project, oldest first."""
    return list(db.scalars(select(Project).order_by(Project.id)))


def rename(db: Session, project: Project, name: str) -> Project:
    """Give a project another name (ValueError as `create`)."""
    named = _clean(name)
    other = db.scalars(select(Project).where(Project.name == named, Project.id != project.id)).first()
    if other is not None:
        raise ValueError(f"there is already a project called {named}")
    project.name = named
    db.flush()
    return project


def parse_aspect(value: str | None) -> float | None:
    """Parse an aspect ratio string `"W:H"` into `W / H`, or `None` for match-source (`None`, `""`, `"source"`)."""
    if value is None:
        return None
    text = value.strip()
    if not text or text.lower() == "source":
        return None
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError(f"aspect_ratio must be 'W:H' (e.g. '16:9' or '9:16'), got {value!r}")
    try:
        w, h = float(parts[0].strip()), float(parts[1].strip())
    except ValueError as exc:
        raise ValueError(f"aspect_ratio must contain positive numbers, got {value!r}") from exc
    if not (math.isfinite(w) and math.isfinite(h) and w > 0.0 and h > 0.0):
        raise ValueError(f"aspect_ratio numbers must be positive and finite, got {value!r}")
    ratio = w / h
    if ratio < 0.2 or ratio > 5.0:
        raise ValueError(f"aspect_ratio {value!r} is out of range (must be between 1:5 and 5:1)")
    return ratio


def normalize_aspect(value: str | None) -> str | None:
    """Validate and canonicalise an aspect ratio string, returning `None` for match-source."""
    if value is None or parse_aspect(value) is None:
        return None
    w_f, h_f = (float(p.strip()) for p in value.strip().split(":"))

    def _fmt(n: float) -> str:
        return str(int(n)) if n == int(n) else f"{n:g}"

    return f"{_fmt(w_f)}:{_fmt(h_f)}"


def set_aspect(db: Session, project: Project, aspect_ratio: str | None) -> Project:
    """Set the project's target output aspect ratio (`None` for match source)."""
    project.aspect_ratio = normalize_aspect(aspect_ratio)
    db.flush()
    return project


def set_resolution(db: Session, project: Project, output_height: int | None) -> Project:
    """Set the project's target vertical resolution in lines (`None` for match source)."""
    if output_height is not None:
        if isinstance(output_height, bool) or not (MIN_OUTPUT_HEIGHT <= output_height <= MAX_OUTPUT_HEIGHT):
            raise ValueError(f"output_height must be between {MIN_OUTPUT_HEIGHT} and {MAX_OUTPUT_HEIGHT} lines")
        if output_height % 2 != 0:
            raise ValueError("output_height must be an even number of lines")
    project.output_height = output_height
    db.flush()
    return project


def set_grain(db: Session, project: Project, method: str | None, strength: float = 4.0, size: float = 1.0) -> Project:
    """Set the project's film grain renderer (`None` for off), strength (0..25), and grain size (0.25..4.0)."""
    if method is not None and method not in GRAIN_METHODS:
        raise ValueError(f"grain_method must be one of {', '.join(GRAIN_METHODS)}, got {method!r}")
    if not (math.isfinite(strength) and 0.0 <= strength <= 25.0):
        raise ValueError("grain_strength must be between 0 and 25")
    if not (math.isfinite(size) and 0.25 <= size <= 4.0):
        raise ValueError("grain_size must be between 0.25 and 4")
    project.grain_method = method
    project.grain_strength = float(strength)
    project.grain_size = float(size)
    db.flush()
    return project


def set_look(
    db: Session, project: Project, look: str | None, strength: float, neutralise: bool | None = None
) -> Project:
    """Choose the project's look (None for none) and how much of it. KeyError for an id that is not a look, ValueError for
    a strength outside 0 to 1; `neutralise` (None leaves it) says whether renders get each shot's colour fix. Renders already made keep the look they were made with; the next one uses this."""
    if not 0.0 <= strength <= 1.0:
        raise ValueError("a look's strength is 0 to 1")
    project.look = None if look is None else looks.check(look)
    project.look_strength = strength
    if neutralise is not None:
        project.neutralise = neutralise
    db.flush()
    return project


def _link(db: Session, project: Project, source: Source) -> ProjectSource:
    link = db.get(ProjectSource, (project.id, source.id))
    if link is None:
        raise KeyError(f"{source.name} is not in the project {project.name}")
    return link


def set_source_look(db: Session, project: Project, source: Source, look: str | None, strength: float) -> None:
    """Give `source` a look in `project` (None clears it): laid on each of its cuts in this project's renders, after the shot's
    colour fix, before the project's own look. Another project keeps its own. KeyError for a source not in the project or an id
    that is not a look, ValueError for a strength outside 0 to 1. Renders made already keep the look they had."""
    if not 0.0 <= strength <= 1.0:
        raise ValueError("a look's strength is 0 to 1")
    link = _link(db, project, source)
    link.look = None if look is None else looks.check(look)
    link.look_strength = strength
    db.flush()


def source_looks(db: Session, project: Project) -> dict[int, tuple[str, float]]:
    """Each source's own look in `project`: source id -> (look id, strength), only those that have one."""
    rows = db.scalars(
        select(ProjectSource).where(ProjectSource.project_id == project.id, ProjectSource.look.is_not(None))
    )
    return {r.source_id: (r.look, r.look_strength) for r in rows if r.look is not None}


def _lock(db: Session, project: Project) -> None:
    """Hold the project's row until the transaction ends, so adding, removing and making a reel in it happen one at a
    time: two additions cannot take the same position, and a reel cannot be made from a source being removed. A no-op
    on SQLite, which writes one at a time anyway."""
    db.execute(select(Project.id).where(Project.id == project.id).with_for_update())


def add_source(db: Session, project: Project, source: Source) -> bool:
    """Put `source` in `project`, last in its order; False when it was already there."""
    _lock(db, project)
    if db.get(ProjectSource, (project.id, source.id)) is not None:
        return False
    last = db.scalar(select(func.max(ProjectSource.position)).where(ProjectSource.project_id == project.id)) or 0
    db.add(ProjectSource(project_id=project.id, source_id=source.id, position=last + 1))
    db.flush()
    return True


def remove_source(db: Session, project: Project, source: Source) -> None:
    """Take `source` out of `project`, closing the gap in its order. The source and its results stay, as in any other
    project. ValueError while a reel of the project is cut from it (or, for its last source, a reel across the project exists), KeyError when it is not in the project."""
    _lock(db, project)
    link = db.get(ProjectSource, (project.id, source.id))
    if link is None:
        raise KeyError(f"{source.name} is not in the project {project.name}")
    if db.scalars(select(Reel).where(Reel.project_id == project.id, Reel.source_id == source.id)).first() is not None:
        raise ValueError(f"{source.name} has a reel in {project.name}: take the reel away first")
    # A reel across the project reads its tapes from the members: the last one cannot go while it exists (and the
    # downgrade of its migration needs a member to give such a reel).
    if db.scalar(select(func.count()).select_from(ProjectSource).where(ProjectSource.project_id == project.id)) == 1:
        whole = db.scalars(select(Reel).where(Reel.project_id == project.id, Reel.source_id.is_(None))).first()
        if whole is not None:
            raise ValueError(
                f"{project.name} has a reel across all its sources: take the reel away before its last source"
            )
    db.delete(link)
    db.flush()
    left = db.scalars(
        select(ProjectSource).where(ProjectSource.project_id == project.id).order_by(ProjectSource.position)
    )
    for position, row in enumerate(left, start=1):
        row.position = position
    db.flush()


def members(db: Session, project: Project) -> list[Source]:
    """The project's sources in the order it plays them."""
    q = (
        select(Source)
        .join(ProjectSource, ProjectSource.source_id == Source.id)
        .where(ProjectSource.project_id == project.id)
        .order_by(ProjectSource.position)
    )
    return list(db.scalars(q))


def contains(db: Session, project: Project, source: Source) -> bool:
    return db.get(ProjectSource, (project.id, source.id)) is not None


def projects_of(db: Session, source: Source) -> list[Project]:
    """The projects a source is in, oldest first."""
    q = select(Project).join(ProjectSource, ProjectSource.project_id == Project.id)
    return list(db.scalars(q.where(ProjectSource.source_id == source.id).order_by(Project.id)))


def out(db: Session, project: Project) -> ProjectOut:
    n = db.scalar(select(func.count()).select_from(ProjectSource).where(ProjectSource.project_id == project.id)) or 0
    r = db.scalar(select(func.count()).select_from(Reel).where(Reel.project_id == project.id)) or 0
    return ProjectOut(
        id=project.id,
        name=project.name,
        created=_utc(project.created),
        sources=n,
        reels=r,
        look=project.look,
        look_strength=project.look_strength,
        neutralise=project.neutralise,
        aspect_ratio=project.aspect_ratio,
        output_height=project.output_height,
        grain_method=project.grain_method,
        grain_strength=project.grain_strength,
        grain_size=project.grain_size,
    )


def detail(db: Session, project: Project) -> ProjectDetail:
    base: dict[str, Any] = out(db, project).model_dump()
    own = [
        SourceLookOut(source_id=i, look=lk, look_strength=st)
        for i, (lk, st) in sorted(source_looks(db, project).items())
    ]
    rows = members(db, project)
    by_group: dict[int, list[int]] = {}
    for s in rows:
        if s.group_id is not None:
            by_group.setdefault(s.group_id, []).append(s.id)
    by_group = {gid: sids for gid, sids in by_group.items() if len(sids) >= 2}
    groups: list[sources.SourceGroupOut] = []
    if by_group:
        group_rows = {g.id: g for g in db.scalars(select(SourceGroup).where(SourceGroup.id.in_(list(by_group.keys()))))}
        for gid, sids in by_group.items():
            g = group_rows.get(gid)
            if g is not None:
                groups.append(sources.SourceGroupOut(id=g.id, name=g.name, source_ids=sids))
    return ProjectDetail(
        **base,
        members=[sources.Described.of(s) for s in rows],
        source_looks=own,
        source_groups=groups,
    )
