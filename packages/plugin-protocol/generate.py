"""Generate standalone public wire types. Run from any checkout, with --check in CI."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SDK = ROOT / "packages/candlescope-plugin-sdk"
SPEC = json.loads((HERE / "protocol.json").read_text(encoding="utf-8"))
TYPES = SPEC["types"]
RECORDS = SPEC["records"]
ENUMS = {
    **SPEC["enums"],
    "ContributionKind": list(SPEC["contributions"].values()),
    "PublicError": list(SPEC["errors"]),
    "Opcode": list(SPEC["formula"]["arity"]),
}
HEADER = "Generated from packages/plugin-protocol/protocol.json. Edit the protocol and run generate.py."
UNIVERSAL = {"string": "str", "object": "dict[str, Any]", "number": "float", "boolean": "bool"}


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def pretty(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def schema():
    def ref(key):
        return {"type": key} if key in UNIVERSAL else {"$ref": "#/$defs/" + key}

    defs = {name: {"enum": values} for name, values in ENUMS.items()}
    for name, desc in TYPES.items():
        if "pattern" in desc:
            rule = {"type": "string", "pattern": "^(?:" + desc["pattern"] + ")$"}
        elif "range" in desc:
            lo, hi = desc["range"]
            rule = {"type": "integer", "minimum": lo, "maximum": hi}
        elif "list" in desc:
            item, lo, hi = desc["list"]
            rule = {"type": "array", "minItems": lo, "maxItems": hi, "items": ref(item)}
        elif "map" in desc:
            key, value, hi = desc["map"]
            rule = {"type": "object", "maxProperties": hi, "propertyNames": ref(key),
                    "additionalProperties": ref(value)}
        else:
            rule = {"anyOf": [ref(key) for key in desc["either"]]}
        defs[name] = rule
    for name, fields in RECORDS.items():
        defs[name] = {
            "type": "object", "additionalProperties": False,
            "required": [k for k, v in fields.items() if not v.startswith("?")],
            "properties": {k: ref(v.lstrip("?")) for k, v in fields.items()},
        }
    # Declaration presence itself changes the supported host API.
    defs["Manifest"]["allOf"] = [{
        "if": {"properties": {"hostApiVersion": {"const": 1}}},
        "then": {"properties": {k: False for k in SPEC["api2Only"]}},
    }]
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **ref("Manifest"), "$defs": defs}


def alias(key, *, ts=False):
    if ts:
        return "Record<string, unknown>" if key == "object" else key
    return UNIVERSAL.get(key, key)


def named_types(ts=False):
    for key, values in ENUMS.items():
        items = [encode(v) for v in values]
        yield key, " | ".join(items) if ts else "Literal[" + ", ".join(items) + "]"
    # A reference to a record in a Python type alias must be forward-declared.
    def item(key):
        result = alias(key, ts=ts)
        return encode(result) if not ts and (key in RECORDS or key in TYPES) else result

    for key, desc in TYPES.items():
        if "list" in desc:
            yield key, ("Array<" if ts else "list[") + item(desc["list"][0]) + (">" if ts else "]")
        elif "map" in desc:
            yield key, ("Record<string, " if ts else "dict[str, ") + item(desc["map"][1]) + (">" if ts else "]")
        elif "either" in desc:
            types = [item(k) for k in desc["either"]]
            yield key, " | ".join(types) if ts else "Union[" + ", ".join(types) + "]"
        else:
            yield key, alias("string", ts=ts) if "pattern" in desc else ("number" if ts else "int")


def generate_python():
    lines = [
        "# " + HEADER,
        "",
        "import math",
        "import re",
        "from typing import Any, Literal, NotRequired, TypedDict, Union",
        "",
        "API = " + repr(SPEC["schema"]),
        "CAPABILITIES = " + repr({k: tuple(v) for k, v in SPEC["capabilities"].items()}),
        "ERRORS = " + repr(SPEC["errors"]),
        "KINDS = " + repr(SPEC["contributions"]),
        "FORMULA = " + repr(SPEC["formula"]),
        "ENUMS = " + repr({k: tuple(v) for k, v in ENUMS.items()}),
        "TYPES = " + repr(TYPES),
        "RECORDS = " + repr(RECORDS),
        "API2_ONLY = " + repr(tuple(SPEC["api2Only"])),
        "",
    ]
    for key, value in named_types():
        lines.append(f"{key} = {value}")
    for key, fields in RECORDS.items():
        lines.extend(["", "", f"class {key}(TypedDict):"])
        for k, v in fields.items():
            ty = alias(v.lstrip("?"))
            lines.append(f"    {k}: " + (f"NotRequired[{ty}]" if v.startswith("?") else ty))
    return "\n".join(lines) + "\n\n\n" + template("python")


def generate_typescript():
    lines = [
        "// " + HEADER,
        "export const api = " + encode(SPEC["schema"]) + ";",
        "export const capabilities = " + encode(SPEC["capabilities"]) + " as const;",
        "export const errors = " + encode(SPEC["errors"]) + " as const;",
        "export const formula = " + encode(SPEC["formula"]) + " as const;",
        "export const contributions = " + encode(SPEC["contributions"]) + " as const;",
        "export const enums = " + encode(ENUMS) + " as const;",
        "export const types = " + encode(TYPES) + " as const;",
        "const records = " + encode(RECORDS) + " as const;",
        "const api2Only = " + encode(SPEC["api2Only"]) + " as const;",
    ]
    lines.extend(f"export type {k} = {v};" for k, v in named_types(ts=True))
    for key, fields in RECORDS.items():
        lines.append("export interface " + key + " {")
        for k, v in fields.items():
            lines.append(f"  {k}{'?' if v.startswith('?') else ''}: {alias(v.lstrip('?'), ts=True)};")
        lines.append("}")
    lines.append(template("typescript"))
    for k in [*RECORDS, *TYPES]:
        lines.append(f'export function is{k}(value: unknown): value is {k} {{ return validWire("{k}", value); }}')
    return "\n".join(lines) + "\n"

def pairs(data):
    return "&[" + ", ".join(f'("{k}", "{v}")' for k, v in data) + "]"


def generate_rust():
    lines = [
        "// " + HEADER,
        template("rust"),
        f'pub const API: &str = "{SPEC["schema"]}";',
        "pub const CAPABILITIES: &[(&str,&str)] = " +
        pairs((k, v) for k, versions in SPEC["capabilities"].items() for v in versions) + ";",
        "pub const ERRORS: &[(&str,&str)] = " + pairs(SPEC["errors"].items()) + ";",
        "pub fn valid_wire(name: &str, value: &Value) -> bool {",
        "    match name {",
        '        "object" => matches!(value, Value::Object(_)),',
        '        "string" => matches!(value, Value::String(_)),',
        '        "boolean" => matches!(value, Value::Bool(_)),',
        '        "number" => matches!(value, Value::Number(s) if s.parse::<f64>().is_ok_and(|v| v.abs() <= 9007199254740991.0)),',
    ]
    for key, values in ENUMS.items():
        choices = " | ".join(encode(v) for v in values)
        test = (f"matches!(value, Value::String(s) if matches!(s.as_str(), {choices}))"
                if isinstance(values[0], str) else f"matches!(integer(value), Some({choices}))")
        lines.append(f'        "{key}" => {test},')
    for k, desc in TYPES.items():
        if "list" in desc:
            op = "list"
        elif "range" in desc:
            lo, hi = desc["range"]
            lines.append(f'        "{k}" => matches!(integer(value), Some({lo}..={hi})),')
            continue
        elif "map" in desc:
            op = "map"
        elif "pattern" in desc:
            if k not in ("Identifier", "Digest", "Capability", "Major"):
                raise ValueError("Add a matching Rust pattern and conformance cases for " + k)
            lines.append(f'        "{k}" => pattern(value, name),')
            continue
        else:
            options = " || ".join(f'valid_wire("{v}", value)' for v in desc["either"])
            lines.append(f'        "{k}" => {options},')
            continue
        args = ", ".join(encode(p) for p in desc[op])
        lines.append(f'        "{k}" => {"map_of" if op == "map" else op}(value, {args}),')
    for k, fields in RECORDS.items():
        extra = ""
        if k == "Manifest":
            keys = " || ".join(f'm.contains_key("{f}")' for f in SPEC["api2Only"])
            extra = (' && !matches!(value, Value::Object(m) if m.get("hostApiVersion").and_then(integer) == Some(1) && (' + keys + '))')
        lines.append(f'        "{k}" => object(value, {pairs(fields.items())}){extra},')
    lines.extend(["        _ => false,", "    }", "}", "", "#[cfg(test)]", "#[test]", "fn public_wire_cases() {"])
    for name, expected, sample in SPEC["fixtures"]:
        lines.append(f'    assert_eq!(valid_wire("{name}", &crate::parse_json(r##"{encode(sample)}"##).unwrap()), {encode(expected)});')
    lines.append("}")
    for key in RECORDS:
        lines.extend([
            "", "#[derive(Clone, Copy, Debug)]", f"pub struct {key}<'a>(&'a Value);",
            f"impl<'a> {key}<'a> {{",
            "    pub fn checked(value: &'a Value) -> Option<Self> {",
            f'        valid_wire("{key}", value).then_some(Self(value))', "    }",
            "    pub fn wire_value(&self) -> &'a Value { self.0 }",
        ])
        for k, ty in RECORDS[key].items():
            field = re.sub(r"(?<!^)(?=[A-Z])", "_", k).lower()
            if field in ("type", "mod", "ref", "use", "match", "where", "loop", "move", "self", "as"):
                field += "_field"
            if ty.startswith("?"):
                lines.extend([f"    pub fn {field}(&self) -> Option<&'a Value> {{",
                              f'        if let Value::Object(m) = self.0 {{ m.get("{k}") }} else {{ None }}', "    }"])
            else:
                lines.extend([f"    pub fn {field}(&self) -> &'a Value {{",
                              f'        if let Value::Object(m) = self.0 {{ &m["{k}"] }} else {{ unreachable!() }}', "    }"])
        lines.append("}")
    return "\n".join([*lines, ""])


def template(name):
    return (HERE / (name + ".txt")).read_text(encoding="utf-8").rstrip() + "\n"


def docs():
    lines = ["# Public API reference", "", HEADER, "", "## Negotiated capabilities", "",
             "| Capability | Versions |", "| --- | --- |"]
    for k, versions in SPEC["capabilities"].items():
        lines.append(f"| {k} | {', '.join(versions)} |")
    lines.extend(["", "## Wire objects", "", "A leading ? denotes an optional field. See [schema](manifest.schema.json)."])
    for k, fields in RECORDS.items():
        lines.extend(["", f"### {k}", "", ", ".join(f"`{f} {v}`" for f, v in fields.items())])
    lines.extend(["", "## Enums", ""])
    for k, values in ENUMS.items():
        lines.append(f"- **{k}** · " + ", ".join(f"`{v}`" for v in values))
    lines.extend(["", "## Errors", ""])
    for k, text in SPEC["errors"].items():
        lines.append(f"- `{k}`  {text}")
    return "\n".join(lines) + "\n"


# Pin the original decoded floor independently of generation and checkout EOLs.
FLOOR_SHA256 = "71a5422c5c0ccf12f5d36e3fa7b4d4f7430cab14de361c1b9b65b4a66619593d"


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def verify_floor():
    if not set(SPEC["enums"]["MarketKind"]) <= set(SPEC["contributions"].values()):
        raise ValueError("Market kind must be a public contribution")
    for name, versions in SPEC["capabilities"].items():
        if (not re.fullmatch(TYPES["Capability"]["pattern"], name)
                or not versions or len(set(versions)) != len(versions)
                or not all(re.fullmatch(TYPES["Major"]["pattern"], v) for v in versions)):
            raise ValueError(f"Invalid advertised capability {name}")
    floor = HERE / "compatibility-v1.json"
    if not floor.is_file():
        raise ValueError("Missing v1 compatibility floor")
    previous = json.loads(floor.read_text(encoding="utf-8"))
    if hashlib.sha256(canonical(previous)).hexdigest() != FLOOR_SHA256:
        raise ValueError("The frozen v1 compatibility floor was modified")
    for part in ("schema", "api2Only", "formula"):
        if canonical(SPEC[part]) != canonical(previous[part]):
            raise ValueError(f"Incompatible change to {part}")
    for group in ("types", "contributions", "enums", "capabilities", "records", "errors"):
        for key, value in previous[group].items():
            new = SPEC[group].get(key)
            if group == "capabilities" and new and set(value) <= set(new):
                continue
            if canonical(new) != canonical(value):
                raise ValueError(f"Changed v1 contract {group}.{key}. Add a new version instead.")
    if not set(map(canonical, previous["fixtures"])) <= set(map(canonical, SPEC["fixtures"])):
        raise ValueError("Missing v1 conformance case")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    verify_floor()
    ts = generate_typescript()
    targets = {
        SDK / "src/candlescope_plugin_sdk/unified/public_api.py": generate_python(),
        SDK / "typescript/public-api.mts": ts,
        ROOT / "frontend/src/features/plugins/publicProtocol.ts": ts,
        ROOT / "packages/candlescope-plugin-sdk-rust-wasm/src/public_api.rs": generate_rust(),
        HERE / "manifest.schema.json": pretty(schema()),
        HERE / "conformance.json": pretty(SPEC["fixtures"]),
        HERE / "reference.md": docs(),
    }
    stale = []
    for path, content in targets.items():
        if not path.is_file() or content != path.read_text(encoding="utf-8"):
            if args.check:
                stale.append(str(path.relative_to(ROOT)))
            else:
                path.write_text(content, encoding="utf-8", newline="\n")
    if stale:
        raise SystemExit("Stale public protocol outputs\n" + "\n".join(stale))
    print(SPEC["schema"], len(targets), "outputs", hashlib.sha256(encode(SPEC).encode()).hexdigest())


if __name__ == "__main__":
    main()
