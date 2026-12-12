# Indicator runtime routing

`indicator-runtime-routes.json` maps script language IDs to the runtime that executes them. The built-in routes are:

```json
{"schemaVersion":1,"routes":[
  {"language":"pine","mode":"sidecar","runtimeId":"candlescope.pine-compat"},
  {"language":"python","mode":"sidecar","runtimeId":"candlescope.python-indicator"}]}
```

The route file lives in the profile's `plugins/` folder: `$CANDLE_DATA_DIR/plugins` (the desktop app sets it), else `%LOCALAPPDATA%/CandleScope/plugins` on Windows or `$XDG_DATA_HOME/candlescope/plugins` (otherwise `~/.local/share/candlescope/plugins`). Override it with `CANDLESCOPE_INDICATOR_RUNTIME_ROUTES`. With neither, the desktop build's packaged routes (`CANDLESCOPE_BUNDLED_INDICATOR_RUNTIME_ROUTES`) apply, and then the built-in ones. Routes are read at startup, not hot-reloaded. A missing override file or an invalid file does not stop the app: `/health` reports `plugin_plane.reasonCode` `INDICATOR_RUNTIME_ROUTES_INVALID` and the built-in routes are used.

Every route uses `"mode": "sidecar"` and names its `runtimeId`. The `legacy` and `shadow` modes belonged to the deleted in-process script runtime. A file that still uses them is refused when it loads: `/health` reports `INDICATOR_RUNTIME_ROUTES_RETIRED_MODE`, says which file it was (the profile's, the override's or the packaged one) and the built-in routes are used. CandleScope never rewrites the file. Give each of those routes `"mode": "sidecar"` and a `runtimeId` (`candlescope.pine-compat` for `pine`, `candlescope.python-indicator` for `python`). Otherwise delete the profile's file, or remove `CANDLESCOPE_INDICATOR_RUNTIME_ROUTES` from the environment and from `.env` if it selected the file; a packaged file needs a reinstall. A file that also routes Pyne is refused as invalid for Pyne first: remove that route; saved scripts are not changed.

New hosted scripts default to Pine. A routed runtime must declare the language, `batch-execution/1` and `render.line-series/1`; otherwise its language is reported unavailable. Runtime failures after startup return an unavailable error rather than silently changing the executor.

`GET /api/v1/indicators/runtimes` exposes validated routes and public SDK descriptors, including optional `meta.ui.languages.<language-id>.monacoLanguage` and `starterSource` hints. These are data only; plugins cannot inject editor code. The catalog excludes launch commands, paths, PIDs, and stderr.

HTTP compute, range, range/batch, and WebSocket script subscriptions share `IndicatorRuntimeService`. CandleScope owns the market context, bars, result serialization, cache identity, and subscription lifecycle. Cache identity includes language as well as source. Built-in indicators continue to use the local indicator engine.

Pyne has been removed. Its scripts, route entries, strategy providers and security endpoint are unsupported; source code is never translated into Pine. Remove retired entries from explicitly configured route files. Historical evidence under `docs/evidence` records earlier releases, not current capabilities.

Shared transport budgets use `SCRIPT_MAX_BARS`, `SCRIPT_TICK_RECOMPUTE_MAX_BARS` and `SCRIPT_HTTP_THREAD_*`. Plugin-specific execution policy belongs to each runtime.

Only the first-party unified runtimes, `candlescope.pine-compat` and `candlescope.python-indicator`, execute routed scripts. A route to any other runtime is reported unavailable in `/health`, `/api/v1/indicators/runtimes` and `/api/v1/indicators/diagnostics`. Setting `CANDLESCOPE_PLUGIN_HOST_ENABLED=0` disables the script sidecars; routed languages are then unavailable.

## Pine live chart rollout

`CANDLESCOPE_PINE_CHART_TRANSPORT=calculation` is the default. It selects the
chart-owned Pine calculation with capability-checked incremental updates.
`CANDLESCOPE_PINE_CHART_TRANSPORT=snapshot` explicitly selects the compatible
Pine sidecar chart path. The host may still negotiate supported IPC patches in
snapshot mode. HTTP batch history, non-Pine scripts and builtin indicators keep
their existing routes.

Quit the entire desktop app before changing this variable, then launch the same
app with the selected startup environment. The desktop host passes one value to
both the backend and the renderer. For a separately hosted web client, build
with the matching `VITE_PINE_CHART_TRANSPORT` value and set the backend startup
environment independently. Check `pine_chart_transport` in `/health`. Invalid
values fail startup. The current client marks snapshot subscriptions explicitly;
a transport mismatch is reported as `INDICATOR_PINE_CHART_TRANSPORT_MISMATCH`.
Old unmarked WebSocket clients keep their compatibility contract.

A full restart ends the old chart-owned calculation. The saved script, its
parameters and underlying data remain in the profile. The selected path rebuilds
from its supported canonical history. An in-flight calculation reference and
unconfirmed intrabar observations do not carry across a transport change.
