"""Deterministic execution-cost sensitivity from frozen Host decisions."""

from __future__ import annotations

from decimal import Decimal
from dataclasses import dataclass
from functools import partial
from typing import Any, Mapping

from app.market_dataset.snapshot import MarketEvent, MarketDatasetError, sha256_hex
from app.core.config import getenv

from .dual_clock_kernel import DualClockSimulationKernel
from .execution_realism import EXECUTION_REALISM_V2
from .kernel import SimulationKernel, SimulationResult, _bar_decimal
from .linear_perp_account_v2 import LinearPerpetualAccountV2
from .account_execution import publish_account_liquidation
from .trade_kernel import TradeSimulationKernel
from .result_hashes import financial_hash


def build_cost_sensitivity_matrix(
    kernel: SimulationKernel | TradeSimulationKernel | DualClockSimulationKernel,
    events: tuple[MarketEvent, ...],
    primary: SimulationResult,
    *, fast_bar: bool = True, _dual_offsets: list[tuple[int, int]] | None = None,
) -> dict[str, object]:
    """Replay immutable accepted decision intents without invoking the Provider."""

    if getattr(kernel, "execution_model_revision", None) != EXECUTION_REALISM_V2:
        return {}
    frozen = list(getattr(kernel, "frozen_intents", []))
    by_sequence: dict[int, list[dict]] = {}
    for item in frozen:
        by_sequence.setdefault(int(item["sequence"]), []).extend(dict(intent) for intent in item.get("intents") or [])

    def strategy(_visible: tuple[MarketEvent, ...], event: MarketEvent) -> list[dict]:
        return [dict(intent) for intent in by_sequence.get(event.sequence, [])]

    # The scenarios replay the same event objects, so a print's source event
    # hash is computed once for all of them and taken from the primary result.
    clone = partial(_clone_kernel, _digests=_primary_source_digests(kernel, primary))
    base_rate = Decimal(str(getattr(kernel, "participation_rate")))
    fused = None
    if (fast_bar and type(kernel) is SimulationKernel and kernel.bar_clock == "BAR"
            and getenv("BACKTEST_FUSED_BAR_SENSITIVITY_ENABLED", "1").strip() == "1"):
        replays = [
            clone(kernel, _bar_sensitivity=True,
                  taker_fee_bps=kernel.taker_fee_bps * multiplier,
                  maker_fee_bps=kernel.maker_fee_bps * multiplier,
                  slippage_bps=kernel.slippage_bps * multiplier)
            for multiplier in (Decimal("1.25"), Decimal("1.5"))
        ]
        replays.append(clone(kernel, _bar_sensitivity=True, participation_rate=base_rate / Decimal("2")))
        fused = iter(_run_bar_scenarios(replays, events, by_sequence))
    fused_trades = None
    fused_run = None
    if type(kernel) is DualClockSimulationKernel:
        fused_run = (_run_dual_scenarios
                     if getenv("BACKTEST_FUSED_DUAL_SENSITIVITY_ENABLED", "1").strip() == "1" else None)
    elif type(kernel) is TradeSimulationKernel:
        fused_run = (_run_trade_scenarios
                     if getenv("BACKTEST_FUSED_TRADE_SENSITIVITY_ENABLED", "1").strip() == "1" else None)
    if fused_run is not None:
        replays = [
            clone(kernel, taker_fee_bps=kernel.taker_fee_bps * multiplier,
                  maker_fee_bps=kernel.maker_fee_bps * multiplier,
                  slippage_bps=kernel.slippage_bps * multiplier)
            for multiplier in (Decimal("1.25"), Decimal("1.5"))
        ]
        replays.append(clone(kernel, latency_ms=kernel.latency_ms + 100,
                             latency_events=kernel.latency_events + 1))
        replays.append(clone(kernel, participation_rate=base_rate / Decimal("2")))
        if (fused_run is _run_dual_scenarios and _dual_offsets is not None
                and _can_reuse_boundaries(kernel, events, replays, _dual_offsets, by_sequence)):
            fused_trades = iter(_replay_signal_ranges(replays, events, _dual_offsets, by_sequence))
        else:
            fused_trades = iter(fused_run(replays, events, by_sequence))
    scenarios: list[dict[str, object]] = [
        _scenario_wire(
            "BASELINE",
            {
                "fee_multiplier": "1",
                "slippage_multiplier": "1",
                "latency_ms_delta": 0,
                "latency_events_delta": 0,
                "participation_rate": str(base_rate),
            },
            primary,
        )
    ]
    for name, multiplier in (
        ("COSTS_PLUS_25_PERCENT", Decimal("1.25")),
        ("COSTS_PLUS_50_PERCENT", Decimal("1.5")),
    ):
        replay = clone(
            kernel, _bar_sensitivity=fast_bar,
            taker_fee_bps=getattr(kernel, "taker_fee_bps") * multiplier,
            maker_fee_bps=getattr(kernel, "maker_fee_bps") * multiplier,
            slippage_bps=getattr(kernel, "slippage_bps") * multiplier,
        )
        result = (next(fused_trades) if fused_trades is not None else
                  next(fused) if fused is not None else _run_scenario(replay, events, strategy))
        scenarios.append(
            _scenario_wire(
                name,
                {
                    "fee_multiplier": str(multiplier),
                    "slippage_multiplier": str(multiplier),
                    "latency_ms_delta": 0,
                    "latency_events_delta": 0,
                    "participation_rate": str(base_rate),
                },
                result,
            )
        )
    if isinstance(kernel, SimulationKernel):
        scenarios.append(
            {
                **_scenario_wire(
                    "LATENCY_PLUS_ONE_TIER",
                    {
                        "fee_multiplier": "1",
                        "slippage_multiplier": "1",
                        "latency_ms_delta": 0,
                        "latency_events_delta": 0,
                        "participation_rate": str(base_rate),
                    },
                    primary,
                ),
                "status": "NOT_APPLICABLE_BAR_CLOCK",
            }
        )
    else:
        replay = clone(
            kernel, _bar_sensitivity=fast_bar,
            latency_ms=getattr(kernel, "latency_ms") + 100,
            latency_events=getattr(kernel, "latency_events") + 1,
        )
        result = next(fused_trades) if fused_trades is not None else _run_scenario(replay, events, strategy)
        scenarios.append(
            _scenario_wire(
                "LATENCY_PLUS_ONE_TIER",
                {
                    "fee_multiplier": "1",
                    "slippage_multiplier": "1",
                    "latency_ms_delta": 100,
                    "latency_events_delta": 1,
                    "participation_rate": str(base_rate),
                },
                result,
            )
        )
    lower_rate = base_rate / Decimal("2")
    replay = clone(kernel, _bar_sensitivity=fast_bar, participation_rate=lower_rate)
    result = (next(fused_trades) if fused_trades is not None else
                  next(fused) if fused is not None else _run_scenario(replay, events, strategy))
    scenarios.append(
        _scenario_wire(
            "PARTICIPATION_DOWN_ONE_TIER",
            {
                "fee_multiplier": "1",
                "slippage_multiplier": "1",
                "latency_ms_delta": 0,
                "latency_events_delta": 0,
                "participation_rate": str(lower_rate),
            },
            result,
        )
    )
    payload = {
        "schemaVersion": "candlescope.cost-sensitivity/1",
        "purpose": "ROBUSTNESS_CHECK_NOT_PARAMETER_TUNING",
        "decision_source": "FROZEN_PRIMARY_HOST_INTENTS",
        "included_in_primary_config_hash": False,
        "scenarios": scenarios,
    }
    return {**payload, "matrix_hash": "sha256:" + sha256_hex(payload)}


