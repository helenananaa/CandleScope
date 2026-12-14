"""Repository entry point for unified packages and platform plugin tools."""

from __future__ import annotations

import sys
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# The repository CLI is a supported source-checkout entry point. Pin its SDK
# before importing any app package so a clean child process neither requires an
# installed wheel nor accidentally imports a sibling worktree's SDK.
from plugin_sdk_isolation import pin_in_repo_plugin_sdk  # noqa: E402

pin_in_repo_plugin_sdk(BACKEND_ROOT)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["v2"]:
        # ADR-PLUGIN-001 P4: nothing builds, inspects or installs v2 packages.
        print(
            "Platform v2 packages are retired. Build an updated package with 'unified build' or 'v3 build'.",
            file=sys.stderr,
        )
        return 2
    if arguments[:1] == ["v3"]:
        from app.plugins.marketplace.github_import.cli import main as platform_v3_main

        return platform_v3_main(arguments[1:])
    if arguments[:1] == ["unified"]:
        from unified_plugin import main as unified_main

        return unified_main(arguments[1:])
    print(
        "The legacy script installer is retired. Use 'unified' with an updated package, or 'v3' for GitHub imports.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
