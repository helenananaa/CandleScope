"""Build and inspect plugin packages. Only the explicit lab command runs restricted examples."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from plugin_sdk_isolation import SDK_SOURCE, pin_in_repo_plugin_sdk

pin_in_repo_plugin_sdk(Path(__file__).resolve().parents[1])

from app.plugins.lifecycle import (
    LifecycleError,
    PackageStore,
    build_package,
    verify_package,
)
from app.plugins.lifecycle import grants
from app.plugins.trust import PluginTrust
from scripts import plugin_author, plugin_market, plugin_signing, plugin_workflow
from app.plugins.marketplace.errors import MarketplaceError
from app.plugins.lifecycle.store import ACTIVATED_API_VERSIONS
from app.plugins.security.errors import PlatformSecurityError
from candlescope_plugin_sdk.platform_v2 import PlatformContractError
from candlescope_plugin_sdk.unified import Manifest, PlanError


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="candlescope-plugin", description=__doc__)
    parser.add_argument(
        "--trust-policy",
        type=Path,
        help="explicit host policy for this isolated CLI invocation",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    plugin_signing.register_commands(commands)
    plugin_author.register_commands(commands)
    plugin_market.register_commands(commands)
    plugin_workflow.register_commands(commands)
    graph = commands.add_parser("lab-graph", help="rehearse a complete restricted service graph offline")
    graph.add_argument("projects", type=Path, nargs="+")
    graph.add_argument("--commands", action="store_true", help="also exercise test command widgets")
    graph.add_argument("--report", type=Path, help="write a new offline HTML report without response payloads")
    pair = commands.add_parser("lab-pair", help="exercise restricted paired projects offline")
    pair.add_argument("provider", type=Path)
    pair.add_argument("consumer", type=Path)
    pair.add_argument("--upgrade-to", type=Path, help="also exercise a newer compatible provider and reapproval")
    pair.add_argument("--commands", action="store_true", help="also invoke explicit test command widgets")
    lab = commands.add_parser("lab", help="exercise a restricted author project against offline fixtures")
    lab.add_argument("source", type=Path)
    lab.add_argument("--scenario", type=Path, required=True)
    lab.add_argument("--watch", action="store_true", help="retest saves, r to replay last pass, q to stop")
    verify = commands.add_parser(
        "verify",
        help="require a trusted offline package, never accept development mode",
    )
    verify.add_argument("package", type=Path)
    build = commands.add_parser("build")
    build.add_argument("source", type=Path)
    build.add_argument("output", type=Path)
    build.add_argument("--key", type=Path)
    build.add_argument("--publisher")
    build.add_argument(
        "--include-python-sdk", action="store_true",
        help="bundle the in-repository Python SDK beside the sidecar, without modifying its source tree",
    )
    inspect = commands.add_parser("inspect")
    inspect.add_argument("package", type=Path)
    for name in ("stage", "review", "list", "activate", "disable", "uninstall"):
        command = commands.add_parser(name)
        command.add_argument("--root", type=Path, required=True)
        if name == "stage":
            command.add_argument("package", type=Path)
        elif name in {"review", "activate"}:
            command.add_argument("digest")
        elif name in {"disable", "uninstall"}:
            command.add_argument("plugin_id")
        if name in {"activate", "disable", "uninstall"}:
            command.add_argument("--expected-revision", type=int, required=True)
        if name == "activate":
            command.add_argument(
                "--approve",
                required=True,
                help="reviewed trust:sha256:<digest>; not an authentication token",
            )
    args = parser.parse_args(argv)
    try:
        if args.command == "lab-graph":
            from scripts.plugin_lab_pair import run_graph
            return run_graph(args.projects, commands=args.commands, report=args.report)
        if args.command == "lab-pair":
            from scripts.plugin_lab_pair import run_pair
            return run_pair(args.provider, args.consumer, commands=args.commands, upgrade_to=args.upgrade_to)
        if args.command == "lab":
            from scripts.plugin_lab import run
            return run(args.source, args.scenario, watch=args.watch)
        if args.command in ("dev", "test"):
            return plugin_workflow.preview(args)
        if args.command == "reference":
            from scripts.plugin_reference import reference
            result = reference(args.search, args.output)
        elif args.command == "runtime-prepare":
            from app.plugins.lifecycle.node_preparation import prepare
            result = prepare(args.source, output=args.output, license_file=args.license)
        elif args.command == "publish":
            result = plugin_workflow.publish(args)
        elif args.command in plugin_author.COMMANDS:
            result = plugin_author.run_command(args)
        elif args.command in plugin_market.COMMANDS:
            result = plugin_market.run_command(args)
        elif args.command in {
            "keygen",
            "sign",
            "sign-statement",
            "verify-statement",
            "policy",
        }:
            result = plugin_signing.run_command(args)
        elif args.command == "build":
            if bool(args.key) != bool(args.publisher):
                raise ValueError("--key and --publisher must be supplied together")
            if args.key and args.key.resolve().is_relative_to(args.source.resolve()):
                raise ValueError("Keep the signing key outside the package source directory")
            signer = (
                plugin_signing.read_key(args.key).bundle_signer(args.publisher)
                if args.key
                else None
            )
            result = build_package(
                args.source, args.output, signer=signer,
                python_sdk=SDK_SOURCE / "candlescope_plugin_sdk" if args.include_python_sdk else None,
            ).review()
        elif args.command == "verify":
            package = verify_package(args.package)
            PluginTrust.load(args.trust_policy).admit(package)
            result = {**package.review(), "publisherVerified": True}
        elif args.command == "inspect":
            package = verify_package(args.package)
            capabilities = grants.review(package.manifest)
            result = {
                **package.review(),
                **({"capabilities": capabilities} if capabilities is not None else {}),
            }
        else:
            store = PackageStore(args.root, trust=PluginTrust.load(args.trust_policy))
            if args.command == "stage":
                # A package this build cannot activate is not kept: no record
                # could free its space. inspect reviews it without a store.
                package = store.stage(args.package)
                if package.manifest.host_api_version not in ACTIVATED_API_VERSIONS:
                    raise LifecycleError(
                        f"this version cannot run hostApiVersion "
                        f"{package.manifest.host_api_version} plugin packages yet; "
                        "inspect reviews it without staging"
                    )
                result = store.review_package(package)
            elif args.command == "review":
                result = store.review(args.digest)
            elif args.command == "list":
                result = store.snapshot()
            elif args.command == "activate":
                manifest = Manifest.from_wire(store.review(args.digest)["manifest"])
                if manifest.host_api_version >= 2:
                    # Only the app checks a version 2 package (its capabilities,
                    # and its providers against the ones it runs) before it
                    # commits; a CLI commit could replace a working version
                    # with one the app refuses to run.
                    raise LifecycleError(
                        "hostApiVersion 2 packages are activated from the app"
                    )
                result = store.activate(
                    args.digest,
                    expected_revision=args.expected_revision,
                    acknowledgement=args.approve,
                )
            else:
                result = getattr(store, args.command)(
                    args.plugin_id, expected_revision=args.expected_revision
                )
    except (
        OSError,
        ValueError,
        MarketplaceError,
        PlanError,
        PlatformContractError,
        PlatformSecurityError,
    ) as exc:
        print(
            json.dumps({"status": "rejected", "error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(
            {"status": "incompatible" if args.command in ("check", "doctor") and not result["compatible"] else "ok",
             "executorsAttached": False, "result": result},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 2 if (args.command == "doctor" or (args.command == "check" and args.strict)) and not result["compatible"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
