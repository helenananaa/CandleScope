"""Durable native runs with exactly one account authority: the plugin engine.

Separate records and endpoints prevent native fills entering SimulationKernel,
host cost sensitivity, training replay or a shared account ledger accidentally.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from app.core.committed_updates import committed_updates_for
from app.backtest.pine_ticker import pine_ticker_symbol
from app.core.config import runtime_environment
from app.data_engine.history.expected_bars import calendar_by_id, follows, session_bucket_within, session_buckets
from app.data_engine.interval_policy import IntervalAlignment, parse_interval_spec
from .errors import BacktestError

PROTOCOL = "candlescope.native-strategy/1"
NATIVE_LANGUAGES = ("pine",)
TERMINAL = {"COMPLETED", "FAILED", "CANCELLED", "INTERRUPTED"}
MAX_BYTES = 64 * 1024 * 1024
_CANONICAL_ENCODER = json.JSONEncoder(sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def encoded(value):
    # JSONEncoder keeps traversal/cycle state local to each encode call. Reuse
    # only its fixed settings across the frequent stream and journal writes.
    return _CANONICAL_ENCODER.encode(value)


def digest(value):
    return "sha256:" + hashlib.sha256(encoded(value).encode()).hexdigest()


def timeframe(interval):
    import re
    spec = parse_interval_spec(interval)
    if spec is None:
        raise BacktestError("NATIVE_INPUT_UNSUPPORTED", "unsupported chart interval")
    # Pine's timeframe describes duration. The qualified interval remains the
    # frozen data identity; bars must already be on that grid before execution.
    match = re.fullmatch(r"(\d+)([smhdwM])", spec.requested.split("~", 1)[0])
    n, unit = int(match[1]), match[2]
    return str(n * 60) if unit == "h" else str(n) if unit == "m" else f"{n}{unit.upper()}"


def validate_context_grids(payload):
    """One Pine symbol/timeframe can refer to only one bucket grid."""
    grids = {}
    for index, item in enumerate([payload, *payload.get("contexts", [])]):
        metadata = payload["context"] if index == 0 else item
        spec = parse_interval_spec(item["interval"])
        if spec is None:
            raise BacktestError("NATIVE_INPUT_UNSUPPORTED", "unsupported requested interval")
        pair = (metadata["symbol"], timeframe(spec.canonical))
        if pair in grids and grids[pair] != spec.signature:
            raise BacktestError("NATIVE_CONTEXT_GRID_CONFLICT",
                               "one Pine symbol/timeframe cannot bind different anchor grids")
        grids[pair] = spec.signature


def frozen_boundaries(interval, bars):
    from app.data_engine.bar_basis import frozen_boundary_windows
    return frozen_boundary_windows(interval, bars[0]["time"] * 1000, bars[-1]["time"] * 1000)


SESSION_WINDOWS = "candlescope.session-closes/1"
# The plugin hands frozen windows (``bar_boundaries``) to the runtime as host bar calendars.
BAR_CALENDARS = "host-bar-calendars/1"
# String literals (kept: they may hold ``//``) and line comments (dropped). Every match succeeds, an
# unclosed string ending at its line, so each character is read once even in malformed source.
_LITERALS_AND_COMMENTS = re.compile(r'"(?:[^"\\\n]|\\.)*"?|\'(?:[^\'\\\n]|\\.)*\'?|//[^\n]*')
_CALL = r"\s*(?:\)\s*)*\("  # the argument list, also after a grouped callee: (time_close)("D")
_MEMBER = r"\s*(?:\)\s*)*\.\s*"  # also after a grouped namespace: (timeframe).change
# Uses that keep a run on nominal closes rather than session windows:
# - calls that read bar times of other timeframes or sessions: a symbol with a calendar needs
#   intervals for each such timeframe (``missing bar calendar timeframe``), and session arguments
#   were never qualified on session windows (host-bar-boundaries/1 refused them);
# - synthetic tickers (Renko bricks, ...): their series have no windows, so they would close at
#   open + width while their source closes with the session;
# - ``calc_bars_count``: host-bar-boundaries/1 ignored it on a request of the chart's own series.
_NOMINAL_USES = re.compile(
    rf"(?<![\w.])(?:time|time_close){_CALL}|(?<![\w.])timeframe{_MEMBER}change{_CALL}"
    rf"|(?<![\w.])ticker{_MEMBER}(?:renko|heikinashi|kagi|linebreak|pointfigure){_CALL}"
    r"|\bcalc_bars_count\b")


def keeps_nominal_closes(payload):
    """Whether the script or a library uses something the Pine runtime cannot run on session windows.

    Comments do not count; strings do, and a false match only keeps the run on nominal closes.
    """
    def code(source):
        return _LITERALS_AND_COMMENTS.sub(lambda match: "" if match[0].startswith("//") else match[0], source)

    return any(_NOMINAL_USES.search(code(source)) for source in [payload["source"], *payload.get("libraries", {}).values()])


def session_windows(closes):
    """Frozen windows that end each bar at its frozen close, a session's for a cut bar.

    ``closes`` maps each bar's open to its last millisecond; a window's end is exclusive.
    """
    windows = [[opened, closed + 1] for opened, closed in sorted(closes.items())]
    return {"id": f"{SESSION_WINDOWS}:{digest(windows)[7:39]}", "windows": windows}


def _ordered(closes):
    """Whether bars, given as open -> last millisecond, end before the next one opens."""
    rows = sorted(closes.items())
    return all(opened > closed for (_, closed), (opened, _) in zip(rows, rows[1:]))


def resolve_plugin(language):
    if language not in NATIVE_LANGUAGES:
        raise BacktestError("NATIVE_INPUT_UNSUPPORTED", "unsupported strategy language")
    env = runtime_environment()
    if env.get("CANDLESCOPE_PLUGIN_HOST_ENABLED", "1").lower() in {"0", "false", "off"}:
        raise BacktestError("FLAG_DISABLED", "plugin host is disabled")
    from app.plugins.lifecycle.pine import strategy_launch
    from app.plugins.lifecycle.store import LifecycleError

    try:
        unified = strategy_launch()
    except LifecycleError as exc:
        raise BacktestError("NATIVE_RUNTIME_UNAVAILABLE", str(exc)) from exc
    return unified


def pin_native_launch(plugin, *, restore=False):
    from app.plugins.lifecycle.pine import pin_strategy_launch
    from app.plugins.lifecycle.store import LifecycleError

    try:
        return pin_strategy_launch(plugin, restore=restore)
    except LifecycleError as exc:
        raise BacktestError("NATIVE_RUNTIME_UNAVAILABLE", str(exc)) from exc


def invoke(plugin, payload, cancelled=None, timeout=120):
    """File-backed IPC bounds memory; timeout/cancellation kill and reap the child."""
    from app.plugins.lifecycle.pine import track_strategy_process, untrack_strategy_process

    plugin = pin_native_launch(plugin)
    raw = encoded(payload).encode("utf-8")
    if len(raw) > MAX_BYTES:
        raise BacktestError("BUDGET_EXCEEDED", "native input exceeds 64 MiB")
    with tempfile.TemporaryFile() as inp, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        inp.write(raw)
        inp.seek(0)
        # Explicit application name avoids Windows' MAX_PATH argv[0] limit and
        # preserves the managed venv launcher instead of resolving its base Python.
        process = subprocess.Popen(plugin["command"], executable=plugin["command"][0], stdin=inp, stdout=out, stderr=err,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        deadline = time.monotonic() + timeout
        try:
            track_strategy_process(plugin, process)
            while process.poll() is None:
                if cancelled is not None and cancelled.is_set():
                    raise BacktestError("NATIVE_CANCELLED", "native execution cancelled")
                if time.monotonic() > deadline:
                    raise BacktestError("NATIVE_TIMEOUT", "native execution exceeded its host deadline")
                if os.fstat(out.fileno()).st_size > MAX_BYTES or os.fstat(err.fileno()).st_size > MAX_BYTES:
                    raise BacktestError("BUDGET_EXCEEDED", "native output exceeds 64 MiB")
                time.sleep(0.05)
            if os.fstat(out.fileno()).st_size > MAX_BYTES:
                raise BacktestError("BUDGET_EXCEEDED", "native output exceeds 64 MiB")
            out.seek(0)
            if process.returncode:
                err.seek(0)
                raise BacktestError("NATIVE_RUNTIME_UNAVAILABLE", err.read(4096).decode("utf-8", errors="replace"))
            try:
                response = json.load(out)
            except (ValueError, UnicodeError) as exc:
                raise BacktestError("NATIVE_PROTOCOL_ERROR", "plugin returned invalid JSON") from exc
            if not isinstance(response, dict) or response.get("ok") is not True:
                raise BacktestError("NATIVE_EXECUTION_FAILED", "native engine rejected the run",
                                    details={"diagnostics": response.get("diagnostics", []) if isinstance(response, dict) else []})
            pin_native_launch(plugin)
            return response
        finally:
            try:
                if process.poll() is None:
                    process.kill()
                process.wait()
            finally:
                untrack_strategy_process(plugin, process)


class NativeBacktests:
    def __init__(self, runtime, *, resolver=resolve_plugin, runner=invoke, follow_sessions=None):
        self.runtime, self.resolver, self.runner = runtime, resolver, runner
        from .native_follow_sessions import FollowSessions
        # Pine FOLLOW rebuilds extend a warm engine session when they continue the previous one (B-157a).
        self.follow_sessions = follow_sessions if follow_sessions is not None else (
            FollowSessions() if runner is invoke else None)
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="native-backtest")
        self.cancel_events = {}
        self.closed = False
        db_path = runtime.settings.db_path.with_name("native-backtests.db")
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        # Wakes run watchers after each committed state change; carries no data.
        self.run_updates = committed_updates_for(db_path, "native-runs")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, key TEXT UNIQUE, hash TEXT NOT NULL, record TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS native_inputs (id TEXT PRIMARY KEY, wire TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS native_run_summaries (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
        # Upgrade old records once. Subsequent list/startup reads never decode
        # completed reports merely to display their metadata.
        for run_id, raw in self.db.execute("SELECT id,record FROM runs WHERE id NOT IN (SELECT id FROM native_run_summaries)"):
            record = json.loads(raw)
            self._save_summary(record)
        for run_id, raw in self.db.execute("SELECT id,record FROM native_run_summaries").fetchall():
            record = json.loads(raw)
            if record["state"] not in TERMINAL:
                record = self.get(run_id)
                record.update(state="INTERRUPTED", error={"code": "HOST_RESTARTED", "message": "host stopped before native completion; rerun explicitly"})
                self.db.execute("UPDATE runs SET record=? WHERE id=?", (encoded(record), run_id))
                self._save_summary(record)
        self.db.commit()
        from .native_replay import NativeReplay
        self.replay = NativeReplay(self)
        from .native_follow_results import FollowResults
        # FOLLOW rebuilds of the user's runs (ADR O2): only the results a chart can still show are kept.
        self.follows = FollowResults(self.db)
        with self.lock:
            self._collect_follows()

    def capabilities(self):
        result = []
        for language in NATIVE_LANGUAGES:
            try:
                plugin = self.resolver(language)
                description = self.runner(plugin, {"operation": "describe"}, timeout=15)
                try:
                    external_plugin = {**plugin, "command": [*plugin["command"][:-1], plugin["command"][-1].replace(".native_strategy", ".external_strategy")]}
                    external = self.runner(external_plugin, {"operation": "describe"}, timeout=15)
                    from .external_support import external_available as supports_external
                    external_available = (external["identity"].get("protocol") == PROTOCOL
                                          and supports_external(language, external["identity"]))
                except Exception:
                    external_available = False
                    external = {}
                from .external_support import pine_replay_available
                result.append({"language": language, "available": True, "identity": description["identity"], "external_available": external_available,
                    **({"external_replay":"candlescope.external-replay/1"} if language=="pine" and external_available and pine_replay_available(external["identity"]) else {}),
                    **({"external_controls": {key: external["identity"][key] for key in
                        ("workbench_control", "risk_stop_contract", "closing_tick_contract", "external_sizing", "order_metadata_contract") if key in external["identity"]}}
                        if language=="pine" and external_available and external["identity"].get("workbench_control") else {})})
            except Exception as exc:
                result.append({"language": language, "available": False, "reason": str(exc)})
        return {"execution_mode": "NATIVE", "engines": result, "interactive_replay": True,
                "replay_method": "HISTORICAL_PREFIX_REBUILD", "external_matching_feedback": "BAR_CLOSE_ORDERS_V2",
                "input_profile": "frozen-standard-ohlcv", "account_settings": "script-owned"}

    def _freeze(self, value):
        return self._freeze_with_quality(value)[0]

    def _freeze_with_quality(self, value):
        """The frozen bars, the snapshot's quality, and the last millisecond of each bar.

        A stock session cuts the last intraday bar of each day short (XNYS 1h at
        15:30 ends at 16:00), so on a session calendar each such bar closes at its
        stored close. Every other bar closes on the interval grid, as before.
        """
        ref = self.runtime._dataset_ref(
            dataset_id=value["dataset_id"], data_epoch=value["data_epoch"],
            snapshot_hash=value["snapshot_hash"], start_time_ms=value["start_time_ms"],
            end_time_ms=value["end_time_ms"], interval=value["interval"],
            exchange=value.get("exchange", "binance"), market_type=value.get("market_type", "usdm"))
        snapshot = self.runtime.snapshots.open(ref)
        try:
            bars, closes = [], []
            interval = parse_interval_spec(value["interval"])
            try:
                calendar = calendar_by_id(ref.calendar_id)
            except LookupError as exc:
                raise BacktestError("DATA_QUALITY_FAILED", str(exc)) from exc
            # Daily and coarser buckets close on the UTC grid on every calendar. Of the intraday
            # bars, only stock and ETF sessions cut any short: the 24x5 forex calendar ends its
            # days at 23:59:59, which no trading session does.
            session_cut = (calendar is not None and ref.market_type.lower() in {"stock", "etf"}
                           and interval.alignment is IntervalAlignment.FIXED_EPOCH
                           and not interval.timezone and interval.nominal_ms < 86_400_000)
            calendar_buckets = session_buckets(calendar, interval)
            if calendar_buckets:
                first_data_ms = int(self.runtime.local_data.revision_details(
                    value["dataset_id"], value["data_epoch"])["manifest"]["first_open_ms"])
            for event in snapshot.events:
                if event.role != "BARS":
                    continue
                bar = event.payload
                if interval is not None and (interval.phase_ms or interval.timezone) and interval.floor_ms(int(bar["open_time_ms"])) != int(bar["open_time_ms"]):
                    raise BacktestError("DATA_QUALITY_FAILED", "native snapshot is not aligned to its anchor")
                if interval is not None and interval.timezone and interval.next_ms(int(bar["open_time_ms"])) - 1 != int(bar["close_time_ms"]):
                    raise BacktestError("DATA_QUALITY_FAILED", "native snapshot has an incorrect calendar close")
                if not (session_bucket_within(calendar, interval, int(bar["open_time_ms"]),
                                              value["start_time_ms"], value["end_time_ms"], first_data_ms)
                        if calendar_buckets
                        else value["start_time_ms"] <= int(bar["open_time_ms"])
                        and int(bar["close_time_ms"]) <= value["end_time_ms"]):
                    raise BacktestError("DATA_QUALITY_FAILED", "native ranges must contain whole confirmed bars")
                if bars and (interval is None or not (
                        interval.is_successor(bars[-1]["time"] * 1000, int(bar["open_time_ms"])) if calendar is None
                        else follows(calendar, interval.canonical, bars[-1]["time"] * 1000, int(bar["open_time_ms"])))):
                    raise BacktestError("DATA_QUALITY_FAILED", "native snapshot has missing bars")
                opened, grid_close = int(bar["open_time_ms"]), interval.next_ms(int(bar["open_time_ms"])) - 1
                if session_cut and not opened <= int(bar["close_time_ms"]) <= grid_close:
                    raise BacktestError("DATA_QUALITY_FAILED", "native snapshot closes a bar outside its interval")
                bars.append({"time": opened // 1000,
                             **{key: float(bar[key]) for key in ("open", "high", "low", "close", "volume")}})
                closes.append(int(bar["close_time_ms"]) if session_cut else grid_close)
            if not bars:
                raise BacktestError("DATA_QUALITY_FAILED", "native snapshot contains no bars")
            return bars, snapshot.quality, closes
        finally:
            snapshot.close()

    def analyze_source(self, source, libraries=None):
        plugin = self.resolver("pine")
        identity = self.runner(plugin, {"operation": "describe"}, timeout=15)["identity"]
        if identity.get("adapter") != "pine-native/3":
            raise BacktestError("PINE_RUNTIME_UPGRADE_REQUIRED", "Pine input discovery requires bridge 0.4.0 / engine 0.4.0")
        return self.runner(plugin, {"protocol": PROTOCOL, "identity": identity,
            "operation": "analyze", "source": source, "libraries": libraries or {}}, timeout=15)

    def create(self, payload, key, *, follow_of=None):
        """Create (or, for a known key, return) a run; ``follow_of`` names the user's run this one rebuilds."""
        if not self.runtime.settings.bar_effective:
            raise BacktestError("FLAG_DISABLED", "BAR backtests are disabled")
        if payload.get("signal_chart") is not None:
            from app.data_engine.synthetic_series.signals import normalize_signal_chart
            try:payload = {**payload, "signal_chart": normalize_signal_chart(payload["signal_chart"])}
            except ValueError as exc:raise BacktestError("NATIVE_INPUT_INVALID",str(exc)) from exc
            if payload.get("execution_mode") != "CANDLESCOPE":
                raise BacktestError("EXTERNAL_UNSUPPORTED", "Chart strategy signals require Host matching with real market prices")
        fingerprint = digest(payload)
        with self.lock:
            if follow_of is not None:
                self._check_follow_base(follow_of)
            existing = self.db.execute("SELECT hash,record FROM runs WHERE key=?", (key,)).fetchone()
            if existing:
                record = json.loads(existing[1])
                if existing[0] != fingerprint:
                    from .workbench_identity import request_identity
                    stored = record.get("config")
                    if (not isinstance(stored, dict) or digest(stored) != existing[0]
                            or digest(request_identity(stored)) != digest(request_identity(payload))):
                        raise BacktestError("IDEMPOTENCY_CONFLICT", "key belongs to different native inputs")
                if follow_of is not None:
                    # Identical inputs share one rebuild (O2): it is now this base's newest too.
                    self.link_follow(record["run_id"], follow_of)
                return record
            if self.closed or len(self.cancel_events) + len(self.replay.jobs) >= 2:
                raise BacktestError("RUN_CAPACITY_EXCEEDED", "two native runs are already active")
            external = payload.get("execution_mode") == "CANDLESCOPE"
            if payload["language"] == "pine" and payload.get("parameters"):
                # Direct runs (including uploaded execution tapes) can bypass
                # automatic history preparation. Check only new requests here.
                from .pine_parameters import validate_pine_parameters
                analysis = self.analyze_source(payload["source"], payload.get("libraries"))
                validate_pine_parameters(analysis.get("inputs"), payload["parameters"])
            plugin = self.resolver(payload["language"])
            if external:
                if payload.get("magnifier"):
                    raise BacktestError("EXTERNAL_UNSUPPORTED", "host matching requires execution events instead of native Magnifier")
                plugin = {**plugin, "command": [*plugin["command"][:-1], plugin["command"][-1].replace(".native_strategy", ".external_strategy")]}
            identity = self.runner(plugin, {"operation": "describe"}, timeout=15)["identity"]
            if identity.get("protocol") != PROTOCOL:
                raise BacktestError("NATIVE_PROTOCOL_ERROR", "unsupported native plugin protocol")
            validate_context_grids(payload)
            needs_boundaries = any(parse_interval_spec(item["interval"]).timezone for item in [payload, *payload.get("contexts", [])])
            # Host matching takes windows only for bars a trading session cuts short.
            if needs_boundaries and (external or identity.get("bar_calendars") != BAR_CALENDARS):
                raise BacktestError("NATIVE_CAPABILITY_UNSUPPORTED", "Calendar bars require a Pine runtime with host bar calendars")
            bars, quality, closes = self._freeze_with_quality(payload)
            manifest = self.runtime.local_data.get_manifest(payload["dataset_id"])
            if pine_ticker_symbol(payload["context"]["symbol"]) != manifest["symbol"] or payload["context"]["timeframe"] != timeframe(payload["interval"]):
                raise BacktestError("DATA_SNAPSHOT_MISMATCH", "chart metadata differs from frozen dataset")
            contexts, keys = [], set()
            # Each Pine key's frozen closes by bar open, whether a session cuts any of its bars short,
            # and whether two of its datasets disagree on a close or overlap (that key then keeps
            # nominal closes: the runtime refuses overlapping windows).
            frozen_closes = {}

            def keep_closes(key, interval, bars, closes):
                grid = parse_interval_spec(interval)
                series = frozen_closes.setdefault(key, {"closes": {}, "cut": False, "clash": False})
                for bar, closed in zip(bars, closes, strict=True):
                    series["clash"] |= series["closes"].setdefault(bar["time"] * 1000, closed) != closed
                    series["cut"] |= closed != grid.next_ms(bar["time"] * 1000) - 1

            chart_key = f"{payload['context']['symbol']}:{payload['context']['timeframe']}"
            keep_closes(chart_key, payload["interval"], bars, closes)
            for context in payload.get("contexts", []):
                pair = (context["symbol"], context["timeframe"])
                if pair in keys:
                    raise BacktestError("SCHEMA_UNKNOWN_FIELD", "duplicate requested context")
                keys.add(pair)
                requested = self.runtime.local_data.get_manifest(context["dataset_id"])
                if pine_ticker_symbol(pair[0]) != requested["symbol"] or pair[1] != timeframe(context["interval"]):
                    raise BacktestError("DATA_SNAPSHOT_MISMATCH", "requested metadata differs from frozen dataset")
                context_metadata = context.get("metadata")
                context_profile = {}
                if payload["language"] == "pine":
                    from app.exchanges.symbol_catalog import get_cached_symbol_metadata
                    from .pine_contract_metadata import catalog_chart_metadata, catalog_contract_profile
                    cached = get_cached_symbol_metadata(context.get("exchange", "binance"),
                                                        context.get("market_type", "usdm"), requested["symbol"])
                    context_metadata = catalog_chart_metadata(cached, context_metadata)
                    context_profile = catalog_contract_profile(cached)
                context_bars, _, context_closes = self._freeze_with_quality(context)
                keep_closes(f"{pair[0]}:{pair[1]}", context["interval"], context_bars, context_closes)
                contexts.append({"symbol": pair[0], "timeframe": pair[1], "interval": parse_interval_spec(context["interval"]).canonical, "bars": context_bars,
                    **({"metadata": context_metadata} if context_metadata else {}),
                    **({"contract_profile": context_profile} if context_profile else {})})
            magnifier = None
            if payload.get("magnifier"):
                if payload["language"] != "pine":
                    raise BacktestError("NATIVE_INPUT_UNSUPPORTED", "Bar Magnifier is a Pine input profile")
                lower_ref = payload["magnifier"]
                lower_manifest = self.runtime.local_data.get_manifest(lower_ref["dataset_id"])
                if lower_manifest["symbol"] != manifest["symbol"]:
                    raise BacktestError("DATA_SNAPSHOT_MISMATCH", "Magnifier symbol differs from chart")
                lower, _, lower_closes = self._freeze_with_quality(lower_ref)
                chart_interval = parse_interval_spec(payload["interval"])
                lower_interval = parse_interval_spec(lower_ref["interval"])
                chart_bars, cursor = [], 0
                for index, bar in enumerate(bars):
                    # A session may cut the chart bar short; the lower bars must cover it to its close.
                    start, end = bar["time"] * 1000, closes[index] + 1
                    if lower_interval.next_ms(start) >= chart_interval.next_ms(start):
                        raise BacktestError("NATIVE_INPUT_UNSUPPORTED", "Magnifier interval must be lower than chart")
                    while cursor < len(lower) and lower[cursor]["time"] * 1000 < start:
                        cursor += 1
                    selected = []
                    while cursor < len(lower) and lower[cursor]["time"] * 1000 < end:
                        selected.append(lower[cursor])
                        cursor += 1
                    if not selected or selected[0]["time"] * 1000 != start or lower_closes[cursor - 1] + 1 != end:
                        raise BacktestError("DATA_QUALITY_FAILED", "Magnifier requires full intrabar coverage")
                    chart_bars.append({"chartBarIndex": index, "bars": selected})
                magnifier = {"schemaVersion": 1, "chartBars": chart_bars}
            # A session cuts the last intraday bar of each stock day short (ADR-DATA-002 §7.6). The
            # runtime closes such a bar at the session close only through host windows; without
            # them it closes every bar at open + width.
            session = {}
            # The runtime evaluates a script, and each requested expression, on its series' windows,
            # which the calls ``keeps_nominal_closes`` finds cannot use. A chart signal runs on a
            # synthetic chart whose symbol no window names, and explicit bar calendars are the user's.
            if (identity.get("bar_calendars") == BAR_CALENDARS and not payload.get("signal_chart")
                    and not (payload.get("host_inputs") or {}).get("barCalendars")
                    and not keeps_nominal_closes(payload)):
                # A symbol with a calendar has no continuous-UTC fallback, so every frozen series of a
                # symbol with a cut series gets windows (a whole bar's window ends at its grid close
                # anyway), or none does when one of them clashes or overlaps itself.
                by_symbol = {}
                for series_key in frozen_closes:  # Not ``key``: that is the run's idempotency key.
                    by_symbol.setdefault(series_key.rpartition(":")[0], []).append(series_key)
                for series_keys in by_symbol.values():
                    if any(frozen_closes[item]["cut"] for item in series_keys) and all(
                            not frozen_closes[item]["clash"] and _ordered(frozen_closes[item]["closes"])
                            for item in series_keys):
                        session.update({item: frozen_closes[item]["closes"] for item in series_keys})
                if external and {item for item in session if frozen_closes[item]["cut"]} - {chart_key}:
                    # Host matching kept requested cut series on nominal closes under
                    # host-bar-boundaries/1, which could not find host-fed bars of a windowed
                    # series. Calendars can; until that is qualified, such a run keeps nominal
                    # closes and the grid clock as before. A request of the chart's own series is
                    # read from the chart, so it keeps the windows.
                    session = {}
            nominal_chart = frozen_closes[chart_key]["cut"] and chart_key not in session
            wire = {"protocol": PROTOCOL, "identity": identity, "source": payload["source"],
                    "parameters": payload.get("parameters", {}), "bars": bars, "contexts": contexts,
                    "interval": parse_interval_spec(payload["interval"]).canonical,
                    "libraries": payload.get("libraries", {}), "context": payload["context"], "magnifier": magnifier}
            if payload.get("signal_chart"):
                if identity.get("ordered_chart_strategy") != "ordered-chart-strategy/1":
                    raise BacktestError("EXTERNAL_UNSUPPORTED", "Install an ordered chart strategy runtime")
                wire.update(signal_chart=payload["signal_chart"], chart_signal_contract="ordered-chart-strategy/1")
            if payload.get("currency_rates") is not None:
                wire["currency_rates"] = payload["currency_rates"]
            if payload["language"] == "pine":
                from app.exchanges.symbol_catalog import get_cached_symbol_metadata
                chart = dict(wire["context"])
                from .pine_contract_metadata import catalog_chart_metadata, catalog_contract_profile
                metadata = get_cached_symbol_metadata(payload.get("exchange", "binance"),
                                                      payload.get("market_type", "usdm"), manifest["symbol"])
                bound = catalog_chart_metadata(metadata, chart.get("metadata"))
                if bound is not None:
                    chart["metadata"] = bound
                profile = catalog_contract_profile(metadata)
                if profile:
                    chart["contract_profile"] = profile
                wire["context"] = chart
                if external and contexts and nominal_chart:
                    # Host matching sends requested bars with each event, and the runtime takes
                    # them only once the chart bar's nominal close has passed. A chart without
                    # session windows therefore keeps the grid clock (ADR-DATA-002 §7.6).
                    grid = parse_interval_spec(payload["interval"])
                    wire["execution_times"] = [grid.next_ms(bar["time"] * 1000) - 1 for bar in bars]
                else:
                    wire["execution_times"] = closes
            if payload["language"] == "pine":
                from app.indicator.pine_host import symbol_metadata
                inputs = {key: value for key, value in (payload.get("host_inputs") or {}).items() if value is not None}
                # Exact metadata is frozen into the run wire and its identity hash.
                if not inputs.get("chartMetadata"):
                    metadata = symbol_metadata(payload.get("exchange", "binance"), payload.get("market_type", "usdm"), manifest["symbol"])
                    if metadata:
                        inputs["chartMetadata"] = metadata
                inputs["chartMetadata"] = {k: v for k, v in inputs.get("chartMetadata", {}).items() if v is not None}
                inputs["symbolMetadata"] = {key: {k: v for k, v in value.items() if v is not None}
                    for key, value in inputs.get("symbolMetadata", {}).items()}
                for context in payload.get("contexts", []):
                    metadata = symbol_metadata(context.get("exchange", payload.get("exchange", "binance")),
                        context.get("market_type", payload.get("market_type", "usdm")), context["symbol"].split(":", 1)[-1])
                    if metadata:
                        inputs["symbolMetadata"].setdefault(context["symbol"], metadata)
                wire["host_inputs"] = inputs
                if not external and "executionTimes" not in inputs:
                    inputs["executionTimes"] = list(closes)
                    wire["clock_policy"] = "historical-bar-close"
                elif external:
                    wire["clock_policy"] = "scheduled-observation"
                else:
                    # The script's own clock; the runtime refuses two different ones.
                    wire["execution_times"] = list(inputs["executionTimes"])
                    wire["clock_policy"] = "host-supplied"
            if needs_boundaries:
                wire["bar_boundaries"] = {f"{payload['context']['symbol']}:{payload['context']['timeframe']}": frozen_boundaries(payload["interval"], bars)}
                for context in contexts:
                    wire["bar_boundaries"][f"{context['symbol']}:{context['timeframe']}"] = frozen_boundaries(context["interval"], context["bars"])
            if session:
                wire.setdefault("bar_boundaries", {}).update(
                    {key: session_windows(rows) for key, rows in sorted(session.items())})
            if external:
                from .external import host_identity
                from .external_market import freeze_execution
                wire.update(fill_recalculation=payload.get("fill_recalculation", False), execution_fidelity=payload.get("execution_fidelity", "BAR_APPROX"))
                wire["execution_provenance"] = (payload.get("execution_data") or {}).get("provenance", {})
                # The chart has one per-fill fee. Freeze both sides in new execution
                # inputs only, so saved runs keep the pricing they actually used.
                settings = payload["host_settings"]
                wire.update(host_settings={**settings, "maker_fee_bps": settings["taker_fee_bps"]},
                            interval=payload["interval"], host_runtime_identity=host_identity(),
                            account_model="SPOT_CASH_V1" if payload.get("market_type", "usdm") == "spot" else "LINEAR_PERP_ONE_WAY_V1",
                            context_intervals=[item["interval"] for item in payload.get("contexts", [])])
                if payload["language"] == "pine":
                    from .pine_workbench_v2 import freeze_grid
                    account_settings = freeze_grid(wire, payload)
                    from .workbench_sensitivity import CONTRACT as COST_CONTRACT
                    wire.update(pine_cost_contract=COST_CONTRACT,
                                cost_sensitivity_mode=account_settings.cost_sensitivity_mode)
                    from .pine_workbench import freeze_control
                    freeze_control(self, plugin, wire, payload)
                if wire.get("signal_chart"):
                    control=(wire.get("pine_host_control") or {}).get("execution") or {}
                    if control.get("calcOnEveryHistoryTick"):
                        raise BacktestError("EXTERNAL_UNSUPPORTED","Special chart tick recalculation requires physical prints")
                    if wire.get("fill_recalculation") or wire.get("pine_print_tick_contract"):
                        if identity.get("chart_signal_events")!="candlescope.chart-signal-events/1":
                            raise BacktestError("EXTERNAL_UNSUPPORTED","Install the chart event runtime")
                        wire.update(chart_event_contract="candlescope.chart-signal-events/1",chart_every_tick=bool(wire.get("pine_print_tick_contract")))
                        wire.pop("pine_print_tick_contract",None)
                        wire.pop("fixed_history_contract",None)
                    elif wire.get("fixed_history_contract"):
                        raise BacktestError("EXTERNAL_UNSUPPORTED","Chart close signals require causal endpoint-independent Pine")
                from .pine_workbench_v2 import freeze_account
                freeze_account(wire, payload, settings=account_settings if payload["language"] == "pine" else None)
                wire["execution_events"] = freeze_execution(self, payload, bars,
                    allow_bar_callbacks=bool(wire.get("pine_bar_path_contract")), closes=wire.get("execution_times"))
            if len(encoded(wire).encode()) > MAX_BYTES:
                raise BacktestError("BUDGET_EXCEEDED", "native input exceeds 64 MiB")
            run_id = "native_" + uuid.uuid4().hex
            record = {"run_id": run_id, "execution_mode": "CANDLESCOPE" if external else "NATIVE", "state": "QUEUED",
                      "created_at_ms": int(time.time() * 1000), "config": payload,
                      "input_hash": digest(wire), "source_hash": digest(payload["source"]),
                      "runtime_identity": identity, "plugin_installation": plugin.get("installation"),
                      "runtime_launch": plugin,
                      "row_count": len(bars),
                      # ADR-DATA-002 D2f: the stock's suspensions in the run range, for the report.
                      **({"suspensions": quality["suspensions"]} if "suspensions" in quality else {}),
                      "result": None, "error": None}
            if external and payload["language"]=="pine":
                record["replay_contract"]="candlescope.external-replay/1"
            self.db.execute("INSERT INTO runs VALUES (?,?,?,?)", (run_id, key, fingerprint, encoded(record)))
            self.db.execute("INSERT INTO native_inputs VALUES (?,?)", (run_id, encoded(wire)))
            self._save_summary(record)
            if follow_of is not None:
                self.follows.link(run_id, follow_of, record["created_at_ms"])
                self._collect_follows()
            self.db.commit()
            if follow_of is None:
                # A rebuild is not the user's run: the base already links the code's version.
                self._record_version(record)
            cancel = threading.Event()
            self.cancel_events[run_id] = cancel
            self.pool.submit(self._execute, run_id, plugin, wire, cancel, follow_of)
            return record

    def get(self, run_id, *, if_state=None):
        with self.lock:
            if if_state is not None:
                row = self.db.execute("SELECT record FROM native_run_summaries WHERE id=?", (run_id,)).fetchone()
                if not row:
                    raise BacktestError("RUN_NOT_FOUND", "native run not found")
                summary = json.loads(row[0])
                if summary["state"] == if_state:
                    return {**summary, "run_unchanged": True}
            row = self.db.execute("SELECT record FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise BacktestError("RUN_NOT_FOUND", "native run not found")
            record = json.loads(row[0])
            result = record.get("result")
            if ("commission" in record or not isinstance(result, dict)
                    or not (result.get("orders") or result.get("trades"))):
                return record
            # Old reports predate the separate commission view. Read only the
            # two metadata objects the Pine adapter merged at execution time.
            metadata = None
            if record.get("execution_mode") == "NATIVE":
                meta = self.db.execute("""SELECT json_extract(wire,'$.context.metadata','$.host_inputs.chartMetadata')
                    FROM native_inputs WHERE id=? AND json_valid(wire)""", (run_id,)).fetchone()
                if meta:
                    metadata = json.loads(meta[0])
        from .native_fees import fee_breakdown
        commission = fee_breakdown(record, frozen_metadata=metadata)
        if commission is not None:
            record["commission"] = commission
        return record

    def _record_version(self, record):
        """Link the new run to the version of its code (ADR-BACKTEST-015 P3b); best effort, like the host."""
        from .strategy_versions import StrategyVersions, native_material
        try:
            StrategyVersions(self.runtime.service.repository).record(
                native_material(record), run_id=record["run_id"],
                family="external" if record["execution_mode"] == "CANDLESCOPE" else "native",
                now_ms=int(record["created_at_ms"]))
        except Exception:
            logging.getLogger(__name__).warning("Strategy version for run %s was not recorded", record["run_id"],
                                                exc_info=True)

    def status_summary(self, run_id):
        """State, profile and whether a result is stored, without decoding the report."""
        with self.lock:
            try:
                row = self.db.execute("""SELECT s.record, json_extract(r.record,'$.config.language'),
                    json_extract(r.record,'$.config.execution_fidelity'), json_type(r.record,'$.result')
                    FROM native_run_summaries s JOIN runs r ON r.id=s.id WHERE s.id=?""", (run_id,)).fetchone()
            except sqlite3.OperationalError as exc:
                if str(exc) != "malformed JSON":
                    raise
                # Preserve the ordinary reader's malformed-record exception.
                record = self.get(run_id)
                config = record.get("config") or {}
                return {**{key: value for key, value in record.items() if key not in {"result", "config", "commission"}},
                        "language": config.get("language"), "execution_fidelity": config.get("execution_fidelity"),
                        "result_present": isinstance(record.get("result"), dict)}
        if row is None:
            raise BacktestError("RUN_NOT_FOUND", "native run not found")
        return {**json.loads(row[0]), "language": row[1], "execution_fidelity": row[2], "result_present": row[3] == "object"}

    def list(self):
        """The newest runs the user made; FOLLOW rebuilds are read through the chart that shows them."""
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT s.record FROM native_run_summaries s JOIN runs r ON r.id=s.id "
                "WHERE r.id NOT IN (SELECT run_id FROM native_follow_results) ORDER BY r.rowid DESC LIMIT 100")]

    def _check_follow_base(self, base_run_id):
        if (not isinstance(base_run_id, str) or self.follows.is_rebuild(base_run_id)
                or self.db.execute("SELECT 1 FROM runs WHERE id=?", (base_run_id,)).fetchone() is None):
            raise BacktestError("FOLLOW_BASE_INVALID", "a FOLLOW rebuild follows one of the user's own runs")

    def link_follow(self, run_id, base_run_id):
        """Record an existing run as a FOLLOW rebuild of ``base_run_id`` and drop what that supersedes."""
        with self.lock:
            self._check_follow_base(base_run_id)
            if run_id == base_run_id or self.db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone() is None:
                raise BacktestError("FOLLOW_BASE_INVALID", "a FOLLOW rebuild is another stored run")
            self.follows.link(run_id, base_run_id, int(time.time() * 1000))
            self._collect_follows()
            self.db.commit()

    def _collect_follows(self):
        """Delete FOLLOW rebuilds that no chart can show any more (ADR O2). Caller holds the lock."""
        removed = self.follows.collect()
        for run_id in removed:
            for table in ("runs", "native_inputs", "native_run_summaries"):
                self.db.execute(f"DELETE FROM {table} WHERE id=?", (run_id,))
        self.db.commit()
        return removed

    def _replay_origin(self, run_id):
        """Read the original seal and settings without expanding the batch report."""
        with self.lock:
            try:
                row = self.db.execute("""SELECT json_remove(record,'$.config','$.result','$.commission'),
                    json_extract(record,'$.config.language','$.config.interval','$.config.contexts'),
                    json_type(record,'$.config.language'),json_type(record,'$.config.interval'),json_type(record,'$.config.contexts'),
                    json_extract(record,'$.result.account_authority','$.result.report_hash'),
                    json_type(record,'$.config'),json_type(record,'$.result')
                    FROM runs WHERE id=?""", (run_id,)).fetchone()
            except sqlite3.OperationalError as exc:
                if str(exc) != "malformed JSON":
                    raise
                # Preserve the ordinary reader's malformed-record exception.
                return self.get(run_id)
            if row is None:
                raise BacktestError("RUN_NOT_FOUND", "native run not found")
            if row[6:] != ("object", "object"):
                # Pending runs have no result yet. Creation must still report
                # NOT_READY; damaged shapes retain the existing error path.
                return self.get(run_id)
            origin = json.loads(row[0])
            origin["config"] = {name: value for name, value, kind in zip(
                ("language", "interval", "contexts"), json.loads(row[1]), row[2:5]) if kind is not None}
            origin["result"] = dict(zip(("account_authority", "report_hash"), json.loads(row[5])))
            return origin

    def _save_summary(self, record):
        summary = {key: value for key, value in record.items() if key not in {"result", "config", "commission"}}
        self.db.execute("INSERT OR REPLACE INTO native_run_summaries VALUES (?,?)", (record["run_id"], encoded(summary)))

    def _update(self, run_id, **values):
        record = self.get(run_id)
        record.update(values)
        self.db.execute("UPDATE runs SET record=? WHERE id=?", (encoded(record), run_id))
        self._save_summary(record)
        self.db.commit()
        self.run_updates.notify(run_id)

    def _mark_running(self, run_id):
        # Only the initial state changes here. Keep the complete frozen input
        # in SQLite and project the authoritative summary before committing.
        # Result publication and legacy records retain the ordinary updater.
        try:
            row = self.db.execute("""UPDATE runs SET record=json_set(record,'$.state','RUNNING')
                WHERE id=? AND CASE WHEN json_valid(record) THEN
                    json_extract(record,'$.state')='QUEUED'
                    AND json_type(record,'$.config')='object'
                    AND json_type(record,'$.result')='null' ELSE 0 END
                RETURNING json_remove(record,'$.config','$.result')""", (run_id,)).fetchone()
        except sqlite3.OperationalError as exc:
            if not (str(exc).startswith("no such function: json_")
                    or str(exc) == 'near "RETURNING": syntax error'):
                raise
            row = None
        if row is None:
            self._update(run_id, state="RUNNING")
            return
        self._save_summary(json.loads(row[0]))
        self.db.commit()
        self.run_updates.notify(run_id)

    def _execute(self, run_id, plugin, wire, cancel, follow_of=None):
        try:
            with self.lock:
                if cancel.is_set():
                    return
                self._mark_running(run_id)
            external = "host_settings" in wire
            if external:
                from .external import run_external_host
                result = run_external_host(plugin, wire, self.runner, cancel)
            else:
                result = (self.follow_sessions.run(follow_of, plugin, wire, cancel)
                          if follow_of is not None and self.follow_sessions is not None else None)
                # Whether the next rebuild of this base can extend this one: then the chart keeps the window's start.
                extendable = result is not None
                if result is None:
                    result = self.runner(plugin, wire, cancelled=cancel)
            if result.get("identity") != wire["identity"] or result.get("execution_mode") != ("CANDLESCOPE" if external else "NATIVE"):
                raise BacktestError("NATIVE_IDENTITY_MISMATCH", "result identity differs from frozen engine")
            authority = "candlescope" if external else "pine-compat-runtime"
            if result.get("account_authority") != authority:
                raise BacktestError("NATIVE_PROTOCOL_ERROR", "unexpected account authority")
            result["bars"] = wire["bars"]
            from .native_checkpoint import checkpoint_digest
            result["report_hash"] = checkpoint_digest(result)
            # Keep derived display fields outside the sealed engine payload.
            from .native_fees import fee_breakdown
            commission = fee_breakdown({"execution_mode": result["execution_mode"], "result": result, "config": wire})
            with self.lock:
                if not cancel.is_set():
                    self._update(run_id, state="COMPLETED", result=result, commission=commission,
                                 **({"follow": {"extendable": extendable}} if follow_of is not None and not external else {}))
                    if self.follows.is_rebuild(run_id):
                        self._collect_follows()
                # The committed row owns the result now. Release the job's
                # complete graph before a reader can acquire this lock and
                # materialize its independent public copy.
                result = commission = None
        except Exception as exc:
            with self.lock:
                if not cancel.is_set():
                    self._update(run_id, state="FAILED", error={"code": getattr(exc, "code", "NATIVE_EXECUTION_FAILED"),
                                 "message": str(exc), "details": getattr(exc, "details", {})})
                    if self.follows.is_rebuild(run_id):
                        self._collect_follows()
        finally:
            with self.lock:
                self.cancel_events.pop(run_id, None)

    def cancel(self, run_id):
        with self.lock:
            record = self.get(run_id)
            if record["state"] not in TERMINAL:
                event = self.cancel_events.get(run_id)
                if event:
                    event.set()
                self._update(run_id, state="CANCELLED")
                record = self.get(run_id)
                if self.follows.is_rebuild(run_id):
                    self._collect_follows()
                return record
            return self.get(run_id)

    def shutdown(self):
        self.replay.shutdown()
        if self.follow_sessions is not None:
            self.follow_sessions.close()
        with self.lock:
            self.closed = True
            for run_id, event in self.cancel_events.items():
                event.set()
                self._update(run_id, state="INTERRUPTED")
        self.pool.shutdown(wait=True)
        self.db.close()
