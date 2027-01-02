"""One-shot or save-triggered offline checks for independent plugin projects."""
from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.local_publishers import _scope
from app.plugins.lifecycle.paths import is_link
from scripts.plugin_lab_scenario import LabError, digest, require, scenario, wire
from scripts.plugin_signing import SigningKey

WORKER = Path(__file__).with_name("plugin_lab_worker.py").resolve()
SDK = WORKER.parents[2] / "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk"


def validate_candidate(manifest):
    require(manifest.trust == "restricted" and manifest.host_api_version == 2
            and not manifest.commands and not manifest.dependencies
            and manifest.id != "candlescope" and not manifest.id.startswith("candlescope.")
            and all(entry.kind == "data" or (
                entry.kind == "sidecar" and entry.runtime in ("python-module", "node-module")
            ) for entry in manifest.entries)
            and any(e.kind == "sidecar" for e in manifest.entries)
            and bool(manifest.contributions)
            and all(c.kind in {"indicator/1", "series-provider/1", "market-data-provider/2", "symbol-provider/2",
                               "scanner/1", "panel/1", "menu-item/1"} for c in manifest.contributions)
            and set(manifest.permissions) <= {"indicator.input/1", "network.connect/1", "network.wss/1", "secrets.use/1"},
            "UNSUPPORTED_LAB_PROFILE")
    return _scope(manifest)


def source_stamp(source, fixture=None):
    require(source.is_dir() and not is_link(source), "INVALID_PROJECT")
    if fixture is not None:
        require(fixture.is_file() and not is_link(fixture)
                and not fixture.resolve().is_relative_to(source.resolve()), "INVALID_PROJECT")
    data = hashlib.sha256()
    remaining = 16 * 1024 * 1024
    for i, path in enumerate(([fixture] if fixture else []) + _bounded_paths(source)):
        require(not is_link(path) and (path.is_file() or path.is_dir()), "INVALID_PROJECT")
        if path.is_dir():
            continue
        remaining -= path.stat().st_size
        require(remaining >= 0, "PROJECT_TOO_LARGE")
        data.update(wire([i, path.name if fixture is not None and not i else path.relative_to(source).as_posix()]))
        with path.open("rb") as handle:
            data.update(hashlib.file_digest(handle, "sha256").digest())
    return data.hexdigest()


def _bounded_paths(source):
    paths = []
    for path in source.rglob("*"):
        require(not is_link(path), "INVALID_PROJECT")
        paths.append(path)
        require(len(paths) <= 1024, "PROJECT_TOO_LARGE")
    return sorted(paths)


def _environment(root):
    # No production profile, Python paths, proxy variables, cloud credentials,
    # plugin development override, system vault or environment API keys.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS", "SYSTEMDRIVE", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "CANDLESCOPE_PLUGIN_NODE_EXECUTABLE",
    }}
    # Workers get fresh profile directories, but they must verify the very
    # same host-selected binary as doctor, even for a managed installation.
    from app.plugins.lifecycle.restricted_node import NODE_ENV, resolve_host
    source, executable = resolve_host()
    if source in ("managed", "bundled"):
        env[NODE_ENV] = str(executable or "")
    env["PYTHON_DOTENV_DISABLED"] = "1"
    for name in ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                 "DATA_DIR", "CANDLE_DATA_DIR", "CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT", "CANDLESCOPE_DESKTOP_USER_DATA"):
        child = root / ("tmp" if name in ("TEMP", "TMP", "TMPDIR") else name.lower())
        child.mkdir(mode=0o700, exist_ok=True)
        env[name] = str(child)
    return env


def trial(path, expected, doc):
    with tempfile.TemporaryDirectory(prefix="trial-", dir=path.parent) as folder:
        root = Path(folder)
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", str(WORKER), str(path), expected],
                env=_environment(root), cwd=root, input=wire(doc), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=240, check=False, shell=False,
            )
        except subprocess.TimeoutExpired:
            raise LabError("WORKER_TIMEOUT") from None
        require(not result.returncode and 0 < len(result.stdout) <= 1024 * 1024, "WORKER_FAILED")
        return json.loads(result.stdout.splitlines()[-1])


