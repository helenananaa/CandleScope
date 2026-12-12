"""BOOK_ASSISTED fills. Never assumes own queue position."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

from app.market_dataset.snapshot import MarketDatasetError, MarketEvent
from app.market_dataset.trades import assert_trade_stream
from app.market_dataset.snapshot import sha256_hex
from app.simulation.kernel import SimulationResult
from app.simulation.trade_kernel import TradeSimulationKernel, _print_crosses_limit, _print_triggers_stop
from app.simulation.linear_perp_account_v2 import LinearPerpetualAccountV2

BOOK_FILL_POLICY = "BOOK_ASSISTED_CONSERVATIVE_V1"
StrategyFn = Callable[[tuple[MarketEvent, ...], MarketEvent], list[dict]]


def assert_book_chain(events: tuple[MarketEvent, ...]) -> None:
    last_seq: int | None = None
    for event in events:
        if event.role != "ORDER_BOOK":
            continue
        payload = event.payload
        if payload.get("reset") is True:
            last_seq = None
            if payload.get("snapshot") is not True:
                raise MarketDatasetError("book reset requires snapshot", code="DATA_GAP_REJECTED")
        seq = payload.get("book_sequence")
        if seq is None:
            raise MarketDatasetError("book event missing sequence", code="DATA_QUALITY_FAILED")
        seq_i = int(seq)
        if last_seq is not None and seq_i != last_seq + 1 and payload.get("snapshot") is not True:
            raise MarketDatasetError("book sequence gap", code="DATA_GAP_REJECTED")
        last_seq = seq_i


@dataclass(slots=True)
class BookAssistedKernel(TradeSimulationKernel):
    fill_policy: str = BOOK_FILL_POLICY
    last_bid: Decimal | None = None
    last_ask: Decimal | None = None

    def snapshot(self, *, history_encoder=None):
        return {**TradeSimulationKernel.snapshot(self,history_encoder=history_encoder),
            "book_state":{"schema":"book-assisted/1","fill_policy":self.fill_policy,
                "bid":None if self.last_bid is None else str(self.last_bid),
                "ask":None if self.last_ask is None else str(self.last_ask)}}

    def restore(self,payload):
        from .book_checkpoint import corrupt,number
        state=payload.get("book_state") or {}
        if state.get("schema")!="book-assisted/1" or state.get("fill_policy")!=self.fill_policy:
            corrupt("book-assisted checkpoint identity differs")
        bid=None if state.get("bid") is None else number(state["bid"],positive=True)
        ask=None if state.get("ask") is None else number(state["ask"],positive=True)
        if (bid is None)!=(ask is None) or (bid is not None and bid>ask):
            corrupt("invalid checkpoint spread")
        TradeSimulationKernel.restore(self,payload)
        self.last_bid,self.last_ask=bid,ask

    def run(
        self,
        events: tuple[MarketEvent, ...],
        strategy: StrategyFn,
        *,
        warmup_events: int = 0,
    ) -> SimulationResult:
        assert_book_chain(events)
        trades = tuple(event for event in events if event.role == "TRADES")
        self.source_kind = assert_trade_stream(trades)
        visible: list[MarketEvent] = []
        trade_index = 0
        for event in events:
            if event.role == "ORDER_BOOK":
                self._apply_book(event)
                continue
            if event.role != "TRADES":
                continue
            self._last_event = event
            if not isinstance(self.account, LinearPerpetualAccountV2):
                self.account.mark = Decimal(str(event.payload["price"]))
            self._match(event)
            visible.append(event)
            intents = strategy(tuple(visible), event)
            if trade_index < warmup_events:
                intents = []
            self.decisions.append(
                {
                    "sequence": event.sequence,
                    "watermark_ms": event.event_time_ms,
                    "intents": intents,
                    "book_assisted": True,
                }
            )
            for intent in intents:
                self._enqueue(intent, current_sequence=event.sequence)
            trade_index += 1
        result = self.result()
        fills = result.fills
        ledger = {
            "fill_count": len(fills),
            "notional": str(
                sum(
                    (Decimal(str(fill["price"])) * Decimal(str(fill["qty"])) for fill in fills),
                    Decimal("0"),
                )
            ),
            "ambiguity_count": result.ambiguity_count,
        }
        return SimulationResult(
            decision_hash=result.decision_hash,
            fill_hash=result.fill_hash,
            ledger_hash=result.ledger_hash,
            report_hash=sha256_hex(
                {
                    "fidelity_mode": "BOOK_ASSISTED",
                    "source_event_kind": "TRADE_AND_L2",
                    "report_label": "BOOK_ASSISTED",
                    "queue_exact": False,
                    "fills": fills,
                    "ledger": ledger,
                }
            ),
            ambiguity_count=result.ambiguity_count,
            fills=fills,
        )

    def _apply_book(self, event: MarketEvent) -> None:
        payload = event.payload
        if payload.get("bid") is None or payload.get("ask") is None:
            raise MarketDatasetError("book event missing bid/ask", code="DATA_QUALITY_FAILED")
        bid = Decimal(str(payload["bid"]))
        ask = Decimal(str(payload["ask"]))
        if ask < bid:
            raise MarketDatasetError("crossed book is not usable", code="DATA_QUALITY_FAILED")
        self.last_bid = bid
        self.last_ask = ask

    def _match(self, event: MarketEvent) -> None:
        from .v2_margin import reprice
        if event.role == "ORDER_BOOK":
            self._apply_book(event)
            reprice(self, event)
            return
        reprice(self, event)
        if event.role != "TRADES":
            raise MarketDatasetError("book-assisted kernel expected a trade print", code="FIDELITY_UNSUPPORTED")
        if self.last_bid is None or self.last_ask is None:
            raise MarketDatasetError("trade arrived before a usable book", code="DATA_QUALITY_FAILED")
        bid = self.last_bid
        ask = self.last_ask
        print_price = Decimal(str(event.payload["price"]))
        remaining = Decimal(str(event.payload.get("qty") or "0"))
        open_orders = [
            order
            for order in self.orders
            if order.status in {"OPEN", "PARTIAL"}
            and order.eligible_after_sequence <= event.sequence
            and self._order_eligible_time_ms.get(order.order_id, 0) <= event.event_time_ms
        ]
        if self.order_policy is not None:
            for order in open_orders:
                self.order_policy(order, event)
        for order in open_orders:
            if self.order_policy is not None and not self.order_policy(order, event):
                continue
            if order.status not in {"OPEN", "PARTIAL"}:
                continue
            if order.type in {"STOP", "STOP_LIMIT"} and _print_triggers_stop(order, print_price):
                order.activated = True
            if remaining <= 0:
                continue
            if order.type == "MARKET" or (order.type == "STOP" and order.activated):
                price = ask if order.side == "BUY" else bid
                slip = price * self.slippage_bps / Decimal("10000")
                price = price + slip if order.side == "BUY" else price - slip
                fill_qty = min(order.qty, remaining)
                remaining -= self._fill(order, event.sequence, price, fill_qty, "BOOK_ASSISTED_PRINT")
            elif (order.type == "LIMIT" or (order.type == "STOP_LIMIT" and order.activated)) and order.limit_price is not None:
                opposite = ask if order.side == "BUY" else bid
                crossed = (
                    opposite <= order.limit_price
                    if order.side == "BUY"
                    else opposite >= order.limit_price
                )
                if crossed and _print_crosses_limit(order, print_price):
                    fill_qty = min(order.qty, remaining)
                    remaining -= self._fill(
                        order,
                        event.sequence,
                        order.limit_price,
                        fill_qty,
                        "BOOK_CONSERVATIVE_LIMIT",
                    )
