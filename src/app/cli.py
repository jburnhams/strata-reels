"""Command line. From strata-python: `doctor` (versions and imports), `set` (a setting), `serve` (the web server) and
`openapi` (the schema file the web app's types are generated from). The app's own: `add` adds footage as sources (and
queues each one's ingest: the content hash, then the proxy, thumbnails, peaks, shots and speech), `sources` lists
them, `scenes` lists a source's scenes (from its shots, once the jobs have run, with each one's description and
faces), `chapters` its chapters (the scenes grouped by occasion, each with its name or the person's title),
`reel` plans a highlight reel of a tape to a length (a new proposal on the tape's latest reel, or a new reel) and
`reels` lists them, `render` renders a reel's revision to a file with its manifest, `fit-chapters` what the person's chapter corrections say the grouping's weights should be, `jobs` lists the job queue and `work` runs what is queued, here, until nothing is (the server runs the queue
itself while it is up)."""

import argparse
import json
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from strata_python import cli as shared
from strata_python import mediatime
from strata_python.tasks import Conflict

from app import (
    __version__,
    chapters,
    db,
    describe,
    jobs,
    planner,
    projects,
    reels,
    renders,
    scenes,
    settings,
    shots,
    songs,
    sources,
)

if TYPE_CHECKING:
    from fastapi import FastAPI


def run_server(host: str, port: int) -> None:
    from app.server import app as server_app  # here, so the other commands do not import FastAPI's routes

    server_app.main(["--host", host, "--port", str(port)])


def create_app() -> "FastAPI":
    from app.server.app import create_app as create  # only when `openapi` runs

    return create()


def cmd_add(args: argparse.Namespace) -> int:
    with db.opened() as engine, Session(engine) as s:
        q = jobs.queue(engine)
        try:
            project = projects.get(s, args.project) if args.project is not None else projects.library(s)
        except KeyError as e:
            print(f"  {e.args[0]} (./app projects lists them)", file=sys.stderr)
            return 1
        for path in args.paths:
            try:
                source, new = sources.add(s, path)
            except sources.SourceError as e:
                print(f"  refused: {e}", file=sys.stderr)
                return 1
            projects.add_source(s, project, source)
            s.commit()
            jobs.ingest_later(q, source, again=not new, by="cli")
            print(
                json.dumps(sources.as_json(source))
                if args.json
                else f"  {'added' if new else 'known'} #{source.id} {source.name}"
            )
    return 0


def cmd_projects(args: argparse.Namespace) -> int:
    """With a name, make that project (and with `--add`, put those sources in it); without, list the projects."""
    with db.session() as s:
        try:
            if args.name:
                project = projects.create(s, args.name)
                wanted: list[int] = args.add or []
                for source_id in wanted:
                    found = s.get(sources.Source, source_id)
                    if found is None:
                        raise KeyError(f"there is no source {source_id}")
                    projects.add_source(s, project, found)
                s.commit()
                print(f"  made #{project.id} {project.name}")
                return 0
        except (KeyError, ValueError) as e:
            s.rollback()
            print(f"  {e.args[0] if isinstance(e, KeyError) else e}", file=sys.stderr)
            return 1
        items = [projects.out(s, p) for p in projects.all_projects(s)]
    if args.json:
        print(json.dumps([i.model_dump(mode="json") for i in items], indent=1))
        return 0
    if not items:
        print("  (no projects yet: ./app add puts footage in the Library, ./app projects NAME makes one)")
    for i in items:
        print(f"  #{i.id:<4} {i.name:40} {i.sources:4} sources  {i.reels:3} reels")
    return 0


def cmd_sources(args: argparse.Namespace) -> int:
    with db.session() as s:
        items = [sources.as_json(x) for x in sources.all_sources(s)]
    if args.json:
        print(json.dumps(items, indent=1))
        return 0
    if not items:
        print("  (no sources yet: ./app add /path/to/tape.mkv)")
    with db.session() as s:
        hashes = {x.id: x.sha256 for x in sources.all_sources(s)}
    for x in items:
        known = (hashes.get(x["id"]) or "")[:12] or "(hashing)"
        print(f"  #{x['id']:<4} {x['name']:40} {x['duration'] or 0:9.1f} s  {known:12}  {x['path']}")
    return 0