def _scenario_wire(
    name: str, assumptions: Mapping[str, object], result: SimulationResult | _SensitivityResult
) -> dict[str, object]:
    wire = {
        "name": name,
        "status": "COMPLETED",
        "assumptions": dict(assumptions),
        "metrics": (result.metrics if isinstance(result, _SensitivityResult)
                    else _metrics(result.fills, result.ledger)),
        "hashes": {
            "fill": result.fill_hash,
            "ledger": result.ledger_hash,
        },
    }
    return {**wire, "scenario_hash": "sha256:" + sha256_hex(wire)}


def _primary_source_digests(kernel: Any, primary: SimulationResult) -> dict:
    """Source event hashes of the primary fills, keyed like source_event_trace's map.

    The primary result paired each fill, in order, with the event it came from.
    """
    events = getattr(getattr(kernel, "execution", kernel), "_fill_source_events", ())
    digests: dict = {}
    if len(events) != len(primary.fills):
        return digests
    for event, fill in zip(events, primary.fills):
        digest = fill.get("source_event_hash")
        if (type(digest) is str and fill.get("source_sequence") == event.sequence
                and fill.get("source_event_time_ms") == event.event_time_ms):
            digests[id(event)] = (event, digest)
    return digests


def _clone_kernel(kernel: Any, *, _bar_sensitivity=False, _digests=None, **overrides: object) -> Any:
    common = {
        "account_model": kernel.account_model,
        "funding_mode": kernel.funding_mode,
        "leverage": kernel.leverage,
        "host_policy_revision": kernel.host_policy_revision,
        "slippage_bps": kernel.slippage_bps,
        "taker_fee_bps": kernel.taker_fee_bps,
        "maker_fee_bps": kernel.maker_fee_bps,
        "funding_rate": kernel.funding_rate,
        "funding_interval_ms": kernel.funding_interval_ms,
        "initial_balance": kernel.initial_balance,
        "execution_model_revision": kernel.execution_model_revision,
        "participation_rate": kernel.participation_rate,
        "latency_ms": kernel.latency_ms,
        "latency_events": kernel.latency_events,
        "order_end_policy": kernel.order_end_policy,
        "equity_curve_event_interval": kernel.equity_curve_event_interval,
    }
    if isinstance(kernel, (SimulationKernel, DualClockSimulationKernel)):
        common["process_orders_on_close"] = kernel.process_orders_on_close
    common.update(overrides)
    if isinstance(kernel, DualClockSimulationKernel):
        clone = DualClockSimulationKernel(
            signal_interval=kernel.signal_interval,
            execution_fidelity=kernel.execution_fidelity,
            gap_policy=kernel.gap_policy,
            max_events=kernel.max_events,
            checkpoint_event_interval=0,
            **common,
        )
        clone.execution._source_digests = _digests
        return clone
    if isinstance(kernel, TradeSimulationKernel):
        clone = TradeSimulationKernel(
            max_events=kernel.max_events,
            checkpoint_event_interval=0,
            **common,
        )
        clone._source_digests = _digests
        return clone
    kind = _BarSensitivityKernel if _bar_sensitivity and type(kernel) is SimulationKernel else SimulationKernel
    from .ohlc_path import CHART_CLOCKS
    if kernel.bar_clock == "PRACTICE":
        common.update(bar_clock="PRACTICE", leverage=kernel.leverage)
    if kernel.bar_clock in CHART_CLOCKS:
        # Chart clocks replay on their own path; the OHLC path clock replays as BAR, as before.
        kind = SimulationKernel
        common["bar_clock"] = kernel.bar_clock
    clone = kind(
        price_tick=kernel.price_tick,
        qty_step=kernel.qty_step,
        min_notional=kernel.min_notional,
        market_rules=kernel.market_rules,
        market_board=kernel.market_board,
        gap_policy=kernel.gap_policy,
        fill_policy=kernel.fill_policy,
        bar_path_scenario=kernel.bar_path_scenario,
        **common,
    )
    if kind is _BarSensitivityKernel:
        # The owned clones produce the same flat fill records as the host.
        # Preserve its reference encoder when the optimization is disabled.
        clone._record_encoder = kernel._record_encoder
    clone._source_digests = _digests
    return clone


