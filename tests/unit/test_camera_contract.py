"""The web camera editor copies three facts from strata-python's camera effect (`web/src/screens/cameraPath.ts`): the ease names, the
largest zoom and the `waypoints` setting. A copy nothing checks goes stale silently, and the real save would then be refused, so this
reads the TypeScript and compares it with the real effect."""

import re
from pathlib import Path

from strata_python import effects
from strata_python.effects import camera

SRC = (Path(__file__).parents[2] / "web" / "src" / "screens" / "cameraPath.ts").read_text()


def test_web_eases_and_max_zoom_match_the_effect() -> None:
    eases = re.search(r"EASES = \[([^\]]*)\]", SRC)
    assert eases is not None
    assert tuple(re.findall(r"'(\w+)'", eases.group(1))) == camera.EASES
    zoom = re.search(r"MAX_ZOOM = ([\d.]+)", SRC)
    assert zoom is not None
    assert float(zoom.group(1)) == camera.MAX_ZOOM


def test_the_effect_describes_a_waypoints_setting() -> None:
    assert [s["name"] for s in effects.schema("camera") if s["kind"] == "waypoints"] == ["waypoints"]


def test_the_slow_push_the_editor_starts_with_is_accepted() -> None:
    body = re.search(r"slowPush = \(\): Waypoint\[\] => \[(.*?)\n\]", SRC, re.S)
    assert body is not None
    push = [
        {k: (v.strip("'") if v.startswith("'") else float(v)) for k, v in re.findall(r"(\w+): ('?[\w.]+'?)", point)}
        for point in re.findall(r"\{([^}]*)\}", body.group(1))
    ]
    assert len(push) == 2
    assert effects.Applied("camera", {"waypoints": push}).params["waypoints"]
