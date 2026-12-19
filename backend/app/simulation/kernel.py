"""BAR_APPROX reference kernel used as the Host execution truth."""

from __future__ import annotations

from copy import deepcopy

import hashlib
import json

from dataclasses import asdict, dataclass, field, fields, replace
from decimal import Decimal, InvalidOperation
from collections.abc import Iterable
from typing import Callable, Mapping

from app.market_dataset.snapshot import MarketDatasetError, MarketEvent, sha256_hex
from .result_hashes import record_fields, result_hashes
from app.simulation.chart_decisions import decision_plans
from app.simulation.v2_margin import reprice
from app.simulation.contract_accounting import ContractAccount
from app.simulation.spot_cash_account import ACCOUNT_MODEL as SPOT_ACCOUNT_MODEL, SpotCashAccount, reserved_spot_order_reason, reject_spot_fill
from app.simulation.a_share_rules import MARKET_RULES as A_SHARE_RULES, AShareCashAccount, session_day
from app.simulation.linear_perp_account_v2 import (
    ACCOUNT_MODEL as ACCOUNT_MODEL_V2,
    LinearPerpetualAccountV2,
)
from app.simulation.account_execution import (
    publish_account_liquidation, enrich_account_executions, restore_account_executions,
)
from app.simulation.execution_realism import (
    BAR_PATH_SCENARIO,
    EXECUTION_REALISM_V2,
    PINE_BAR_FILL_POLICY,
    PINE_BAR_PATH_SCENARIO,
    source_event_trace,
)
from app.simulation.ohlc_path import (
    BAR_CLOCK, BAR_CLOCKS, PATH_CLOCKS, PATH_MODEL, PINE_CHART, PINE_PATH, PINE_V2, OhlcPathClock,
)
from app.simulation.practice_clock import PRACTICE, PRACTICE_CONTRACT, PRACTICE_FILL_POLICY, PracticeClock

DEFAULT_FILL_POLICY = "BAR_NEXT_BAR_WORST_CASE_V1"

ALLOWED_ORDER_TYPES = frozenset({"MARKET", "LIMIT", "STOP", "STOP_LIMIT"})
ALLOWED_SIDES = frozenset({"BUY", "SELL"})
GAP_POLICIES = frozenset({"REJECT", "PAUSE", "SKIP_WITH_WARNING"})


@dataclass(slots=True)
class SimulatedOrder:
    order_id: str
    side: str
    type: str
    qty: Decimal
    eligible_after_sequence: int
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    status: str = "OPEN"
    fill_price: Decimal | None = None
    fill_sequence: int | None = None
    activated: bool = False
    oco_group: str | None = None
    reduce_only: bool = False


@dataclass(frozen=True, slots=True)
class SimulatedFill:
    order_id: str
    sequence: int
    event_time_ms: int
    side: str
    price: Decimal
    qty: Decimal
    fee: Decimal
    reason: str
    action: str = ""
    position_before: Decimal = Decimal("0")
    position_after: Decimal = Decimal("0")
    contract_multiplier: Decimal = Decimal("1")


@dataclass(frozen=True, slots=True)
class SimulationResult:
    decision_hash: str
    fill_hash: str
    ledger_hash: str
    report_hash: str
    ambiguity_count: int
    fills: list[dict]
    orders: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    ledger: dict = field(default_factory=dict)
    equity_curve: list[dict] = field(default_factory=list)


_FLAT_RECORD_FIELDS = {kind: tuple(item.name for item in fields(kind))
                       for kind in (SimulatedOrder, SimulatedFill, MarketEvent)}
_ATOMIC_RECORD_TYPES = frozenset((str, int, bool, type(None), Decimal))


def _flat_record(record):
    names = _FLAT_RECORD_FIELDS.get(type(record))
    if names is not None:
        if record_fields is not None:
            result = record_fields(record, names, Decimal)
            return asdict(record) if result is None else result
        result = {name: getattr(record, name) for name in names}
        if all(type(value) in _ATOMIC_RECORD_TYPES for value in result.values()):
            return result
    # Custom rows, subclasses and mutable values retain recursive detachment.
    return asdict(record)


StrategyFn = Callable[[tuple[MarketEvent, ...], MarketEvent], list[dict]]


