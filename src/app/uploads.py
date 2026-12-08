"""Footage sent from the browser: saved in the project's own folder on this server, then added as a source of the project.

The body of an upload is streamed to disk as it arrives (a digitised tape is several GB, so nothing is held in memory) into a
partial file beside where it will live, and only a complete file takes its name: a connection that drops leaves nothing behind
that could be taken for footage. The route sends the bytes as the request body, not as a multipart form, so no form parser
(and no dependency) is needed and the browser can show its progress.

Where files go: `<home>/projects/<project id>/uploads/<name>`. A name already taken by other content gets ` (2)`, ` (3)`... before
its extension, so two tapes both called `tape.mp4` are both kept; a file with the content of a known source is not stored a
second time (the known source is the answer), unless that source's own file is gone, in which case the upload takes its place.

What may be sent is judged twice: by extension before the first byte (`check_name`: it names the kinds taken, so a person
dropping a spreadsheet hears it at once), then by what ffprobe finds in the saved file (`sources.add`), which is the authority.
A file that fails that is deleted again."""

import contextlib
import filecmp
import os
import re
import shutil
import uuid
from collections.abc import Callable

from sqlalchemy.orm import Session
from strata_python import files, media

from app import projects, settings, sources
from app.models import Source

# By extension, for the quick first refusal and the picker's filter. ffprobe has the last word, so a missing entry here only
# costs a person a rename; it is not a list of what the app can read.
EXTENSIONS: dict[str, tuple[str, ...]] = {
    "video": (".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".mpg", ".mpeg", ".ts", ".mts", ".m2ts", ".mxf", ".wmv", ".flv", ".3gp", ".ogv", ".gif"),
    "audio": (".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".aif", ".aiff", ".wma"),
    "image": (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"),
}  # fmt: skip
ALLOWED = tuple(e for kind in EXTENSIONS.values() for e in kind)
NAME_BYTES = 200
SPARE = 256 * 1024 * 1024  # left free on the disk after an upload: the derived files and the database need room too


def folder(project_id: int) -> str:
    return os.path.join(settings.SETTINGS.home(), "projects", str(project_id), "uploads")


def check_name(name: str) -> str:
    """The name to save a file under, from what the browser said it was called. ValueError (a 400) for one that is not a
    kind of footage taken, naming the kinds. Only the last part of a path is kept and control characters are dropped, so a
    name cannot reach outside the project's folder."""
    clean = re.sub(r"[\x00-\x1f\x7f]", "", name.replace("\\", "/").rsplit("/", 1)[-1]).strip().strip(".")
    stem, ext = os.path.splitext(clean)
    if not stem:
        raise ValueError("a file needs a name")
    if ext.lower() not in ALLOWED:
        raise ValueError(
            f"{clean} is not a video, sound or picture file this takes (video, audio or still images such as .mp4, .wav, .jpg)"
        )
    # 255 bytes is a Linux file name's limit (and room is left for " (2)"): count bytes, since one character of
    # Chinese is three of them, and cut on a character so the name stays valid UTF-8
    room = NAME_BYTES - len(ext.encode())
    if len(stem.encode()) > room:
        stem = stem.encode()[:room].decode(errors="ignore")
    return stem + ext


def begin(db: Session, project_id: int, name: str, size: int | None) -> tuple[str, str]:
    """Get ready for a file: the checked name and the path of the partial file to stream into. KeyError (404) for a project
    there is not, ValueError (400) for a name not taken, an empty file or one that would not leave the disk room."""
    projects.get(db, project_id)
    clean = check_name(name)
    if size == 0:
        raise ValueError(f"{clean} is empty")
    where = folder(project_id)
    os.makedirs(where, exist_ok=True)
    if size is not None and size > shutil.disk_usage(where).free - SPARE:
        raise ValueError(
            f"{clean} is {size / 1e9:.1f} GB and the disk has {shutil.disk_usage(where).free / 1e9:.1f} GB free"
        )
    db.rollback()  # end the read: the transfer can take minutes and must not hold a transaction open (a server may drop an idle one)
    return clean, os.path.join(where, f".{uuid.uuid4().hex}.part")


def _claim(where: str, name: str) -> str:
    """Reserve a free name in `where` (exclusively, so two uploads of one name never take the same) and return its path."""
    stem, ext = os.path.splitext(name)
    for n in range(1, 10_000):
        path = os.path.join(where, name if n == 1 else f"{stem} ({n}){ext}")
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            continue
        return path
    raise ValueError(f"{name} has too many copies in this project's uploads")  # pragma: no cover


def finish(
    db: Session, project_id: int, name: str, part: str, probe: Callable[[str], media.Probe] | None = None
) -> tuple[Source, bool]:
    """Give the complete partial file its name, add it as a source and put it in the project. The source and whether it is new.
    SourceError (a 400) for a file that is not footage ffprobe can read: the file is deleted. A file whose content is already a
    source is not kept again. `probe` is ffprobe (looked up when called, so a test can stand in for it), as in `sources.add`."""
    project = projects.get(db, project_id)
    final = None
    try:
        known = sources.by_fingerprint(db, files.quick_fingerprint(part))
        if known is not None and os.path.isfile(known.path):
            # The fingerprint is the size and both ends, so two recordings could share it: the upload is dropped as a
            # duplicate only when every byte matches, and otherwise refused (the app cannot hold both as sources).
            if not filecmp.cmp(part, known.path, shallow=False):
                raise sources.SourceError(
                    f"{name} has the same size and the same start and end as {known.name}, which is already a source, but the contents differ: "
                    "the app cannot tell the two apart"
                )
            os.remove(part)
            projects.add_source(db, project, known)
            db.commit()
            return known, False
        final = _claim(os.path.dirname(part), name)
        os.replace(part, final)
        source, new = sources.add(db, final, probe or media.probe)
    except BaseException:
        _remove(part)
        if final is not None:
            _remove(final)
        raise
    projects.add_source(db, project, source)
    db.commit()
    return source, new


def discard(part: str) -> None:
    """Delete a partial file whose upload did not finish."""
    _remove(part)


def _remove(path: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)
