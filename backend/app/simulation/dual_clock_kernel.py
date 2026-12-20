"""BAR-signal / aggregate-trade-execution deterministic reference loop."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Mapping

from app.core.config import getenv
from app.market_dataset.snapshot import MarketDatasetError, MarketEvent, sha256_hex
from .result_hashes import result_hashes
from app.market_dataset.trades import assert_trade_stream

from .kernel import SimulationResult, _decision_record, record_result_replay_signal
from .trade_bar_builder import TradeBarBuilder
from .trade_kernel import TradeSimulationKernel, _wire_order
from .linear_perp_account_v2 import LinearPerpetualAccountV2
from .account_execution import publish_account_liquidation
from .dual_clock_book import BOOK_MODES, apply_quote, execution_type, report_identity

DualClockStrategyFn = Callable[[tuple[MarketEvent, ...], MarketEvent], list[dict]]

@dataclass(slots=True)
class DualClockSimulationKernel:
    signal_interval: str
    execution_fidelity: str = field(default="AGG_TRADE_EXECUTION", kw_only=True)
    process_orders_on_close: bool = field(default=False, kw_only=True)
    gap_policy: str = "REJECT"
    max_events: int = 2_000_000
    checkpoint_event_interval: int = 10_000
    slippage_bps: Decimal = Decimal("0")
    taker_fee_bps: Decimal = Decimal("0")
    maker_fee_bps: Decimal = Decimal("0")
    funding_rate: Decimal = Decimal("0")
    funding_interval_ms: int = 28_800_000
    initial_balance: Decimal = Decimal("10000")
    account_model: str = "LINEAR_PERP_ONE_WAY_V1"
    funding_mode: str = "OFF"
    leverage: Decimal = Decimal("1")
    host_policy_revision: str | None = None
    execution_model_revision: str | None = None
    participation_rate: Decimal | None = None
    latency_ms: int = 0
    latency_events: int = 0
    order_end_policy: str = "CANCEL_AT_END"
    equity_curve_event_interval: int = 1
    equity_curve_mode: str | None = None
    scale_stream_decisions: bool = False
    capture_result_replay: bool = False
    replay_closed_bar_signals: list[dict] = field(default_factory=list)
    replay_signal_trace_complete: bool = True
    execution_reporter: Callable[[dict], None] | None = field(default=None, repr=False)
    execution: TradeSimulationKernel = field(init=False)
    builder: TradeBarBuilder = field(init=False)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    execution_event_count: int = 0
    _last_source_sequence: int | None = None
    _last_book_sequence: int | None = None
    _physical_event_count: int = 0
    frozen_intents: list[dict] = field(default_factory=list)
    _decision_chain_hash: str = "sha256:GENESIS"
    _decision_count: int = 0
    _pending_account_callbacks: list[dict] = field(default_factory=list)
    _account_callback_count: int = 0

    def __post_init__(self) -> None:
        self.builder = TradeBarBuilder(self.signal_interval, gap_policy=self.gap_policy)
        self.signal_interval = self.builder.interval
        self.execution = execution_type(self.execution_fidelity)(
            source_kind="AGG_TRADE",
            max_events=self.max_events,
            checkpoint_event_interval=0,
            slippage_bps=self.slippage_bps,
            taker_fee_bps=self.taker_fee_bps,
            maker_fee_bps=self.maker_fee_bps,
            funding_rate=self.funding_rate,
            funding_interval_ms=self.funding_interval_ms,
            initial_balance=self.initial_balance,
            account_model=self.account_model,
            funding_mode=self.funding_mode,
            leverage=self.leverage,
            host_policy_revision=self.host_policy_revision,
            execution_model_revision=self.execution_model_revision,
            participation_rate=self.participation_rate,
            latency_ms=self.latency_ms,
            latency_events=self.latency_events,
            order_end_policy=self.order_end_policy,
            equity_curve_event_interval=self.equity_curve_event_interval,
            equity_curve_mode=self.equity_curve_mode,
            execution_reporter=self.execution_reporter,
        )

    @property
    def account(self):
        return self.execution.account

    @property
    def projected_position_qty(self) -> Decimal:
        return self.execution.projected_position_qty

    def snapshot(self, *, history_encoder=None) -> dict[str, Any]:
        extended = history_encoder is not None and getattr(history_encoder, "extended", False)
        return {
            "schemaVersion": "candlescope.dual-clock-kernel/1",
            **({"execution_fidelity": self.execution_fidelity,
                "last_book_sequence": self._last_book_sequence,
                "physical_event_count": self._physical_event_count}
               if self.execution_fidelity != "AGG_TRADE_EXECUTION" else {}),
            **({"account_fill_callbacks": {"pending": [dict(row) for row in self._pending_account_callbacks],
                "delivered": self._account_callback_count}}
                if self._pending_account_callbacks or self._account_callback_count else {}),
            **({"process_orders_on_close": True} if self.process_orders_on_close else {}),
            "signal_interval": self.signal_interval,
            "gap_policy": self.gap_policy,
            "execution": self.execution.snapshot(history_encoder=history_encoder),
            "bar_builder": self.builder.snapshot(),
            "scale_stream_decisions": self.scale_stream_decisions,
            "decisions": history_encoder("dual_decisions", self.decisions) if extended else list(self.decisions),
            **(
                {
                    "decision_chain_hash": self._decision_chain_hash,
                    "decision_count": self._decision_count,
                }
                if self.scale_stream_decisions
                else {}
            ),
            "execution_event_count": self.execution_event_count,
            "last_source_sequence": self._last_source_sequence,
            **({
                "replay_closed_bar_signals": history_encoder("dual_replay_signals", self.replay_closed_bar_signals)
                if extended else list(self.replay_closed_bar_signals),
                "replay_signal_trace_complete": self.replay_signal_trace_complete,
            } if self.capture_result_replay else {}),
            **(
                {"frozen_intents": history_encoder("dual_frozen_intents", self.frozen_intents) if extended else list(self.frozen_intents)}
                if self.execution_model_revision is not None
                else {}
            ),
        }

    def restore(self, payload: Mapping[str, Any]) -> None:
        if (
            payload.get("schemaVersion") != "candlescope.dual-clock-kernel/1"
            or payload.get("execution_fidelity", "AGG_TRADE_EXECUTION") != self.execution_fidelity
            or bool(payload.get("process_orders_on_close")) != self.process_orders_on_close
            or payload.get("signal_interval") != self.signal_interval
            or payload.get("gap_policy") != self.gap_policy
            or bool(payload.get("scale_stream_decisions") or False)
            != self.scale_stream_decisions
        ):
            raise MarketDatasetError(
                "dual-clock checkpoint identity changed", code="CHECKPOINT_CORRUPT"
            )
        self.execution.restore(payload["execution"])
        self._last_book_sequence = payload.get("last_book_sequence")
        self._physical_event_count = payload.get("physical_event_count", 0)
        if (type(self._physical_event_count) is not int
                or not 0 <= self._physical_event_count <= self.max_events):
            raise MarketDatasetError("invalid physical event count", code="CHECKPOINT_CORRUPT")
        if self.execution_fidelity == "BOOK_ASSISTED":
            observed = self.execution.last_bid is not None
            if ((self._last_book_sequence is None) != (not observed)
                    or (self._last_book_sequence is not None and
                        (type(self._last_book_sequence) is not int or self._last_book_sequence < 0))):
                raise MarketDatasetError("invalid chart book cursor", code="CHECKPOINT_CORRUPT")
        self.builder.restore(payload["bar_builder"])
        self.decisions = [dict(item) for item in payload.get("decisions") or []]
        if self.capture_result_replay:
            self.replay_closed_bar_signals = [dict(item) for item in payload.get("replay_closed_bar_signals") or []]
            self.replay_signal_trace_complete = payload.get("replay_signal_trace_complete") is True
        if self.scale_stream_decisions:
            self._decision_chain_hash = str(
                payload.get("decision_chain_hash") or "sha256:GENESIS"
            )
            self._decision_count = int(payload.get("decision_count") or 0)
        self.execution_event_count = int(payload.get("execution_event_count") or 0)
        self._last_source_sequence = (
            None
            if payload.get("last_source_sequence") is None
            else int(payload["last_source_sequence"])
        )
        self.frozen_intents = list(payload.get("frozen_intents") or [])
        callbacks = payload.get("account_fill_callbacks") or {}
        self._pending_account_callbacks = [dict(row) for row in callbacks.get("pending", [])]
        self._account_callback_count = callbacks.get("delivered", 0)
        receipts = self.execution._account_execution_receipts
        pending_ids = [row.get("order_id") for row in self._pending_account_callbacks]
        if (type(self._account_callback_count) is not int or self._account_callback_count < 0
                or len(set(pending_ids)) != len(pending_ids)
                or self._account_callback_count + len(pending_ids) > len(receipts)
                or any(row.get("order_id") not in receipts or row.get("execution_time_ms") !=
                    receipts[row["order_id"]]["event_time_ms"] for row in self._pending_account_callbacks)):
            raise MarketDatasetError("invalid pending account callback", code="CHECKPOINT_CORRUPT")

    def run(
        self,
        events: tuple[MarketEvent, ...],
        strategy: DualClockStrategyFn,
        *,
        warmup_events: int = 0,
        finalize: bool = False,
        checkpoint_callback: Callable[[MarketEvent], None] | None = None,
        fill_callback: Callable[[MarketEvent, MarketEvent], list[dict]] | None = None,
        tick_callback: Callable[[MarketEvent, MarketEvent], list[dict]] | None = None,
        close_callback=None,
        end_time_ms: int | None = None,
        combined_callbacks: bool = False,
    ) -> SimulationResult:
        from app.market_dataset.trades import trade_source_sequence

        if tick_callback is not None and fill_callback is not None and not combined_callbacks:
            raise MarketDatasetError("tick and fill callbacks must use one strategy clock", code="FIDELITY_UNSUPPORTED")
        if self.process_orders_on_close and close_callback is None:
            raise MarketDatasetError("closing-tick handler is required", code="FIDELITY_UNSUPPORTED")
        lazy_curve = getenv("BACKTEST_LAZY_DUAL_CURVE_ENABLED", "1").strip() == "1"
        trades = tuple(event for event in events if event.role == "TRADES")
        if self.execution_fidelity in BOOK_MODES and len(events) + self._physical_event_count > self.max_events:
            raise MarketDatasetError("physical book event budget exceeded", code="BUDGET_EXCEEDED")
        if len(trades) > self.max_events:
            raise MarketDatasetError(
                "trade event budget exceeded", code="BUDGET_EXCEEDED"
            )
        if trades:
            source_kind = assert_trade_stream(trades)
            if source_kind != "AGG_TRADE":
                raise MarketDatasetError(
                    "dual-clock execution requires AGG_TRADE", code="FIDELITY_MISLABEL"
                )
        def emit(completed, source):
            for bar in completed:
                previous = self.execution._last_event
                if self.process_orders_on_close:
                    from .closing_tick import closing_event
                    self.execution._last_event = closing_event(bar, source.sequence - 1)
                try:
                    intents = strategy((bar,), bar)
                    if bar.sequence <= warmup_events:
                        intents = []
                    from .chart_decisions import decision_plans
                    for plan in decision_plans(intents):
                        decision = _decision_record(
                            plan,
                            sequence=(getattr(plan, "decision", None) or {}).get("sequence", bar.sequence) if fill_callback or tick_callback else bar.sequence,
                            watermark_ms=bar.event_time_ms,
                        )
                        if fill_callback is not None or tick_callback is not None:
                            decision.update(trigger="BAR_CLOSE", signal_sequence=bar.sequence)
                        if self.capture_result_replay and self.replay_signal_trace_complete:
                            self.replay_signal_trace_complete = record_result_replay_signal(
                                self.replay_closed_bar_signals, decision, bar, source.sequence,
                            )
                        if self.scale_stream_decisions:
                            self._decision_chain_hash = "sha256:" + sha256_hex(
                                {"previous": self._decision_chain_hash, "decision": decision}
                            )
                            self._decision_count += 1
                        else:
                            self.decisions.append(decision)
                        if self.execution_model_revision is not None and plan:
                            self.frozen_intents.append(
                                {
                                    "sequence": bar.sequence,
                                    "intents": [dict(intent) for intent in plan],
                                }
                            )
                        # The signal precedes this boundary source event. Admission
                        # happens before its account updates; fills require a trade.
                        self.execution._enqueue_many(
                            plan, current_sequence=source.sequence - (2 if self.process_orders_on_close else 1),
                            accepted_time_ms=bar.event_time_ms,
                        )
                    if self.process_orders_on_close:
                        close_callback(bar, source.sequence - 1)
                finally:
                    if self.process_orders_on_close:
                        self.execution._last_event = previous
        def observe_fill(source, settlement=None, *, deferred=False):
            if settlement is not None and not self.builder.has_forming_bar(source.event_time_ms):
                self._pending_account_callbacks.append(dict(settlement))
                return
            forming = self.builder.forming_bar(source.event_time_ms)
            intents = fill_callback(source, forming)
            from .chart_decisions import decision_plans
            for plan in decision_plans(intents):
                wire = getattr(plan, "decision", None) or {}
                decision = _decision_record(plan, sequence=wire.get("sequence", forming.sequence),
                    watermark_ms=source.event_time_ms)
                decision.update(trigger="ORDER_FILL", signal_sequence=forming.sequence, source_sequence=source.sequence)
                if settlement is not None:
                    decision.update(execution_kind="ACCOUNT_LIQUIDATION", **settlement, observation_deferred=deferred)
                    self._account_callback_count += 1
                if self.scale_stream_decisions:
                    self._decision_chain_hash = "sha256:" + sha256_hex({"previous": self._decision_chain_hash, "decision": decision})
                    self._decision_count += 1
                else:
                    self.decisions.append(decision)
                self.execution._enqueue_many(plan, current_sequence=source.sequence)

        def with_execution_reports(operation, source):
            if fill_callback is None:
                return operation()
            prior_reporter = self.execution.execution_reporter
            def report(execution):
                if prior_reporter is not None:
                    prior_reporter(execution)
                if execution.get("fill"):
                    settlement = ({"order_id": execution["order_id"],
                        "execution_time_ms": execution["fill"]["event_time_ms"]}
                        if execution.get("account_liquidation") else None)
                    observe_fill(source, settlement)
            self.execution.execution_reporter = report
            try:
                return operation()
            finally:
                self.execution.execution_reporter = prior_reporter

        def apply_account_event(source):
            self.execution.account.apply(source)
            publish_account_liquidation(self.execution)

        primary = events
        if (type(self) is DualClockSimulationKernel and lazy_curve
                and tick_callback is None and fill_callback is None and close_callback is None):
            from .dual_clock_idle import eligible_events
            primary = eligible_events(self, events, checkpoint_callback)
        for trade in primary:
            if self.capture_result_replay:
                self.execution.order_reveal_sequence = trade.sequence
            if self.execution_fidelity in BOOK_MODES:
                previous = self.execution._last_event
                if previous is not None and (trade.sequence <= previous.sequence or trade.event_time_ms < previous.event_time_ms):
                    raise MarketDatasetError("physical book timeline did not advance", code="DATA_GAP_REJECTED")
                self._physical_event_count += 1
            if trade.role == "ORDER_BOOK":
                # Close the previous bar with the quote visible before this
                # update. The quote itself never creates a forming-bar tick.
                emit(self.builder.close_before(trade.event_time_ms), trade)
                self.execution._last_event = trade
                with_execution_reports(lambda: apply_quote(self, trade), trade)
                if checkpoint_callback is not None:
                    checkpoint_callback(trade)
                continue
            if trade.role in {"INSTRUMENT_RULES", "MARK_INDEX", "FUNDING"}:
                emit(self.builder.close_before(trade.event_time_ms), trade)
                self.execution._last_event = trade
                if trade.role == "FUNDING" and self.execution.market_observer is not None:
                    self.execution.market_observer(trade)
                with_execution_reports(lambda: apply_account_event(trade), trade)
                if self.execution.market_observer is not None:
                    self.execution.market_observer(trade)
                if checkpoint_callback is not None:
                    checkpoint_callback(trade)
                continue
            if trade.role != "TRADES":
                raise MarketDatasetError(
                    "dual-clock kernel received unsupported role",
                    code="FIDELITY_MISLABEL",
                )
            source_sequence = trade_source_sequence(trade)
            if self._last_source_sequence is not None:
                if source_sequence <= self._last_source_sequence:
                    raise MarketDatasetError(
                        "aggregate trade cursor did not advance",
                        code="DATA_GAP_REJECTED",
                    )
                if source_sequence != self._last_source_sequence + 1:
                    raise MarketDatasetError(
                        "aggregate trade id gap rejected",
                        code="DATA_GAP_REJECTED",
                    )

            completed = self.builder.push(trade)
            if completed:
                emit(completed, trade)

            self.execution._last_event = trade
            if isinstance(self.execution.account, LinearPerpetualAccountV2):
                self.execution.account.validate_ready()
            else:
                # A closing callback can observe the event. Re-read the
                # payload after it, reuse the validated price on idle prints.
                self.execution.account.mark = (
                    Decimal(str(trade.payload["price"])) if completed else self.builder.last_price
                )
            if self.execution.funding_rate != 0 and self.execution.market_observer is not None:
                self.execution.market_observer(trade)
            if fill_callback is not None and self._pending_account_callbacks:
                for pending in tuple(self._pending_account_callbacks):
                    observe_fill(trade, pending, deferred=True)
                    self._pending_account_callbacks.remove(pending)
            if self.execution.funding_rate != 0:
                with_execution_reports(lambda: self.execution._apply_funding(trade), trade)
            if self.execution.market_observer is not None:
                self.execution.market_observer(trade)
            # push() already validated this print. Check after all callbacks
            # that can place orders. Book kernels also consume idle prints.
            if (type(self.execution) is not TradeSimulationKernel
                    or not self.execution._resting_filter_enabled
                    or self.execution._working_orders()):
                with_execution_reports(lambda: self.execution._match(trade), trade)
            if tick_callback is not None:
                # This observation sees all prior orders settled on the current
                # print. Its new orders become eligible only on a later print.
                forming = self.builder.forming_bar(trade.event_time_ms)
                intents = tick_callback(trade, forming)
                from .chart_decisions import decision_plans
                for plan in decision_plans(intents):
                    wire = getattr(plan, "decision", None) or {}
                    decision = _decision_record(plan, sequence=wire.get("sequence", forming.sequence),
                        watermark_ms=trade.event_time_ms)
                    decision.update(trigger="REALTIME_TICK", signal_sequence=forming.sequence,
                        source_sequence=trade.sequence)
                    if self.scale_stream_decisions:
                        self._decision_chain_hash = "sha256:" + sha256_hex({"previous":self._decision_chain_hash,"decision":decision})
                        self._decision_count += 1
                    else:
                        self.decisions.append(decision)
                    self.execution._enqueue_many(plan, current_sequence=trade.sequence)

            sample_curve = (
                self.equity_curve_mode == "UTC_DAILY_CLOSE_V1"
                or self.execution_model_revision is None
                or self.execution_event_count == 0
                or (self.execution_event_count + 1) % self.equity_curve_event_interval == 0
            )
            if sample_curve or not lazy_curve:
                curve_point = {
                    "sequence": trade.sequence,
                    "event_time_ms": trade.event_time_ms,
                    "equity": str(self.execution.account.equity()),
                    "position_qty": str(self.execution.account.position_qty),
                    "wallet_balance": str(self.execution.account.quote_balance),
                    "available_balance": str(
                        self.execution.account.available_balance()
                        if isinstance(self.execution.account, LinearPerpetualAccountV2)
                        else self.execution.account.equity()
                    ),
                }
                if self.equity_curve_mode == "UTC_DAILY_CLOSE_V1":
                    self.execution._record_equity_point(curve_point)
                elif (
                    self.execution_model_revision is None
                    or self.execution_event_count == 0
                    or (self.execution_event_count + 1) % self.equity_curve_event_interval
                    == 0
                ):
                    self.execution._record_equity_point(curve_point)
            self.execution_event_count += 1
            self._last_source_sequence = source_sequence
            if checkpoint_callback is not None:
                checkpoint_callback(trade)
        if end_time_ms is not None:
            if (type(end_time_ms) is not int or (self.execution._last_event is not None
                    and self.execution._last_event.event_time_ms > end_time_ms)):
                raise MarketDatasetError('invalid frozen chart endpoint',code='DATA_QUALITY_FAILED')
            sequence = self.execution._last_event.sequence + 1 if self.execution._last_event is not None else 1
            # The frozen interval ending is a clock boundary, never a trade or
            # new book observation. Unfilled orders still need a later print.
            boundary=MarketEvent(sequence,end_time_ms+1,'CLOCK_BOUNDARY',{})
            emit(self.builder.close_before(end_time_ms+1),boundary)
        self.execution._append_terminal_curve_point()
        if finalize:
            if self.capture_result_replay and self.execution._last_event is not None:
                self.execution.order_reveal_sequence = self.execution._last_event.sequence
            self.execution.finalize_orders()
        return self.result()

    def result(self) -> SimulationResult:
        if (type(self.execution) is TradeSimulationKernel
                and getenv("BACKTEST_DIRECT_DUAL_RESULT_ENABLED", "1").strip() == "1"):
            # The inner decision/ledger/report hashes are replaced by the dual
            # clock result. Build only the financial evidence that survives.
            fills, ledger = self.execution._financial_result()
            fill_hash = None
            orders = [_wire_order(order) for order in self.execution.orders]
            rejected = list(self.execution.rejected)
            curve = list(self.execution.equity_curve)
            ambiguity = self.execution.ambiguity_count
        else:
            base = self.execution.result()
            fills, ledger = base.fills, dict(base.ledger)
            fill_hash, orders = base.fill_hash, base.orders
            rejected, curve = base.rejected, base.equity_curve
            ambiguity = base.ambiguity_count
        if self._pending_account_callbacks or self._account_callback_count:
            ledger["account_fill_callbacks"] = {"policy": "OBSERVED_FORMING_BAR_OR_NEXT_TRADE_V1",
                "delivered": self._account_callback_count,
                "pending": [dict(row) for row in self._pending_account_callbacks]}
        ledger["signal_event_count"] = self.builder.signal_count
        ledger["execution_event_count"] = self.execution_event_count
        if self.execution_fidelity in BOOK_MODES:
            ledger["book_execution"] = {**report_identity(self.execution_fidelity),
                "fill_policy": self.execution.fill_policy,
                "physical_event_count": self._physical_event_count,
                **({"sampled": self.execution.disclosure()}
                   if self.execution_fidelity == "BOOK_SAMPLED" else {})}
        fill_hash, ledger_hash, report_hash = result_hashes(
            fills, ledger, report_identity(self.execution_fidelity), fill_hash=fill_hash,
        )
        return SimulationResult(
            decision_hash=(
                self._decision_chain_hash
                if self.scale_stream_decisions
                else sha256_hex(self.decisions)
            ),
            fill_hash=fill_hash,
            ledger_hash=ledger_hash,
            report_hash=report_hash,
            ambiguity_count=ambiguity,
            fills=fills,
            orders=orders,
            rejected=rejected,
            ledger=ledger,
            equity_curve=curve,
        )