@dataclass(slots=True)
class SimulationKernel(OhlcPathClock, PracticeClock):
    """The Host bar kernel. ``bar_clock`` declares how a bar is matched (ADR-BACKTEST-015 P6b, P6e3):
    ``BAR`` decides each bar once in the worst case; the Pine path clocks walk an OHLC path
    (``ohlc_path``); ``PRACTICE`` matches with the practice account model (``practice_clock``).
    The clock, like every other setting here, is fixed for the run."""
    process_orders_on_close: bool = field(default=False, kw_only=True)
    account_model: str = "LINEAR_PERP_ONE_WAY_V1"
    funding_mode: str = "OFF"
    leverage: Decimal = Decimal("1")
    host_policy_revision: str | None = None
    slippage_bps: Decimal = Decimal("1")
    taker_fee_bps: Decimal = Decimal("0")
    maker_fee_bps: Decimal = Decimal("0")
    funding_rate: Decimal = Decimal("0")
    funding_interval_ms: int = 28_800_000
    initial_balance: Decimal = Decimal("10000")
    price_tick: Decimal | None = None
    qty_step: Decimal | None = None
    min_notional: Decimal | None = None
    # ADR-DATA-002 D2h: A-share lots, costs and T+1 on a spot cash account.
    market_rules: str | None = None
    market_board: str = "MAIN"
    gap_policy: str = "REJECT"
    fill_policy: str = DEFAULT_FILL_POLICY
    execution_model_revision: str | None = None
    participation_rate: Decimal | None = None
    latency_ms: int = 0
    latency_events: int = 0
    order_end_policy: str = "CANCEL_AT_END"
    bar_path_scenario: str | None = None
    ambiguity_count: int = 0
    paused: bool = False
    fee_total: Decimal = Decimal("0")
    orders: list[SimulatedOrder] = field(default_factory=list)
    _active_orders: dict[str, SimulatedOrder] = field(default_factory=dict, init=False, repr=False)
    _active_list_id: int = field(default=0, init=False, repr=False)
    _active_count: int = field(default=-1, init=False, repr=False)

    def _live_orders(self):
        # The public list remains the authoritative history. Restore/list replacement
        # rebuilds this derived index once; normal enqueue/close updates it in place.
        if id(self.orders) != self._active_list_id or len(self.orders) != self._active_count:
            self._active_orders = {order.order_id: order for order in self.orders
                                   if order.status in {"OPEN", "PARTIAL"}}
            self._active_list_id, self._active_count = id(self.orders), len(self.orders)
        return self._active_orders.values()

    fills: list[SimulatedFill] = field(default_factory=list)
    decisions: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    equity_curve: list[dict] = field(default_factory=list)
    equity_curve_event_interval: int = 1
    equity_curve_mode: str | None = None
    scale_stream_decisions: bool = False
    capture_result_replay: bool = field(default=False, kw_only=True)
    replay_closed_bar_signals: list[dict] = field(default_factory=list, init=False)
    replay_signal_trace_complete: bool = field(default=True, init=False)
    order_policy: Callable[[SimulatedOrder, MarketEvent], bool] | None = field(default=None, repr=False)
    market_observer: Callable[[MarketEvent], None] | None = field(default=None, repr=False)
    bar_open_observer: Callable[[MarketEvent], None] | None = field(default=None, init=False, repr=False)
    # While `_match` fills an order: the market price it priced that fill from, before slippage.
    fill_market_price: Decimal | None = field(default=None, init=False, repr=False, compare=False)
    execution_reporter: Callable[[dict], None] | None = field(
        default=None,
        repr=False,
    )
    account: ContractAccount | LinearPerpetualAccountV2 = field(init=False)
    _next_order_id: int = 1
    _last_event: MarketEvent | None = None
    _next_funding_time_ms: int | None = None
    _market_event_count: int = 0
    _order_tif: dict[str, str] = field(default_factory=dict)
    _order_events: list[dict] = field(default_factory=list)
    frozen_intents: list[dict] = field(default_factory=list)
    _decision_chain_hash: str = "sha256:GENESIS"
    _decision_count: int = 0
    _record_encoder: Callable = field(default=asdict, init=False, repr=False, compare=False)
    _native_empty_hash: Callable | None = field(default=None, init=False, repr=False, compare=False)
    _specialized_bar: bool = field(default=False, init=False, repr=False, compare=False)
    _checkpoint_history: object = field(default=None, init=False, repr=False, compare=False)
    # Source event hashes shared with the cost scenarios (see build_cost_sensitivity_matrix).
    _source_digests: dict | None = field(default=None, init=False, repr=False, compare=False)
    bar_clock: str = BAR_CLOCK
    # Pine OHLC path clocks: path cursor, chart source cursor, V2 bar state (ohlc_path).
    path_sequence: int = 0
    path_level_provider: Callable | None = field(default=None, repr=False)
    source_sequence: int = 0
    source_time_ms: int | None = None
    chart_bar_count: int = 0
    _capacity_left: Decimal | None = None
    _auxiliary: list = field(default_factory=list, repr=False)
    _auxiliary_cursor: int = 0
    _active_bar: MarketEvent | None = field(default=None, repr=False)
    _observation_point: MarketEvent | None = field(default=None, repr=False)
    _pending_callbacks: list = field(default_factory=list, repr=False)
    _delivered_account_callbacks: list = field(default_factory=list, repr=False)
    _last_bar_close_ms: int | None = None
    _last_path_price: Decimal | None = None
    _callback: object = field(default=None, repr=False)
    _failed_bar: bool = field(default=False, repr=False)
    # PRACTICE clock: the practice account's candle cursor and each order's placement time.
    _practice_cursor: object = field(default=None, repr=False)
    _practice_created: dict = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if self.bar_clock not in BAR_CLOCKS and self.bar_clock != PRACTICE:
            raise MarketDatasetError("unknown bar clock", code="FIDELITY_UNSUPPORTED")
        if self.fill_policy == DEFAULT_FILL_POLICY and self.bar_clock != BAR_CLOCK:
            self.fill_policy = (PRACTICE_FILL_POLICY if self.bar_clock == PRACTICE
                                else PINE_BAR_FILL_POLICY if self.bar_clock == PINE_V2 else PATH_MODEL)
        self._init_account()
        self._check_path_clock()
        self._check_practice_clock()

    def _init_account(self) -> None:
        if self.account_model == SPOT_ACCOUNT_MODEL and (self.leverage != 1 or self.funding_mode != "OFF" or self.funding_rate != 0):
            raise MarketDatasetError("Spot cash requires leverage 1 and funding OFF", code="SPOT_ACCOUNT_CONFIG_INVALID")
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            if (
                self.participation_rate is None
                or self.participation_rate <= 0
                or self.participation_rate > 1
            ):
                raise MarketDatasetError(
                    "V2 participation rate must be in (0, 1]",
                    code="SCHEMA_UNKNOWN_FIELD",
                )
            if not self._supports_bar_path_scenario():
                raise MarketDatasetError(
                    "V2 bar path scenario is not frozen",
                    code="FIDELITY_UNSUPPORTED",
                )
        if self.market_rules is not None and (self.market_rules != A_SHARE_RULES
                                              or self.account_model != SPOT_ACCOUNT_MODEL):
            raise MarketDatasetError("A-share market rules run on spot cash accounts", code="FIDELITY_UNSUPPORTED")
        if self.account_model == ACCOUNT_MODEL_V2:
            self.account = LinearPerpetualAccountV2(
                initial_balance=self.initial_balance,
                leverage=self.leverage,
                funding_mode=self.funding_mode,
                taker_fee_bps=self.taker_fee_bps,
            )
            return
        if self.market_rules == A_SHARE_RULES:
            self.account = AShareCashAccount(board=self.market_board, quote_balance=self.initial_balance,
                                             taker_fee_bps=self.taker_fee_bps, tick=self.price_tick,
                                             min_notional=self.min_notional)
            return
        if self.account_model == SPOT_ACCOUNT_MODEL:
            self.account = SpotCashAccount(quote_balance=self.initial_balance, taker_fee_bps=self.taker_fee_bps,
                                           tick=self.price_tick, step=self.qty_step, min_notional=self.min_notional)
            return
        self.account = ContractAccount(
            quote_balance=self.initial_balance,
            taker_fee_bps=self.taker_fee_bps,
            require_mark=False,
            require_funding=False,
            tick=self.price_tick,
            step=self.qty_step,
            min_notional=self.min_notional,
            liquidation_enabled=False,
        )

    def _supports_bar_path_scenario(self):
        return self.bar_path_scenario == (PINE_BAR_PATH_SCENARIO if self.bar_clock == PINE_V2 else BAR_PATH_SCENARIO)

    @property
    def projected_position_qty(self) -> Decimal:
        pending = sum(
            (
                order.qty if order.side == "BUY" else -order.qty
                for order in self._live_orders()
                if order.type == "MARKET" and order.status in {"OPEN", "PARTIAL"}
            ),
            Decimal("0"),
        )
        return self.account.position_qty + pending

    def _opening_reserve_qty(self, order: SimulatedOrder) -> Decimal:
        from .v2_margin import opening_quantity
        return opening_quantity(self, order)

    _account_execution_receipts: dict = field(default_factory=dict)

    def snapshot(self, *, history_encoder=None) -> dict:
        if self.bar_clock == BAR_CLOCK:
            return self._bar_snapshot(history_encoder)
        if self.bar_clock == PRACTICE:
            return self._practice_snapshot(self._bar_snapshot(history_encoder))
        self._check_path_snapshot()
        return self._path_snapshot(self._bar_snapshot(history_encoder))

    def _bar_snapshot(self, history_encoder) -> dict:
        return {
            **({"account_execution_receipts": deepcopy(self._account_execution_receipts)}
               if self._account_execution_receipts else {}),
            **({"process_orders_on_close": True} if self.process_orders_on_close else {}),
            "scale_stream_decisions": self.scale_stream_decisions,
            **(
                {
                    "execution_model_revision": self.execution_model_revision,
                    "participation_rate": str(self.participation_rate),
                    "order_end_policy": self.order_end_policy,
                    "bar_path_scenario": self.bar_path_scenario,
                    "order_tif": dict(self._order_tif),
                    "order_events": list(self._order_events),
                    "frozen_intents": list(self.frozen_intents),
                    "decision_chain_hash": self._decision_chain_hash,
                    "decision_count": self._decision_count,
                    "equity_curve_event_interval": self.equity_curve_event_interval,
                    "equity_curve_mode": self.equity_curve_mode,
                    "fill_source_events": [
                        {
                            "sequence": event.sequence,
                            "event_time_ms": event.event_time_ms,
                            "role": event.role,
                            "payload": dict(event.payload),
                        }
                        for event in self._fill_source_events
                    ],
                }
                if self.execution_model_revision == EXECUTION_REALISM_V2
                else {}
            ),
            **(
                {
                    "decision_chain_hash": self._decision_chain_hash,
                    "decision_count": self._decision_count,
                    "equity_curve_event_interval": self.equity_curve_event_interval,
                    "equity_curve_mode": self.equity_curve_mode,
                }
                if self.scale_stream_decisions
                and self.execution_model_revision != EXECUTION_REALISM_V2
                else {}
            ),
            **(
                {"host_policy_revision": self.host_policy_revision}
                if self.host_policy_revision is not None
                else {}
            ),
            **({"market_rules": self.market_rules} if self.market_rules is not None else {}),
            **(
                {
                    "account_model": self.account_model,
                    "funding_mode": self.funding_mode,
                    "leverage": str(self.leverage),
                    "market_event_count": self._market_event_count,
                }
                if isinstance(self.account, (LinearPerpetualAccountV2, SpotCashAccount))
                else {}
            ),
            "slippage_bps": str(self.slippage_bps),
            "taker_fee_bps": str(self.taker_fee_bps),
            "maker_fee_bps": str(self.maker_fee_bps),
            "funding_rate": str(self.funding_rate),
            "funding_interval_ms": self.funding_interval_ms,
            "next_funding_time_ms": self._next_funding_time_ms,
            "gap_policy": self.gap_policy,
            "market_event_count": self._market_event_count,
            "ambiguity_count": self.ambiguity_count,
            "paused": self.paused,
            "fee_total": str(self.fee_total),
            "orders": ([self._record_encoder(order) for order in self.orders]
                       if history_encoder is None else history_encoder("orders", self.orders)),
            "fills": ([self._record_encoder(fill) for fill in self.fills]
                      if history_encoder is None else history_encoder("fills", self.fills)),
            "decisions": list(self.decisions),
            **({
                "replay_closed_bar_signals": list(self.replay_closed_bar_signals),
                "replay_signal_trace_complete": self.replay_signal_trace_complete,
            } if self.capture_result_replay else {}),
            "rejected": list(self.rejected),
            "equity_curve": list(self.equity_curve),
            "account": self.account.snapshot(),
            "next_order_id": self._next_order_id,
            "last_event": (
                None
                if self._last_event is None
                else {
                    "sequence": self._last_event.sequence,
                    "event_time_ms": self._last_event.event_time_ms,
                    "role": self._last_event.role,
                    "payload": dict(self._last_event.payload),
                }
            ),
        }

    def restore(self, payload: Mapping[str, object]) -> None:
        if self.bar_clock == PINE_V2:
            self._restore_v2(payload)
        elif self.bar_clock == PINE_CHART:
            self._restore_chart(payload)
        elif self.bar_clock == PINE_PATH:
            self._restore_path(payload)
        elif self.bar_clock == PRACTICE:
            self._restore_practice(payload)
        else:
            self._restore_bar(payload)

    def _restore_bar(self, payload: Mapping[str, object]) -> None:
        if payload.get("pine_bar_path") is not None and self.bar_clock not in PATH_CLOCKS:
            raise MarketDatasetError("Pine BAR path requires its own matcher", code="CHECKPOINT_CORRUPT")
        if payload.get("practice_path") is not None and self.bar_clock != PRACTICE:
            raise MarketDatasetError("a practice path checkpoint requires the practice clock", code="CHECKPOINT_CORRUPT")
        if bool(payload.get("process_orders_on_close")) != self.process_orders_on_close:
            raise MarketDatasetError("closing-tick checkpoint identity changed", code="CHECKPOINT_CORRUPT")
        if bool(payload.get("scale_stream_decisions") or False) != bool(
            self.scale_stream_decisions
        ):
            raise MarketDatasetError(
                "decision stream checkpoint identity changed",
                code="CHECKPOINT_CORRUPT",
            )
        if payload.get("equity_curve_mode") != self.equity_curve_mode:
            raise MarketDatasetError(
                "equity curve checkpoint identity changed", code="CHECKPOINT_CORRUPT"
            )
        if payload.get("execution_model_revision") != self.execution_model_revision:
            raise MarketDatasetError(
                "execution model checkpoint identity changed",
                code="CHECKPOINT_CORRUPT",
            )
        if payload.get("host_policy_revision") != self.host_policy_revision:
            raise MarketDatasetError(
                "Host policy checkpoint identity changed", code="CHECKPOINT_CORRUPT"
            )
        if payload.get("market_rules") != self.market_rules:
            raise MarketDatasetError(
                "market rules checkpoint identity changed", code="CHECKPOINT_CORRUPT"
            )
        if (
            str(payload.get("account_model") or "LINEAR_PERP_ONE_WAY_V1")
            != self.account_model
        ):
            raise MarketDatasetError(
                "account model checkpoint identity changed", code="CHECKPOINT_CORRUPT"
            )
        self.slippage_bps = Decimal(
            str(payload.get("slippage_bps") or self.slippage_bps)
        )
        self.taker_fee_bps = Decimal(str(payload.get("taker_fee_bps") or "0"))
        self.maker_fee_bps = Decimal(str(payload.get("maker_fee_bps") or "0"))
        self.funding_rate = Decimal(str(payload.get("funding_rate") or "0"))
        self.funding_interval_ms = int(payload.get("funding_interval_ms") or 28_800_000)
        self._next_funding_time_ms = (
            None
            if payload.get("next_funding_time_ms") is None
            else int(payload["next_funding_time_ms"])
        )
        self.gap_policy = str(payload.get("gap_policy") or self.gap_policy)
        self.ambiguity_count = int(payload["ambiguity_count"])
        self.paused = bool(payload.get("paused") or False)
        self.fee_total = Decimal(str(payload.get("fee_total") or "0"))
        self.orders = [_order_from_mapping(item) for item in payload["orders"]]  # type: ignore[union-attr]
        self.fills = [
            SimulatedFill(
                order_id=str(item["order_id"]),
                sequence=int(item["sequence"]),
                event_time_ms=int(item.get("event_time_ms") or 0),
                side=str(
                    item.get("side") or _order_side(self.orders, str(item["order_id"]))
                ),
                price=Decimal(str(item["price"])),
                qty=Decimal(str(item["qty"])),
                fee=Decimal(str("0" if item.get("fee") is None else item["fee"])),
                reason=str(item["reason"]),
                contract_multiplier=Decimal(str(item.get("contract_multiplier", "1"))),
                action=str(item.get("action") or ""),
                position_before=Decimal(
                    str(
                        "0"
                        if item.get("position_before") is None
                        else item["position_before"]
                    )
                ),
                position_after=Decimal(
                    str(
                        "0"
                        if item.get("position_after") is None
                        else item["position_after"]
                    )
                ),
            )
            for item in payload["fills"]  # type: ignore[union-attr]
        ]
        self.decisions = list(payload["decisions"])  # type: ignore[arg-type]
        if self.capture_result_replay:
            self.replay_closed_bar_signals = [dict(item) for item in payload.get("replay_closed_bar_signals") or []]
            self.replay_signal_trace_complete = payload.get("replay_signal_trace_complete") is True
        self.rejected = list(payload.get("rejected") or [])  # type: ignore[arg-type]
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            self._order_tif = {
                str(key): str(value)
                for key, value in dict(payload.get("order_tif") or {}).items()
            }
            self._order_events = list(payload.get("order_events") or [])  # type: ignore[arg-type]
            self.frozen_intents = list(payload.get("frozen_intents") or [])  # type: ignore[arg-type]
            self._decision_chain_hash = str(
                payload.get("decision_chain_hash") or "sha256:GENESIS"
            )
            self._decision_count = int(payload.get("decision_count") or 0)
            self._fill_source_events = [
                MarketEvent(
                    sequence=int(item["sequence"]),
                    event_time_ms=int(item["event_time_ms"]),
                    role=str(item["role"]),
                    payload=dict(item["payload"]),  # type: ignore[arg-type]
                )
                for item in payload.get("fill_source_events") or []  # type: ignore[union-attr]
            ]
        elif self.scale_stream_decisions:
            self._decision_chain_hash = str(
                payload.get("decision_chain_hash") or "sha256:GENESIS"
            )
            self._decision_count = int(payload.get("decision_count") or 0)
            self.equity_curve_event_interval = int(
                payload.get("equity_curve_event_interval") or 1
            )
        self.equity_curve = list(payload.get("equity_curve") or [])  # type: ignore[arg-type]
        account = payload.get("account")
        if isinstance(account, Mapping):
            self.account.restore(account)
        self._next_order_id = int(payload["next_order_id"])
        self._market_event_count = int(payload.get("market_event_count") or 0)
        last_event = payload.get("last_event")
        self._last_event = (
            None
            if not isinstance(last_event, Mapping)
            else MarketEvent(
                sequence=int(last_event["sequence"]),
                event_time_ms=int(last_event["event_time_ms"]),
                role=str(last_event["role"]),
                payload=dict(last_event["payload"]),  # type: ignore[arg-type]
            )
        )

        restore_account_executions(self, payload)

    def run(
        self,
        events: Iterable[MarketEvent],
        strategy: StrategyFn,
        *,
        warmup_events: int = 0,
        finalize: bool = False,
        checkpoint_callback: Callable[[MarketEvent], None] | None = None,
        close_callback=None,
        **clock_options,
    ) -> SimulationResult:
        if self.bar_clock == PINE_PATH:
            raise MarketDatasetError("Pine BAR path requires its explicit execution clock", code="FIDELITY_UNSUPPORTED")
        if self.bar_clock == PRACTICE:
            if clock_options or close_callback is not None:
                raise TypeError("the practice clock takes no strategy callbacks or closing ticks")
            self._run_practice(events, strategy, warmup_events=warmup_events, finalize=finalize,
                               checkpoint_callback=checkpoint_callback)
            return self.result()
        if self.bar_clock != BAR_CLOCK:
            # Chart clocks take strategy callbacks; a closing-tick handler is not one of them.
            if close_callback is not None:
                clock_options["close_callback"] = close_callback
            run = self._run_v2_clock if self.bar_clock == PINE_V2 else self._run_chart_clock
            return run(events, strategy, warmup_events=warmup_events, finalize=finalize,
                       checkpoint_callback=checkpoint_callback, **clock_options)
        if clock_options:
            raise TypeError(f"the BAR clock takes no {', '.join(sorted(clock_options))}")
        self._execute_bar_batch(events, strategy, warmup_events=warmup_events, finalize=finalize,
                                checkpoint_callback=checkpoint_callback, close_callback=close_callback)
        return self.result()

    def advance(
        self,
        events: Iterable[MarketEvent],
        strategy: StrategyFn,
        *,
        warmup_events: int = 0,
        checkpoint_callback: Callable[[MarketEvent], None] | None = None,
        close_callback=None,
    ) -> None:
        """Process a continuation without ending orders or building a full report.

        The host owns input identity, continuity, persistence and publication. This
        primitive only preserves the existing BAR event order across batches. A
        final run((), ..., finalize=True) keeps the historical finishing contract.
        Other execution clocks must opt in through their own qualified path.
        """
        if type(self) is not SimulationKernel or self.bar_clock not in {BAR_CLOCK, PRACTICE}:
            raise MarketDatasetError("This execution clock has no qualified BAR continuation", code="FIDELITY_UNSUPPORTED")
        if self.bar_clock == PRACTICE:
            if close_callback is not None:
                raise TypeError("the practice clock takes no closing ticks")
            self._run_practice(events, strategy, warmup_events=warmup_events, finalize=False,
                               checkpoint_callback=checkpoint_callback, finish_batch=False)
            return
        self._execute_bar_batch(events, strategy, warmup_events=warmup_events, finalize=False,
                                checkpoint_callback=checkpoint_callback, close_callback=close_callback, finish_batch=False)

    def _execute_bar_batch(self, events, strategy, *, warmup_events, finalize, checkpoint_callback,
                           close_callback, finish_batch=True):
        if self.process_orders_on_close and close_callback is None:
            raise MarketDatasetError("closing-tick handler is required", code="FIDELITY_UNSUPPORTED")
        loop = (self._run_plain_bars if self._specialized_bar and not self.process_orders_on_close
                and type(self) is SimulationKernel and self.bar_clock == BAR_CLOCK and type(self.account) is ContractAccount
                and self.funding_rate == 0 and warmup_events == 0 and self.market_observer is None
                and self.bar_open_observer is None else self._run_events)
        loop(events, strategy, warmup_events=warmup_events,
                         finalize=finalize, checkpoint_callback=checkpoint_callback, finish_batch=finish_batch,
                         **({"close_callback": close_callback} if close_callback is not None else {}))

    def _run_plain_bars(self, events, strategy, *, warmup_events, finalize, checkpoint_callback, finish_batch=True):
        # Host-owned BAR runs select this lane once. Matching, accounting,
        # decisions and control/checkpoint callbacks retain their original order.
        from itertools import chain
        iterator = iter(events)
        accept, match = self._accept_event, self._match
        record, enqueue, equity = self._record_decision, self._enqueue_many, self._record_equity
        account = self.account
        for event in iterator:
            if self.paused:
                break
            if (event.role != "BARS" or self.account is not account or self.funding_rate != 0
                    or self.market_observer is not None or self.bar_open_observer is not None):
                self._run_events(chain((event,), iterator), strategy, warmup_events=0,
                                 finalize=finalize, checkpoint_callback=checkpoint_callback, finish_batch=finish_batch)
                return
            if not accept(event):
                continue
            self._market_event_count += 1
            close = _bar_decimal(event, "close")
            account.mark = close
            match(event)
            self.fill_market_price = None
            account.mark = close
            intents = strategy((event,), event)
            for plan in decision_plans(intents):
                record(plan, event)
                enqueue(plan, current_sequence=event.sequence)
            equity(event)
            if checkpoint_callback is not None:
                checkpoint_callback(event)
        if finish_batch:
            self._append_terminal_curve_point()
            if finalize:
                self.finalize_orders()

    def _run_events(
        self,
        events: Iterable[MarketEvent],
        strategy: StrategyFn,
        *,
        warmup_events: int = 0,
        finalize: bool = False,
        checkpoint_callback: Callable[[MarketEvent], None] | None = None,
        close_callback=None,
        finish_batch: bool = True,
    ) -> None:
        for event in events:
            if self.paused:
                break
            if not self._accept_event(event):
                continue
            if event.role in {"INSTRUMENT_RULES", "MARK_INDEX", "FUNDING"}:
                if event.role == "FUNDING" and self.market_observer is not None:
                    self.market_observer(event)  # Open the session before its first funding debit/credit.
                self.account.apply(event)
                publish_account_liquidation(self)
                if self.market_observer is not None:
                    self.market_observer(event)
                if checkpoint_callback is not None:
                    checkpoint_callback(event)
                continue
            if event.role != "BARS":
                raise MarketDatasetError(
                    "BAR kernel received unsupported role", code="FIDELITY_MISLABEL"
                )
            self._market_event_count += 1
            market_event = (
                MarketEvent(
                    sequence=self._market_event_count,
                    event_time_ms=event.event_time_ms,
                    role=event.role,
                    payload=event.payload,
                )
                if isinstance(self.account, LinearPerpetualAccountV2)
                else event
            )
            account_v2 = isinstance(self.account, LinearPerpetualAccountV2)
            observer = self.market_observer
            bar_open = self.bar_open_observer
            if account_v2:
                self.account.validate_ready()
            else:
                close = _bar_decimal(event, "close")
                # Risk windows open, and fixed funding is checked, at the last price known before
                # this bar: the previous close, or this bar's open on the first bar.
                before = self.account.mark if self.account.mark is not None else _bar_decimal(event, "open")
                self.account.mark = before if bar_open is not None else close
            if bar_open is not None:
                bar_open(market_event)
                if not account_v2:
                    self.account.mark = close
            funding_due = self._next_funding_time_ms
            if self.funding_rate != 0:
                self._apply_funding(market_event)
            if observer is not None and funding_due is not None and self._next_funding_time_ms != funding_due:
                # Risk sees a fixed funding payment before this bar's orders match.
                if not account_v2:
                    self.account.mark = before
                observer(market_event)
                if not account_v2:
                    self.account.mark = close
            self._match(market_event)
            self.fill_market_price = None
            if not account_v2:
                self.account.mark = close
            # Working orders have settled before risk sees the bar's close.
            if observer is not None:
                observer(market_event)
            intents = strategy((market_event,), market_event)
            if self._market_event_count <= warmup_events:
                intents = []
            for plan in decision_plans(intents):
                self._record_decision(plan, market_event)
                self._enqueue_many(plan, current_sequence=market_event.sequence - (1 if self.process_orders_on_close else 0))
            if self.process_orders_on_close:
                close_callback(market_event, market_event.sequence)
            self._record_equity(market_event)
            if checkpoint_callback is not None:
                checkpoint_callback(event)
        if finish_batch:
            self._append_terminal_curve_point()
            if finalize:
                self.finalize_orders()

    def _record_decision(self, intents, market_event):
        if ((self.execution_model_revision == EXECUTION_REALISM_V2 or self.scale_stream_decisions)
                and type(intents) is list and not intents
                and type(market_event.sequence) is int and type(market_event.event_time_ms) is int
                and type(self._decision_chain_hash) is str):
            digest = (self._native_empty_hash(self._decision_chain_hash, market_event.sequence,
                      market_event.event_time_ms, hashlib.sha256) if self._native_empty_hash is not None else None)
            self._decision_chain_hash = digest if digest is not None else _empty_decision_hash(
                self._decision_chain_hash, market_event.sequence, market_event.event_time_ms)
            self._decision_count += 1
            return
        decision = _decision_record(
            intents,
            sequence=market_event.sequence,
            watermark_ms=market_event.event_time_ms,
        )
        if self.capture_result_replay and self.replay_signal_trace_complete:
            self.replay_signal_trace_complete = record_result_replay_signal(
                self.replay_closed_bar_signals, decision, market_event, market_event.sequence,
            )
        if (
            self.execution_model_revision == EXECUTION_REALISM_V2
            or self.scale_stream_decisions
        ):
            self._decision_chain_hash = "sha256:" + sha256_hex(
                {"previous": self._decision_chain_hash, "decision": decision}
            )
            self._decision_count += 1
        else:
            self.decisions.append(decision)
        if self.execution_model_revision == EXECUTION_REALISM_V2 and intents:
            self.frozen_intents.append(
                {
                    "sequence": market_event.sequence,
                    "intents": [dict(intent) for intent in intents],
                }
            )

    def _record_equity(self, market_event):
        # Do not build valuations/strings for samples that the selected policy
        # discards. Account/risk updates still execute for every source event.
        if (self.equity_curve_mode != "UTC_DAILY_CLOSE_V1"
                and (self.scale_stream_decisions or self.execution_model_revision == EXECUTION_REALISM_V2)
                and self._market_event_count != 1
                and self.equity_curve_event_interval > 1
                and self._market_event_count % self.equity_curve_event_interval != 0):
            return
        curve_point = {
            "sequence": market_event.sequence,
            "event_time_ms": market_event.event_time_ms,
            "equity": str(self.account.equity()),
            "position_qty": str(self.account.position_qty),
        }
        if isinstance(self.account, LinearPerpetualAccountV2):
            curve_point.update(
                {
                    "wallet_balance": str(self.account.quote_balance),
                    "available_balance": str(self.account.available_balance()),
                }
            )
        if self.equity_curve_mode == "UTC_DAILY_CLOSE_V1":
            self._record_equity_point(curve_point)
        elif self.scale_stream_decisions or self.execution_model_revision == EXECUTION_REALISM_V2:
            if (
                self._market_event_count == 1
                or self.equity_curve_event_interval <= 1
                or self._market_event_count % self.equity_curve_event_interval == 0
            ):
                self._record_equity_point(curve_point)
        else:
            self._record_equity_point(curve_point)

    def _append_terminal_curve_point(self) -> None:
        if (
            self.execution_model_revision != EXECUTION_REALISM_V2
            or self._last_event is None
            or self._last_event.role != "BARS"
            or (
                self.equity_curve
                and self.equity_curve[-1]["sequence"] == self._last_event.sequence
            )
        ):
            return
        point = {
            "sequence": self._last_event.sequence,
            "event_time_ms": self._last_event.event_time_ms,
            "equity": str(self.account.equity()),
            "position_qty": str(self.account.position_qty),
        }
        if isinstance(self.account, LinearPerpetualAccountV2):
            point.update(
                {
                    "wallet_balance": str(self.account.quote_balance),
                    "available_balance": str(self.account.available_balance()),
                }
            )
        self._record_equity_point(point)

    def _record_equity_point(self, point: dict) -> None:
        if self.equity_curve and self.equity_curve[-1] == point:
            return
        if (
            self.equity_curve_mode == "UTC_DAILY_CLOSE_V1"
            and self.equity_curve
            and int(self.equity_curve[-1]["event_time_ms"]) // 86_400_000
            == int(point["event_time_ms"]) // 86_400_000
        ):
            self.equity_curve[-1] = point
            return
        self.equity_curve.append(point)

    def finalize_orders(self) -> None:
        for order in list(self._live_orders()):
            if order.status in {"OPEN", "PARTIAL"}:
                if (
                    self.execution_model_revision == EXECUTION_REALISM_V2
                    and self.order_end_policy == "KEEP_OPEN"
                ):
                    continue
                order.status = (
                    "CANCELLED"
                    if self.execution_model_revision == EXECUTION_REALISM_V2
                    else "CANCELLED_EOF"
                )
                self._lifecycle(order, order.status, reason="END_OF_RANGE")
                if isinstance(self.account, LinearPerpetualAccountV2):
                    self.account.release_order_margin(order.order_id)

    def _financial_result(self):
        fills = [self._record_encoder(fill) for fill in self.fills]
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            for fill, event in zip(fills, self._fill_source_events, strict=True):
                fill.update(source_event_trace(event, source_kind="BAR", digests=self._source_digests))
        enrich_account_executions(self, fills)
        account = self.account.snapshot()
        account["equity"] = str(self.account.equity())
        account["initial_balance"] = str(self.initial_balance)
        ledger = {
            "fill_count": len(self.fills),
            "notional": str(
                sum((fill.price * fill.qty for fill in self.fills), Decimal("0"))
            ),
            "fee_total": str(self.fee_total),
            "ambiguity_count": self.ambiguity_count,
            "account": account,
            "account_hash": self.account.ledger_hash(),
            "open_order_count": sum(
                order.status in {"OPEN", "PARTIAL"} for order in self.orders
            ),
        }
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            ledger["order_events"] = list(self._order_events)
            ledger["decision_count"] = self._decision_count
        if self.bar_clock == PINE_V2:
            return self._v2_financial_result(fills, ledger)
        return fills, ledger

    def result(self) -> SimulationResult:
        fills, ledger = self._financial_result()
        orders = [_wire_order(order) for order in self.orders]
        fill_hash, ledger_hash, report_hash = result_hashes(
            fills, ledger, {"fidelity_mode": "BAR_APPROX", "report_label": "APPROXIMATE"},
        )
        result = SimulationResult(
            decision_hash=(
                self._decision_chain_hash
                if self.execution_model_revision == EXECUTION_REALISM_V2
                or self.scale_stream_decisions
                else sha256_hex(self.decisions)
            ),
            fill_hash=fill_hash,
            ledger_hash=ledger_hash,
            report_hash=report_hash,
            ambiguity_count=self.ambiguity_count,
            fills=fills,
            orders=orders,
            rejected=list(self.rejected),
            ledger=ledger,
            equity_curve=list(self.equity_curve),
        )
        if self.bar_clock == PRACTICE:
            return replace(result, report_hash="sha256:" + sha256_hex({
                "parent": result.report_hash, "path_contract": PRACTICE_CONTRACT, "fill_policy": PRACTICE_FILL_POLICY}))
        return result if self.bar_clock == BAR_CLOCK else self._path_result(result)

    def _accept_event(self, event: MarketEvent) -> bool:
        previous = self._last_event
        self._last_event = event
        if previous is None:
            return True
        if int(event.event_time_ms) < int(previous.event_time_ms):
            raise MarketDatasetError(
                "bar time went backwards", code="DATA_GAP_REJECTED"
            )
        if int(event.sequence) == int(previous.sequence) + 1:
            return True
        if self.gap_policy not in GAP_POLICIES:
            raise MarketDatasetError("unknown gap policy", code="SCHEMA_UNKNOWN_FIELD")
        if self.gap_policy == "REJECT":
            raise MarketDatasetError("bar sequence gap", code="DATA_GAP_REJECTED")
        if self.gap_policy == "PAUSE":
            self.paused = True
            self._last_event = previous
            return False
        self.ambiguity_count += 1
        return True

    def _enqueue_many(
        self,
        intents: list[dict],
        *,
        current_sequence: int,
    ) -> None:
        if not intents:
            return
        if isinstance(intents, (list, tuple)) and len(intents) == 1:
            # Only a pair of intents can form an implicit OCO group.
            self._enqueue(execution_intent(intents[0]), current_sequence=current_sequence)
            return
        normalized = [execution_intent(intent) for intent in intents]
        limits = [
            item
            for item in normalized
            if item.get("type") == "LIMIT" and not item.get("oco_group")
        ]
        stops = [
            item
            for item in normalized
            if item.get("type") == "STOP" and not item.get("oco_group")
        ]
        if len(limits) == 1 and len(stops) == 1:
            limit = limits[0]
            stop = stops[0]
            if limit.get("side") == stop.get("side") and str(limit.get("qty")) == str(
                stop.get("qty")
            ):
                group = f"oco-{current_sequence}-{self._next_order_id}"
                limit["oco_group"] = group
                stop["oco_group"] = group
        for intent in normalized:
            self._enqueue(intent, current_sequence=current_sequence)

    def _enqueue(self, intent: Mapping[str, object], *, current_sequence: int) -> None:
        if self.bar_clock == PRACTICE:
            self._practice_enqueue(intent, current_sequence=current_sequence)
            return
        self._live_orders()
        current_price = (
            None
            if self._last_event is None
            else _bar_decimal(self._last_event, "close")
        )
        price_tick = self.price_tick
        qty_step = self.qty_step
        min_notional = self.min_notional
        if isinstance(self.account, (LinearPerpetualAccountV2, AShareCashAccount)):
            price_tick = self.account.tick
            qty_step = self.account.step
            min_notional = self.account.min_notional
        reason = reject_intent(
            intent,
            current_price=current_price,
            price_tick=price_tick,
            qty_step=qty_step,
            min_notional=min_notional,
            contract_multiplier=getattr(self.account, "multiplier", Decimal("1")),
            min_quantity=getattr(self.account, "min_quantity", None),
            max_quantity=getattr(self.account, "max_quantity", None),
            allow_reduce_only_below_min_notional=(
                self.host_policy_revision is not None
            ),
            allow_ioc=self.execution_model_revision == EXECUTION_REALISM_V2,
        )
        if reason is None and isinstance(self.account, AShareCashAccount):
            reason = self.account.quantity_reason(str(intent["side"]), Decimal(str(intent["qty"])))
        if reason is None and isinstance(self.account, SpotCashAccount):
            reason = reserved_spot_order_reason(
                self.account, intent, self._live_orders(), current_price, max(self.taker_fee_bps, self.maker_fee_bps),
                day=None if self._last_event is None else session_day(self._last_event.event_time_ms))
        if reason is not None:
            rejected = {
                "accepted": False,
                "reason": reason,
                "sequence": current_sequence,
                "intent": dict(intent),
            }
            self.rejected.append(rejected)
            self._rejected_lifecycle(rejected)
            if self.execution_reporter is not None:
                self.execution_reporter(rejected)
            return
        order = SimulatedOrder(
            order_id=f"ord-{self._next_order_id}",
            side=str(intent["side"]),
            type=str(intent["type"]),
            qty=Decimal(str(intent["qty"])),
            limit_price=_optional_decimal(intent.get("limit_price")),
            stop_price=_optional_decimal(intent.get("stop_price")),
            eligible_after_sequence=current_sequence + 1,
            oco_group=(
                None
                if not str(intent.get("oco_group") or "").strip()
                else str(intent["oco_group"])
            ),
            reduce_only=bool(intent.get("reduce_only") or False),
        )
        self.orders.append(order)
        self._active_orders[order.order_id] = order
        self._active_count = len(self.orders)
        self._order_tif[order.order_id] = str(intent.get("tif") or "GTC").upper()
        self._lifecycle(order, "NEW")
        if isinstance(self.account, LinearPerpetualAccountV2):
            reference = (
                current_price if current_price is not None else self.account.mark
            )
            assert reference is not None
            fee_bps = (
                self.maker_fee_bps
                if order.type in {"LIMIT", "STOP_LIMIT"}
                else self.taker_fee_bps
            )
            try:
                self.account.reserve_order_margin(
                    order_id=order.order_id,
                    qty=self._opening_reserve_qty(order),
                    reference_price=reference,
                    estimated_fee=self._execution_fee(reference, order.qty, fee_bps),
                )
            except MarketDatasetError as exc:
                self.orders.pop()
                self._active_orders.pop(order.order_id, None)
                self._active_count = len(self.orders)
                self._order_tif.pop(order.order_id, None)
                rejected = {
                    "accepted": False,
                    "reason": exc.code,
                    "sequence": current_sequence,
                    "intent": dict(intent),
                }
                self.rejected.append(rejected)
                self._rejected_lifecycle(rejected, order_id=order.order_id)
                if self.execution_reporter is not None:
                    self.execution_reporter(rejected)
                return
        if self.execution_reporter is not None:
            self.execution_reporter(
                {
                    "accepted": True,
                    "sequence": current_sequence,
                    "order": _wire_order(order),
                    **({"client_tag": intent["client_tag"]} if "client_tag" in intent else {}),
                }
            )
        self._lifecycle(order, "ACCEPTED")
        self._lifecycle(order, "OPEN")
        self._next_order_id += 1

    def _match(self, event: MarketEvent, *, _prices=None) -> None:
        active = self._live_orders()
        if not active:
            return
        if isinstance(self.account, LinearPerpetualAccountV2):
            reprice(self, event)
        bar = event.payload
        open_orders = [
            order
            for order in active
            if order.status in {"OPEN", "PARTIAL"}
            and order.eligible_after_sequence <= event.sequence
        ]
        if self.order_policy is not None:
            open_orders = [order for order in open_orders if self.order_policy(order, event)]
        if not open_orders:
            return
        remaining_capacity = (
            (Decimal(str(bar.get("volume") or "0")) if _prices is None else _prices("volume")) * self.participation_rate
            if self.execution_model_revision == EXECUTION_REALISM_V2
            else None
        )
        high = Decimal(str(bar["high"])) if _prices is None else _prices("high")
        low = Decimal(str(bar["low"])) if _prices is None else _prices("low")
        open_ = Decimal(str(bar["open"])) if _prices is None else _prices("open")
        # A lone order cannot conflict with a sibling in this bar. Keep the
        # common matching loop below for capacity, callbacks and IOC expiry.
        ambiguous_groups = ()
        if len(open_orders) > 1:
            stop_hits = [
                order for order in open_orders
                if order.type == "STOP" and _stop_hit(order, high, low)
            ]
            target_hits = [
                order for order in open_orders
                if order.type == "LIMIT" and _limit_hit(order, high, low)
            ]
            ambiguous_groups = {
                order.oco_group for order in stop_hits if order.oco_group is not None
            } & {order.oco_group for order in target_hits if order.oco_group is not None}
        for group in sorted(ambiguous_groups):
            self.ambiguity_count += 1
            for order in stop_hits:
                if order.oco_group == group and order.status in {"OPEN", "PARTIAL"}:
                    if self.order_policy is not None and not self.order_policy(order, event):
                        continue
                    self.fill_market_price = _stop_market_price(order, open_)
                    used = self._fill(
                        order,
                        event.sequence,
                        _adverse_stop_fill_price(order, open_, self.slippage_bps),
                        "WORST_CASE_STOP",
                        remaining_capacity,
                    )
                    if remaining_capacity is not None:
                        remaining_capacity -= used
        for order in open_orders:
            if self.order_policy is not None and not self.order_policy(order, event):
                continue
            if order.status not in {"OPEN", "PARTIAL"}:
                continue
            if remaining_capacity is not None and remaining_capacity <= 0:
                break
            used = Decimal("0")
            if order.type == "MARKET":
                slip = open_ * self.slippage_bps / Decimal("10000")
                price = open_ + slip if order.side == "BUY" else open_ - slip
                self.fill_market_price = open_
                used = self._fill(
                    order, event.sequence, price, "NEXT_BAR_OPEN", remaining_capacity
                )
            elif order.type == "LIMIT" and _limit_hit(order, high, low):
                assert order.limit_price is not None
                self.fill_market_price = open_ if _limit_gapped(order, open_) else order.limit_price
                used = self._fill(
                    order,
                    event.sequence,
                    order.limit_price,
                    "LIMIT_THROUGH" if _limit_gapped(order, open_) else "LIMIT_TOUCH",
                    remaining_capacity,
                )
            elif order.type == "STOP_LIMIT":
                was_active = order.activated
                if not order.activated and _stop_hit(order, high, low):
                    order.activated = True
                if order.activated and _limit_hit(order, high, low):
                    assert order.limit_price is not None
                    if was_active:
                        gapped = _limit_gapped(order, open_)
                        self.fill_market_price = open_ if gapped else order.limit_price
                    else:
                        # Activated in this bar: the market reached the stop (or opened past it),
                        # then traded at or better than the limit.
                        assert order.stop_price is not None
                        if order.side == "BUY":
                            self.fill_market_price = min(max(open_, order.stop_price), order.limit_price)
                        else:
                            self.fill_market_price = max(min(open_, order.stop_price), order.limit_price)
                    used = self._fill(
                        order,
                        event.sequence,
                        order.limit_price,
                        "LIMIT_THROUGH" if _limit_gapped(order, open_) else "LIMIT_TOUCH",
                        remaining_capacity,
                    )
            elif order.type == "STOP" and _stop_hit(order, high, low):
                self.fill_market_price = _stop_market_price(order, open_)
                used = self._fill(
                    order,
                    event.sequence,
                    _adverse_stop_fill_price(order, open_, self.slippage_bps),
                    "STOP_TRIGGER",
                    remaining_capacity,
                )
            if remaining_capacity is not None:
                remaining_capacity -= used
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            for order in open_orders:
                if self._order_tif.get(order.order_id) == "IOC" and order.status in {
                    "OPEN",
                    "PARTIAL",
                }:
                    order.status = "EXPIRED"
                    self._lifecycle(order, "EXPIRED", reason="IOC_REMAINDER")
                    if isinstance(self.account, LinearPerpetualAccountV2):
                        self.account.release_order_margin(order.order_id)

    def _fill(
        self,
        order: SimulatedOrder,
        sequence: int,
        price: Decimal,
        reason: str,
        capacity: Decimal | None = None,
    ) -> Decimal:
        self._live_orders()
        fill_qty = order.qty if capacity is None else min(order.qty, capacity)
        if fill_qty <= 0:
            return Decimal("0")
        if order.reduce_only:
            reducible = (
                max(self.account.position_qty, Decimal("0"))
                if order.side == "SELL"
                else max(-self.account.position_qty, Decimal("0"))
            )
            fill_qty = min(fill_qty, reducible)
            if fill_qty <= 0:
                order.status = (
                    "CANCELLED"
                    if self.execution_model_revision == EXECUTION_REALISM_V2
                    else "CANCELLED_REDUCE_ONLY"
                )
                self._lifecycle(order, order.status, reason="REDUCE_ONLY_ZERO")
                if isinstance(self.account, LinearPerpetualAccountV2):
                    self.account.release_order_margin(order.order_id)
                return Decimal("0")
        a_share = isinstance(self.account, AShareCashAccount)
        day = session_day(self._last_event.event_time_ms) if a_share and self._last_event is not None else None
        if a_share:
            # Holdings stay in the board's steps: a partial fill rounds down to a whole step.
            fill_qty -= fill_qty % self.account.step
            # T+1: a sell the holding covers but today's buys are part of stays open until the next trading day;
            # one larger than the holding is refused below.
            if fill_qty <= 0 or (order.side == "SELL"
                                 and self.account.sellable(day) < fill_qty <= self.account.position_qty):
                return Decimal("0")
        else:
            step = self.account.step if isinstance(self.account, LinearPerpetualAccountV2) else self.qty_step
            # Only a part that capacity cut short is rounded; the whole order, or a close of the
            # whole position, fills as admitted even after the step changed.
            if (step is not None and fill_qty < order.qty
                    and not (order.reduce_only and fill_qty == reducible)
                    and (remainder := fill_qty % step)):
                fill_qty -= remainder
                if fill_qty == 0:
                    return fill_qty
        if isinstance(self.account, LinearPerpetualAccountV2):
            reprice(self, execution_price=price)
        if order.status not in {"OPEN", "PARTIAL"}:
            return Decimal("0")
        fee_bps = self.maker_fee_bps if reason in {"LIMIT_TOUCH"} else self.taker_fee_bps
        fee = (self.account.fill_fee(side=order.side, price=price, qty=fill_qty, commission_bps=fee_bps, day=day,
                                     order_id=order.order_id)
               if a_share else self._execution_fee(price, fill_qty, fee_bps))
        if isinstance(self.account, SpotCashAccount):
            rejection = self.account.fill_rejection(side=order.side, price=price, qty=fill_qty, fee=fee)
            if rejection:
                reject_spot_fill(self, order, sequence, rejection)
                if a_share:
                    self.account.order_commission.pop(order.order_id, None)
                return Decimal("0")
        order_qty_before = order.qty
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            order.qty -= fill_qty
            order.status = "FILLED" if order.qty <= 0 else "PARTIAL"
        else:
            order.status = "FILLED"
        if order.status == "FILLED":
            self._active_orders.pop(order.order_id, None)
        order.fill_price = price
        order.fill_sequence = sequence
        self.fee_total += fee
        if not isinstance(self.account, (LinearPerpetualAccountV2, SpotCashAccount)):
            self.account.mark = price
        position_before = self.account.position_qty
        def publish_fill():
            position_after = self.account.position_qty
            fill = SimulatedFill(
                order_id=order.order_id,
                sequence=sequence,
                event_time_ms=(
                    0 if self._last_event is None else self._last_event.event_time_ms
                ),
                side=order.side,
                price=price,
                qty=fill_qty,
                fee=fee,
                reason=reason,
                action=_fill_action(position_before, position_after),
                position_before=position_before,
                position_after=position_after,
                contract_multiplier=getattr(self.account, "multiplier", Decimal(1)),
            )
            self.fills.append(fill)
            if self.execution_model_revision == EXECUTION_REALISM_V2:
                assert self._last_event is not None
                self._fill_source_events.append(self._last_event)
                self._lifecycle(order, order.status, fill_qty=fill_qty)
            if order.oco_group is not None and order.status == "FILLED":
                for sibling in list(self._live_orders()):
                    if (
                        sibling.order_id != order.order_id
                        and sibling.oco_group == order.oco_group
                        and sibling.status in {"OPEN", "PARTIAL"}
                    ):
                        sibling.status = (
                            "CANCELLED"
                            if self.execution_model_revision == EXECUTION_REALISM_V2
                            else "CANCELLED_OCO"
                        )
                        self._lifecycle(
                            sibling, sibling.status, reason="OCO_SIBLING_FILLED"
                        )
                        if isinstance(self.account, LinearPerpetualAccountV2):
                            self.account.release_order_margin(sibling.order_id)
            if isinstance(self.account, LinearPerpetualAccountV2):
                reprice(self)
            if self.execution_reporter is not None:
                self.execution_reporter(
                    {
                        "accepted": True,
                        "fill": {**self._record_encoder(fill), "side": order.side},
                        "order_id": order.order_id,
                    }
                )

        if isinstance(self.account, LinearPerpetualAccountV2):
            self.account.apply_fill(
                side=order.side,
                price=price,
                qty=fill_qty,
                fee=fee,
                event_time_ms=(
                    0 if self._last_event is None else self._last_event.event_time_ms
                ),
                after_booked=publish_fill,
                order_id=order.order_id,
                order_margin_fraction=(
                    fill_qty / order_qty_before
                    if self.execution_model_revision == EXECUTION_REALISM_V2
                    else Decimal("1")
                ),
            )
            publish_account_liquidation(self)
        elif a_share:
            self.account.apply_fill(side=order.side, price=price, qty=fill_qty, fee=fee, day=day,
                                    order_id=order.order_id, commission_bps=fee_bps,
                                    order_done=order.status == "FILLED")
            publish_fill()
        else:
            self.account.apply_fill(side=order.side, price=price, qty=fill_qty, fee=fee)
            publish_fill()
        return fill_qty

    _fill_source_events: list[MarketEvent] = field(default_factory=list)

    def _execution_fee(self, price, quantity, fee_bps):
        multiplier = getattr(self.account, "multiplier", Decimal(1)) or Decimal(1)
        return price * quantity * multiplier * fee_bps / Decimal("10000")

    def _lifecycle(
        self,
        order: SimulatedOrder,
        state: str,
        *,
        reason: str | None = None,
        fill_qty: Decimal | None = None,
    ) -> None:
        if order.status not in {"OPEN", "PARTIAL"}:
            self._active_orders.pop(order.order_id, None)
            if isinstance(self.account, AShareCashAccount):
                self.account.order_commission.pop(order.order_id, None)  # an ended order owes no more commission
        if self.execution_model_revision != EXECUTION_REALISM_V2:
            return
        self._order_events.append(
            {
                "ordinal": len(self._order_events) + 1,
                "order_id": order.order_id,
                "state": state,
                "sequence": 0
                if self._last_event is None
                else self._last_event.sequence,
                "event_time_ms": 0
                if self._last_event is None
                else self._last_event.event_time_ms,
                "remaining_qty": str(order.qty),
                **({"fill_qty": str(fill_qty)} if fill_qty is not None else {}),
                **({"reason": reason} if reason is not None else {}),
            }
        )

    def _rejected_lifecycle(
        self, rejected: Mapping[str, object], *, order_id: str | None = None
    ) -> None:
        if self.execution_model_revision != EXECUTION_REALISM_V2:
            return
        self._order_events.append(
            {
                "ordinal": len(self._order_events) + 1,
                "order_id": order_id,
                "state": "REJECTED",
                "sequence": int(rejected.get("sequence") or 0),
                "event_time_ms": 0
                if self._last_event is None
                else self._last_event.event_time_ms,
                "reason": str(rejected.get("reason") or "REJECTED"),
            }
        )

    def _apply_funding(self, event: MarketEvent) -> None:
        if isinstance(self.account, LinearPerpetualAccountV2):
            if (
                self.funding_mode != "FIXED_SCENARIO"
                or self.funding_rate == 0
                or self.funding_interval_ms <= 0
            ):
                return
            if self._next_funding_time_ms is None:
                self._next_funding_time_ms = (
                    event.event_time_ms + self.funding_interval_ms
                )
                return
            while event.event_time_ms >= self._next_funding_time_ms:
                self.account.apply_fixed_funding(
                    event_time_ms=self._next_funding_time_ms,
                    rate=self.funding_rate,
                    period_id=f"fixed:{self._next_funding_time_ms}",
                )
                publish_account_liquidation(self)
                self._next_funding_time_ms += self.funding_interval_ms
            return
        if self.funding_rate == 0 or self.funding_interval_ms <= 0:
            return
        if self._next_funding_time_ms is None:
            self._next_funding_time_ms = event.event_time_ms + self.funding_interval_ms
            return
        while event.event_time_ms >= self._next_funding_time_ms:
            if self.account.position_qty != 0:
                self.account.apply(
                    MarketEvent(
                        sequence=event.sequence,
                        event_time_ms=self._next_funding_time_ms,
                        role="FUNDING",
                        payload={
                            "rate": str(self.funding_rate),
                            "period_id": f"fixed:{self._next_funding_time_ms}",
                        },
                    )
                )
            self._next_funding_time_ms += self.funding_interval_ms


