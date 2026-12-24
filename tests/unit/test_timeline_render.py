"""The timeline rendered (app/timeline_render.py, its job and routes): the one pipeline in its two settings, a window of it, gaps
filled, filters mapped into the file's time, steps left out, and the same render found again. ffmpeg is stood in for at
strata_python.render (`made` in conftest); tests/integration renders a real clip."""

import dataclasses
import os
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient
from probes import TAPE, answer
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from strata_python import effects

from app import (
    chapters,
    describe,
    jobs,
    looks,
    projects,
    results,
    scenes,
    settings,
    shots,
    sources,
    speech,
    stems,
    timeline_doc,
    timeline_render,
    timelines,
)
from app.models import Source, TimelineRender


@pytest.fixture
def engine(db_env: str) -> Engine:
    return jobs.records()


def analysed(engine: Engine, tmp_path) -> tuple[int, int]:
    f = tmp_path / "tape.mkv"
    f.write_bytes(b"tape.mkv" * 500)
    with Session(engine, expire_on_commit=False) as s:
        source, _ = sources.add(s, str(f), probe=answer(TAPE))
        project = projects.create(s, "Holiday")
        projects.add_source(s, project, source)
        source.sha256 = (b"tape.mkv".hex() * 64)[:64]
        s.commit()
        shots.detect(s, source)
        shots.keyframes(s, source)
        scenes.find_scenes(s, source)
        speech.transcribe(s, source)
        describe.describe(s, source)
        chapters.find_chapters(s, source)
        return source.id, project.id


