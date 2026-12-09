"""The colour studio against the real ffmpeg (installed by integration.yml): three real stills of different colours go
through the render's own graph in the three ways, the readout measures how far apart they are, and tagging puts the look on
the chosen sources only, in that project only."""

import subprocess

import pytest
from sqlalchemy.orm import Session

from app import colourstudio, jobs, projects, sources

pytestmark = pytest.mark.integration

LOOK = "builtin:black-white"


def _png(path, colour: str) -> str:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={colour}:size=320x240",
            "-frames:v",
            "1",
            str(path),
        ],
        check=True,
    )
    return str(path)


@pytest.fixture
def three(db_env: str, tmp_path):
    """A project with a warm, a cool and a mid-grey still, and another project holding the warm one."""
    engine = jobs.records()
    with Session(engine, expire_on_commit=False) as s:
        project = projects.create(s, "Studio")
        other = projects.create(s, "Other")
        made = []
        for i, c in enumerate(("0xD08040", "0x4070D0", "0x808080")):
            source, _ = sources.add(s, _png(tmp_path / f"{i}.png", c))
            source.sha256 = f"{i:02x}" * 32
            projects.add_source(s, project, source)
            made.append(source)
        projects.add_source(s, other, made[0])
        s.commit()
        yield s, project, other, made


def test_a_grey_look_brings_the_stills_closer_and_a_look_does_not_change_what_it_is_not_laid_on(three):
    s, project, _, made = three
    plain = colourstudio.studio(s, project, None, 1.0)
    assert [m.name for m in plain.members] == ["0.png", "1.png", "2.png"]
    assert all(m.has_picture and m.look is None for m in plain.members)
    assert (plain.spread["shot"] or 0) > 20  # an orange, a blue and a grey
    assert plain.spread["look"] == plain.spread["shot"]  # no look: the third way is the first

    grey = colourstudio.studio(s, project, LOOK, 1.0)
    assert grey.spread["shot"] == plain.spread["shot"]  # the look is a draft: the first way does not move
    assert 0 < (grey.spread["look"] or 0) < (grey.spread["shot"] or 0) / 2  # colour is gone, lightness stays
    odd = max(grey.members, key=lambda m: m.distance["shot"] or 0)
    assert 0 < (odd.distance["look"] or 0) < (odd.distance["shot"] or 0)

    assert colourstudio.apply(s, project, [made[0].id, made[1].id, made[0].id], LOOK, 0.5) == 2
    tagged = {m.name: (m.look, m.look_strength) for m in colourstudio.studio(s, project, None, 1.0).members}
    assert tagged == {"0.png": (LOOK, 0.5), "1.png": (LOOK, 0.5), "2.png": (None, 1.0)}


def test_the_tag_is_this_projects_and_a_bad_apply_changes_nothing(three):
    s, project, other, made = three
    colourstudio.apply(s, project, [made[0].id], LOOK, 1.0)
    assert [m.look for m in colourstudio.studio(s, other, None, 1.0).members] == [None]
    with pytest.raises(KeyError, match="not in the project"):
        colourstudio.apply(s, other, [made[0].id, made[1].id], LOOK, 1.0)  # the second is not in `other`
    with pytest.raises(KeyError):
        colourstudio.apply(s, project, [made[1].id], "builtin:nope", 1.0)
    with pytest.raises(ValueError, match="strength"):
        colourstudio.apply(s, project, [made[1].id], LOOK, 2.0)
    assert [m.look for m in colourstudio.studio(s, project, None, 1.0).members] == [LOOK, None, None]
    assert colourstudio.apply(s, project, [made[0].id], None, 1.0) == 1  # None takes the look off
    assert [m.look for m in colourstudio.studio(s, project, None, 1.0).members] == [None, None, None]


def test_a_picture_is_a_jpeg_in_one_of_the_three_ways(three):
    s, project, _, made = three
    for way in colourstudio.WAYS:
        with open(colourstudio.picture(s, project, made[0], way, LOOK, 1.0), "rb") as f:
            assert f.read(3) == b"\xff\xd8\xff"
    with pytest.raises(KeyError, match="no way"):
        colourstudio.picture(s, project, made[0], "other", None, 1.0)


def test_preview_video_encodes_a_playable_mp4(db_env: str, tmp_path):
    from strata_python import media

    from app import looks

    clip = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0xD08040:size=320x241:duration=2:rate=25",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-vf",
            "scale=320:240",
            str(clip),
        ],
        check=True,
    )
    engine = jobs.records()
    with Session(engine, expire_on_commit=False) as s:
        project = projects.create(s, "VideoPreview")
        source, _ = sources.add(s, str(clip))
        source.sha256 = "ab" * 32
        projects.add_source(s, project, source)
        s.commit()
        out = colourstudio.preview_video(s, project, source, LOOK, 1.0, fix=False, seconds=1.5)

    mp4_path = looks.video_preview_path(out.key)
    probed = media.probe(mp4_path)
    assert probed.video is not None
    assert probed.video.width % 2 == 0
    assert probed.video.height % 2 == 0
    assert out.duration == 1.5