def execution_intent(intent: Mapping[str, object]) -> dict[str, object]:
    # Adapt SDK prices only on the execution copy, leaving the recorded decision intact.
    result = dict(intent)
    for wire, kernel in (("limitPrice", "limit_price"), ("stopPrice", "stop_price")):
        if wire in result:
            price = result.pop(wire)
            if kernel in result and result[kernel] != price:
                raise MarketDatasetError(f"conflicting {wire} and {kernel}", code="PROVIDER_PROTOCOL_VIOLATION")
            result[kernel] = price
    return result


def reject_intent(
    intent: Mapping[str, object],
    *,
    current_price: Decimal | None = None,
    price_tick: Decimal | None = None,
    qty_step: Decimal | None = None,
    min_notional: Decimal | None = None,
    contract_multiplier: Decimal = Decimal("1"),
    min_quantity: Decimal | None = None,
    max_quantity: Decimal | None = None,
    allow_reduce_only_below_min_notional: bool = False,
    allow_ioc: bool = False,
) -> str | None:
    side = str(intent.get("side") or "")
    order_type = str(intent.get("type") or "")
    tif = str(intent.get("time_in_force") or intent.get("tif") or "GTC")
    try:
        qty = Decimal(str(intent.get("qty")))
    except (InvalidOperation, TypeError, ValueError):
        return "INVALID_QTY"
    if side not in ALLOWED_SIDES:
        return "INVALID_SIDE"
    if order_type not in ALLOWED_ORDER_TYPES:
        return "UNSUPPORTED_TYPE"
    if not qty.is_finite() or qty <= 0:
        return "NON_POSITIVE_QTY"
    if not isinstance(contract_multiplier, Decimal) or not contract_multiplier.is_finite() or contract_multiplier <= 0:
        return "INVALID_CONTRACT_MULTIPLIER"
    if min_quantity is not None and qty < min_quantity:
        return "MIN_QTY"
    if max_quantity is not None and qty > max_quantity:
        return "MAX_QTY"
    if tif not in ({"GTC", "IOC"} if allow_ioc else {"GTC"}):
        return "UNSUPPORTED_TIF"
    limit_price, limit_error = _validated_price(intent.get("limit_price"))
    stop_price, stop_error = _validated_price(intent.get("stop_price"))
    if order_type in {"LIMIT", "STOP_LIMIT"} and limit_price is None:
        return limit_error or "LIMIT_PRICE_REQUIRED"
    if order_type in {"STOP", "STOP_LIMIT"} and stop_price is None:
        return stop_error or "STOP_PRICE_REQUIRED"
    if qty_step is not None and qty % qty_step != 0:
        return "QTY_STEP_MISMATCH"
    for price in (limit_price, stop_price):
        if price is not None and price_tick is not None and price % price_tick != 0:
            return "PRICE_TICK_MISMATCH"
    reference_price = limit_price or stop_price or current_price
    if (
        min_notional is not None
        and reference_price is not None
        and reference_price * qty * contract_multiplier < min_notional
        and not (
            allow_reduce_only_below_min_notional
            and bool(intent.get("reduce_only") or False)
        )
    ):
        return "MIN_NOTIONAL"
    return None