def _metrics(fills, ledger):
    return {
        "fill_count": len(fills),
        "fee_total": str(ledger.get("fee_total") or "0"),
        "ending_equity": str((ledger.get("account") or {}).get("equity") or "0"),
        "open_order_count": int(ledger.get("open_order_count") or 0),
    }


@dataclass(frozen=True, slots=True)
class _SensitivityResult:
    # All four scenarios need full hashes. Only their metrics survive in the
    # matrix, so let each expanded fill/ledger tree go before building the next.
    metrics: dict
    fill_hash: str
    ledger_hash: str

    @classmethod
    def from_rows(cls, fills, ledger):
        return cls(_metrics(fills, ledger), financial_hash(fills), financial_hash(ledger))


class _BarSensitivityKernel(SimulationKernel):
    """Same execution/account engine, only the evidence consumed by the matrix."""
    def run(self, *args, **kwargs):
        raise TypeError("use run_sensitivity; this kernel does not produce a full run report")

    def snapshot(self):
        raise TypeError("sensitivity-only execution has no resumable checkpoint")

    def _record_decision(self, intents, market_event):
        self._decision_count += 1

    def _record_equity(self, market_event):
        pass

    def _append_terminal_curve_point(self):
        pass

    def run_sensitivity(self, events, strategy):
        self._run_events(events, strategy, finalize=True)
        return self.sensitivity_result()

    def sensitivity_result(self):
        return _SensitivityResult.from_rows(*self._financial_result())


