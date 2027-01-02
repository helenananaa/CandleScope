"""Offline API catalog built from the installed SDK bindings and shipped templates."""
from __future__ import annotations

import json

from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified import public_api as api
from scripts.plugin_author import EXAMPLES, TEMPLATES
from scripts.plugin_report import page, text


def _rows():
    for name, versions in api.CAPABILITIES.items():
        yield "Capabilities", name, "major " + ", ".join(versions)
    for name in sorted(TEMPLATES):
        source = EXAMPLES / name.removesuffix("-ts")
        manifest = Manifest.from_json((source / "manifest.json").read_bytes())
        entries = sorted({e.runtime or e.kind for e in manifest.entries})
        if name.endswith("-ts"):
            entries = ["node-module" if v == "python-module" else v for v in entries]
        kinds = sorted({item.kind for item in manifest.contributions})
        yield "Templates", name, " · ".join([*entries, *kinds, *(k + "@" + v for k, v in manifest.requires)])
    for name, kind in api.KINDS.items():
        yield "Contributions", kind, name
    for name, fields in api.RECORDS.items():
        yield "Records", name, ", ".join(k + " " + v for k, v in fields.items())
    for name, spec in api.TYPES.items():
        yield "Constraints", name, json.dumps(spec, ensure_ascii=False)
    for name, values in api.ENUMS.items():
        yield "Enumerations", name, ", ".join(map(str, values))
    for name, arity in api.FORMULA["arity"].items():
        yield "Operations", name, f"{arity} operand(s)"
    for name, value in api.FORMULA.items():
        if name != "arity":
            yield "Limits", name, str(value)
    for code, suggestion in api.ERRORS.items():
        yield "Diagnostics", code, suggestion


def reference(search, output):
    if len(search) > 160:
        raise ValueError("Choose a shorter search")
    needle = search.strip().casefold()
    rows = [{"section": category, "name": name, "description": value}
            for category, name, value in _rows() if needle in f"{category} {name} {value}".casefold()]
    result = {"contract": api.API, "matches": len(rows)}
    if not output:
        return {**result, "items": rows}
    if output.suffix.lower() != ".html":
        raise ValueError("Use a new .html file")
    sections = {}
    for row in rows:
        label = text(row["name"])
        if row["section"] == "Templates":
            label = "candlescope-plugin create demo --template " + label
        entry = f'<li><b>{label}</b><br><code>{text(row["description"])}</code></li>'
        sections.setdefault(row["section"], []).append(entry)
    nav = [f'<a href="#s-{i}">{text(k)}</a>' for i, k in enumerate(sections)]
    content = [f'<section id="s-{i}"><h2>{text(k)}</h2><ul>{"".join(entries)}</ul></section>'
               for i, (k, entries) in enumerate(sections.items())]
    docs = EXAMPLES.parents[1] / "packages/candlescope-plugin-sdk/docs"
    guides = []
    for guide in ("author-workflow", "computation", "isolated-views", "workspace-methods", "development-lab",
                  "composition", "market-streams", "release-history", "window-indicators"):
        source = (docs / (guide + ".md")).read_text(encoding="utf8")
        if needle in source.casefold():
            title, _, body = source.partition("\n")
            guides.append(f'<details><summary>{text(title.lstrip("# "))}</summary>'
                          f'<pre style="white-space:pre-wrap">{text(body)}</pre></details>')
    if guides:
        content.insert(0, '<section><h2>Guides and examples</h2>' + "".join(guides) + "</section>")
    page(output, "Plugin API reference", f'{api.API} · {len(rows)} entries · Offline edition',
         "<nav>" + "".join(nav) + "</nav>" + "".join(content))
    return {**result, "guides": len(guides)}