def _decision_record(
    intents: list[dict], *, sequence: int, watermark_ms: int
) -> dict[str, object]:
    provider_decision = getattr(intents, "decision", None)
    if provider_decision is not None:
        return {
            "sequence": sequence,
            "watermark_ms": watermark_ms,
            "provider_decision": provider_decision,
        }
    return {
        "sequence": sequence,
        "watermark_ms": watermark_ms,
        "intents": intents,
    }


MAX_REPLAY_CLOSED_BAR_SIGNALS = 10_000


def record_result_replay_signal(trace: list[dict], decision, bar: MarketEvent, reveal_sequence: int) -> bool:
    wire = decision.get("provider_decision")
    if not isinstance(wire, Mapping):
        return True
    kind = wire.get("kind")
    payload = wire.get("payload") or {}
    if kind == "SIGNAL":
        value = str(payload.get("direction") or "FLAT")
    elif kind == "TARGET_POSITION":
        value = str(payload.get("targetExposure") or "0")
    elif kind == "ORDER_INTENT":
        intents = payload.get("intents")
        value = str(len(intents) if isinstance(intents, list) else 1)
    else:
        return True
    if len(trace) >= MAX_REPLAY_CLOSED_BAR_SIGNALS:
        trace.clear()
        return False
    trace.append({
        "reveal_sequence": reveal_sequence, "signal_sequence": (wire.get("chart_signal") or {}).get("ordinal", bar.sequence - 1) + 1,
        **({"chart_signal": wire["chart_signal"]} if wire.get("chart_signal") else {}),
        "event_time_ms": bar.event_time_ms, "kind": kind, "value": value,
    })
    return True


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _order_side(orders: list[SimulatedOrder], order_id: str) -> str:
    for order in orders:
        if order.order_id == order_id:
            return order.side
    return "BUY"