def cmd_scenes(args: argparse.Namespace) -> int:
    with db.session() as s:
        source = s.get(sources.Source, args.source)
        if source is None:
            print(f"  there is no source {args.source} (./app sources lists them)", file=sys.stderr)
            return 1
        found = scenes.current(s, source)
        if found is None:
            print(f"  {source.name} has no scenes yet: ./app jobs shows what is queued, ./app work runs it")
            return 1
        grouped = found.payload
        told = describe.current_descriptions(s, source)
        faces = describe.current_faces(s, source)
        cut = shots.current(s, source)
    # each scene with what step 3 found about it, where it has run: its description and the most faces in a frame
    listed: list[dict[str, Any]] = []
    for sc in grouped["scenes"]:
        d = told.get(sc["start"])
        people = None if faces is None or cut is None else describe.people_in(faces.payload, cut.payload, sc)
        listed.append({**sc, "description": None if d is None else d.payload["description"], "faces": people})
    if args.json:
        print(json.dumps({**grouped, "scenes": listed}, indent=1))
        return 0
    for i, sc in enumerate(listed):
        start, end = float(mediatime.rational(sc["start"])), float(mediatime.rational(sc["end"]))
        sure = "" if sc["confidence"] is None else f"  (boundary {sc['confidence']:.0%})"
        faces_seen = "" if sc["faces"] is None else f"  {sc['faces']} faces"
        print(f"  {i + 1:>3}  {start:9.2f} to {end:9.2f} s  {len(sc['shots']):3} shots{sure}{faces_seen}")
        if sc["description"] is not None:
            print(f"       {sc['description'].get('summary', '')}")
    return 0


def cmd_chapters(args: argparse.Namespace) -> int:
    with db.session() as s:
        source = s.get(sources.Source, args.source)
        if source is None:
            print(f"  there is no source {args.source} (./app sources lists them)", file=sys.stderr)
            return 1
        found = chapters.current(s, source)
        if found is None:
            print(f"  {source.name} has no chapters yet: ./app jobs shows what is queued, ./app work runs it")
            return 1
        grouped = found.payload
        names = chapters.current_names(s, source)
        titles = chapters.titles(s, source)
    listed: list[dict[str, Any]] = [
        {
            **ch,
            "name": None if ch["start"] not in names else names[ch["start"]].payload["name"],
            "title": titles.get(ch["start"]),  # the person's, which wins over the name's
        }
        for ch in grouped["chapters"]
    ]
    if args.json:
        print(json.dumps({**grouped, "chapters": listed}, indent=1))
        return 0
    for i, ch in enumerate(listed):
        start, end = float(mediatime.rational(ch["start"])), float(mediatime.rational(ch["end"]))
        sure = "" if ch["confidence"] is None else f"  (boundary {ch['confidence']:.0%})"
        title = (
            f"  {ch['title']} (yours)"
            if ch["title"]
            else ""
            if ch["name"] is None
            else f"  {ch['name'].get('title', '')}"
        )
        print(f"  {i + 1:>3}  {start:9.2f} to {end:9.2f} s  {len(ch['scenes']):3} scenes{sure}{title}")
        if ch["name"] is not None:
            print(f"       {ch['name'].get('summary', '')}")
    return 0


def cmd_songs(args: argparse.Namespace) -> int:
    with db.session() as s:
        source = s.get(sources.Source, args.source)
        if source is None:
            print(f"  there is no source {args.source} (./app sources lists them)", file=sys.stderr)
            return 1
        if args.identify:
            # Posts clips of the tape's music to the recognition service (AudD bills each; Shazam is rate limited).
            # Only on request, never from the pipeline.
            print("  asking the recognition service about the music stem (this can take minutes)...", file=sys.stderr)
            try:
                songs.identify(s, source)
            except ValueError as e:  # no content hash or no stems yet, or the soundtrack was split again meanwhile
                print(f"  {e}", file=sys.stderr)
                return 1
        out = songs.status(s, source)
    if args.json:
        print(out.model_dump_json(indent=1))
        return 0
    if not out.has_music:
        print(f"  {source.name} has no music stem yet: split its audio first (./app work runs queued jobs)")
        return 1
    if not out.ready:
        print(
            f"  {source.name}: songs not asked for yet. ./app songs {source.id} --identify sends its music to a service"
        )
        return 1
    for sg in out.songs:
        print(f"  {sg.start:9.2f} to {sg.end:9.2f} s  {sg.artist} - {sg.title}")
    print(f"  {len(out.songs)} songs; {out.queried} clips asked about, {out.model}")
    return 0


