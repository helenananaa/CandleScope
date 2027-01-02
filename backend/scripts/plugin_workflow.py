"""Project entry points over the existing reversible lab and local market reviewer."""
from __future__ import annotations

import json
import shutil
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

from scripts.plugin_lab_scenario import LabError, digest, require, wire


def register_commands(commands):
    prepare = commands.add_parser("runtime-prepare", help="verify and copy the exact Windows x64 Node runtime offline")
    prepare.add_argument("source", type=Path, help="local node.exe")
    target = prepare.add_mutually_exclusive_group(required=True)
    target.add_argument("--user", action="store_true", help="install a managed per-user runtime")
    target.add_argument("--output", type=Path, help="new directory for desktop staging")
    prepare.add_argument("--license", type=Path, help="matching Node LICENSE required for --output")
    ref = commands.add_parser("reference", help="browse the local API, template and error catalog")
    ref.add_argument("search", nargs="?", default="")
    ref.add_argument("--output", type=Path, help="write a new self-contained HTML reference")
    for name in ("dev", "test"):
        run = commands.add_parser(name, help="watch changes" if name == "dev" else "run an offline project test")
        run.add_argument("projects", type=Path, nargs="+", metavar="PROJECT")
        run.add_argument("--scenario", type=Path, help="synthetic fixture for a single sidecar")
        run.add_argument("--commands", action="store_true", help="also run explicit command widgets in the test graph")
        run.add_argument("--report", type=Path, help="write a new offline HTML report for a single run")
        if name == "dev":
            run.add_argument("--once", action="store_true", help="run once without watching for saves")
    pub = commands.add_parser("publish", help="prepare a signed, LOCAL review directory without uploading or trusting it")
    pub.add_argument("package", type=Path)
    pub.add_argument("destination", type=Path)
    pub.add_argument("--key", type=Path, required=True, help="the same private key used for this package")
    pub.add_argument("--display-name", required=True, help="publisher name on the proposed release")
    pub.add_argument("--url", help="proposed artifact URL, defaulting to the local example origin")
    pub.add_argument("--previous", type=Path, help="require an upgrade from a previous archive by the same publisher")


def _diagnostic(exc):
    # Do not echo source fragments, credentials or file paths in lab receipts.
    from candlescope_plugin_sdk.unified.manifest import ManifestError

    if isinstance(exc, ManifestError):
        return {"hint": "Check the manifest and contribution fields with 'check --strict'."}
    cause = exc
    for _ in range(6):
        if isinstance(cause, json.JSONDecodeError):
            return {"line": cause.lineno, "column": cause.colno, "hint": "Check the JSON at this location."}
        if cause is None:
            break
        cause = cause.__cause__
    return {"hint": "Run 'doctor' and 'check --strict' for this project."}


class PreviewSession:
    """Hold one immutable recipe or set of signed archives. Use fresh workers for each graph run."""

    def __init__(self, root, sources, commands):
        self.root, self.sources, self.commands = root, sources, commands
        self.last = self.scope = None
        self.generation = 0
        self.active = ExitStack()
        self.charts = []

    def close(self):
        self.active.close()

    def stamp(self):
        from scripts.plugin_lab import source_stamp

        return tuple(source_stamp(source) for source in self.sources)

    def _capture(self, stack):
        if len(self.sources) == 1:
            from scripts.plugin_author import _candidate

            study = _candidate(self.sources[0])
            return study, ("candles", study.manifest.id), study.digest

        from app.plugins.lifecycle.local_publishers import _scope
        from scripts.plugin_lab_pair import build_graph, validate_graph

        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.root)))
        packages = build_graph(self.sources, folder)
        plan = validate_graph([p.manifest for p in packages])
        return ((folder, packages, plan), tuple(_scope(p.manifest) for p in packages),
                digest([p.content_sha256 for p in packages]))

    def _evaluate(self, data):
        if len(self.sources) == 1:
            from scripts.plugin_preview import inspect_study

            result, self.charts = inspect_study(data)
            return result

        from scripts.plugin_lab_pair import _run_worker, graph_projects

        folder, packages, plan = data
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            trial = Path(directory)
            for i in range(len(packages)):
                name = f"p{i}.cspkg"
                shutil.copyfile(folder / name, trial / name)
            return {**_run_worker(trial, packages, self.commands, graph=True),
                    "profile": "graph", "activationOrder": plan["activationOrder"], "projects": graph_projects(packages)}

    def apply(self, *, replay=False):
        start = time.monotonic()
        stage = "build"
        self.charts = []
        try:
            with ExitStack() as stack:
                if replay:
                    require(self.last is not None, "NO_PASSING_VERSION")
                    data, scope, fingerprint = self.last
                else:
                    stamp = self.stamp()
                    data, scope, fingerprint = self._capture(stack)
                    require(stamp == self.stamp(), "SOURCE_CHANGED")
                    require(self.scope is None or scope == self.scope, "REVIEW_REQUIRED")
                stage = "preview"
                result = self._evaluate(data)
                if result["status"] == "passed" and not replay:
                    require(stamp == self.stamp(), "SOURCE_CHANGED")
                    self.active.close()
                    self.active = stack.pop_all()
                    self.scope, self.last = scope, (data, scope, fingerprint)
                    self.generation += 1
        except LabError as exc:
            result = {"status": "failed", "stage": stage, "error": exc.code, **exc.details}
        except (OSError, ValueError, RuntimeError, RecursionError) as exc:
            result = {"status": "failed", "stage": stage, "error": type(exc).__name__, **_diagnostic(exc)}
        return {**result, "generation": self.generation, "replay": replay,
                "lastPassing": self.last[2] if self.last else None,
                "elapsedMs": round(1000 * (time.monotonic() - start))}