def _fill_action(before: Decimal, after: Decimal) -> str:
    if before == 0:
        return "OPEN_LONG" if after > 0 else "OPEN_SHORT"
    if after == 0:
        return "CLOSE_LONG" if before > 0 else "CLOSE_SHORT"
    if before > 0 > after:
        return "REVERSE_TO_SHORT"
    if before < 0 < after:
        return "REVERSE_TO_LONG"
    if abs(after) > abs(before):
        return "ADD_LONG" if after > 0 else "ADD_SHORT"
    return "REDUCE_LONG" if before > 0 else "REDUCE_SHORT"


def _validated_price(value: object) -> tuple[Decimal | None, str | None]:
    if value is None:
        return None, None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None, "INVALID_PRICE"
    if not price.is_finite() or price <= 0:
        return None, "INVALID_PRICE"
    return price, None


def _bar_decimal(event: MarketEvent, name: str) -> Decimal:
    try:
        value = Decimal(str(event.payload[name]))
    except (KeyError, InvalidOperation, TypeError, ValueError) as exc:
        raise MarketDatasetError(
            f"bar {name} is invalid",
            code="DATA_QUALITY_FAILED",
        ) from exc
    if not value.is_finite() or value <= 0:
        raise MarketDatasetError(
            f"bar {name} must be finite and positive",
            code="DATA_QUALITY_FAILED",
        )
    return value