def cmd_fit_chapters(args: argparse.Namespace) -> int:
    """What the person's chapter corrections say the grouping's weights should be: printed, not applied (a release
    takes them into `chapters.PARAMETERS`, as the scenes' weights were taken from the first real tape)."""
    examples: list[chapters.Example] = []
    taught: list[str] = []
    with db.session() as s:
        st = jobs.store()
        for source in s.scalars(select(sources.Source).order_by(sources.Source.id)):
            found = chapters.current(s, source)
            if found is None or not chapters.follows_marks(s, source, found):
                continue  # not grouped by the marks that hold now: its labels would be ones taken back
            got = chapters.examples_of(found.payload, jobs.checked(st, source))
            if got:
                examples += got
                taught.append(source.name)
    jobs.close_records()
    fitted = chapters.fit(examples, prior=args.prior)
    now, then = chapters.agreement(examples, chapters.PARAMETERS), chapters.agreement(examples, fitted)
    if args.json:
        print(json.dumps({"tapes": taught, "boundaries": len(examples), "now": chapters.PARAMETERS,
                          "fitted": fitted, "agreement_now": now, "agreement_fitted": then}, indent=1))  # fmt: skip
        return 0
    if not examples:
        print("  nothing to learn from yet: mark chapters on a tape's page, or say a tape's chapters are right")
        return 1
    print(f"  {len(examples)} boundaries judged on {len(taught)} tapes ({', '.join(taught)})")
    print(f"  agree with you now {now:.0%}, with the fitted weights {then:.0%}")
    for k, v in fitted.items():
        print(f"  {k:14} {float(chapters.PARAMETERS[k]):8.4f} -> {v:8.4f}")
    return 0


def cmd_reel(args: argparse.Namespace) -> int:
    """A proposal for the tape's latest reel (a new reel with `--new` or when it has none), accepted with `--accept`.
    Without a source, a reel across every tape of the project given with `--project`."""
    with db.session() as s:
        source = None if args.source is None else s.get(sources.Source, args.source)
        if args.source is not None and source is None:
            print(f"  there is no source {args.source} (./app sources lists them)", file=sys.stderr)
            return 1
        if source is None and args.project is None:
            print("  name a source, or --project for a reel across the whole project", file=sys.stderr)
            return 1
        try:
            target = None if args.target is None else reels.length(args.target)
            chosen = None if args.project is None else projects.get(s, args.project)
            where = [chosen] if chosen is not None else projects.projects_of(s, source) if source is not None else []
            if len(where) != 1:
                name = "the source" if source is None else source.name
                raise ValueError(
                    f"{name} is in {len(where)} projects: choose one with --project (./app projects lists them)"
                )
            # the reels of this source, or the project's own reels across its tapes
            known = [r for r in reels.all_reels(s, source, where[0]) if (r.source_id is None) == (source is None)]
            if known and not args.new:
                reel = known[-1]
                rev = reels.propose(s, reel, seed=args.seed, target=target, author="cli")
            else:
                reel, rev = reels.create(s, where[0], source, target or reels.length(120), name=args.name, author="cli")
                if args.seed:
                    rev = reels.propose(s, reel, seed=args.seed, author="cli")
            if args.accept:
                rev = reels.accept(s, reel.id, rev.id, author="cli")
        except (KeyError, ValueError, Conflict) as e:
            print(f"  {e.args[0] if isinstance(e, KeyError) else e}", file=sys.stderr)
            return 1
        shown = reels.revision_out(s, rev)
    if args.json:
        print(shown.model_dump_json(indent=1))
        return 0
    print(
        f"  reel #{reel.id} {reel.name}: revision {shown.id} ({shown.state}), {len(shown.clips)} clips, "
        f"{planner.clock(mediatime.rational(shown.duration_seconds))} of {planner.clock(reels.length(reel.target))}"
    )
    for c in shown.clips:
        marks = "".join(m for m, on in (("  locked", c.locked), ("  pinned", c.pinned)) if on)
        print(
            f"  {planner.clock(mediatime.rational(c.at_seconds)):>8}  {c.start_seconds:9.2f} to {c.end_seconds:9.2f} s"
            f"  {c.score:5.2f}  {', '.join(c.reasons)}{marks}"
        )
    for x in shown.conflicts:
        print(f"  ! {x.message}")
    return 0


