# Trusted extensions

CandleScope requires both Ed25519 and ML-DSA-65 signatures from a publisher authorized for the plugin ID and trust level. See the [signing and migration guide](plugin-signing_zh.md). Install packages from the desktop plugin center and approve the exact archive digest and trust setting. The Trusted extensions panel selects a theme and workspace layout from the enabled packages.

Two examples are available in [examples/unified-plugins](../examples/unified-plugins/). Build unsigned inspection candidates from the repository root. Add the publisher’s signing key and publisher ID with `--key` and `--publisher` before distribution.

```sh
python backend/scripts/unified_plugin.py build examples/unified-plugins/paper /tmp/paper.cspkg
python backend/scripts/unified_plugin.py build examples/unified-plugins/terminal /tmp/terminal.cspkg
```

Paper provides a theme through a restricted `data` entry. Terminal uses full trust for its workspace layout and its frontend, backend and desktop entries. Full-trust code has the host process's access. The review shows the exact trust level and available entry points.

## Appearance data

A `data` entry with ID `theme` references a JSON object of schema `candlescope.theme/1`. It declares a `base` of `dark` or `light` and a bounded map of supported color, size and typography tokens. The application validates the values before approving the archive.

A `data` entry with ID `layout` references a JSON object of schema `candlescope.layout/1`. It declares the `page` and `workspace` slot order, with each host slot present exactly once. The package requires full trust. Selection is shared by windows and persists across app restarts. Disabling or uninstalling the provider clears the selection.

## Updating a previous installation

Original `.csext` archives and `trusted-extensions-v1/state.json` remain in the profile. The Trusted extensions panel lists those records for review.

- For an appearance package, install the publisher’s dual-signed release, approve it, then select its theme or layout. The legacy conversion endpoint is retired.
- For a package containing code, install its updated unified release. Authors should declare each execution entry and every startup factory it replaces. Use `ctx.track` to release owned resources. Current hooks and context contracts are described in the [unified host guide](../backend/app/plugins/lifecycle/README_zh.md).

For recovery, launch the desktop app with `--extensions-safe-mode` or use `--disable-unified-plugin=<package-id>` to persistently disable a specific package and its dependents. Start normally to apply the remaining selections.