def _wire_order(order: SimulatedOrder) -> dict[str, object]:
    return {
        "order_id": order.order_id,
        "side": order.side,
        "type": order.type,
        "qty": str(order.qty),
        "eligible_after_sequence": order.eligible_after_sequence,
        "limit_price": None if order.limit_price is None else str(order.limit_price),
        "stop_price": None if order.stop_price is None else str(order.stop_price),
        "status": order.status,
        "fill_price": None if order.fill_price is None else str(order.fill_price),
        "fill_sequence": order.fill_sequence,
        "activated": order.activated,
        "oco_group": order.oco_group,
        "reduce_only": order.reduce_only,
    }


def _order_from_mapping(item: Mapping[str, object]) -> SimulatedOrder:
    return SimulatedOrder(
        order_id=str(item["order_id"]),
        side=str(item["side"]),
        type=str(item["type"]),
        qty=Decimal(str(item["qty"])),
        eligible_after_sequence=int(item["eligible_after_sequence"]),
        limit_price=_optional_decimal(item.get("limit_price")),
        stop_price=_optional_decimal(item.get("stop_price")),
        status=str(item.get("status") or "OPEN"),
        fill_price=_optional_decimal(item.get("fill_price")),
        fill_sequence=(
            None if item.get("fill_sequence") is None else int(item["fill_sequence"])
        ),
        activated=bool(item.get("activated") or False),
        oco_group=(None if item.get("oco_group") is None else str(item["oco_group"])),
        reduce_only=bool(item.get("reduce_only") or False),
    )


