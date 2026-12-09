"""Filters that come as a set: a picture effect with the sound items that go with it (overview §6d).

Why: a paused-VHS look is a picture filter (`pause`: the held frame, field judder, block sign, noise band) *and* its sound (the
footage under it muted, a steady hiss). Jonathan: audio filters are items like the picture ones, so the person can tune the hiss,
drop the mute or move one above another; so the preset makes three separate items, linked, rather than putting the sound inside
the picture item. The picture item's own sound settings are therefore switched off (`audio_mode` keep, no hiss, no thump) and the
companions carry them. Nothing here is enforced afterwards: each item is an ordinary filter the person can edit, move or delete.
"""

from typing import Any

#: name -> (label, the picture filter's settings, the companions as (kind, settings, label))
PRESETS: dict[str, dict[str, Any]] = {
    "pause": {
        "label": "Paused VHS",
        "kind": "pause",
        "params": {"audio_mode": "keep", "hiss": 0.0, "thump": False},
        "companions": [
            ("gain", {"mute": True, "fade": 0.02}, "Mute under the pause"),
            ("hiss", {"level_db": -18.0, "amount": 0.5}, "Tape hiss"),
        ],
    },
}


def names() -> list[str]:
    return sorted(PRESETS)


def get(name: str) -> dict[str, Any]:
    """The preset, or ValueError naming the ones there are."""
    try:
        return PRESETS[name]
    except KeyError:
        raise ValueError(f"there is no filter preset {name!r}; the presets are {', '.join(names())}") from None