class _SharedBarPrices:
    """Lazy immutable Decimal inputs; capacity and accounting stay per scenario."""
    def __init__(self, event):
        self.payload = event.payload
        self.values = {}

    def __call__(self, name):
        if name not in self.values:
            raw = self.payload.get(name) or "0" if name == "volume" else self.payload[name]
            self.values[name] = Decimal(str(raw))
        return self.values[name]


def _run_bar_scenarios(replays, events, by_sequence):
    """Advance owned independent accounts on one shared source clock.

    These clones have identical gap/account policies, no provider or external
    callbacks, and only consume frozen intents. Financial operations continue
    to use the reference funding, matching, enqueue and finalization methods.
    """
    clock = replays[0]
    account_v2 = isinstance(clock.account, LinearPerpetualAccountV2)
    funding = clock.funding_rate != 0 and clock.funding_interval_ms > 0
    if account_v2:
        funding = funding and clock.funding_mode == "FIXED_SCENARIO"
    for event in events:
        if clock.paused:
            break
        ambiguity_before = clock.ambiguity_count
        accepted = clock._accept_event(event)
        gap_ambiguity = clock.ambiguity_count - ambiguity_before
        for replay in replays[1:]:
            replay._last_event = clock._last_event
            replay.paused = clock.paused
            replay.ambiguity_count += gap_ambiguity
        if not accepted:
            continue
        if event.role in {"INSTRUMENT_RULES", "MARK_INDEX", "FUNDING"}:
            for replay in replays:
                replay.account.apply(event)
                publish_account_liquidation(replay)
            continue
        if event.role != "BARS":
            raise MarketDatasetError("BAR kernel received unsupported role", code="FIDELITY_MISLABEL")
        count = clock._market_event_count + 1
        market_event = (MarketEvent(count, event.event_time_ms, event.role, event.payload)
                        if account_v2 else event)
        close = None if account_v2 else _bar_decimal(event, "close")
        intents = by_sequence.get(market_event.sequence)
        prices = None
        for replay in replays:
            replay._market_event_count = count
            if account_v2:
                replay.account.validate_ready()
            else:
                replay.account.mark = close
            if funding:
                replay._apply_funding(market_event)
            # No code outside these owned clones can mutate the order index.
            if replay._active_orders:
                if prices is None:
                    prices = _SharedBarPrices(market_event)
                replay._match(market_event, _prices=prices)
                if not account_v2:
                    replay.account.mark = close
            replay._decision_count += 1
            if intents:
                replay._enqueue_many(intents, current_sequence=market_event.sequence)
    for replay in replays:
        replay.finalize_orders()
    return [replay.sensitivity_result() for replay in replays]


def _run_scenario(kernel, events, strategy):
    if isinstance(kernel, _BarSensitivityKernel):
        return kernel.run_sensitivity(events, strategy)
    return kernel.run(events, strategy, warmup_events=0, finalize=True)