def _limit_hit(order: SimulatedOrder, high: Decimal, low: Decimal) -> bool:
    if order.limit_price is None:
        return False
    if order.side == "BUY":
        return low <= order.limit_price
    return high >= order.limit_price


def _stop_hit(order: SimulatedOrder, high: Decimal, low: Decimal) -> bool:
    if order.stop_price is None:
        return False
    if order.side == "SELL":
        return low <= order.stop_price
    return high >= order.stop_price


def _stop_price(order: SimulatedOrder) -> Decimal:
    if order.type == "STOP_LIMIT" and order.limit_price is not None:
        return order.limit_price
    assert order.stop_price is not None
    return order.stop_price


def _limit_gapped(order: SimulatedOrder, open_price: Decimal) -> bool:
    if order.limit_price is None:
        return False
    if order.side == "BUY":
        return open_price < order.limit_price
    return open_price > order.limit_price


def _stop_market_price(order: SimulatedOrder, open_price: Decimal) -> Decimal:
    """Where a triggered stop meets the market: its stop, or the open when the bar gapped past it."""
    stop = _stop_price(order)
    return max(open_price, stop) if order.side == "BUY" else min(open_price, stop)


def _adverse_stop_fill_price(
    order: SimulatedOrder,
    open_price: Decimal,
    slippage_bps: Decimal,
) -> Decimal:
    base = _stop_market_price(order, open_price)
    slip = base * slippage_bps / Decimal("10000")
    return base + slip if order.side == "BUY" else base - slip


def _empty_decision_hash(previous: str, sequence: int, watermark_ms: int) -> str:
    """Exact sorted stdlib JSON for a plain empty-intent decision.

    Only the two integers and prior hash vary. The prior string still uses the
    standard encoder, including Unicode/escape behavior after legacy restores.
    """
    payload = (b'{"decision":{"intents":[],"sequence":' + str(sequence).encode("ascii")
               + b',"watermark_ms":' + str(watermark_ms).encode("ascii")
               + b'},"previous":' + json.encoder.encode_basestring_ascii(previous).encode("utf-8") + b'}')
    return "sha256:" + hashlib.sha256(payload).hexdigest()
