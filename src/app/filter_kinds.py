"""What filters a timeline can hold, for the editor's menu and forms: each kind with its domain, its settings (the form is drawn from
them) and the presets that add a picture filter with its sound. The settings are strata-python's own declarations, so a new
effect there shows up here with no change."""

from strata_python import effects
from strata_python.contracts import ApiModel

from . import filter_presets, greenscreen, timeline_doc, visionmixer


class FilterKindOut(ApiModel):
    kind: str
    domain: str  # "picture" | "audio"
    settings: list[
        dict[str, object]
    ]  # strata_python.effects.schema(kind): name, label, kind, default, min, max, step, unit, choices, help, group


class FilterPresetOut(ApiModel):
    name: str
    label: str
    kind: str  # the picture filter
    companions: list[str]  # the kinds of the sound items added with it


class FilterKindsOut(ApiModel):
    kinds: list[FilterKindOut]
    presets: list[FilterPresetOut]


def listing() -> FilterKindsOut:
    kinds = [
        FilterKindOut(kind=k, domain=timeline_doc.domain_of(k), settings=effects.schema(k)) for k in effects.names()
    ]
    kinds.append(FilterKindOut(kind=visionmixer.NAME, domain="picture", settings=visionmixer.SCHEMA))
    kinds.append(FilterKindOut(kind=greenscreen.NAME, domain="picture", settings=greenscreen.SCHEMA))
    presets = [
        FilterPresetOut(
            name=n,
            label=filter_presets.get(n)["label"],
            kind=filter_presets.get(n)["kind"],
            companions=[c[0] for c in filter_presets.get(n)["companions"]],
        )
        for n in filter_presets.names()
    ]
    return FilterKindsOut(kinds=kinds, presets=presets)