def _can_reuse_boundaries(kernel, events, replays, offsets, by_sequence):
    """Only the fresh, validated worker tape can supply a full signal clock."""
    return (
        kernel.execution_fidelity == "AGG_TRADE_EXECUTION"
        and kernel.account_model == "LINEAR_PERP_ONE_WAY_V1"
        and not kernel.process_orders_on_close and kernel.funding_rate == 0
        and 0 < len(events) == kernel.execution_event_count <= kernel.max_events
        and len(offsets) == kernel.builder.signal_count
        and all(1 <= seq <= len(offsets) for seq in by_sequence)
        and all(0 < pos < len(events) and (i == 0 or pos > offsets[i - 1][0])
                and events[pos - 1].event_time_ms <= close_ms < events[pos].event_time_ms
                for i, (pos, close_ms) in enumerate(offsets))
        and getenv("BACKTEST_PRUNED_DUAL_SENSITIVITY_ENABLED", "1").strip() == "1"
        and all(r.execution._active_index_enabled for r in replays)
    )


def _replay_signal_ranges(replays, events, offsets, by_sequence):
    """Replay every eligible print for each independent cost scenario.

    A zero-funding legacy perpetual has no mark-driven liquidation. Between
    orders only its mark and last event change. Restore both immediately
    before admission. Latency starts at the recorded signal close, even
    between sparse prints. Process each print while any order is working
    and always value and finalize at the last real print.
    """
    executions = [r.execution for r in replays]
    signals = [(*offsets[seq - 1], intents) for seq, intents in sorted(by_sequence.items())]
    for i, (start, close_ms, intents) in enumerate(signals):
        prior = events[start - 1]
        mark = Decimal(str(prior.payload["price"]))
        for execution in executions:
            execution._last_event = prior
            execution.account.mark = mark
            execution._enqueue_many(
                intents, current_sequence=events[start].sequence - 1,
                accepted_time_ms=close_ms,
            )
        stop = signals[i + 1][0] if i + 1 < len(signals) else len(events)
        for index in range(start, stop):
            trade = events[index]
            price = Decimal(str(trade.payload["price"]))
            working = False
            for execution in executions:
                if execution._active_orders:
                    execution._last_event = trade
                    execution.account.mark = price
                    execution._match(trade)
                    working |= bool(execution._active_orders)
            if not working:
                break
    last = events[-1]
    for execution in executions:
        execution._last_event = last
        execution.account.mark = Decimal(str(last.payload["price"]))
    return _dual_results(executions, len(offsets), len(events))


def _run_dual_scenarios(replays, events, by_sequence):
    """Owned sensitivity clones share validation/bar construction, never accounts.

    Only fill/ledger evidence is consumed by the matrix. No provider callbacks,
    decisions, resumable checkpoints or equity curves are produced here.
    """
    from app.market_dataset.trades import assert_trade_stream

    clock = replays[0]
    trades = tuple(e for e in events if e.role == "TRADES")
    if len(trades) > clock.max_events:
        raise MarketDatasetError("trade event budget exceeded", code="BUDGET_EXCEEDED")
    if trades and assert_trade_stream(trades) != "AGG_TRADE":
        raise MarketDatasetError("dual-clock execution requires AGG_TRADE", code="FIDELITY_MISLABEL")
    executions = [r.execution for r in replays]
    account_v2 = isinstance(executions[0].account, LinearPerpetualAccountV2)
    # With indexing disabled the matcher uses the reference order list, so
    # an empty index alone is not proof that repricing can be skipped.
    prune_idle = (
        getenv("BACKTEST_PRUNED_DUAL_SENSITIVITY_ENABLED", "1").strip() == "1"
        and all(execution._active_index_enabled for execution in executions)
    )
    funding = clock.funding_rate != 0 and clock.funding_interval_ms > 0
    if account_v2:
        funding = funding and clock.funding_mode == "FIXED_SCENARIO"

    def enqueue_signals(completed, sequence):
        for bar in completed:
            intents = by_sequence.get(bar.sequence)
            if intents:
                for execution in executions:
                    execution._enqueue_many(
                        intents, current_sequence=sequence - 1,
                        accepted_time_ms=bar.event_time_ms,
                    )

    previous = None
    count = 0
    for trade in events:
        if trade.role in {"INSTRUMENT_RULES", "MARK_INDEX", "FUNDING"}:
            # As in the primary clock, close a pending bucket before applying
            # an account event. Even without a trade, working margin can change.
            enqueue_signals(clock.builder.close_before(trade.event_time_ms), trade.sequence)
            for execution in executions:
                execution._last_event = trade
                execution.account.apply(trade)
                publish_account_liquidation(execution)
            continue
        if trade.role != "TRADES":
            raise MarketDatasetError("dual-clock kernel received unsupported role", code="FIDELITY_MISLABEL")
        source_sequence = int(trade.payload.get("source_sequence") or trade.sequence)
        if previous is not None and source_sequence != previous + 1:
            raise MarketDatasetError("aggregate trade id gap rejected", code="DATA_GAP_REJECTED")
        completed = clock.builder.push(trade)
        if completed:
            enqueue_signals(completed, trade.sequence)
        price = None if account_v2 else clock.builder.last_price
        for execution in executions:
            execution._last_event = trade
            if account_v2:
                execution.account.validate_ready()
            else:
                execution.account.mark = price
            if funding or not prune_idle:
                execution._apply_funding(trade)
            # Owned clones have no external order mutations or restore path.
            # The builder above validates price/quantity even when no order is active.
            if execution._active_orders or not prune_idle:
                execution._match(trade)
        previous = source_sequence
        count += 1
    return _dual_results(executions, clock.builder.signal_count, count)