class Session:
    """Retain the signed bytes with their inputs. No live host is reused across saves."""

    def __init__(self, root, source, fixture, *, execute=trial):
        self.root, self.source, self.fixture = root, source, fixture
        self.last = self.scope = None
        self.execute = execute
        self.key = SigningKey.generate()
        self.generation = 0
        self._active = ExitStack()

    def stamp(self):
        return source_stamp(self.source, self.fixture)

    def close(self):
        self._active.close()

    def apply(self, *, replay=False):
        start = time.monotonic()
        stage = "scenario"
        details = {}
        try:
            with ExitStack() as candidate:
                if replay:
                    require(self.last is not None, "NO_PASSING_VERSION")
                    path, artifact, doc, scope = self.last
                else:
                    stamp = source_stamp(self.source, self.fixture)
                    with self.fixture.open("rb") as handle:
                        doc = scenario(handle.read(512 * 1024 + 1))
                    stage = "build"
                    directory = candidate.enter_context(tempfile.TemporaryDirectory(prefix="build-", dir=self.root))
                    path = Path(directory) / "plugin.cspkg"
                    from candlescope_plugin_sdk.unified import Manifest
                    with (self.source / "manifest.json").open("rb") as handle:
                        declaration = Manifest.from_json(handle.read(256 * 1024 + 1))
                    validate_candidate(declaration)
                    include = any(e.runtime == "python-module" for e in declaration.entries)
                    artifact = build_package(self.source, path, signer=self.key.bundle_signer("lab.author"),
                                             python_sdk=SDK if include else None)
                    scope = validate_candidate(artifact.manifest)
                    require(source_stamp(self.source, self.fixture) == stamp, "SOURCE_CHANGED")
                stage = "review"
                details = {"content": artifact.content_sha256, "scenario": digest(doc),
                           "scope": scope, "permissions": sorted(artifact.manifest.permissions)}
                require(self.scope is None or self.scope == scope, "REVIEW_REQUIRED")
                stage = "worker"
                result = self.execute(path, artifact.sha256, doc)
                if result.get("status") == "passed" and not replay:
                    require(source_stamp(self.source, self.fixture) == stamp, "SOURCE_CHANGED")
                    self._active.close()
                    self._active = candidate.pop_all()
                    self.scope = scope
                    self.last = path, artifact, doc, scope
                    self.generation += 1
        except LabError as exc:
            result = {"status": "failed", "error": exc.code, "stage": stage, **exc.details}
        except (ValueError, OSError, RuntimeError, RecursionError) as exc:
            result = {"status": "failed", "stage": stage, "error": type(exc).__name__}
        return {**details, **result, "generation": self.generation, "replay": replay,
                "lastPassing": self.last[1].content_sha256 if self.last else None,
                "elapsedMs": round((time.monotonic() - start) * 1000, 1)}


def _watch(session):
    commands = queue.Queue(maxsize=16)

    def reader():
        for line in sys.stdin:
            if line.strip() in ("r", "q"):
                commands.put(line.strip())
                if line.strip() == "q":
                    return

    threading.Thread(target=reader, daemon=True).start()
    previous = waiting = None
    while True:
        try:
            command = commands.get(timeout=0.2)
            if command == "q":
                return 0 if session.last else 2
            print(wire(session.apply(replay=True)).decode(), flush=True)
        except queue.Empty:
            pass
        try:
            stamp = session.stamp()
        except (OSError, LabError):
            stamp = "invalid"
        if stamp == previous:
            waiting = None
        elif stamp != waiting:
            waiting = stamp
        else:
            result = session.apply()
            print(wire(result).decode(), flush=True)
            previous, waiting = stamp, None


def run(source, fixture, *, watch=False):
    with tempfile.TemporaryDirectory(prefix="cs-lab-") as root:
        session = Session(Path(root), source.absolute(), fixture.absolute())
        try:
            if watch:
                return _watch(session)
            result = session.apply()
            print(wire(result).decode(), flush=True)
            return 0 if result["status"] == "passed" else 2
        except KeyboardInterrupt:
            return 130
        finally:
            session.close()
