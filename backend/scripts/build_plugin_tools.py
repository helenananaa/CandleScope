"""Build private preview wheels from the checked-out public contracts and host.

The CLI invokes its matching host in an isolated interpreter. It never places
CandleScope's internal app or scripts packages on an author's import path.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import subprocess
import tomllib
import zipfile
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SDK = ROOT / "packages/candlescope-plugin-sdk"
VERSION = "0.2.1+extensions.1064"
PREFIX = "candlescope_plugin_tools"
SCRIPTS = ("plugin_workflow", "plugin_preview", "plugin_reference", "unified_plugin", "plugin_sdk_isolation", "plugin_author", "plugin_signing", "plugin_market",
           "plugin_market_site", "plugin_lab", "plugin_lab_worker", "plugin_lab_pair", "plugin_lab_scenario", "plugin_report")
HOST = ("plugins", "numeric", "data_sources", "data_engine", "exchanges", "host_credentials", "core")
DEPS = ("cryptography==51.0.1", "aiohttp>=3.13.3,<4", "orjson>=3.11,<4", "python-socks>=2.8,<3",
        "websockets>=15.0.1", "python-dotenv>=1.2,<2")
ENTRY = """import os
from pathlib import Path
import subprocess
import sys


def main():
    root = Path(__file__).resolve().parent
    entry = root / "host" / "backend" / "scripts" / "unified_plugin.py"
    bootstrap = ("import runpy,sys; from pathlib import Path; sys.argv=sys.argv[1:]; "
                 "sys.path.insert(0,str(Path(sys.argv[0]).parent)); runpy.run_path(sys.argv[0],run_name='__main__')")
    return subprocess.call([sys.executable, "-I", "-B", "-X", "utf8", "-c", bootstrap,
                            str(entry), *sys.argv[1:]], env=dict(os.environ, PYTHON_DOTENV_DISABLED="1"))


if __name__ == "__main__":
    raise SystemExit(main())
"""


@cache
def tracked():
    listing = subprocess.check_output(["git", "-C", str(ROOT), "ls-files", "-z"])
    return frozenset(p.decode("utf-8") for p in listing.split(b"\0") if p)


def read(path):
    if path.relative_to(ROOT).as_posix() not in tracked():
        raise ValueError("Untracked input in author distribution")
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(ROOT):
        raise ValueError("invalid author tool input")
    return path.read_bytes().replace(b"\r\n", b"\n")


def sources(root, extensions=(".py",)):
    for name in sorted(tracked()):
        path = ROOT / name
        if not path.is_relative_to(root) or path.suffix not in extensions:
            continue
        omitted = {"ccxt_ext", "twelvedata", "alpaca", "github_import", "__pycache__"}
        if not omitted.intersection(path.relative_to(root).parts):
            yield path


def sdk_files():
    root = SDK / "src"
    return {p.relative_to(root).as_posix(): read(p) for p in sources(root / "candlescope_plugin_sdk", (".py", ".json"))}


def host_files():
    from plugin_sdk_isolation import pin_in_repo_plugin_sdk
    pin_in_repo_plugin_sdk(ROOT / "backend")
    from scripts.plugin_author import TEMPLATES

    paths = [ROOT / "backend/scripts" / (name + ".py") for name in SCRIPTS]
    app = ROOT / "backend/app"
    paths += [app / p for p in ("__init__.py", "python_runtime.py", "official-plugin-trust.json")]
    paths += [app / "backtest/__init__.py"]
    paths += [app / "backtest/strategy" / (name + ".py") for name in (
        "__init__", "host_adapter", "protocol", "python_scale", "qualified_json", "serial_worker",
    )]
    for directory in HOST:
        paths.extend(sources(app / directory))
    for name, entries in TEMPLATES.items():
        directory = ROOT / "examples/unified-plugins" / name.removesuffix("-ts")
        paths.extend(directory / v for v in ("manifest.json", *entries))
    paths.extend(sources(SDK / "typescript", (".mts", ".ts", ".js")))
    paths.extend(sources(ROOT / "packages/plugin-protocol", (".json", ".md")))
    paths.extend(sources(SDK / "docs", (".md",)))
    paths.extend(sources(ROOT / "examples/plugin-lab", (".json",)))
    return {PREFIX + "/host/" + p.relative_to(ROOT).as_posix(): read(p) for p in paths}


def wheel(output, name, files, deps=(), entry=None):
    dist = name + "-" + VERSION
    info = dist + ".dist-info/"
    files[info + "METADATA"] = (
        "Metadata-Version: 2.1\nName: " + name.replace("_", "-") + "\nVersion: " + VERSION
        + "\nRequires-Python: >=3.11\nLicense: GPL-3.0-only\n"
        + "".join("Requires-Dist: " + dep + "\n" for dep in deps) + "\n"
    ).encode()
    files[info + "WHEEL"] = b"Wheel-Version: 1.0\nGenerator: candlescope\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[info + "LICENSE"] = read(ROOT / "LICENSE")
    if entry:
        files[info + "entry_points.txt"] = ("[console_scripts]\n" + entry + "\n").encode()
    record = io.StringIO(newline="")
    writer = csv.writer(record)
    for key, data in sorted(files.items()):
        checksum = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        writer.writerow((key, "sha256=" + checksum, len(data)))
    writer.writerow((info + "RECORD", "", ""))
    files[info + "RECORD"] = record.getvalue().encode()
    target = output / (dist + "-py3-none-any.whl")
    with zipfile.ZipFile(target, "x") as archive:
        for key, data in sorted(files.items()):
            meta = zipfile.ZipInfo(key)
            meta.create_system = 3
            meta.external_attr = 0o100644 << 16
            archive.writestr(meta, data, compress_type=zipfile.ZIP_DEFLATED)
    return {"file": target.name, "size": target.stat().st_size,
            "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}


def build(output):
    output.mkdir(exist_ok=False, parents=True)
    project = tomllib.loads(read(SDK / "pyproject.toml").decode())["project"]
    if VERSION.partition("+")[0] != project["version"]:
        raise ValueError("Update the author tools version to match the SDK")
    scripts = "\n".join(f"{name} = {target}" for name, target in project["scripts"].items())
    sdk = sdk_files()
    key = "candlescope_plugin_sdk/__init__.py"
    original = f'__version__ = "{project["version"]}"'.encode()
    if sdk[key].count(original) != 1:
        raise ValueError("Unexpected SDK module version")
    sdk[key] = sdk[key].replace(original, f'__version__ = "{VERSION}"'.encode())
    tools = host_files()
    tools.update({PREFIX + "/host/packages/candlescope-plugin-sdk/src/" + k: v for k, v in sdk.items()})
    tools[PREFIX + "/__init__.py"] = ENTRY.encode()
    return [wheel(output, "candlescope_plugin_sdk", sdk, entry=scripts),
            wheel(output, PREFIX, tools, DEPS, "candlescope-plugin = candlescope_plugin_tools:main")]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    print(json.dumps(build(parser.parse_args().output), indent=2))
