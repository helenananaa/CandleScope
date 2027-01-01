"""Compile opt-in stable numeric projections from signed chart declarations."""
from .manifest import (
    INDICATOR,
    MAX_CONTRIBUTIONS,
    SERIES_PROVIDER,
    Contribution,
    ManifestError,
    identifier,
)


def expand_outputs(contributions):
    """Keep the manifest unchanged. Only the host expands these read-only views."""
    existing = {c.id: c for c in contributions}
    extra = []
    for item in contributions:
        if item.kind != INDICATOR:
            continue
        config = item.configuration
        if "numericOutputs" not in config:
            continue
        spec = config["input"]
        provider = existing[spec["source"]]
        if provider.kind != SERIES_PROVIDER or provider.configuration["timing"] != "published":
            raise ManifestError("numeric outputs need a local published provider")
        names = config["numericOutputs"]
        plots = {"value": {**config, "field": spec["field"]}}
        plots.update({p["id"]: p for p in config["layers"].get("plots", [])})
        if not isinstance(names, dict) or names.keys() != plots.keys():
            raise ManifestError("numeric outputs must name every plotted value exactly once")
        for key, plot in plots.items():
            name = identifier(names[key], "numeric output id")
            if name in existing or len(existing) >= MAX_CONTRIBUTIONS:
                raise ManifestError("duplicate or excess numeric output")
            projection = Contribution.from_wire({
                "id": name, "kind": INDICATOR, "entryId": item.entry_id,
                "configuration": {
                    "title": plot["title"], "color": plot["color"],
                    "plot": "histogram" if plot["plot"] == "histogram" else "line",
                    "input": {**spec, "field": plot["field"]},
                },
            })
            existing[name] = projection
            extra.append(projection)
    return (*contributions, *extra)