def cmd_reels(args: argparse.Namespace) -> int:
    with db.session() as s:
        listed = [reels.reel_out(s, r) for r in reels.all_reels(s)]
    if args.json:
        print(json.dumps([r.model_dump(mode="json") for r in listed], indent=1))
        return 0
    if not listed:
        print("  (no reels yet: ./app reel SOURCE --target 2:00)")
    for r in listed:
        now = "no revision accepted" if r.current_id is None else f"revision {r.current_id}, {r.clips} clips"
        print(f"  #{r.id:<4} {r.name:40} {r.source_name:24} {now}, {r.proposals} open")
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    """Queue the render of a reel's revision (its current one by default); `--work` runs the queue here until it is done."""
    with db.opened() as engine:
        q = jobs.queue(engine)
        with Session(engine) as s:
            try:
                reel = reels.get(s, args.reel)
                rev = reels.revision(s, reel, args.revision) if args.revision else reels.current(s, reel)
                if rev is None:
                    raise ValueError(f"reel {reel.id} has no accepted revision: name one with --revision")
                row = renders.request(s, q, reel, rev)
            except (KeyError, ValueError) as e:
                print(f"  {e.args[0] if isinstance(e, KeyError) else e}", file=sys.stderr)
                return 1
            if args.work and row.file is None:
                jobs.work(q)
                s.refresh(row)
            shown = renders.out(s, q, row)
    jobs.close_records()
    if args.json:
        print(shown.model_dump_json(indent=1))
        return 0
    if shown.state == "done":
        print(f"  render #{shown.id} of revision {shown.revision_id}: {renders.path_of(row)}")
        print(f"  {shown.bytes} bytes, sha256 {shown.sha256}")
    else:
        print(f"  render #{shown.id} of revision {shown.revision_id}: {shown.state} (job #{shown.job_id})")
        if shown.error:
            print(f"  {shown.error}")
    return 1 if shown.state == "failed" else 0


def cmd_jobs(args: argparse.Namespace) -> int:
    with db.opened() as engine:
        page = jobs.queue(engine).page(limit=args.limit)
    if args.json:
        print(page.model_dump_json(indent=1))
        return 0
    if not page.items:
        print("  (no jobs)")
    for t in page.items:
        print(f"  #{t.id:<5} {t.kind:14} {t.state:10} {t.domain or '':16} {t.error or ''}")
    return 0


