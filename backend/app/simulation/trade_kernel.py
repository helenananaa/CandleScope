"""TRADE_TAPE / AGG_TRADE_TAPE reference loop. Separate from BAR fill policy."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy

from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Callable, Mapping

from app.core.config import getenv
from app.market_dataset.snapshot import MarketDatasetError, MarketEvent, sha256_hex
from .result_hashes import result_hashes
from app.market_dataset.trades import assert_trade_stream
from app.simulation.contract_accounting import ContractAccount
from app.simulation.v2_margin import reprice
from app.simulation.spot_cash_account import ACCOUNT_MODEL as SPOT_ACCOUNT_MODEL, SpotCashAccount, reserved_spot_order_reason, reject_spot_fill
from app.simulation.account_execution import (
    publish_account_liquidation, enrich_account_executions, restore_account_executions,
)
from app.simulation.linear_perp_account_v2 import (
    ACCOUNT_MODEL as ACCOUNT_MODEL_V2,
    LinearPerpetualAccountV2,
)
from app.simulation.kernel import (
    SimulatedFill,
    SimulatedOrder,
    SimulationResult,
    _decision_record,
    _flat_record,
    _fill_action,
    execution_intent,
    reject_intent,
)
from app.simulation.execution_realism import (
    EXECUTION_REALISM_V2,
    source_event_trace,
)
from app.simulation.pending_market import PendingMarketTotal

try:
    import _candlescope_tape as _native
except ImportError:
    _native = None
_empty_trade_digest = (
    getattr(_native, "empty_trade_digest", None)
    if getattr(_native, "TAPE_ABI", None) == 1
    and getenv("BACKTEST_NATIVE_ENCODING_ENABLED", "1").strip() == "1" else None
)


TRADE_FILL_POLICY = "TRADE_NEXT_PRINT_CONSERVATIVE_V1"
# Working orders before projected_position_qty keeps a running total instead of scanning.
PENDING_TRACK_MIN_ORDERS = 64
# Below this the backlog has cleared: a short scan costs less than the bookkeeping.
PENDING_TRACK_STOP_ORDERS = 16
StrategyFn = Callable[[tuple[MarketEvent, ...], MarketEvent], list[dict]]


def _empty_trade_hash(previous: str, event: MarketEvent) -> str:
    """Exact canonical V2 decision for a single print without an intent.

    The four OHLC values are the same Decimal spelling. Volume retains
    Decimal addition and context, including the original sum's trailing zeros.
    """
    price = str(Decimal(str(event.payload["price"])))
    volume = str(Decimal(0) + Decimal(str(event.payload["qty"])))
    if _empty_trade_digest is not None:
        result = _empty_trade_digest(previous, event.sequence, event.event_time_ms, price, volume)
        if result is not None:
            return result
    prior = json.encoder.encode_basestring_ascii(previous)
    raw = ('{"decision":{"derived_bar":{"authority":"OBSERVATION_ONLY",'
           f'"close":"{price}","high":"{price}","low":"{price}","open":"{price}",'
           f'"volume":"{volume}"}},"intents":[],"sequence":{event.sequence},'
           f'"watermark_ms":{event.event_time_ms}}},"previous":{prior}}}')
    return "sha256:" + hashlib.sha256(raw.encode("ascii")).hexdigest()


def derived_bar_feature(events: tuple[MarketEvent, ...]) -> dict[str, str] | None:
    """Aggregate prints into an observation-only bar. Never used for fills."""
    if len(events) == 1 and events[0].role == "TRADES":
        payload = events[0].payload
        price = str(Decimal(str(payload["price"])))
        # Preserve the reference sum's Decimal context and scale.
        volume = Decimal(0) + Decimal(str(payload["qty"]))
        return dict(open=price, high=price, low=price, close=price,
                    volume=str(volume), authority="OBSERVATION_ONLY")
    trades = [event for event in events if event.role == "TRADES"]
    if not trades:
        return None
    prices = [Decimal(str(event.payload["price"])) for event in trades]
    qty = sum((Decimal(str(event.payload["qty"])) for event in trades), Decimal("0"))
    return {
        "open": str(prices[0]),
        "high": str(max(prices)),
        "low": str(min(prices)),
        "close": str(prices[-1]),
        "volume": str(qty),
        "authority": "OBSERVATION_ONLY",
    }


@dataclass(slots=True)
class TradeSimulationKernel:
    account_model: str = "LINEAR_PERP_ONE_WAY_V1"
    funding_mode: str = "OFF"
    leverage: Decimal = Decimal("1")
    host_policy_revision: str | None = None
    fill_policy: str = TRADE_FILL_POLICY
    execution_model_revision: str | None = None
    participation_rate: Decimal | None = None
    latency_ms: int = 0
    latency_events: int = 0
    order_end_policy: str = "CANCEL_AT_END"
    max_events: int = 2_000_000
    checkpoint_event_interval: int = 10_000
    slippage_bps: Decimal = Decimal("0")
    taker_fee_bps: Decimal = Decimal("0")
    maker_fee_bps: Decimal = Decimal("0")
    funding_rate: Decimal = Decimal("0")
    funding_interval_ms: int = 28_800_000
    initial_balance: Decimal = Decimal("10000")
    ambiguity_count: int = 0
    orders: list[SimulatedOrder] = field(default_factory=list)
    fills: list[SimulatedFill] = field(default_factory=list)
    decisions: list[dict] = field(default_factory=list)
    checkpoints: list[dict] = field(default_factory=list)
    _next_order_id: int = 1
    source_kind: str = "RAW_TRADE"
    rejected: list[dict] = field(default_factory=list)
    fee_total: Decimal = Decimal("0")
    equity_curve: list[dict] = field(default_factory=list)
    equity_curve_event_interval: int = 1
    equity_curve_mode: str | None = None
    order_policy: Callable[[SimulatedOrder, MarketEvent], bool] | None = field(default=None, repr=False)
    market_observer: Callable[[MarketEvent], None] | None = field(default=None, repr=False)
    execution_reporter: Callable[[dict], None] | None = field(
        default=None,
        repr=False,
    )
    account: ContractAccount | LinearPerpetualAccountV2 = field(init=False)
    _last_event: MarketEvent | None = None
    _next_funding_time_ms: int | None = None
    _market_event_count: int = 0
    _order_tif: dict[str, str] = field(default_factory=dict)
    _order_eligible_time_ms: dict[str, int] = field(default_factory=dict)
    _order_events: list[dict] = field(default_factory=list)
    order_reveal_sequence: int | None = None
    _fill_source_events: list[MarketEvent] = field(default_factory=list)
    frozen_intents: list[dict] = field(default_factory=list)
    _decision_chain_hash: str = "sha256:GENESIS"
    _decision_count: int = 0

    _active_orders: dict[str, SimulatedOrder] = field(default_factory=dict, repr=False)
    _indexed_order_count: int = field(default=0, init=False, repr=False)
    _market_head: int | None = field(default=None, init=False, repr=False, compare=False)
    _indexed_order_list_id: int = field(default=0, init=False, repr=False)
    _checkpoint_history: Any = field(default=None, repr=False)
    _record_encoder: Callable = field(default=asdict, init=False, repr=False, compare=False)
    _active_index_enabled: bool = field(default_factory=lambda: getenv("BACKTEST_TRADE_ACTIVE_INDEX_ENABLED", "1").strip() == "1", repr=False)
    _resting_filter_enabled: bool = field(default_factory=lambda: getenv("BACKTEST_TRADE_RESTING_FILTER_ENABLED", "1").strip() == "1", repr=False)
    # Set while this kernel makes every order change itself (see _enable_owned_market_queue),
    # so a running total can follow its working market quantities.
    _pending_trackable: bool = field(default=False, init=False, repr=False, compare=False)
    _pending_market: PendingMarketTotal | None = field(default=None, init=False, repr=False, compare=False)
    # Source event hashes shared with the cost scenarios (see build_cost_sensitivity_matrix).
    _source_digests: dict | None = field(default=None, init=False, repr=False, compare=False)

    def _working_orders(self):
        if not self._active_index_enabled:
            return self.orders
        # Support restored/prepopulated histories without scanning on every print.
        if self._indexed_order_list_id != id(self.orders) or self._indexed_order_count != len(self.orders):
            self._market_head = None
            self._pending_trackable = False
            self._pending_market = None
            self._active_orders = {o.order_id: o for o in self.orders if o.status in {"OPEN", "PARTIAL"}}
            self._indexed_order_count = len(self.orders)
            self._indexed_order_list_id = id(self.orders)
        return self._active_orders.values()

    def __post_init__(self) -> None:
        if self.account_model == SPOT_ACCOUNT_MODEL and (self.leverage != 1 or self.funding_mode != "OFF" or self.funding_rate != 0):
            raise MarketDatasetError("Spot cash requires leverage 1 and funding OFF", code="SPOT_ACCOUNT_CONFIG_INVALID")
        if getenv("BACKTEST_FLAT_TRADE_RECORDS_ENABLED", "1").strip() == "1":
            self._record_encoder = _flat_record
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            if (
                self.participation_rate is None
                or self.participation_rate <= 0
                or self.participation_rate > 1
                or self.latency_ms < 0
                or self.latency_events < 0
            ):
                raise MarketDatasetError(
                    "invalid execution realism V2 configuration",
                    code="SCHEMA_UNKNOWN_FIELD",
                )
        if self.account_model == ACCOUNT_MODEL_V2:
            self.account = LinearPerpetualAccountV2(
                initial_balance=self.initial_balance,
                leverage=self.leverage,
                funding_mode=self.funding_mode,
                taker_fee_bps=self.taker_fee_bps,
            )
            return
        if self.account_model == SPOT_ACCOUNT_MODEL:
            self.account = SpotCashAccount(quote_balance=self.initial_balance, taker_fee_bps=self.taker_fee_bps)
            return
        self.account = ContractAccount(
            quote_balance=self.initial_balance,
            taker_fee_bps=self.taker_fee_bps,
            require_mark=False,
            require_funding=False,
            liquidation_enabled=False,
        )

    @property
    def position_qty(self) -> Decimal:
        return self.account.position_qty

    @property
    def projected_position_qty(self) -> Decimal:
        """Filled position plus outstanding target-position market quantity."""
        working = self._working_orders()
        tracker = self._pending_market
        if tracker is None and self._pending_trackable and len(self._active_orders) >= PENDING_TRACK_MIN_ORDERS:
            tracker = self._pending_market = PendingMarketTotal.of(working)
            self._pending_trackable = tracker is not None
        pending = None if tracker is None else tracker.value()
        if pending is None:
            pending = sum(
                (
                    order.qty if order.side == "BUY" else -order.qty
                    for order in working
                    if order.type == "MARKET" and order.status in {"OPEN", "PARTIAL"}
                ),
                Decimal("0"),
            )
        return self.position_qty + pending

    def _opening_reserve_qty(self, order: SimulatedOrder) -> Decimal:
        from .v2_margin import opening_quantity
        return opening_quantity(self, order)

    _account_execution_receipts: dict = field(default_factory=dict)

    def snapshot(self, *, history_encoder=None) -> dict[str, Any]:
        extended = history_encoder is not None and getattr(history_encoder, "extended", False)
        return {
            **({"account_execution_receipts": deepcopy(self._account_execution_receipts)}
               if self._account_execution_receipts else {}),
            **(
                {
                    "execution_model_revision": self.execution_model_revision,
                    "participation_rate": str(self.participation_rate),
                    "latency_ms": self.latency_ms,
                    "latency_events": self.latency_events,
                    "order_end_policy": self.order_end_policy,
                    "order_tif": dict(self._order_tif),
                    "order_eligible_time_ms": dict(self._order_eligible_time_ms),
                    "order_events": history_encoder("order_events", self._order_events) if extended else list(self._order_events),
                    "fill_source_events": history_encoder("fill_source_events", self._fill_source_events) if extended else [
                        {
                            "sequence": event.sequence,
                            "event_time_ms": event.event_time_ms,
                            "role": event.role,
                            "payload": dict(event.payload),
                        }
                        for event in self._fill_source_events
                    ],
                    "frozen_intents": history_encoder("frozen_intents", self.frozen_intents) if extended else list(self.frozen_intents),
                    "decision_chain_hash": self._decision_chain_hash,
                    "decision_count": self._decision_count,
                    "equity_curve_event_interval": self.equity_curve_event_interval,
                    "equity_curve_mode": self.equity_curve_mode,
                }
                if self.execution_model_revision == EXECUTION_REALISM_V2
                else {}
            ),
            **(
                {"host_policy_revision": self.host_policy_revision}
                if self.host_policy_revision is not None
                else {}
            ),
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
            "next_order_id": self._next_order_id,
            "market_event_count": self._market_event_count,
            "ambiguity_count": self.ambiguity_count,
            "source_kind": self.source_kind,
            "position_qty": str(self.position_qty),
            "slippage_bps": str(self.slippage_bps),
            "taker_fee_bps": str(self.taker_fee_bps),
            "maker_fee_bps": str(self.maker_fee_bps),
            "funding_rate": str(self.funding_rate),
            "funding_interval_ms": self.funding_interval_ms,
            "next_funding_time_ms": self._next_funding_time_ms,
            "fee_total": str(self.fee_total),
            "equity_curve": list(self.equity_curve),
            "account": self.account.snapshot(),
            "orders": history_encoder("orders", self.orders) if history_encoder is not None else [self._record_encoder(order) for order in self.orders],
            "fills": history_encoder("fills", self.fills) if history_encoder is not None else [self._record_encoder(fill) for fill in self.fills],
            "decisions": history_encoder("decisions", self.decisions) if extended else list(self.decisions),
            "rejected": list(self.rejected),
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

    def restore(self, payload: Mapping[str, Any]) -> None:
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
        if (
            str(payload.get("account_model") or "LINEAR_PERP_ONE_WAY_V1")
            != self.account_model
        ):
            raise MarketDatasetError(
                "account model checkpoint identity changed", code="CHECKPOINT_CORRUPT"
            )
        self._next_order_id = int(payload["next_order_id"])
        self._market_event_count = int(payload.get("market_event_count") or 0)
        self.ambiguity_count = int(payload["ambiguity_count"])
        self.source_kind = str(payload["source_kind"])
        self.slippage_bps = Decimal(str(payload.get("slippage_bps") or "0"))
        self.taker_fee_bps = Decimal(str(payload.get("taker_fee_bps") or "0"))
        self.maker_fee_bps = Decimal(str(payload.get("maker_fee_bps") or "0"))
        self.funding_rate = Decimal(str(payload.get("funding_rate") or "0"))
        self.funding_interval_ms = int(payload.get("funding_interval_ms") or 28_800_000)
        self._next_funding_time_ms = (
            None
            if payload.get("next_funding_time_ms") is None
            else int(payload["next_funding_time_ms"])
        )
        self.fee_total = Decimal(str(payload.get("fee_total") or "0"))
        self.equity_curve = list(payload.get("equity_curve") or [])  # type: ignore[arg-type]
        account_payload = payload.get("account")
        if isinstance(account_payload, Mapping):
            self.account.restore(account_payload)
        else:
            self.account.position_qty = Decimal(str(payload.get("position_qty") or "0"))
        self.orders = [
            SimulatedOrder(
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
                    None
                    if item.get("fill_sequence") is None
                    else int(item["fill_sequence"])
                ),
                activated=bool(item.get("activated") or False),
                oco_group=(
                    None
                    if not str(item.get("oco_group") or "").strip()
                    else str(item["oco_group"])
                ),
                reduce_only=bool(item.get("reduce_only") or False),
            )
            for item in payload["orders"]  # type: ignore[union-attr]
        ]
        self._market_head = None
        self._pending_trackable = False
        self._pending_market = None
        self._active_orders = {o.order_id: o for o in self.orders if o.status in {"OPEN", "PARTIAL"}}
        self._indexed_order_count = len(self.orders)
        self._indexed_order_list_id = id(self.orders)
        self._checkpoint_history = None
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
        self.rejected = list(payload.get("rejected") or [])  # type: ignore[arg-type]
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            self._order_tif = {
                str(key): str(value)
                for key, value in dict(payload.get("order_tif") or {}).items()
            }
            self._order_eligible_time_ms = {
                str(key): int(value)
                for key, value in dict(
                    payload.get("order_eligible_time_ms") or {}
                ).items()
            }
            self._order_events = list(payload.get("order_events") or [])  # type: ignore[arg-type]
            self._fill_source_events = [
                MarketEvent(
                    sequence=int(item["sequence"]),
                    event_time_ms=int(item["event_time_ms"]),
                    role=str(item["role"]),
                    payload=dict(item["payload"]),  # type: ignore[arg-type]
                )
                for item in payload.get("fill_source_events") or []  # type: ignore[union-attr]
            ]
            self.frozen_intents = list(payload.get("frozen_intents") or [])  # type: ignore[arg-type]
            self._decision_chain_hash = str(
                payload.get("decision_chain_hash") or "sha256:GENESIS"
            )
            self._decision_count = int(payload.get("decision_count") or 0)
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
        events: tuple[MarketEvent, ...],
        strategy: StrategyFn,
        *,
        warmup_events: int = 0,
        finalize: bool = False,
        checkpoint_callback: Callable[[MarketEvent], None] | None = None,
    ) -> SimulationResult:
        market_events = tuple(event for event in events if event.role == "TRADES")
        if len(market_events) > self.max_events:
            raise MarketDatasetError(
                "trade event budget exceeded", code="BUDGET_EXCEEDED"
            )
        if market_events:
            self.source_kind = assert_trade_stream(market_events)
        for event in events:
            self._last_event = event
            if event.role in {"INSTRUMENT_RULES", "MARK_INDEX", "FUNDING"}:
                if event.role == "FUNDING" and self.market_observer is not None:
                    self.market_observer(event)
                self.account.apply(event)
                publish_account_liquidation(self)
                if self.market_observer is not None:
                    self.market_observer(event)
                if checkpoint_callback is not None:
                    checkpoint_callback(event)
                continue
            if event.role != "TRADES":
                raise MarketDatasetError(
                    "trade kernel received unsupported role", code="FIDELITY_MISLABEL"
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
            if isinstance(self.account, LinearPerpetualAccountV2):
                self.account.validate_ready()
            else:
                self.account.mark = Decimal(str(event.payload["price"]))
            if self.funding_rate != 0 and self.market_observer is not None:
                self.market_observer(market_event)
            if self.funding_rate != 0:
                self._apply_funding(market_event)
            if self.market_observer is not None:
                self.market_observer(market_event)
            self._match(market_event)
            intents = strategy((market_event,), market_event)
            if self._market_event_count <= warmup_events:
                intents = []
            if (self.execution_model_revision == EXECUTION_REALISM_V2
                    and type(intents) is list and not intents
                    and type(market_event.sequence) is int and type(market_event.event_time_ms) is int
                    and type(self._decision_chain_hash) is str):
                self._decision_chain_hash = _empty_trade_hash(self._decision_chain_hash, market_event)
                self._decision_count += 1
            else:
                decision = _decision_record(
                    intents,
                    sequence=market_event.sequence,
                    watermark_ms=market_event.event_time_ms,
                )
                decision["derived_bar"] = derived_bar_feature((market_event,))
                if self.execution_model_revision == EXECUTION_REALISM_V2:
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
            if intents:
                self._enqueue_many(intents, current_sequence=market_event.sequence)
            sample_curve = (
                self.equity_curve_mode == "UTC_DAILY_CLOSE_V1"
                or self.execution_model_revision != EXECUTION_REALISM_V2
                or self._market_event_count == 1
                or self._market_event_count % self.equity_curve_event_interval == 0
            )
            if sample_curve:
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
                elif (
                    self.execution_model_revision != EXECUTION_REALISM_V2
                    or self._market_event_count == 1
                    or self._market_event_count % self.equity_curve_event_interval == 0
                ):
                    self._record_equity_point(curve_point)
            if (
                self.checkpoint_event_interval
                and self._market_event_count % self.checkpoint_event_interval == 0
            ):
                self.checkpoints.append(self.snapshot())
            if checkpoint_callback is not None:
                checkpoint_callback(event)
        self._append_terminal_curve_point()
        if finalize:
            self.finalize_orders()
        return self.result()

    def _append_terminal_curve_point(self) -> None:
        if (
            self.execution_model_revision != EXECUTION_REALISM_V2
            or self._last_event is None
            or self._last_event.role != "TRADES"
            or (
                self.equity_curve
                and self.equity_curve[-1]["sequence"] == self._last_event.sequence
            )
        ):
            return
        self._record_marked_equity(self._last_event)

    def _record_marked_equity(self, event: MarketEvent) -> None:
        point = {
            "sequence": event.sequence,
            "event_time_ms": event.event_time_ms,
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
        self._market_head = None
        for order in self.orders:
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
                fill.update(source_event_trace(event, source_kind=self.source_kind,
                                               digests=self._source_digests))
        enrich_account_executions(self, fills)
        account = self.account.snapshot()
        account["equity"] = str(self.account.equity())
        account["initial_balance"] = str(self.initial_balance)
        ledger = {
            "fill_count": len(self.fills),
            "notional": str(
                sum((fill.price * fill.qty for fill in self.fills), Decimal("0"))
            ),
            "ambiguity_count": self.ambiguity_count,
            "open_order_count": sum(
                order.status in {"OPEN", "PARTIAL"} for order in self.orders
            ),
            "position_qty": str(self.position_qty),
            "fee_total": str(self.fee_total),
            "account": account,
            "account_hash": self.account.ledger_hash(),
        }
        if self.execution_model_revision == EXECUTION_REALISM_V2:
            ledger["order_events"] = list(self._order_events)
            ledger["decision_count"] = self._decision_count
        return fills, ledger

    def result(self) -> SimulationResult:
        fills, ledger = self._financial_result()
        label = (
            "TRADE_SEQUENCE"
            if self.source_kind == "RAW_TRADE"
            else "AGGREGATED_TRADE_SEQUENCE"
        )
        fidelity = "TRADE_TAPE" if self.source_kind == "RAW_TRADE" else "AGG_TRADE_TAPE"
        fill_hash, ledger_hash, report_hash = result_hashes(
            fills, ledger, {"fidelity_mode": fidelity, "source_event_kind": self.source_kind, "report_label": label},
        )
        return SimulationResult(
            decision_hash=(
                self._decision_chain_hash
                if self.execution_model_revision == EXECUTION_REALISM_V2
                else sha256_hex(self.decisions)
            ),
            fill_hash=fill_hash,
            ledger_hash=ledger_hash,
            report_hash=report_hash,
            ambiguity_count=self.ambiguity_count,
            fills=fills,
            orders=[_wire_order(order) for order in self.orders],
            rejected=list(self.rejected),
            ledger=ledger,
            equity_curve=list(self.equity_curve),
        )

    def _enqueue_many(
        self,
        intents: list[dict],
        *,
        current_sequence: int,
        accepted_time_ms: int | None = None,
    ) -> None:
        if not intents:
            return
        if isinstance(intents, (list, tuple)) and len(intents) == 1:
            self._enqueue(
                execution_intent(intents[0]), current_sequence=current_sequence,
                accepted_time_ms=accepted_time_ms,
            )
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
            self._enqueue(
                intent, current_sequence=current_sequence, accepted_time_ms=accepted_time_ms
            )

    def _enqueue(
        self, intent: Mapping[str, object], *, current_sequence: int,
        accepted_time_ms: int | None = None,
    ) -> None:
        reason = reject_intent(
            intent,
            contract_multiplier=getattr(self.account, "multiplier", Decimal("1")),
            min_quantity=getattr(self.account, "min_quantity", None),
            max_quantity=getattr(self.account, "max_quantity", None),
            current_price=(
                self.account.mark
                if isinstance(self.account, LinearPerpetualAccountV2)
                else None
            ),
            price_tick=(
                self.account.tick
                if isinstance(self.account, LinearPerpetualAccountV2)
                else None
            ),
            qty_step=(
                self.account.step
                if isinstance(self.account, LinearPerpetualAccountV2)
                else None
            ),
            min_notional=(
                self.account.min_notional
                if isinstance(self.account, LinearPerpetualAccountV2)
                else None
            ),
            allow_reduce_only_below_min_notional=(
                self.host_policy_revision is not None
            ),
            allow_ioc=self.execution_model_revision == EXECUTION_REALISM_V2,
        )
        if reason is None and isinstance(self.account, SpotCashAccount):
            reason = reserved_spot_order_reason(self.account, intent, self._working_orders(), self.account.mark,
                                               max(self.taker_fee_bps, self.maker_fee_bps))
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
            eligible_after_sequence=current_sequence
            + 1
            + (
                self.latency_events
                if self.execution_model_revision == EXECUTION_REALISM_V2
                else 0
            ),
            oco_group=(
                None
                if not str(intent.get("oco_group") or "").strip()
                else str(intent["oco_group"])
            ),
            reduce_only=bool(intent.get("reduce_only") or False),
        )
        self._working_orders()
        self.orders.append(order)
        self._active_orders[order.order_id] = order
        self._indexed_order_count = len(self.orders)
        self._order_tif[order.order_id] = str(intent.get("tif") or "GTC").upper()
        if accepted_time_ms is None:
            accepted_time_ms = 0 if self._last_event is None else self._last_event.event_time_ms
        self._order_eligible_time_ms[order.order_id] = accepted_time_ms + (
            self.latency_ms
            if self.execution_model_revision == EXECUTION_REALISM_V2
            else 0
        )
        if self._market_head is not None and not self._fifo_compatible(len(self.orders) - 1, self._market_head):
            self._market_head = None
        self._lifecycle(order, "NEW")
        if isinstance(self.account, LinearPerpetualAccountV2):
            assert self.account.mark is not None
            fee_bps = (
                self.maker_fee_bps
                if order.type in {"LIMIT", "STOP_LIMIT"}
                else self.taker_fee_bps
            )
            try:
                self.account.reserve_order_margin(
                    order_id=order.order_id,
                    qty=self._opening_reserve_qty(order),
                    reference_price=self.account.mark,
                    estimated_fee=self._execution_fee(self.account.mark, order.qty, fee_bps),
                )
            except MarketDatasetError as exc:
                self.orders.pop()
                self._active_orders.pop(order.order_id, None)
                self._indexed_order_count = len(self.orders)
                self._order_tif.pop(order.order_id, None)
                self._order_eligible_time_ms.pop(order.order_id, None)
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

    def _enable_owned_market_queue(self) -> None:
        """Only the worker and private sensitivity clones own every order mutation.

        Then every quantity and status change ends in _lifecycle, which also
        keeps the running total of working market quantities.
        """
        self._market_head = None
        self._pending_trackable = False
        self._pending_market = None
        if (type(self) is not TradeSimulationKernel or type(self.account) is not ContractAccount
                or self.execution_model_revision != EXECUTION_REALISM_V2
                or not self._active_index_enabled or not self._resting_filter_enabled
                or self.market_observer is not None or self.order_policy is not None):
            return
        self._working_orders()
        self._pending_trackable = True
        if getenv("BACKTEST_MARKET_FIFO_ENABLED", "1").strip() != "1":
            return
        # Restore from the authoritative history. No queue state is persisted.
        start = len(self.orders) - len(self._active_orders)
        if all(self._fifo_compatible(i, start) for i in range(start, len(self.orders))):
            self._market_head = start

    def _fifo_compatible(self, i, start):
        order = self.orders[i]
        if (order.type != "MARKET" or order.oco_group is not None or order.reduce_only
                or self._order_tif.get(order.order_id) != "GTC"
                or self._active_orders.get(order.order_id) is not order
                or order.status not in {"OPEN", "PARTIAL"} or not order.qty.is_finite() or order.qty <= 0):
            return False
        if i == start:
            return True
        prior = self.orders[i - 1]
        return (order.eligible_after_sequence >= prior.eligible_after_sequence
                and self._order_eligible_time_ms.get(order.order_id, 0)
                >= self._order_eligible_time_ms.get(prior.order_id, 0))

    def _take_market(self, order, event, price, remaining):
        fill_qty = min(order.qty, remaining)
        slip = price * self.slippage_bps / Decimal("10000")
        fill_price = price + slip if order.side == "BUY" else price - slip
        return self._fill(order, event.sequence, fill_price, fill_qty, "NEXT_PRINT")

    def _match(self, event: MarketEvent) -> None:
        if isinstance(self.account, LinearPerpetualAccountV2):
            reprice(self, event)
        working = self._working_orders()
        if self._resting_filter_enabled and not working:
            return
        price = Decimal(str(event.payload["price"]))
        qty = Decimal(str(event.payload["qty"]))
        if self._market_head is not None:
            # Plain GTC markets form a contiguous suffix with monotone
            # eligibility. Once capacity is spent, no later order can fill,
            # trigger, expire or cancel a sibling on this print.
            remaining = qty * self.participation_rate
            while self._market_head < len(self.orders) and remaining > 0:
                order = self.orders[self._market_head]
                if (order.eligible_after_sequence > event.sequence
                        or self._order_eligible_time_ms.get(order.order_id, 0) > event.event_time_ms):
                    break
                remaining -= self._take_market(order, event, price, remaining)
                if order.status != "FILLED":
                    break
                self._market_head += 1
            return
        if self._resting_filter_enabled:
            # Non-crossing plain limits cannot change on this print. IOC must
            # still reach the eligibility/expiry path, even without a fill.
            # STOP_LIMIT is deliberately retained: activation is observable.
            candidates = [order for order in working
                       if order.type != "LIMIT"
                       or _print_crosses_limit(order, price)
                       or self._order_tif.get(order.order_id) == "IOC"]
            if not candidates:
                return
            # An external fill callback may amend a later order in this print.
            # Only discard individual orders when no such callback exists.
            if self.execution_reporter is None:
                working = candidates
        open_orders = [
            order
            for order in working
            if order.status in {"OPEN", "PARTIAL"}
            and order.eligible_after_sequence <= event.sequence
            and self._order_eligible_time_ms.get(order.order_id, 0)
            <= event.event_time_ms
        ]
        if self.order_policy is not None:
            for order in open_orders:
                self.order_policy(order, event)
        realism = self.execution_model_revision == EXECUTION_REALISM_V2
        remaining = qty * self.participation_rate if realism else qty
        for order in open_orders:
            if self.order_policy is not None and not self.order_policy(order, event):
                continue
            if remaining <= 0 and not realism:
                break
            if order.status not in {"OPEN", "PARTIAL"}:
                continue
            # A trigger belongs to the print even when earlier orders took all its capacity.
            if (realism and (order.type == "STOP" or (order.type == "STOP_LIMIT" and remaining <= 0))
                    and self._order_tif.get(order.order_id) == "GTC"
                    and not order.activated and _print_triggers_stop(order, price)):
                order.activated = True
            if remaining <= 0:
                continue
            if order.type == "MARKET":
                remaining -= self._take_market(order, event, price, remaining)
            elif order.type == "LIMIT" and _print_crosses_limit(order, price):
                assert order.limit_price is not None
                fill_qty = min(order.qty, remaining)
                remaining -= self._fill(
                    order,
                    event.sequence,
                    order.limit_price,
                    fill_qty,
                    "PRINT_THROUGH",
                    maker=_print_makes_order_maker(order, event),
                )
            elif order.type == "STOP" and (order.activated or _print_triggers_stop(order, price)):
                fill_qty = min(order.qty, remaining)
                slip = price * self.slippage_bps / Decimal("10000")
                fill_price = price + slip if order.side == "BUY" else price - slip
                remaining -= self._fill(order, event.sequence, fill_price, fill_qty, "STOP_PRINT")
            elif order.type == "STOP_LIMIT":
                activated_now = False
                if not order.activated and _print_triggers_stop(order, price):
                    order.activated = True
                    activated_now = True
                if order.activated and _print_crosses_limit(order, price):
                    assert order.limit_price is not None
                    fill_qty = min(order.qty, remaining)
                    remaining -= self._fill(
                        order,
                        event.sequence,
                        order.limit_price,
                        fill_qty,
                        "PRINT_THROUGH",
                        maker=(
                            not activated_now
                            and _print_makes_order_maker(order, event)
                        ),
                    )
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
        qty: Decimal,
        reason: str,
        *,
        maker: bool = False,
    ) -> Decimal:
        fill_qty = min(qty, order.qty)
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
        if isinstance(self.account, LinearPerpetualAccountV2) and self.execution_model_revision == EXECUTION_REALISM_V2:
            step = self.account.step
            # Only a part that capacity cut short is rounded; the whole order, or a close of the
            # whole position, fills as admitted even after the step changed.
            if (step is not None and fill_qty < order.qty
                    and not (order.reduce_only and fill_qty == reducible)
                    and (remainder := fill_qty % step)):
                fill_qty -= remainder
                if fill_qty == 0:
                    return fill_qty
        reduce_only_complete = order.reduce_only and fill_qty == reducible
        if isinstance(self.account, LinearPerpetualAccountV2):
            reprice(self, execution_price=price)
        if order.status not in {"OPEN", "PARTIAL"}:
            return Decimal("0")
        fee_bps = (
            self.maker_fee_bps
            if maker or (
                order.type in {"LIMIT", "STOP_LIMIT"}
                and reason not in {"PRINT_THROUGH", "DEPTH_WALK", "PINE_BAR_CLOSE"}
            )
            else self.taker_fee_bps
        )
        fee = self._execution_fee(price, fill_qty, fee_bps)
        if isinstance(self.account, SpotCashAccount):
            rejection = self.account.fill_rejection(side=order.side, price=price, qty=fill_qty, fee=fee)
            if rejection:
                reject_spot_fill(self, order, sequence, rejection)
                return Decimal("0")
        self.fee_total += fee
        order_qty_before = order.qty
        # The event loop already marked the account to its market observation.
        # Execution prices include slippage and must not replace that mark:
        # an open position incurs slippage loss on the fill event itself.
        position_before = self.account.position_qty
        def publish_fill():
            position_after = self.account.position_qty
            order.qty -= fill_qty
            order.status = "FILLED" if order.qty <= 0 or reduce_only_complete else "PARTIAL"
            if reduce_only_complete:
                order.qty = Decimal("0")
            if order.qty < 0:
                order.qty = Decimal("0")
            order.fill_price = price
            order.fill_sequence = sequence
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
            if order.status not in {"OPEN", "PARTIAL"}:
                self._active_orders.pop(order.order_id, None)
            if order.oco_group is not None and order.status == "FILLED":
                for sibling in tuple(self._working_orders()):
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
                order_margin_fraction=fill_qty / order_qty_before,
            )
            publish_account_liquidation(self)
        else:
            self.account.apply_fill(side=order.side, price=price, qty=fill_qty, fee=fee)
            publish_fill()
        return fill_qty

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
        tracker = self._pending_market
        if tracker is not None:
            active = len(self._active_orders)
            if active < PENDING_TRACK_STOP_ORDERS or tracker.changes > active:
                # The backlog cleared, or nothing read the total for longer than
                # a rebuild takes. Rebuilt from the index when it is needed again.
                self._pending_market = None
            elif not tracker.update(order):
                self._pending_market = None
                self._pending_trackable = False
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
                **({"reveal_sequence": self.order_reveal_sequence}
                   if self.order_reveal_sequence is not None else {}),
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
                **({"reveal_sequence": self.order_reveal_sequence}
                   if self.order_reveal_sequence is not None else {}),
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


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _order_side(orders: list[SimulatedOrder], order_id: str) -> str:
    for order in orders:
        if order.order_id == order_id:
            return order.side
    return "BUY"


def _print_crosses_limit(order: SimulatedOrder, price: Decimal) -> bool:
    if order.limit_price is None:
        return False
    if order.side == "BUY":
        return price <= order.limit_price
    return price >= order.limit_price


def _print_triggers_stop(order: SimulatedOrder, price: Decimal) -> bool:
    if order.stop_price is None:
        return False
    if order.side == "SELL":
        return price <= order.stop_price
    return price >= order.stop_price


def _print_makes_order_maker(order: SimulatedOrder, event: MarketEvent) -> bool:
    """Use tape aggressor truth; unknown aggression remains conservatively taker."""
    buyer_is_maker = event.payload.get("is_buyer_maker")
    if type(buyer_is_maker) is not bool:
        return False
    return buyer_is_maker if order.side == "BUY" else not buyer_is_maker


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
