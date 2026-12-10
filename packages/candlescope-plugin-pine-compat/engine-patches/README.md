# Renko event-series candidate

## Current combined Host source

`host-contracts-v7.patch` is the current patch. It is v6 without the
`host-bar-boundaries/1` hunks: `BAR_BOUNDARY_SCHEMA`, `request_bars["$boundaries"]`
parsing, the boundary id and windows on `RequestTimeframe` (and its equality),
`RequestEnvironment::bind_timeframe`, the `E_BAR_BOUNDARIES_*` paths in
`time`/`time_close`/`timeframe.change`, and `python/tests/test_host_bar_boundaries.py`.
Every other v6 hunk is unchanged. It applies to the same commit and keeps the
`0.3.3+cs.1` label; runtime identities bind the installed code digests.

Frozen candle windows now reach the runtime as upstream host bar calendars
(`request_bars["$barCalendars"]`, schema 1, in the engine since 0.3.3). The
adapter's `bar_grids.py` turns the wire's `bar_boundaries` windows into one
`Etc/UTC` calendar per symbol, each window labelled with the UTC date of its
open, so only bar boundaries change (`syminfo.timezone`, calendar components,
`time_tradingday` and implicit VWAP anchors keep their continuous-UTC values).
A registered symbol has no continuous-UTC fallback: the host supplies windows
for every frozen series of that symbol, and the indicator bridge gives a grid
chart's other same-symbol requested timeframes the windows of their previous
nominal closes. An explicit `barCalendars` Host input keeps the symbols it
names. The adapter declares `bar_calendars: host-bar-calendars/1` in place of
`bar_boundaries: host-bar-boundaries/1`.
`packages/candlescope-plugin-pine-compat/tests/test_bar_calendar_grids.py`
carries the former boundary scenarios; upstream pins the same grids in
`python/tests/test_bar_calendar_grids.py` (pine-compat-runtime PR #32).

`host-contracts-v6.patch` is v5 plus
`HistoricalSession.extend(bars, execution_times=None)` for Pine FOLLOW
(ADR-BACKTEST-015 O1, B-157a). A session advanced to its horizon accepts bars
that follow its last bar, and executing them gives the same result as one
dataset of every bar. The exceptions are scripts that read the horizon on
earlier bars (`barstate.islast`, `last_bar_index`) and scripts whose first
window depends on the dataset length (`calc_bars_count`); hosts keep full
rebuilds for those. `python/tests/test_historical_extension.py` pins this.
v6 applies to the same commit and keeps the `0.3.3+cs.1` label, as v3–v5 did;
runtime identities bind the installed code digests.

`host-contracts-v2.patch` applies to Core 0.3.3 commit
`c0ecc3bde5eece9c4f2a63c6785aec9c5e571acc` and versions the downstream wheel
as `0.3.3+cs.1`. It preserves the upstream Renko event rows, metadata, calendar,
currency and incremental Host contracts while adding the frozen boundary
contract from the published 0.3.2+cs.1 runtime. The patch digest and source
archive are pinned in `frontend/scripts/desktop-plugin-sources.json`.

The bridge source is 0.4.0 with SDK 0.2.1. Published bridge 0.3.3 assets and
release locks remain immutable; source bundles are separately marked
`desktop-source-build-unpublished`. `scripts/qualify_host_contracts.py` qualifies
the combined source runtime. Historical candidate records follow below.

## Host completion candidate

`renko-event-rows-v2.patch` applies to runtime commit
`232b93dd109108d227a522ef3f3bcb32ed31a002`. Its SHA-256 is
`6998f47e967a3841f80f264d2cc9dfb78aea1cbe7f90899116510415e5c5f83e`.
The resulting source is commit `199aca438a150a436d6724ceee0afd4595a76b92`.
The parser moved into `request_input.rs`; the existing upper-bound alignment
already selects the final confirmed row in a same-time cohort. The patch keeps
Renko-only nondecreasing timestamps, rejects descending event rows and regular
duplicate timestamps, and maps a known empty Renko context to `na`.

The separate `release/release-lock.host-completion-candidate.windows-x86_64.json`
pins the actual Windows wheels, source base, patch and installed native digest.
It is an unpublished local candidate; it retains version 0.3.2 and must not be
substituted for the published upstream 0.3.2 release. Its managed bundle install,
full Host regression and desktop acceptance must be qualified separately.
Legacy Renko controls alone do not qualify every combination of duplicate event
timestamps, streaming request deltas and dynamically discovered request windows.

## Published 0.3.2 source candidate
The published bridge 0.3.3 recipe used `host-contracts-v1.patch`, which combines
the two historical candidates below and versions the downstream engine as
`0.3.2+cs.1`. The originals remain as historical evidence. The combined patch
applies directly to `28ecae3c645e9269e2099d27cc9abbb1f52ee9ea`, without applying
either original first. Its exact digest is in `frontend/scripts/desktop-plugin-sources.json`.
Native release qualification is run by `scripts/qualify_host_contracts.py`.

`renko-event-rows-v1.patch` applies to the official Pine runtime source at
`28ecae3c645e9269e2099d27cc9abbb1f52ee9ea` (v0.3.2). It preserves every
confirmed brick in a timestamp cohort, uses list order for synthetic history,
and aligns the last confirmed brick to its source market bar. Standard request
streams still reject duplicate times. The host remains responsible for causal
construction, frozen market data and real-price execution.

Build against the pinned source, using the target Python interpreter:

```sh
git checkout 28ecae3c645e9269e2099d27cc9abbb1f52ee9ea
git apply /absolute/path/to/renko-event-rows-v1.patch
uv run --no-project --with maturin maturin build --release --interpreter /absolute/path/to/python --out /absolute/path/to/wheels
```

Run `python/tests/test_renko_event_requests.py` against the produced wheel, then
the CandleScope adapter's `tests/test_event_strategy.py`. Those tests require
the `renko-event-rows/1` engine constant; upstream wheels skip the candidate-only
tests instead of claiming support.

The local candidate retains the upstream package version but has a different
wheel digest. Use a separate lock with `releaseStatus` set to
`local-remediation-candidate-unpublished`, the exact generated wheel SHA-256,
the source commit and patch SHA-256. (This candidate was built with
`scripts/build_bundle.py`, a schema-1 builder retired by ADR-PLUGIN-001.)
Do not substitute its digest into the official published release locks or
claim that this candidate is the upstream release. Preserve the official
bundle for rollback. Publishing a separately versioned engine/plugin release
and platform qualification remain release work.

The strategy adapter supports `ticker.renko(..., "Traditional", size)` and
`ticker.renko(..., "ATR", length)` with close-source confirmation. ATR uses a
causal Wilder series and never recomputes old bricks from future volatility.
This differs intentionally from a display-only chart that fixes its brick
height from the currently loaded window. No claim of tick/wick Renko or exact
TradingView construction is made. Requested markets/timeframes must be the
primary frozen market context or another explicitly frozen context.

# Host candle boundary candidate (issue 117)

`host-bar-boundaries-v1.patch` applies independently to the same official
v0.3.2 source commit `28ecae3c645e9269e2099d27cc9abbb1f52ee9ea`.
It adds `BAR_BOUNDARY_SCHEMA = "host-bar-boundaries/1"` and a reserved
`request_bars["$boundaries"]` dictionary keyed by `SYMBOL:TIMEFRAME`. Each
entry contains a stable `id` and ordered nonoverlapping `[open_ms,end_ms]`
windows. The core remains host-neutral; CandleScope freezes its versioned
rules outside the engine. No host timezone, network or database is consulted.

Actual closes, aliases (`D`/`1D`), `time`/`time_close` offsets,
`timeframe.change`, security alignment and native sessions consume these
windows. Missing windows, malformed ranges and unsupported custom sessions
fail explicitly. The host supplies requested contexts and future/past windows;
the engine does not synthesize another timezone schedule from a nominal label.

In a separate checkout of the pinned source:

```sh
git apply /absolute/path/to/host-bar-boundaries-v1.patch
cargo test -p pine-runtime --lib
uv run --no-project --with maturin maturin build --release --interpreter /absolute/path/to/python --out /absolute/path/to/wheels
# Install the produced wheel into an isolated environment with pytest.
python -m pytest python/tests/test_host_bar_boundaries.py python/tests/test_realtime_session.py
```

In CandleScope, install its current SDK and Pine bridge into that isolated
environment, then run with the normal backend test interpreter:

```sh
NATIVE_CALENDAR_TEST=1 NATIVE_TEST_PYTHON=/absolute/path/to/candidate/python PYTHONPATH=backend python -m pytest backend/tests/test_native_calendar_basis.py
```

This is an **unpublished local candidate**, retaining the upstream package
version but with a different digest. Keep official release locks unchanged.
Source commit, patch and wheel SHA-256 are recorded in the issue 117 QA receipt.
This patch is qualified independently from the Renko patch above; combining
both needs a separate integration/release qualification. No claim of a
published engine upgrade or desktop acceptance is made.