def cmd_work(args: argparse.Namespace) -> int:
    with db.opened() as engine:
        q = jobs.queue(engine)
        jobs.adopt(q)
        ran = jobs.work(q)
        shown = {j.id: jobs.stages_of(j) for j in ran}
    jobs.close_records()
    for j in ran:
        print(f"  #{j.id:<5} {j.kind:14} {j.state:10} {j.domain or '':16} {j.error or ''}")
        for name, state in shown[j.id].items():  # where the tape stands now, stage by stage
            print(f"         {name:10} {state}")
    if not ran:
        print("  (nothing queued)")
    return 1 if any(j.state == "failed" for j in ran) else 0


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="app")
    sub = p.add_subparsers(dest="cmd", required=True)
    shared.add_doctor(sub, "app", __version__, ("fastapi", "uvicorn", "pydantic", "sqlalchemy", "strata_python"))
    ad = sub.add_parser("add", help="add footage as sources (a file is read, never changed)")
    ad.add_argument("paths", nargs="+")
    ad.add_argument("--project", type=int, help="the project's number (default the Library)")
    ad.add_argument("--json", action="store_true")
    ad.set_defaults(fn=cmd_add)
    pr = sub.add_parser("projects", help="list the projects, or make one: projects NAME [--add SOURCE ...]")
    pr.add_argument("name", nargs="?")
    pr.add_argument("--add", type=int, nargs="+", help="sources to put in the new project")
    pr.add_argument("--json", action="store_true")
    pr.set_defaults(fn=cmd_projects)
    so = sub.add_parser("sources", help="list the sources")
    so.add_argument("--json", action="store_true")
    so.set_defaults(fn=cmd_sources)
    sc = sub.add_parser(
        "scenes", help="list a source's scenes: how sure each boundary is, what it shows, how many faces"
    )
    sc.add_argument("source", type=int)
    sc.add_argument("--json", action="store_true")
    sc.set_defaults(fn=cmd_scenes)
    ch = sub.add_parser("chapters", help="list a source's chapters: its scenes grouped by occasion, and their names")
    ch.add_argument("source", type=int)
    ch.add_argument("--json", action="store_true")
    ch.set_defaults(fn=cmd_chapters)
    so = sub.add_parser(
        "songs", help="list the songs found in a source's music stem; --identify asks a recognition service"
    )
    so.add_argument("source", type=int)
    so.add_argument(
        "--identify", action="store_true", help="send clips of the music to the service (outside this machine)"
    )
    so.add_argument("--json", action="store_true")
    so.set_defaults(fn=cmd_songs)
    fi = sub.add_parser(
        "fit-chapters", help="fit the chapter grouping's weights to your marks and checked tapes (prints them)"
    )
    fi.add_argument("--prior", type=float, default=1.0, help="how hard the weights are held to today's (default 1)")
    fi.add_argument("--json", action="store_true")
    fi.set_defaults(fn=cmd_fit_chapters)
    re_ = sub.add_parser("reel", help="plan a highlight reel of a source to a length (a proposal; --accept takes it)")
    re_.add_argument("source", type=int, nargs="?", help="the source (without one: --project, across all its tapes)")
    re_.add_argument("--target", help="its length: seconds, m:ss or h:mm:ss (default the reel's, or 2:00)")
    re_.add_argument("--seed", type=int, default=0, help="another number for another version")
    re_.add_argument("--project", type=int, help="the project's number (needed when the source is in several)")
    re_.add_argument("--name")
    re_.add_argument("--new", action="store_true", help="a new reel, not another plan of the latest one")
    re_.add_argument("--accept", action="store_true", help="make the proposal the reel's current revision")
    re_.add_argument("--json", action="store_true")
    re_.set_defaults(fn=cmd_reel)
    rl = sub.add_parser("reels", help="list the reels")
    rl.add_argument("--json", action="store_true")
    rl.set_defaults(fn=cmd_reels)
    rn = sub.add_parser("render", help="render a reel's revision to a file, frame exact, with a manifest beside it")
    rn.add_argument("reel", type=int)
    rn.add_argument("--revision", type=int, help="which revision (default the reel's current one)")
    rn.add_argument("--work", action="store_true", help="run the queue here until it is made (else the server does)")
    rn.add_argument("--json", action="store_true")
    rn.set_defaults(fn=cmd_render)
    jo = sub.add_parser("jobs", help="list the job queue, newest first")
    jo.add_argument("--limit", type=int, default=50)
    jo.add_argument("--json", action="store_true")
    jo.set_defaults(fn=cmd_jobs)
    wo = sub.add_parser(
        "work", help="run the queued jobs here until none is left (the server does this while it is up)"
    )
    wo.set_defaults(fn=cmd_work)
    shared.add_set(sub, settings.SETTINGS)
    shared.add_serve(sub, run_server, default_port=8360)
    shared.add_openapi(sub, create_app)
    a = p.parse_args(argv)
    return a.fn(a)