def preview(args):
    from scripts.plugin_lab import Session, _watch

    once = args.command == "test" or args.once
    sources = [p.absolute() for p in args.projects]
    require(1 <= len(sources) <= 16, "GRAPH_SIZE")
    require(not args.scenario or len(sources) == 1, "SCENARIO_REQUIRES_ONE_SIDECAR")
    require(not args.commands or len(sources) > 1, "COMMANDS_REQUIRE_GRAPH")
    if args.report:
        require(once and args.report.suffix.lower() == ".html" and not args.report.exists()
                and not any(args.report.resolve().is_relative_to(p.resolve()) for p in sources), "INVALID_REPORT")
    with tempfile.TemporaryDirectory(prefix="cs-preview-") as scratch:
        session = (Session(Path(scratch), sources[0], args.scenario.absolute()) if args.scenario
                   else PreviewSession(Path(scratch), sources, args.commands))
        try:
            if not once:
                return _watch(session)
            result = session.apply()
            if args.report:
                if "projects" in result:
                    from scripts.plugin_report import write_report
                    write_report(args.report, result)
                else:
                    from scripts.plugin_preview import write_preview
                    write_preview(args.report, result, getattr(session, "charts", []))
            print(wire(result).decode())
            return 0 if result["status"] == "passed" else 2
        except KeyboardInterrupt:
            return 130
        finally:
            session.close()


def publish(args):
    from app.plugins.lifecycle import verify_package
    from app.plugins.lifecycle.local_publishers import _scope
    from app.plugins.lifecycle.preflight import validate_data
    from app.plugins.trust import version_key
    from candlescope_plugin_sdk.unified.diagnostics import compare_manifests
    from scripts.plugin_market import run_command

    target = args.destination.absolute()
    if target.exists() or target.is_symlink():
        raise ValueError("Choose a new local review directory")
    package = verify_package(args.package)
    if not package.signer_id:
        raise ValueError("Build a signed package before publishing")
    if error := package.manifest.missing_capabilities():
        raise ValueError(error)
    details = {"localOnly": True, "submitted": False, "approved": False, "trustGranted": False,
               "proposal": "proposal.json", "archive": args.package.name,
               "permissions": sorted(package.manifest.permissions),
               "requires": dict(package.manifest.requires)}
    if args.previous:
        old = verify_package(args.previous)
        if (old.signer_id != package.signer_id or old.publisher_id != package.publisher_id
                or old.manifest.id != package.manifest.id
                or version_key(old.manifest.version) >= version_key(package.manifest.version)):
            raise ValueError("Expected a newer version of the same plugin and publisher key")
        details["upgrade"] = {**compare_manifests(old.manifest, package.manifest),
                              "previousSha256": old.sha256, "scopeChanged": _scope(old.manifest) != _scope(package.manifest)}
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".cs-review-") as folder:
        stage = Path(folder) / "review"
        stage.mkdir(mode=0o700)
        archive = stage / args.package.name
        shutil.copyfile(args.package, archive)
        if verify_package(archive).sha256 != package.sha256:
            raise ValueError("Package changed during review")
        validate_data(archive, package)
        proposed = run_command(SimpleNamespace(
            command="market-release", package=archive, key=args.key, display_name=args.display_name,
            url=args.url or "https://plugins.example.test/packages/" + archive.name, output=stage / "proposal.json",
        ))
        if proposed["packageSha256"] != package.sha256:
            raise ValueError("Proposal does not bind this package")
        details.update(proposed)
        (stage / "review.json").write_text(json.dumps(details, indent=2, ensure_ascii=False) + "\n",
                                           encoding="utf8", newline="\n")
        if target.exists() or target.is_symlink():
            raise ValueError("Review destination is occupied")
        stage.rename(target)
    return details