def _dual_results(executions, signal_count, count):
    results = []
    for execution in executions:
        execution.finalize_orders()
        fills, ledger = execution._financial_result()
        ledger["signal_event_count"] = signal_count
        ledger["execution_event_count"] = count
        results.append(_SensitivityResult.from_rows(fills, ledger))
        del fills, ledger
    return results


def _run_trade_scenarios(replays, events, by_sequence):
    """Owned per-trade clones share one pass over the tape, never accounts.

    Each print follows TradeSimulationKernel.run: mark, funding, match, then
    the frozen intents. Only fill/ledger evidence is consumed by the matrix, so
    the per-print decision hashes, derived bars and equity samples are skipped.
    """
    from app.market_dataset.trades import assert_trade_stream

    clock = replays[0]
    trades = tuple(e for e in events if e.role == "TRADES")
    if len(trades) > clock.max_events:
        raise MarketDatasetError("trade event budget exceeded", code="BUDGET_EXCEEDED")
    source_kind = assert_trade_stream(trades)
    account_v2 = isinstance(clock.account, LinearPerpetualAccountV2)
    funding = clock.funding_rate != 0 and clock.funding_interval_ms > 0
    if account_v2:
        funding = funding and clock.funding_mode == "FIXED_SCENARIO"
    for replay in replays:
        replay.source_kind = source_kind
        replay._enable_owned_market_queue()
    count = 0
    for event in events:
        if event.role in {"INSTRUMENT_RULES", "MARK_INDEX", "FUNDING"}:
            for replay in replays:
                replay._last_event = event
                replay.account.apply(event)
                publish_account_liquidation(replay)
            continue
        if event.role != "TRADES":
            raise MarketDatasetError("trade kernel received unsupported role", code="FIDELITY_MISLABEL")
        count += 1
        market_event = (MarketEvent(count, event.event_time_ms, event.role, event.payload)
                        if account_v2 else event)
        if account_v2:
            for replay in replays:
                replay.account.validate_ready()
        # The reference parses these in every clone's mark/_match; once here
        # keeps a malformed print failing even when every clone is idle.
        price = Decimal(str(event.payload["price"]))
        Decimal(str(event.payload["qty"]))
        intents = by_sequence.get(market_event.sequence)
        for replay in replays:
            replay._last_event = event
            replay._market_event_count = count
            if not account_v2:
                replay.account.mark = price
            if funding:
                replay._apply_funding(market_event)
            # Owned clones have no external order mutations or restore path.
            if replay._active_orders:
                replay._match(market_event)
            replay._decision_count += 1
            if intents:
                replay._enqueue_many(intents, current_sequence=market_event.sequence)
    results = []
    for replay in replays:
        replay.finalize_orders()
        results.append(_SensitivityResult.from_rows(*replay._financial_result()))
    return results