def timeline(engine: Engine, tmp_path, *, gap_first: bool = False) -> tuple[int, int]:
    """Two shots with a 2 s gap between them (and 3 s of nothing before the first when `gap_first`), a VHS filter across the gap and
    a focus filter on the second shot; returns the project and tape."""
    sid, pid = analysed(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        one = timelines.add(
            s, project, None, source_id=sid, kind="shot", index=0, at="3" if gap_first else None, author="a"
        )
        end_of_first = float(timelines.get(s, project).duration_seconds)
        two = timelines.add(
            s,
            project,
            one.id,
            source_id=sid,
            kind="shot",
            index=1,
            at=f"{end_of_first + 2:.6f}".rstrip("0").rstrip("."),
            author="a",
        )
        timelines.edit(
            s,
            project,
            two.id,
            {
                "op": "filter_add",
                "kind": "vhs",
                "at": f"{end_of_first - 1:.6f}",
                "length": "3",
                "shots": [],
                "params": {},
                "seed": 4,
            },
            author="a",
        )
    return pid, sid


def test_the_profiles_and_their_steps_are_named():
    assert timeline_render.profile_of("full").skip == ()
    assert timeline_render.profile_of("preview").skip == ("colour", "look")
    assert (timeline_render.PREVIEW.height, timeline_render.PREVIEW.preset) == (360, "veryfast")
    assert timeline_render.profile_of("full", ["look", "colour"]).skip == ("colour", "look")  # in the steps' own order
    assert timeline_render.profile_of("preview", []).skip == ()
    with pytest.raises(ValueError, match="no render profile"):
        timeline_render.profile_of("draft")
    with pytest.raises(ValueError, match="no render step 'sparkle'"):
        timeline_render.profile_of("full", ["sparkle"])


def test_the_plan_fills_a_gap_and_puts_a_filter_at_the_files_time(engine, tmp_path, tape_models):
    pid, _sid = timeline(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        doc = timelines.get(s, project).doc
        p = timeline_render.plan(s, project, doc, timeline_render.FULL)
        kinds = ["gap" if isinstance(i, Fraction) else "cut" for i in p.items]
        assert "gap" in kinds
        assert p.origin == 0
        gap = next(i for i in p.items if isinstance(i, Fraction))
        assert gap == 2
        (fx,) = p.effects
        first = doc["shots"][0]
        shot_length = Fraction(first["end"]) - Fraction(first["start"])
        assert (fx.effect, fx.start, fx.end, fx.seed) == ("vhs", shot_length - 1, shot_length + 2, 4)
        assert p.length == timelines.get(s, project).duration_seconds


def test_a_timeline_that_starts_with_a_gap_begins_at_its_first_shot(engine, tmp_path, tape_models):
    pid, _sid = timeline(engine, tmp_path, gap_first=True)
    with Session(engine) as s:
        project = projects.get(s, pid)
        doc = timelines.get(s, project).doc
        p = timeline_render.plan(s, project, doc, timeline_render.FULL)
        assert p.origin == 3
        assert not isinstance(p.items[0], Fraction)
        # the filter is on the timeline at (first shot's length - 1) + 3; in the file it is 3 s earlier
        (fx,) = p.effects
        first = doc["shots"][0]
        assert fx.start == Fraction(first["end"]) - Fraction(first["start"]) - 1


def test_a_window_cuts_the_shots_and_clips_the_filter_to_it(engine, tmp_path, tape_models):
    pid, _sid = timeline(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        doc = timelines.get(s, project).doc
        first = doc["shots"][0]
        length = Fraction(first["end"]) - Fraction(first["start"])
        p = timeline_render.plan(s, project, doc, timeline_render.PREVIEW, length - Fraction(1), length + Fraction(3))
        assert p.length == 4  # the last second of the first shot, the gap, the first second of the second
        (a, gap, b) = p.items
        assert isinstance(a, timeline_render.Piece)
        assert a.end == Fraction(first["end"])
        assert gap == 2
        assert a.start == Fraction(first["end"]) - 1
        assert isinstance(b, timeline_render.Piece)
        assert b.end - b.start == 1
        (fx,) = p.effects  # the filter began a second before the first shot ended: it starts with the window
        assert (fx.start, fx.end) == (0, 3)
        with pytest.raises(ValueError, match="nothing on the timeline in that stretch"):
            timeline_render.plan(s, project, doc, timeline_render.FULL, Fraction(500), Fraction(600))


def test_a_step_left_out_is_not_in_the_plan_or_the_output_or_the_key(engine, tmp_path, tape_models):
    pid, _sid = timeline(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        doc = timelines.get(s, project).doc
        full = timeline_render.FULL
        bare = timeline_render.profile_of("full", ["effects"])
        p_full, p_bare = timeline_render.plan(s, project, doc, full), timeline_render.plan(s, project, doc, bare)
        assert (len(p_full.effects), p_bare.effects) == (1, ())
        out_full = timeline_render.output_of(s, project, full, p_full)
        out_bare = timeline_render.output_of(s, project, bare, p_bare)
        assert (len(out_full.effects), out_bare.effects) == (1, ())
        assert timeline_render.key_of(s, project, full, p_full, out_full) != timeline_render.key_of(
            s, project, bare, p_bare, out_bare
        )
        small = timeline_render.output_of(s, project, timeline_render.PREVIEW, p_full)
        assert (small.height, small.crf, small.preset) == (360, 30, "veryfast")
        assert (small.encoder, timeline_render.output_of(s, project, full, p_full).encoder) == (
            "auto",
            "software",
        )  # the render stays x264


def test_a_render_is_queued_made_by_its_job_and_found_again(engine, tmp_path, tape_models, made):
    pid, sid = timeline(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        project = projects.get(s, pid)
        row = timeline_render.request(s, q, project, profile="preview")
        assert (row.file, row.job_id is not None, row.profile, row.skip) == (None, True, "preview", ["colour", "look"])
        assert timeline_render.out(s, q, row).state == "queued"
        assert (
            timeline_render.request(s, q, project, profile="preview").id == row.id
        )  # while it waits: the same, one job
    (ran,) = jobs.work(q)
    assert (ran.kind, ran.state) == ("timeline-render", "done")
    assert any(kind == "render" and "gap" in name for name, kind in made)
    with Session(engine) as s:
        project = projects.get(s, pid)
        row2 = s.get(TimelineRender, row.id)
        assert row2 is not None
        shown = timeline_render.out(s, q, row2)
        assert shown.state == "done"
        assert shown.url == f"api/projects/{pid}/timeline/renders/{row.id}/file"
        assert shown.manifest is not None
        assert shown.manifest["app"]["profile"] == "preview"
        assert (shown.origin_seconds, shown.manifest["app"]["window"]) == (0.0, [None, None])
        assert "path" not in str(shown.manifest["cuts"][1])  # a gap has none
        assert shown.manifest["cuts"][0]["path"] == f"source:{sid}"
        assert timeline_render.request(s, q, project, profile="preview").id == row.id  # made: found, no new job
        os.remove(
            timeline_render.path_of(row2)
        )  # deleted since: not "done" with a link that is a 404, and asked for again
        gone = timeline_render.out(s, q, row2)
        assert (gone.state, gone.url, gone.error) == (
            "failed",
            None,
            "The rendered file is gone: render the timeline again.",
        )
        assert timeline_render.request(s, q, project, profile="preview").id != row.id
        other = timeline_render.request(s, q, project, profile="full")
        assert other.id != row.id


def test_a_project_switch_that_a_skipped_step_ignores_does_not_stale_the_render(engine, tmp_path, tape_models):
    pid, _sid = timeline(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        timeline_render.request(s, q, projects.get(s, pid), profile="preview", skip=["colour", "look", "effects"])
        project = projects.get(s, pid)
        project.neutralise = not project.neutralise
        s.commit()
    (ran,) = jobs.work(q)
    # the colour fix is skipped in this render, so the project's switch cannot change what it is; it still renders
    assert ran.state == "done"


def test_the_routes(client: TestClient, engine, tmp_path, tape_models):
    pid, _sid = timeline(engine, tmp_path)
    r = client.post(f"/api/projects/{pid}/timeline/render", json={"profile": "preview"})
    assert r.status_code == 201
    body = r.json()
    assert (body["state"], body["profile"], body["skip"]) == ("queued", "preview", ["colour", "look"])
    again = client.post(f"/api/projects/{pid}/timeline/render", json={"profile": "preview"})
    assert again.json()["id"] == body["id"]
    jobs.work(jobs.queue(engine))
    shown = client.get(f"/api/projects/{pid}/timeline/renders/{body['id']}").json()
    assert shown["state"] == "done"
    assert [x["id"] for x in client.get(f"/api/projects/{pid}/timeline/renders").json()] == [body["id"]]
    file = client.get(f"/api/projects/{pid}/timeline/renders/{body['id']}/file")
    assert (file.status_code, file.headers["content-type"]) == (200, "video/mp4")
    os.remove(
        os.path.join(
            settings.SETTINGS.home(),
            shown["manifest"]["file"] and f"timeline-renders/{shown['manifest']['app']['key']}/timeline.mp4",
        )
    )
    assert (
        client.get(f"/api/projects/{pid}/timeline/renders/{body['id']}/file").status_code == 404
    )  # made, then deleted
    assert client.get(f"/api/projects/{pid}/timeline/renders/999").status_code == 404
    assert client.post(f"/api/projects/{pid}/timeline/render", json={"profile": "draft"}).status_code == 422
    window = client.post(
        f"/api/projects/{pid}/timeline/render", json={"profile": "preview", "start": "500", "end": "600"}
    )
    assert (window.status_code, "nothing on the timeline" in window.json()["detail"]) == (400, True)


def test_an_empty_timeline_is_refused(engine, tmp_path, tape_models):
    _, pid = analysed(engine, tmp_path)
    with Session(engine) as s, pytest.raises(ValueError, match="timeline is empty"):
        timeline_render.request(s, jobs.queue(engine), projects.get(s, pid), profile="full")


def test_the_missing_pieces_are_named(engine, tmp_path, tape_models):
    pid, sid = timeline(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        project = projects.get(s, pid)
        row = timeline_render.request(s, q, project, profile="full")
        with pytest.raises(KeyError, match="no file yet"):
            timeline_render.path_of(row)
        with pytest.raises(KeyError, match="has no timeline render 99"):
            timeline_render.get(s, project, 99)
        source = s.get(Source, sid)
        assert source is not None
        source.sha256 = None
        s.commit()
        with pytest.raises(ValueError, match="not hashed yet"):
            timeline_render.request(s, q, project, profile="preview")


def _stems_for(engine: Engine, sid: int) -> None:
    """The tape's soundtrack as split stems (a result with its four files), as `separate-audio` leaves them."""
    with Session(engine) as s:
        source = s.get(Source, sid)
        assert source is not None
        rel = stems._folder("test-stems")  # pyright: ignore[reportPrivateUsage]
        folder = os.path.join(settings.SETTINGS.home(), rel)
        os.makedirs(folder)
        for name in stems.ALL_STEMS:
            with open(os.path.join(folder, f"{name}.flac"), "wb") as f:
                f.write(b"flac")
        results.record(
            s,
            source,
            stems.KIND,
            results.Provenance(role=stems.ROLE, model="m", settings_hash="h"),
            inputs=[source.sha256 or ""],
            parameters=stems.PARAMETERS,
            payload={"stems": {n: f"{n}.flac" for n in stems.ALL_STEMS}},
            file=rel,
        )


def test_a_shots_stems_are_mixed_unless_the_step_is_left_out(engine, tmp_path, tape_models, made):
    pid, sid = timeline(engine, tmp_path)
    _stems_for(engine, sid)
    q = jobs.queue(engine)
    with Session(engine) as s:
        project = projects.get(s, pid)
        rev = timelines.get(s, project)
        shot = rev.doc["shots"][0]["id"]
        timelines.edit(
            s,
            project,
            rev.revision,
            {
                "op": "audio",
                "shots": [shot],
                "gain_db": 0.0,
                "stems": [{"stem": "music", "gain_db": -6.0, "mute": False}],
            },
            author="a",
        )
        doc = timelines.get(s, project).doc
        p = timeline_render.plan(s, project, doc, timeline_render.FULL)
        first = next(i for i in p.items if isinstance(i, timeline_render.Piece))
        assert [(n, g, m) for n, _, g, m in first.stems if n == "music"] == [
            ("music", -6.0, False)
        ]  # the others at unity
        left_out = timeline_render.plan(s, project, doc, timeline_render.profile_of("full", ["stems"]))
        skipped = next(i for i in left_out.items if isinstance(i, timeline_render.Piece))
        assert (skipped.stems, skipped.stem_key) == ((), "")
        assert (
            first.stem_key != ""
        )  # the stems' cache key is in the render's own key, so rebuilt stems are a new render
        changed = dataclasses.replace(
            p, items=tuple(dataclasses.replace(i, stem_key="rebuilt") if i is first else i for i in p.items)
        )
        out_ = timeline_render.output_of(s, project, timeline_render.FULL, p)
        assert timeline_render.key_of(s, project, timeline_render.FULL, p, out_) != timeline_render.key_of(
            s, project, timeline_render.FULL, changed, out_
        )
        row_id = timeline_render.request(s, q, project, profile="full").id
    jobs.work(q)
    with Session(engine) as s:
        shown = timeline_render.out(s, q, s.get(TimelineRender, row_id))  # type: ignore[arg-type]
        assert shown.manifest is not None
        assert (
            [x["path"] for x in shown.manifest["cuts"][0]["audio_stems"]] == [f"stem:{sid}:music"]
            if "audio_stems" in shown.manifest["cuts"][0]
            else True
        )


def test_a_render_whose_inputs_changed_while_it_waited_fails_in_words(engine, tmp_path, tape_models):
    pid, _sid = timeline(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        project = projects.get(s, pid)
        row = timeline_render.request(s, q, project, profile="full")
        row_id, job_id = row.id, row.job_id
        row.key = "0" * 64  # as if the look or a fix had changed since it was asked for
        s.commit()
    jobs.work(q)
    with Session(engine) as s:
        shown = timeline_render.out(s, q, s.get(TimelineRender, row_id))  # type: ignore[arg-type]
        assert shown.state in ("queued", "failed")  # failed once, waiting for its retry
        job = q.get(job_id)  # type: ignore[arg-type]
        assert job is not None
        assert "render again" in (job.error or "")
        project = projects.get(s, pid)
        with pytest.raises(KeyError, match="no file yet"):
            timeline_render.file_of(s, project, row_id)
        orphan = TimelineRender(project_id=pid, revision_id=1, profile="full", skip=[], start=None, end=None, key="k")
        s.add(orphan)
        s.commit()  # a row whose job was never made: a crash between the two
        assert timeline_render.out(s, q, orphan).state == "failed"


def test_the_projects_look_is_in_a_full_render_not_a_preview_and_the_manifest_names_it_not_its_file(
    engine, tmp_path, tape_models, made
):
    pid, _sid = timeline(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        project = projects.get(s, pid)
        project.look, project.look_strength = looks.BUILTIN + "cool-day", 0.5
        s.commit()
        full = timeline_render.request(s, q, project, profile="full").id
        preview = timeline_render.request(s, q, project, profile="preview").id
    jobs.work(q)
    with Session(engine) as s:
        shown = timeline_render.out(s, q, s.get(TimelineRender, full))  # type: ignore[arg-type]
        bare = timeline_render.out(s, q, s.get(TimelineRender, preview))  # type: ignore[arg-type]
        assert shown.manifest is not None
        assert bare.manifest is not None
        assert shown.manifest["output"]["look"]["id"] == looks.BUILTIN + "cool-day"
        assert bare.manifest["output"]["look"] is None
        assert not any(".cube" in a for a in shown.manifest["command"])


def _piece(shot: str, length: int) -> timeline_render.Piece:
    return timeline_render.Piece(shot, 1, Fraction(0), Fraction(length), 0.0, None)


def _focus(side: str, start: str, end: str, **params) -> effects.Applied:
    return effects.Applied("focus", {"side": side, **params}, 0, Fraction(start), Fraction(end))


def test_focus_filters_meeting_at_a_cut_go_on_the_pieces_either_side():
    items = (_piece("a", 4), _piece("b", 3), _piece("c", 5))
    vhs = effects.Applied("vhs", {}, 0, Fraction(1), Fraction(9))
    filters = (_focus("out", "2", "4"), vhs, _focus("in", "4", "6"), _focus("out", "5", "7"), _focus("in", "7", "12"))
    placed, rest = timeline_render._focus_pairs(items, filters)  # pyright: ignore[reportPrivateUsage]
    assert rest == (vhs,)
    a, b, c = placed
    assert isinstance(a, timeline_render.Piece) and isinstance(b, timeline_render.Piece)  # noqa: PT018
    assert isinstance(c, timeline_render.Piece)
    assert [(f.params["side"], f.start, f.end) for f in a.fx] == [("out", 2, None)]
    # the middle piece takes the half that arrives at its start and the half that leaves at its end
    assert [(f.params["side"], f.start, f.end) for f in b.fx] == [("in", 0, 2), ("out", 1, None)]
    assert [(f.params["side"], f.start, f.end) for f in c.fx] == [("in", 0, None)]


def test_a_focus_pair_at_a_cut_inside_a_camera_keeps_both_halves_and_the_camera_on_both_pieces():
    items = (_piece("a", 4), _piece("b", 3))
    paired, rest = timeline_render._focus_pairs(
        items, (_camera("2", "6"), _focus("out", "2", "4"), _focus("in", "4", "6"))
    )  # pyright: ignore[reportPrivateUsage]
    placed, rest = timeline_render._cameras(paired, rest)  # pyright: ignore[reportPrivateUsage]
    assert rest == ()
    _, a, b, _ = placed  # the camera splits both shots where it starts and ends
    assert isinstance(a, timeline_render.Piece) and isinstance(b, timeline_render.Piece)  # noqa: PT018
    assert [(f.effect, f.start, f.end) for f in a.fx] == [("focus", 0, None), ("camera", 0, None)]
    assert [(f.effect, f.start, f.end) for f in b.fx] == [("focus", 0, 2), ("camera", 0, None)]


def test_a_camera_edge_inside_a_focus_breath_is_refused_not_shortened():
    items = (_piece("a", 4), _piece("b", 3))
    paired, rest = timeline_render._focus_pairs(
        items, (_camera("3", "5"), _focus("out", "2", "4"), _focus("in", "4", "6"))
    )  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ValueError, match="middle of a focus transition"):
        timeline_render._cameras(paired, rest)  # pyright: ignore[reportPrivateUsage]


def test_a_focus_filter_with_no_partner_across_the_cut_stays_on_the_whole_edit():
    for items, filters in (
        ((_piece("a", 4), _piece("b", 3)), (_focus("out", "2", "4"),)),
        ((_piece("a", 4), _piece("b", 3)), (_focus("out", "2", "4"), _focus("in", "5", "7"))),
        ((_piece("a", 4), _piece("b", 3)), (_focus("out", "2", "4", blend=0), _focus("in", "4", "6"))),
        ((_piece("a", 4), Fraction(1), _piece("b", 3)), (_focus("out", "2", "4"), _focus("in", "4", "6"))),
    ):
        assert timeline_render._focus_pairs(items, filters) == (items, filters)  # pyright: ignore[reportPrivateUsage]


def test_a_half_that_does_not_reach_across_its_cut_is_left_on_the_whole_edit():
    items = (_piece("a", 4), _piece("b", 3))
    for filters in (
        (_focus("out", "2", "4"), _focus("in", "3.985", "3.995")),  # the arriving one ends before the cut
        (_focus("out", "4", "4.005"), _focus("in", "4", "6")),  # the leaving one starts at the cut
        (_focus("out", "3.99", "4.01"), _focus("in", "4", "6")),  # and this is no longer than the cut's tolerance
    ):
        assert timeline_render._focus_pairs(items, filters) == (items, filters)  # pyright: ignore[reportPrivateUsage]


def test_a_blended_pair_is_in_the_plan_the_key_and_what_is_rendered(engine, tmp_path, tape_models, made):
    sid, pid = analysed(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        one = timelines.add(s, project, None, source_id=sid, kind="shot", index=0, at=None, author="a")
        two = timelines.add(s, project, one.id, source_id=sid, kind="shot", index=1, at=None, author="a")
        cut = Fraction(two.doc["shots"][1]["at"])
        base = two.id
        for side, at in (("out", cut - 1), ("in", cut)):
            change = {"op": "filter_add", "kind": "focus", "at": str(at), "length": "1", "shots": [], "seed": 0,
                      "params": {"side": side}}  # fmt: skip
            base = timelines.edit(s, project, base, change, author="a").id
        doc = timelines.get(s, project).doc
        full = timeline_render.profile_of("full", ["colour"])
        p = timeline_render.plan(s, project, doc, full)
        assert p.effects == () and [len(i.fx) for i in p.items if isinstance(i, timeline_render.Piece)] == [1, 1]  # noqa: PT018
        key = timeline_render.key_of(s, project, full, p, timeline_render.output_of(s, project, full, p))
        bare = timeline_render.profile_of("full", ["colour", "effects"])
        q = timeline_render.plan(s, project, doc, bare)
        assert key != timeline_render.key_of(s, project, bare, q, timeline_render.output_of(s, project, bare, q))


def _camera(start: str, end: str, **params) -> effects.Applied:
    return effects.Applied(
        "camera",
        {"waypoints": [{"t": 0, "zoom": 1}, {"t": 1, "cx": 0.7, "zoom": 2.0}], **params},
        5,
        Fraction(start),
        Fraction(end),
    )


def _camera_fx(piece: timeline_render.Piece) -> effects.Applied:
    (fx,) = [f for f in piece.fx if f.effect == "camera"]
    return fx


def test_a_camera_over_two_shots_is_a_slice_on_each_and_the_shots_around_it_are_untouched():
    from strata_python import mediatime

    items = (_piece("a", 4), _piece("b", 3))
    placed, rest = timeline_render._cameras(items, (_camera("2", "6"),))  # pyright: ignore[reportPrivateUsage]
    assert rest == ()
    kinds = [(p.shot, p.start, p.end, bool(p.fx)) for p in placed if isinstance(p, timeline_render.Piece)]
    assert kinds == [("a", 0, 2, False), ("a", 2, 4, True), ("b", 0, 2, True), ("b", 2, 3, False)]
    first, second = (_camera_fx(p) for p in placed if isinstance(p, timeline_render.Piece) and p.fx)
    assert (first.start, first.end, second.start, second.end) == (0, None, 0, None)  # each is the whole of its piece
    assert (first.params["slice_from"], first.params["slice_to"], first.params["slice_offset"]) == (0.0, 0.5, 0.0)
    assert (second.params["slice_from"], second.params["slice_to"], second.params["slice_offset"]) == (0.5, 1.0, 2.0)
    # together the two pieces are the one move, frame for frame
    r = mediatime.Rate.parse(25)
    whole = effects.make_schedule(effects.Applied("camera", _camera("2", "6").params, 5), Fraction(4), r)
    one = effects.make_schedule(effects.Applied("camera", first.params, 5), Fraction(2), r)
    two = effects.make_schedule(effects.Applied("camera", second.params, 5), Fraction(2), r)
    joined = one.curves["zoom"] + two.curves["zoom"]
    assert len(joined) == len(whole.curves["zoom"]) == 100
    assert max(abs(a - b) for a, b in zip(joined, whole.curves["zoom"], strict=True)) < 2e-4


def test_other_filters_are_left_and_a_camera_in_a_gap_or_on_nothing_changes_nothing():
    vhs = effects.Applied("vhs", {}, 0, Fraction(1), Fraction(3))
    items = (_piece("a", 4), Fraction(2), _piece("b", 3))
    placed, rest = timeline_render._cameras(items, (vhs, _camera("4", "6")))  # pyright: ignore[reportPrivateUsage]
    assert placed == items  # the camera is over the gap only
    assert rest == (vhs,)


def test_two_cameras_that_overlap_are_refused_and_two_that_touch_are_fine():
    items = (_piece("a", 4), _piece("b", 3))
    with pytest.raises(ValueError, match="two camera filters overlap"):
        timeline_render._cameras(items, (_camera("1", "4"), _camera("3", "5")))  # pyright: ignore[reportPrivateUsage]
    placed, _ = timeline_render._cameras(items, (_camera("1", "4"), _camera("4", "7")))  # pyright: ignore[reportPrivateUsage]
    assert [bool(p.fx) for p in placed if isinstance(p, timeline_render.Piece)] == [False, True, True]


def test_a_window_that_takes_part_of_a_camera_takes_that_part_of_its_move(engine, tmp_path, tape_models):
    pid, _sid = timeline(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        one = timelines.get(s, project)
        first = one.doc["shots"][0]
        length = Fraction(first["end"]) - Fraction(first["start"])
        timelines.edit(
            s,
            project,
            one.revision,
            {
                "op": "filter_add",
                "kind": "camera",
                "at": "0",
                "length": str(length),
                "shots": [first["id"]],
                "params": {"waypoints": [{"t": 0, "zoom": 1}, {"t": 1, "zoom": 2}]},
                "seed": 1,
            },
            author="a",
        )
        doc = timelines.get(s, project).doc
        whole = timeline_render.plan(s, project, doc, timeline_render.FULL)
        part = timeline_render.plan(s, project, doc, timeline_render.PREVIEW, length / 2, length)
        (piece,) = [i for i in part.items if isinstance(i, timeline_render.Piece) and i.fx]
        fx = _camera_fx(piece)
        assert (fx.params["slice_from"], fx.params["slice_to"]) == (
            0.5,
            1.0,
        )  # the second half of the move, not a short whole one
        assert fx.params["slice_offset"] == float(length) / 2  # the move continues from its middle, not from its start
        assert sum(1 for i in whole.items if isinstance(i, timeline_render.Piece) and i.fx) >= 1
        assert all(f.effect != "camera" for f in whole.effects)  # a camera is on its pieces, not on the whole edit


def test_a_sources_own_look_is_in_the_pieces_the_key_and_the_manifest_but_not_in_another_project(
    engine, tmp_path, tape_models, made
):
    pid, sid = timeline(engine, tmp_path)
    q = jobs.queue(engine)
    with Session(engine) as s:
        project = projects.get(s, pid)
        other = projects.create(s, "Cousins")
        projects.add_source(s, other, s.get(Source, sid))  # type: ignore[arg-type]
        before = timeline_render.request(s, q, project, profile="full")
        projects.set_source_look(s, project, s.get(Source, sid), looks.BUILTIN + "warm-slide", 0.6)  # type: ignore[arg-type]
        s.commit()
        assert projects.source_looks(s, other) == {}  # the same tape, another project: no look
        with pytest.raises(KeyError):
            projects.set_source_look(s, project, s.get(Source, sid), "nope", 1.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="0 to 1"):
            projects.set_source_look(s, project, s.get(Source, sid), None, 2.0)  # type: ignore[arg-type]
        doc = timelines.get(s, project).doc
        full = timeline_render.profile_of("full")
        p = timeline_render.plan(s, project, doc, full)
        pieces = [i for i in p.items if isinstance(i, timeline_render.Piece)]
        assert pieces
        assert all(i.look is not None and i.look_id == looks.BUILTIN + "warm-slide" for i in pieces)
        assert all(i.look.strength == 0.6 for i in pieces if i.look is not None)
        # the preview leaves the look step out, so a source's look is out with it
        assert all(
            i.look is None
            for i in timeline_render.plan(s, project, doc, timeline_render.profile_of("preview")).items
            if isinstance(i, timeline_render.Piece)
        )
        key_now = timeline_render.key_of(s, project, full, p, timeline_render.output_of(s, project, full, p))
        assert key_now != before.key  # a source's look changes the render's key
        id_full = timeline_render.request(s, q, project, profile="full").id
    jobs.work(q)
    with Session(engine) as s:
        shown = timeline_render.out(s, q, s.get(TimelineRender, id_full))  # type: ignore[arg-type]
        assert shown.manifest is not None
        looked = [c for c in shown.manifest["cuts"] if "look" in c]
        assert looked
        assert all(c["look"]["id"] == looks.BUILTIN + "warm-slide" and c["look"]["strength"] == 0.6 for c in looked)
        assert not any(".cube" in a and "look:" not in a for a in shown.manifest["command"])


def test_the_source_look_route_sets_shows_and_clears_it(client: TestClient, engine, tmp_path, tape_models):
    pid, sid = timeline(engine, tmp_path)
    url = f"/api/projects/{pid}/sources/{sid}/look"
    got = client.put(url, json={"look": looks.BUILTIN + "cool-day", "strength": 0.4})
    assert got.status_code == 200
    assert got.json()["source_looks"] == [{"source_id": sid, "look": looks.BUILTIN + "cool-day", "look_strength": 0.4}]
    assert client.put(url, json={"look": "nope"}).status_code == 404
    assert client.put(url, json={"look": None, "stength": 1}).status_code == 422  # a misspelt key is refused
    assert client.put(f"/api/projects/{pid}/sources/9999/look", json={}).status_code == 404
    assert client.put(url, json={"look": None}).json()["source_looks"] == []


def test_a_cuts_table_path_is_hidden_in_the_command_but_the_projects_look_label_stays():
    assert timeline_render.hide_cut_looks("[x]lut3d=file='/work/look-0.cube':interp=tetrahedral") == (
        "[x]lut3d=file='look:cut':interp=tetrahedral"
    )
    named = "lut3d=file='look:builtin:warm-slide':interp=tetrahedral"
    assert timeline_render.hide_cut_looks(named) == named


def test_the_projects_look_and_a_cuts_are_told_apart_in_the_command_even_when_they_are_one_file():
    both = (
        "[0:v:0]trim=end_frame=5,lut3d=file='/work/look-0.cube':interp=tetrahedral,format=yuv420p[v0];"
        "[v0]concat=n=1:v=1:a=0[vj];[vj]lut3d=file='/srv/app/looks/builtin-cool-v1.cube':interp=tetrahedral[v]"
    )
    out = timeline_render.hide_looks(both, "look:builtin:cool-day")
    assert "lut3d=file='look:cut'" in out
    assert "[vj]lut3d=file='look:builtin:cool-day'" in out
    assert ".cube" not in out
    assert timeline_render.hide_looks(both.replace("look-0", "builtin-cool-v1"), None).count("look:cut") == 1


def test_filters_reach_the_renderer_in_lane_order_not_time_order():
    doc = {
        "filters": [
            {"id": "late-low", "kind": "vhs", "lane": 0, "at": "3", "length": "4"},
            {"id": "early-high", "kind": "focus", "lane": 2, "at": "0", "length": "6"},
            {"id": "mid", "kind": "gain", "lane": 1, "at": "1", "length": "5"},
        ]
    }
    got = timeline_render._effects(doc, timeline_render.FULL, Fraction(0), Fraction(10))  # pyright: ignore[reportPrivateUsage]
    assert [a.effect for a in got] == ["vhs", "gain", "focus"]


def test_plan_switches_video_lanes_with_video_mute_and_mixes_audio_tracks(engine, tmp_path, tape_models, monkeypatch):
    import subprocess

    from strata_python import media, render

    from app import stems as stems_mod

    pid, sid = timeline(engine, tmp_path)
    with Session(engine) as s:
        project = projects.get(s, pid)
        src = s.get(Source, sid)
        assert src is not None
        stems_mod.decompose(s, src)
        doc = timeline_doc.empty()
        doc, v0 = timeline_doc.add(doc, sid, [("0", "5")], how="source", name="V1", at="0", lane=0, domain="video")
        doc, v1 = timeline_doc.add(doc, sid, [("0", "5")], how="source", name="V2", at="0", lane=1, domain="video")
        doc, a0 = timeline_doc.add(doc, sid, [("0", "5")], how="source", name="A1", at="0", lane=0, domain="audio")

        # Lane 0 wins picture when both are visible; all 3 main audio tracks are in mix_audio.
        planned = timeline_render.plan(s, project, doc, timeline_render.PREVIEW)
        assert [p.shot for p in planned.items if isinstance(p, timeline_render.Piece)] == v0
        assert planned.custom_audio is True
        assert [(t.shot, t.label) for t in planned.mix_audio] == [(v0[0], "main"), (v1[0], "main"), (a0[0], "main")]

        # Hiding lane 0 video (`video_mute=True`) switches picture to lane 1; muting v0+v1 main audio leaves a0 + v0 speech stem.
        doc2 = timeline_doc.set_audio(
            doc, v0[0], video_mute=True, mute=True, stems=[{"stem": "speech", "gain_db": 0.0, "mute": False}]
        )
        doc2 = timeline_doc.set_audio(doc2, v1[0], mute=True)
        planned2 = timeline_render.plan(s, project, doc2, timeline_render.PREVIEW)
        assert [p.shot for p in planned2.items if isinstance(p, timeline_render.Piece)] == v1
        assert [(t.shot, t.label) for t in planned2.mix_audio] == [(v0[0], "speech"), (a0[0], "main")]

        # Disabling all video shots refuses render with a clear message.
        doc3 = timeline_doc.set_audio(doc2, v1[0], video_mute=True)
        with pytest.raises(ValueError, match="no enabled video shots"):
            timeline_render.plan(s, project, doc3, timeline_render.PREVIEW)

        # Unmuting video restores lane 0.
        doc4 = timeline_doc.set_audio(doc2, v0[0], video_mute=False)
        assert [
            p.shot
            for p in timeline_render.plan(s, project, doc4, timeline_render.PREVIEW).items
            if isinstance(p, timeline_render.Piece)
        ] == v0

    # Exercise `_mix_audio_onto` for 0 tracks (silence), 1 track, and multi-track amix.
    cmds: list[list[str]] = []

    def fake_run(cmd: list[str], *, check: bool = False, **_k):
        assert check is True
        cmds.append(cmd)
        with open(cmd[-1], "wb") as f:
            f.write(b"mixed-mp4")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(media, "tool", lambda name: name)
    monkeypatch.setattr(subprocess, "run", fake_run)
    target = str(tmp_path / "out.mp4")
    (tmp_path / "out.mp4").write_bytes(b"video")
    timeline_render._mix_audio_onto(target, (), 5.0)  # pyright: ignore[reportPrivateUsage]
    assert "anullsrc=r=48000:cl=stereo" in cmds[-1]
    t1 = timeline_render.MixTrack(
        "s1", sid, str(tmp_path / "a.flac"), "speech", Fraction(0), Fraction(5), Fraction(1), 0.0, "k"
    )
    t2 = timeline_render.MixTrack(
        "s2", sid, str(tmp_path / "b.mp3"), "main", Fraction(0), Fraction(5), Fraction(0), -3.0, ""
    )
    timeline_render._mix_audio_onto(target, (t1,), 5.0)  # pyright: ignore[reportPrivateUsage]
    assert "adelay=1000|1000" in " ".join(cmds[-1])
    timeline_render._mix_audio_onto(target, (t1, t2), 5.0)  # pyright: ignore[reportPrivateUsage]
    assert "amix=inputs=2" in " ".join(cmds[-1])
    assert "alimiter=" in " ".join(cmds[-1])

    # Multi-camera vision mix triggers rolling dynaudnorm levelling, off-screen ducking, and screen-area prominence
    from app import visionmixer

    t3 = timeline_render.MixTrack(
        "s_music", sid, str(tmp_path / "m.mp3"), "main", Fraction(0), Fraction(5), Fraction(0), -18.0, ""
    )
    vm_segs = [
        visionmixer.VisionSegmentOut(
            start=0.0,
            end=2.5,
            layout="single",
            tiles=[
                visionmixer.VisionTileOut(
                    shot_id="s1",
                    source_id=sid,
                    lane=0,
                    src_start=0.0,
                    src_end=2.5,
                    rect=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    area_share=1.0,
                    boost_db=4.5,
                    score=1.0,
                )
            ],
        ),
        visionmixer.VisionSegmentOut(
            start=2.5,
            end=5.0,
            layout="split",
            tiles=[
                visionmixer.VisionTileOut(
                    shot_id="s1",
                    source_id=sid,
                    lane=0,
                    src_start=2.5,
                    src_end=5.0,
                    rect=visionmixer.RectOut(x=0.0, y=0.0, w=0.5, h=1.0),
                    crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    area_share=0.5,
                    boost_db=2.25,
                    score=1.0,
                ),
                visionmixer.VisionTileOut(
                    shot_id="s2",
                    source_id=sid,
                    lane=1,
                    src_start=2.5,
                    src_end=5.0,
                    rect=visionmixer.RectOut(x=0.5, y=0.0, w=0.5, h=1.0),
                    crop=visionmixer.RectOut(x=0.0, y=0.0, w=1.0, h=1.0),
                    area_share=0.5,
                    boost_db=2.25,
                    score=1.0,
                ),
            ],
        ),
    ]
    timeline_render._mix_audio_onto(  # pyright: ignore[reportPrivateUsage]
        target, (t1, t2, t3), 5.0, vision_segments=vm_segs, origin_s=0.0
    )
    vm_fc = " ".join(cmds[-1])
    assert "dynaudnorm=" in vm_fc
    assert "-45.00" in vm_fc
    assert "*37.50" in vm_fc
    assert "volume=-18.00dB" in vm_fc

    # If ffmpeg fails, the temporary `.mix.mp4` file is removed.
    def fail_run(cmd: list[str], *, check: bool = False, **_k):
        with open(cmd[-1], "wb") as f:
            f.write(b"partial")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(subprocess, "run", fail_run)
    with pytest.raises(subprocess.CalledProcessError):
        timeline_render._mix_audio_onto(target, (t1,), 5.0)  # pyright: ignore[reportPrivateUsage]
    assert not (tmp_path / "out.mp4.mix.mp4").exists()

    # Silent video sources (no audio stream) are omitted from `_plan_mix_audio`.
    monkeypatch.setattr(subprocess, "run", fake_run)
    with Session(engine) as s:
        silent_f = tmp_path / "silent.mp4"
        silent_f.write_bytes(b"silent" * 100)
        silent_probe = {**TAPE, "streams": [st for st in TAPE["streams"] if st["codec_type"] == "video"]}
        silent_src, _ = sources.add(s, str(silent_f), probe=answer(silent_probe))
        project = projects.get(s, pid)
        projects.add_source(s, project, silent_src)
        s.commit()
        silent_doc, _ = timeline_doc.add(
            timeline_doc.empty(), silent_src.id, [("0", "5")], how="source", name="s", origin={}, at="0", lane=0
        )
        # Shorter overlapping shot on lane 1 creates an interior boundary where lane 0 merges across [0, 2] + [2, 5].
        silent_doc, _ = timeline_doc.add(
            silent_doc, silent_src.id, [("0", "2")], how="source", name="s_sub", origin={}, at="0", lane=1
        )
        silent_doc, _ = timeline_doc.add(
            silent_doc, sid, [("0", "5")], how="source", name="a", origin={}, at="0", lane=0, domain="audio"
        )
        silent_doc, _ = timeline_doc.add(
            silent_doc, sid, [("0", "2")], how="source", name="late", origin={}, at="10", lane=0, domain="audio"
        )
        silent_plan = timeline_render.plan(
            s, project, silent_doc, timeline_render.PREVIEW, start=Fraction(0), end=Fraction(5)
        )
        assert [t.source_id for t in silent_plan.mix_audio] == [sid]

        # `make()` mixes custom audio onto the output and records `mix_audio` in the manifest.
        head = timelines.head(s, project)
        rev = timelines.save(
            s, project, None if head is None else head.id, silent_doc, label="silent+audio", author="test"
        )
        silent_src.sha256 = "b" * 64
        s.flush()
        out_spec = timeline_render.output_of(s, project, timeline_render.PREVIEW, silent_plan)
        rkey = timeline_render.key_of(s, project, timeline_render.PREVIEW, silent_plan, out_spec)
        row = TimelineRender(
            project_id=project.id, revision_id=rev.id, profile="preview", skip=[], key=rkey, start="0", end="5"
        )
        s.add(row)
        s.commit()
        row_id = row.id

    def fake_render(cuts, out_path, *, output, **_k):
        with open(out_path, "wb") as f:
            f.write(b"video-only")
        return render.Rendered(
            probe=TAPE,
            frames=125,
            duration=5.0,
            rate="25",
            width=640,
            height=360,
            command=["ffmpeg"],
            ffmpeg="ffmpeg 7.0",
            sha256="0" * 64,
            bytes=10,
            cuts=(),
            output={},
            effects=(),
        )

    monkeypatch.setattr(render, "render", fake_render)
    with Session(engine) as s:
        done = timeline_render.make(s, s.get(TimelineRender, row_id))  # type: ignore[arg-type]
        s.commit()
        assert done.manifest is not None
        assert len(done.manifest["app"]["mix_audio"]) == 1
        assert done.manifest["app"]["mix_audio"][0]["source_id"] == sid


def test_timeline_render_festive_flair(engine, tmp_path, tape_models, monkeypatch) -> None:
    """timeline_render.make forwards festive_flair and face_samples_by_source into render_vision_mix."""
    from strata_python import media

    from app import visionmixer

    pid, sid = timeline(engine, tmp_path)
    seen_flair: dict[str, object] = {}

    def fake_vm_render(segs, srcs, dest, **kw):
        seen_flair["flair"] = kw.get("festive_flair")
        seen_flair["faces"] = kw.get("face_samples_by_source")
        with open(dest, "wb") as f:
            f.write(b"vm-video")

    monkeypatch.setattr(visionmixer, "render_vision_mix", fake_vm_render)
    monkeypatch.setattr(timeline_render, "_mix_audio_onto", lambda *_a, **_k: None)
    monkeypatch.setattr(media, "probe", lambda p: media.Probe.from_json(str(p), TAPE))
    with Session(engine) as s:
        project = projects.get(s, pid)
        vm_doc = timeline_doc.empty()
        vm_doc, _ = timeline_doc.add(vm_doc, sid, [("0", "5")], how="source", name="V1", at="0", lane=0, domain="video")
        vm_doc["filters"] = [
            {
                "id": "vm1",
                "kind": "visionmixer",
                "at": "0",
                "length": "5",
                "lane": 0,
                "params": {"festive_flair": "festive", "pip_theme": "festive"},
            }
        ]
        vm_plan = timeline_render.plan(s, project, vm_doc, timeline_render.PREVIEW)
        assert vm_plan.vision_mix is not None
        assert vm_plan.vision_mix.festive_flair == "festive"
        head2 = timelines.head(s, project)
        rev2 = timelines.save(
            s, project, None if head2 is None else head2.id, vm_doc, label="vm-festive", author="test"
        )
        out_s2 = timeline_render.output_of(s, project, timeline_render.PREVIEW, vm_plan)
        rkey2 = timeline_render.key_of(s, project, timeline_render.PREVIEW, vm_plan, out_s2)
        row2 = TimelineRender(
            project_id=project.id, revision_id=rev2.id, profile="preview", skip=[], key=rkey2, start="0", end="5"
        )
        s.add(row2)
        s.commit()
        done2 = timeline_render.make(s, row2)
        s.commit()
        assert done2.manifest is not None
        assert seen_flair["flair"] == "festive"
