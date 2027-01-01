"""Transport-independent facade for trading accounts and the trade journal."""
from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from functools import wraps
from typing import Any, Callable, Protocol

from .journal import (
    field_timing,
    locked_risk,
    plan_timing,
    trade_metrics,
)
from .models import (
    ACCOUNT_KINDS,
    DEFAULT_PRACTICE_SETTINGS,
    ORDER_TYPES,
    PLANNED_ACCOUNT_KINDS,
    SIDES,
    TradingAccountError,
    bounded_text,
    conflict,
    dec_str,
    invalid,
    new_id,
    normalize_instrument,
    normalize_tags,
    not_found,
    now_ms,
    optional_decimal,
    to_decimal,
    valid_id,
)
from app.simulation.practice_account import (
    BAR_MS,
    Cursor,
    PracticeBuyingPower,
    PracticeMatcher,
    PracticeSettings,
    WorkingOrder,
    advance_cursor,
    reachable,
)
from app.data_engine.series_identity import KlineSeriesIdentity

from .account_models import MarketRules, market_rules
from .series import market_series, requested_series, series_text, series_view, stored_series
from .sessions import closed_between, market_calendar
from .stats import TradeFacts, compute_stats, journal_tags
from .journal_service import JournalService
from .store import TradingStore
from .trades import Trade, build_trades

ZERO = Decimal("0")
FRESH_PRICE_MS = 15_000
SUGGESTION_LOOKBACK_MS = 24 * 3600 * 1000
# A cursor whose candle, extremes and status are unchanged is written back at
# most this often; only its last close and observation time are newer.
CURSOR_FLUSH_MS = 10_000


class MarketPort(Protocol):
    """Read-only candle access used for marks, cursor seeding and excursions.

    A market that follows a provider series also receives ``series_identity``
    (ADR-DATA-002 D1c); the exchange's own series is read without it.
    """

    def latest_bar(self, exchange: str, market_type: str, symbol: str) -> dict[str, Any] | None: ...

    def bars(
        self,
        exchange: str,
        market_type: str,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int | None,
        limit: int,
    ) -> tuple[list[dict[str, Any]], bool]: ...


Instrument = tuple[str, str, str]


def _instrument_of(row: dict[str, Any]) -> Instrument:
    return (row["exchange"], row["market_type"], row["symbol"])


def _hedge_fields(row: dict[str, Any]) -> dict[str, str]:
    leg = row.get("position_side")
    if not leg:
        return {}
    opening = (leg == "LONG") == (row["side"] == "buy")
    return {"positionSide": leg, "positionEffect": "open" if opening else "close"}


def _fill_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "exchange": row["exchange"],
        "marketType": row["market_type"],
        "symbol": row["symbol"],
        **series_view(row.get("series_identity")),
        "side": row["side"],
        **_hedge_fields(row),
        "qty": dec_str(row["qty"]),
        "price": dec_str(row["price"]),
        "fee": dec_str(row["fee"]),
        "feeCurrency": row["fee_currency"],
        "liquidity": row["liquidity"],
        "orderId": row["order_id"],
        "tsMs": row["ts_ms"],
        "source": row["source"],
        "note": row["note"],
    }


def _order_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "accountId": row["account_id"],
        "exchange": row["exchange"],
        "marketType": row["market_type"],
        "symbol": row["symbol"],
        **series_view(row.get("series_identity")),
        "side": row["side"],
        **_hedge_fields(row),
        "type": row["type"],
        "qty": dec_str(row["qty"]),
        "limitPrice": dec_str(row["limit_price"]),
        "stopPrice": dec_str(row["stop_price"]),
        "reduceOnly": bool(row["reduce_only"]),
        "ocoGroup": row["oco_group"],
        "tag": row["tag"],
        "parentId": row["parent_id"],
        "bracketStop": dec_str(row["bracket_stop"]),
        "bracketTarget": dec_str(row["bracket_target"]),
        "status": row["status"],
        "createdAtMs": row["created_at_ms"],
        "updatedAtMs": row["updated_at_ms"],
        "fillPrice": dec_str(row["fill_price"]),
        "filledQty": dec_str(row["filled_qty"]),
        "filledAtMs": row["filled_at_ms"],
        "reason": row["reason"],
    }


def _working_order(row: dict[str, Any]) -> WorkingOrder:
    return WorkingOrder(
        id=row["id"],
        side=row["side"],
        type=row["type"],
        qty=row["qty"],
        created_at_ms=int(row["created_at_ms"]),
        limit_price=row["limit_price"],
        stop_price=row["stop_price"],
        reduce_only=bool(row["reduce_only"]),
        oco_group=row["oco_group"],
        tag=row["tag"],
        bracket_stop=row["bracket_stop"],
        bracket_target=row["bracket_target"],
        parent_id=row["parent_id"],
        position_side=row["position_side"],
        protection_trade_id=row["protection_trade_id"],
    )


def _cursor_from_row(row: dict[str, Any]) -> Cursor:
    return Cursor(
        bar_time=int(row["bar_time"]),
        seen_high=row["seen_high"],
        seen_low=row["seen_low"],
        last_close=row["last_close"],
        observed_ms=int(row["observed_ms"]),
        closes_only=bool(row["closes_only"]),
    )


def _cursor_key(cursor: Cursor, status: str, detail: str) -> tuple[Any, ...]:
    return (cursor.bar_time, cursor.seen_high, cursor.seen_low, cursor.closes_only, status, detail)


@dataclass(slots=True)
class _Feed:
    """In-memory practice cursor of one instrument; SQLite holds the last flush."""

    cursor: Cursor
    status: str
    detail: str
    flushed: tuple[Any, ...]
    flushed_at_ms: int
    flushed_cursor: Cursor
    # Last measured matcher step: live update -> applied (see practice_runtime).
    timing: dict[str, int] = field(default_factory=dict)
    # The kline series this market follows; None is the exchange's own.
    series: KlineSeriesIdentity | None = None


def _bar_decimal(bar: dict[str, Any], key: str) -> Decimal:
    value = bar[key]
    if isinstance(value, Decimal):
        return value
    return Decimal(repr(value) if isinstance(value, float) else str(value))


# Margins per contract the user entered on a practice account, for markets whose
# source publishes none (ADR-DATA-002 D5d). Kept in the settings JSON, keyed by
# "exchange|marketType|symbol"; symbols never contain "|".
CONTRACT_MARGINS = "contractMargins"
MAX_CONTRACT_MARGIN = Decimal("1000000000")


def _margin_key(instrument: Instrument) -> str:
    return "|".join(instrument)


def _contract_margin(settings: dict[str, Any], instrument: Instrument) -> Decimal | None:
    value = (settings.get(CONTRACT_MARGINS) or {}).get(_margin_key(instrument))
    return Decimal(value) if value else None


def _plain_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in settings.items() if key != CONTRACT_MARGINS}


def _kept_contract_margins(settings: dict[str, Any]) -> dict[str, Any]:
    margins = settings.get(CONTRACT_MARGINS)
    return {CONTRACT_MARGINS: margins} if margins else {}


def _contract_margin_views(settings: dict[str, Any]) -> list[dict[str, str]]:
    views = []
    for key, value in sorted((settings.get(CONTRACT_MARGINS) or {}).items()):
        exchange, market_type, symbol = key.split("|", 2)
        views.append({"exchange": exchange, "marketType": market_type, "symbol": symbol,
                      "marginPerContract": value})
    return views


def _ledger_snapshot(method):
    @wraps(method)
    def read(self, *args, **kwargs):
        with self.store.read_snapshot():
            return method(self, *args, **kwargs)
    return read


def _observed_state(method):
    @wraps(method)
    def update(self, *args, **kwargs):
        result = method(self, *args, **kwargs)
        # A successful matcher observation may only update the unflushed mark.
        # Wake readers without inventing a durable ledger revision for it.
        self.store.updates.notify("state")
        return result
    return update


class TradingAccountService(JournalService):
    def __init__(
        self,
        store: TradingStore,
        *,
        snapshot_dir: Path,
        market: MarketPort | None = None,
        clock: Callable[[], int] = now_ms,
        id_factory: Callable[[str], str] = new_id,
    ) -> None:
        super().__init__(store, snapshot_dir=snapshot_dir, clock=clock, id_factory=id_factory)
        self.market = market
        self._feeds: dict[Instrument, _Feed] = {}
        self._projection_state = threading.local()
        self._practice_position_version: tuple[int, int] | None = None
        self._practice_position_instruments: set[Instrument] = set()

    # ══════════════════════════════════════════════════════════
    #  Accounts
    # ══════════════════════════════════════════════════════════

    def _account(self, account_id: str) -> dict[str, Any]:
        account = self.store.account(account_id) if valid_id(account_id) else None
        if account is None:
            raise not_found("Account")
        return account

    @staticmethod
    def _practice_settings(raw: Any, *, base: dict[str, str] | None = None) -> dict[str, str]:
        source = DEFAULT_PRACTICE_SETTINGS.copy()
        if base is not None:
            source.update(base)
            # Accounts created before position modes always used net positions.
            source["positionMode"] = base.get("positionMode", "ONE_WAY")
        if raw is not None:
            if not isinstance(raw, dict):
                raise invalid("settings must be an object")
            for key in DEFAULT_PRACTICE_SETTINGS:
                if key in raw and raw[key] is not None:
                    source[key] = raw[key]
        mode = source["positionMode"]
        if mode not in ("ONE_WAY", "HEDGE"):
            raise invalid("Unsupported contract position mode")
        if base is not None and mode != base.get("positionMode", "ONE_WAY"):
            raise conflict("Position mode is fixed when an account is created")
        initial = to_decimal(source["initialBalance"], "initialBalance", positive=True)
        taker = to_decimal(source["takerFeeRate"], "takerFeeRate")
        maker = to_decimal(source["makerFeeRate"], "makerFeeRate")
        slippage = to_decimal(source["slippageBps"], "slippageBps")
        leverage = to_decimal(source["leverage"], "leverage", positive=True)
        if not (ZERO <= taker <= Decimal("0.01") and ZERO <= maker <= Decimal("0.01")):
            raise invalid("fee rates must be between 0 and 0.01")
        if not ZERO <= slippage <= Decimal("100"):
            raise invalid("slippageBps must be between 0 and 100")
        if not Decimal("1") <= leverage <= Decimal("125"):
            raise invalid("leverage must be between 1 and 125")
        return {
            "initialBalance": dec_str(initial) or "0",
            "takerFeeRate": dec_str(taker) or "0",
            "makerFeeRate": dec_str(maker) or "0",
            "slippageBps": dec_str(slippage) or "0",
            "positionMode": mode,
            "leverage": dec_str(leverage) or "1",
        }

    def create_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("kind") or "").strip()
        if kind in PLANNED_ACCOUNT_KINDS:
            raise conflict(
                "Exchange accounts are planned but not available yet",
                code="TRADING_ACCOUNT_KIND_PLANNED",
            )
        if kind not in ACCOUNT_KINDS:
            raise invalid("kind must be practice or manual")
        name = bounded_text(payload.get("name"), "name", maximum=80, required=True).strip()
        quote = bounded_text(payload.get("quoteCurrency") or "USDT", "quoteCurrency", maximum=12).strip().upper()
        settings = self._practice_settings(payload.get("settings")) if kind == "practice" else {}
        account_id = self.new_id("acc")
        created = self.clock()
        with self.store.transaction() as conn:
            self.store.insert(conn, "accounts", {
                "id": account_id,
                "kind": kind,
                "name": name,
                "quote_currency": quote,
                "settings_json": json.dumps(settings, sort_keys=True),
                "created_at_ms": created,
                "archived": 0,
            })
            if kind == "practice":
                self.store.insert(conn, "cash_flows", {
                    "id": self.new_id("cf"),
                    "account_id": account_id,
                    "kind": "initial",
                    "amount": settings["initialBalance"],
                    "ts_ms": created,
                    "note": "",
                })
        return self.account_view(self._account(account_id))

    def update_account(self, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        account = self._account(account_id)
        values: dict[str, Any] = {}
        if "name" in payload:
            values["name"] = bounded_text(payload.get("name"), "name", maximum=80, required=True).strip()
        if "archived" in payload:
            values["archived"] = 1 if payload.get("archived") else 0
        if "settings" in payload and account["kind"] == "practice":
            raw = payload.get("settings") or {}
            if isinstance(raw, dict) and "initialBalance" in raw:
                raw = {key: value for key, value in raw.items() if key != "initialBalance"}
            values["settings_json"] = json.dumps(
                {**self._practice_settings(raw, base=account["settings"]),
                 **_kept_contract_margins(account["settings"])},
                sort_keys=True,
            )
        if values:
            with self.store.transaction() as conn:
                self.store.update(conn, "accounts", values, "id = ?", (account_id,))
        return self.account_view(self._account(account_id))

    def reset_practice(self, account_id: str) -> dict[str, Any]:
        """Start a new practice period: balance back to the initial amount."""
        account = self._account(account_id)
        if account["kind"] != "practice":
            raise conflict("Only practice accounts can be reset")
        trades = self._trades(account_id)
        if any(trade.status == "open" for trade in trades):
            raise conflict("Close open positions before resetting", code="TRADING_POSITION_OPEN")
        now = self.clock()
        balance = self._balance(account_id, trades)
        initial = Decimal(account["settings"]["initialBalance"])
        with self.store.transaction() as conn:
            for row in self.store.orders(account_id, status="working", limit=10_000):
                self.store.update(conn, "orders", {
                    "status": "cancelled", "reason": "account_reset", "updated_at_ms": now,
                    "cancelled_at_ms": now,
                }, "id = ?", (row["id"],))
            self.store.insert(conn, "cash_flows", {
                "id": self.new_id("cf"),
                "account_id": account_id,
                "kind": "reset",
                "amount": initial - balance,
                "ts_ms": now,
                "note": "",
            })
        return self.account_summary(account_id)

    def account_view(self, account: dict[str, Any]) -> dict[str, Any]:
        kind = account["kind"]
        return {
            "id": account["id"],
            "kind": kind,
            "name": account["name"],
            "quoteCurrency": account["quote_currency"],
            "settings": ({"positionMode": "ONE_WAY", **_plain_settings(account["settings"])}
                         if kind == "practice" else account["settings"]),
            # Only accounts holding a figure carry the field, so other views stay as they were.
            **({"contractMargins": margins} if kind == "practice"
               and (margins := _contract_margin_views(account["settings"])) else {}),
            "createdAtMs": account["created_at_ms"],
            "archived": account["archived"],
            "capabilities": {
                "placeOrders": kind == "practice",
                "manualFills": kind == "manual",
                "sync": False,
            },
        }

    def list_accounts(self) -> dict[str, Any]:
        return {
            "accounts": [self.account_view(account) for account in self.store.accounts()],
            "kinds": list(ACCOUNT_KINDS),
            "plannedKinds": list(PLANNED_ACCOUNT_KINDS),
        }

    # ══════════════════════════════════════════════════════════
    #  Ledger projections
    # ══════════════════════════════════════════════════════════

    def _trades(self, account_id: str) -> list[Trade]:
        projection = getattr(self._projection_state, "trades", None)
        if projection is not None and account_id in projection:
            return projection[account_id]
        trades = build_trades(account_id, self.store.fills(account_id))
        if projection is not None:
            projection[account_id] = trades
        return trades

    def _balance(self, account_id: str, trades: list[Trade]) -> Decimal:
        cash = sum((row["amount"] for row in self.store.cash_flows(account_id)), ZERO)
        realized = sum((trade.realized_pnl - trade.fees for trade in trades), ZERO)
        return cash + realized

    def _trade_mark(self, trade: Trade) -> tuple[Decimal | None, int | None, str]:
        return self._mark((trade.exchange, trade.market_type, trade.symbol),
                          stored_series(trade.exchange, trade.series_identity))

    def _mark(self, instrument: Instrument, series: KlineSeriesIdentity | None) -> tuple[Decimal | None, int | None, str]:
        marks = getattr(self._projection_state, "marks", None)
        key = (instrument, series)
        if marks is not None and key in marks:
            return marks[key]
        value = self._read_mark(instrument, series)
        if marks is not None:
            marks[key] = value
        return value

    def _read_mark(self, instrument: Instrument, series: KlineSeriesIdentity | None) -> tuple[Decimal | None, int | None, str]:
        feed = self._feed(instrument)
        # A cursor prices only the series it follows.
        cursor = feed.cursor if feed is not None and feed.series == series else None
        now = self.clock()
        if cursor is not None and now - cursor.observed_ms <= FRESH_PRICE_MS:
            return cursor.last_close, cursor.observed_ms, "practice" if feed.status == "live" else "stale"
        if self.market is not None:
            try:
                bar = self.market.latest_bar(*instrument, **market_series(series))
            except Exception:
                bar = None
            if bar is not None:
                at = int(bar["time"]) * 1000
                current = self._current_bar(instrument, series, at, now)
                if cursor is None or at >= cursor.observed_ms or current:
                    return _bar_decimal(bar, "close"), at, "market" if current else "stale"
        if cursor is not None:
            return cursor.last_close, cursor.observed_ms, "stale"
        return None, None, "none"

    @contextmanager
    def _pinned_account_view(self):
        """Freeze the in-memory marks alongside the caller's current WAL snapshot."""
        if hasattr(self._projection_state, "feeds"):
            yield
            return
        with self.store.locked():
            self._projection_state.feeds = {key: replace(feed, timing=dict(feed.timing))
                                            for key, feed in self._feeds.items()}
        self._projection_state.marks = {}
        self._projection_state.trades = {}
        try:
            yield
        finally:
            del self._projection_state.marks
            del self._projection_state.feeds
            del self._projection_state.trades

    @_ledger_snapshot
    def account_state(self, account_id: str) -> dict[str, Any]:
        # Pin the cursor and every financial projection to the same WAL read.
        cursor = self.store.state_cursor()
        with self._pinned_account_view():
            summary = self.account_summary(account_id)
            try:
                trades, journal_error = self.list_trades(account_id)["trades"], None
            except Exception:
                # Keep financial views available if optional journal decoding
                # fails. Trades then lack their journal links, and say so.
                trades = [trade.to_dict(mark=self._trade_mark(trade)[0]
                                        if trade.status == "open" else None)
                          for trade in list(reversed(self._trades(account_id)))[:200]]
                journal_error = "Trading journal unavailable"
            # The journal itself is read on demand (list_entries); a full copy
            # in every frame could outgrow what a client accepts.
            return {"cursor": cursor, "summary": summary, "trades": trades,
                    "journalRevision": self._journal_revision(account_id, cursor["epoch"]),
                    "journalError": journal_error}

    def _journal_revision(self, account_id: str, epoch: str) -> str:
        """Changes whenever list_entries for this account may read differently.

        Journal writes advance the stored counter. Entry views also show
        phase, plan and position side from their linked trade, which fills
        alone can change (a back-dated manual exit, a deleted fill).
        """
        trades = {trade.id: trade for trade in self._trades(account_id)}
        linked = []
        for trade_id in self.store.linked_trade_ids(account_id):
            trade = trades.get(trade_id)
            linked.append([trade_id] if trade is None else
                          [trade_id, trade.opened_at_ms, trade.closed_at_ms, trade.position_side])
        digest = hashlib.sha256(json.dumps(linked, separators=(",", ":")).encode()).hexdigest()[:16]
        return f"{epoch}.{self.store.journal_revision(account_id)}.{digest}"

    @_ledger_snapshot
    def account_summary(self, account_id: str) -> dict[str, Any]:
        account = self._account(account_id)
        trades = self._trades(account_id)
        balance = self._balance(account_id, trades)
        leverage = Decimal(account["settings"].get("leverage", "1")) if account["kind"] == "practice" else Decimal(1)
        unrealized = ZERO
        used_margin = ZERO
        valuation_status = "current"
        positions = []
        for trade in trades:
            if trade.status != "open":
                continue
            mark, mark_ms, mark_source = self._trade_mark(trade)
            if mark is None:
                valuation_status = "unknown"
            elif valuation_status == "current" and mark_source == "stale":
                valuation_status = "stale"
            value = trade.unrealized_pnl(mark)
            unrealized += value or ZERO
            price = mark if mark is not None else (trade.avg_entry_price or ZERO)
            instrument = (trade.exchange, trade.market_type, trade.symbol)
            used_margin += self._rules(instrument, account).margin(trade.open_qty, price, leverage)
            view = trade.to_dict(mark=mark)
            view["markAtMs"] = mark_ms
            view["markSource"] = mark_source
            positions.append(view)
        equity = balance + unrealized
        working = [_order_view(row) for row in self.store.orders(account_id, status="working", limit=500)]
        instruments = {(row["exchange"], row["marketType"], row["symbol"]) for row in working}
        if account["kind"] == "practice":
            instruments.update(
                (trade.exchange, trade.market_type, trade.symbol)
                for trade in trades if trade.status == "open"
            )
        feeds = []
        for instrument in sorted(instruments):
            feed = self._feed(instrument)
            feeds.append({
                "exchange": instrument[0],
                "marketType": instrument[1],
                "symbol": instrument[2],
                **({"identity": feed.series.to_dict()} if feed and feed.series else {}),
                "status": feed.status if feed else "waiting",
                "detail": feed.detail if feed else "",
                "observedMs": feed.cursor.observed_ms if feed else None,
                "lastPrice": dec_str(feed.cursor.last_close) if feed else None,
                "lagMs": feed.timing.get("lagMs") if feed else None,
                "timing": dict(feed.timing) if feed and feed.timing else None,
            })
        return {
            "account": self.account_view(account),
            "balance": dec_str(balance),
            "equity": dec_str(equity),
            "unrealizedPnl": dec_str(unrealized),
            "usedMargin": dec_str(used_margin),
            "valuationStatus": valuation_status,
            "available": dec_str(equity - used_margin),
            "positions": positions,
            "workingOrders": working,
            "feeds": feeds,
            "closedTrades": sum(1 for trade in trades if trade.status == "closed"),
        }

    # ══════════════════════════════════════════════════════════
    #  Trades
    # ══════════════════════════════════════════════════════════

    @_ledger_snapshot
    def list_trades(self, account_id: str, *, status: str | None = None, limit: int = 200) -> dict[str, Any]:
        self._account(account_id)
        trades = self._trades(account_id)
        by_trade, _ = self._entries_by_trade(account_id)
        linked_ids = [entry["id"] for items in by_trade.values() for entry in items]
        revisions = self.store.revisions_for(linked_ids)
        selected = [trade for trade in reversed(trades) if status in (None, "", trade.status)][:limit]
        out = []
        for trade in selected:
            entries = by_trade.get(trade.id, [])
            note, plan = self._trade_note_and_plan(trade, entries, revisions)
            latest_fields = revisions[note["id"]][-1]["fields"] if note and revisions.get(note["id"]) else {}
            reviewed = any(latest_fields.get(key) for key in ("goodDecisions", "errors", "hypotheses", "adherence"))
            mark = None
            if trade.status == "open":
                mark = self._trade_mark(trade)[0]
            view = trade.to_dict(mark=mark)
            view.update({
                "noteId": note["id"] if note else None,
                "entryCount": len(entries),
                "needsReview": trade.status == "closed" and not reviewed,
                "plan": plan,
                "metrics": trade_metrics(trade, plan),
            })
            out.append(view)
        return {"trades": out}

    @_ledger_snapshot
    def account_stats(
        self,
        account_id: str,
        *,
        from_ms: int | None = None,
        to_ms: int | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Closed-trade statistics of one account; the period filters on close time."""
        account = self._account(account_id)
        if from_ms is not None and to_ms is not None and from_ms >= to_ms:
            raise invalid("from must be before to")
        wanted = normalize_tags(tags)
        trades = self._trades(account_id)
        closed = [
            trade for trade in trades
            if trade.closed_at_ms is not None
            and (from_ms is None or trade.closed_at_ms >= from_ms)
            and (to_ms is None or trade.closed_at_ms < to_ms)
        ]
        by_trade, _ = self._entries_by_trade(account_id)
        revisions = self.store.revisions_for(
            [entry["id"] for trade in closed for entry in by_trade.get(trade.id, [])]
        )
        facts = []
        for trade in closed:
            entries = by_trade.get(trade.id, [])
            note, plan = self._trade_note_and_plan(trade, entries, revisions)
            note_revisions = revisions.get(note["id"], []) if note else []
            latest = note_revisions[-1]["fields"] if note_revisions else {}
            facts.append(TradeFacts(
                trade=trade,
                risk=locked_risk(plan),
                tags=journal_tags(entries, latest),
                plan_timing=plan_timing(field_timing(note_revisions, trade)),
            ))
        if wanted:
            facts = [row for row in facts if all(tag in row.tags for tag in wanted)]
        return {
            "accountId": account_id,
            "accountKind": account["kind"],
            "quoteCurrency": account["quote_currency"],
            "filters": {"fromMs": from_ms, "toMs": to_ms, "tags": wanted},
            "openTrades": sum(1 for trade in trades if trade.status == "open"),
            **compute_stats(facts),
        }

    def _trade(self, account_id: str, trade_id: str) -> Trade:
        for trade in self._trades(account_id):
            if trade.id == trade_id:
                return trade
        raise not_found("Trade")

    @_ledger_snapshot
    def trade_detail(self, account_id: str, trade_id: str) -> dict[str, Any]:
        account = self._account(account_id)
        trades = self._trades(account_id)
        trade = next((item for item in trades if item.id == trade_id), None)
        if trade is None:
            raise not_found("Trade")
        by_trade, all_entries = self._entries_by_trade(account_id)
        entries = by_trade.get(trade.id, [])
        revisions = self.store.revisions_for([entry["id"] for entry in entries])
        note, plan = self._trade_note_and_plan(trade, entries, revisions)
        mark = None
        if trade.status == "open":
            mark = self._trade_mark(trade)[0]
        upper = trade.closed_at_ms or self.clock()
        candidates = [
            entry
            for entry in all_entries
            if entry["trade_id"] is None
            and entry["kind"] == "note"
            and _instrument_of(entry) == (trade.exchange, trade.market_type, trade.symbol)
            and trade.opened_at_ms - SUGGESTION_LOOKBACK_MS <= entry["created_at_ms"] <= upper
        ]
        candidate_revisions = self.store.revisions_for([entry["id"] for entry in candidates])
        suggestions = [
            self._link_suggestion(entry, candidate_revisions.get(entry["id"], []))
            for entry in candidates
        ]
        view = trade.to_dict(mark=mark)
        view.update({
            "noteId": note["id"] if note else None,
            "plan": plan,
            "metrics": trade_metrics(trade, plan),
            "entries": [
                self._entry_view(entry, revisions.get(entry["id"], []), trade, include_history=True)
                for entry in sorted(entries, key=lambda item: item["created_at_ms"])
            ],
            "linkSuggestions": suggestions,
        })
        if account["kind"] == "practice":
            view["protectionOrders"] = self._trade_protection_orders(trade, upper)
        return view

    def _trade_protection_orders(self, trade: Trade, upper: int) -> list[dict[str, Any]]:
        orders = self.store.all(
            """SELECT id, type, qty, limit_price, stop_price, parent_id, protection_trade_id,
                      status, created_at_ms, filled_at_ms, cancelled_at_ms, reason, updated_at_ms
                 FROM orders
                WHERE account_id = ? AND exchange = ? AND market_type = ? AND symbol = ?
                  AND side = ? AND reduce_only = 1 AND type IN ('stop', 'limit')
                  AND created_at_ms <= ?
                ORDER BY created_at_ms, id""",
            (trade.account_id, trade.exchange, trade.market_type, trade.symbol,
             "sell" if trade.direction == "long" else "buy", upper),
        )
        entry_orders = {leg.order_id for leg in trade.legs if leg.role in {"open", "add"}}
        protection_orders = []
        for order in orders:
            # The exit of a late entry works from before the ledger time of its fill.
            start = max(order["created_at_ms"], trade.opened_at_ms)
            if order["parent_id"] is not None:
                if order["parent_id"] not in entry_orders:
                    continue
            elif order["protection_trade_id"] != trade.id:
                # Late fills can change which trade appears to contain a legacy order's timestamp.
                continue
            end = None
            if order["status"] == "filled":
                end = order["filled_at_ms"]
            elif order["status"] == "cancelled":
                end = order["cancelled_at_ms"]
                if end is None and order["reason"] in {"user_cancelled", "account_reset"}:
                    # These actions took effect immediately on the ledger clock.
                    end = order["updated_at_ms"]
            if order["status"] != "working" and (end is None or end < start):
                continue
            is_stop = order["type"] == "stop"
            price = order["stop_price"] if is_stop else order["limit_price"]
            if price is None or price <= ZERO:
                continue
            protection_orders.append({
                "id": order["id"],
                "kind": "stopLoss" if is_stop else "takeProfit",
                "price": dec_str(price),
                "qty": dec_str(order["qty"]),
                "activeFromMs": start,
                "inactiveFromMs": end,
            })
        return protection_orders

    def trade_excursion(self, account_id: str, trade_id: str) -> dict[str, Any]:
        """MFE/MAE from candles over the holding period (an estimate)."""
        trade = self._trade(account_id, trade_id)
        if self.market is None:
            raise TradingAccountError("TRADING_MARKET_UNAVAILABLE", "Market data is unavailable", status=503)
        end = trade.closed_at_ms or self.clock()
        duration = max(0, end - trade.opened_at_ms)
        interval, step = ("1m", 60_000) if duration <= 2 * 86_400_000 else (
            ("15m", 900_000) if duration <= 30 * 86_400_000 else ("1h", 3_600_000)
        )
        start = trade.opened_at_ms - trade.opened_at_ms % step
        bars, complete = self.market.bars(
            trade.exchange, trade.market_type, trade.symbol, interval, start, end, 5_000,
            **market_series(stored_series(trade.exchange, trade.series_identity)),
        )
        avg = trade.avg_entry_price
        if not bars or avg is None:
            return {"available": False, "interval": interval, "complete": complete}
        high = max(_bar_decimal(bar, "high") for bar in bars)
        low = min(_bar_decimal(bar, "low") for bar in bars)
        favorable = (high - avg) if trade.direction == "long" else (avg - low)
        adverse = (avg - low) if trade.direction == "long" else (high - avg)
        favorable = max(favorable, ZERO)
        adverse = max(adverse, ZERO)
        by_trade, _ = self._entries_by_trade(account_id)
        entries = by_trade.get(trade.id, [])
        revisions = self.store.revisions_for([entry["id"] for entry in entries])
        _, plan = self._trade_note_and_plan(trade, entries, revisions)
        risk = Decimal(plan["riskUsdt"]) if plan and plan.get("riskUsdt") else None
        to_r = (lambda value: dec_str((value * trade.max_qty / risk).quantize(Decimal("0.01")))) \
            if risk and risk > 0 else (lambda value: None)
        return {
            "available": True,
            "interval": interval,
            "complete": complete,
            "bars": len(bars),
            "mfePrice": dec_str(favorable),
            "maePrice": dec_str(adverse),
            "mfePct": dec_str((favorable / avg * 100).quantize(Decimal("0.01"))),
            "maePct": dec_str((adverse / avg * 100).quantize(Decimal("0.01"))),
            "mfeR": to_r(favorable),
            "maeR": to_r(adverse),
        }

    # ══════════════════════════════════════════════════════════
    #  Practice orders
    # ══════════════════════════════════════════════════════════

    def _rules(self, instrument: Instrument, account: dict[str, Any] | None = None) -> MarketRules:
        """The account model the market's catalog row declares (ADR-DATA-002 D5b).

        With ``account``, a per-contract market whose source publishes no
        margin uses the margin the user entered for it there (D5d).
        """
        margin = _contract_margin(account["settings"], instrument) if account is not None else None
        return market_rules(self.market, instrument, account_margin=margin)

    def _settings(self, account: dict[str, Any], instrument: Instrument) -> PracticeSettings:
        settings = account["settings"]
        return PracticeSettings(
            taker_fee_rate=Decimal(settings["takerFeeRate"]),
            maker_fee_rate=Decimal(settings["makerFeeRate"]),
            slippage_bps=Decimal(settings["slippageBps"]),
            allow_short=self._rules(instrument).contract,
        )

    def market_rules(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The practice rules of one market, for the order ticket.

        With ``accountId``, they include the margin the user entered for the
        market on that account.
        """
        instrument = normalize_instrument(payload.get("exchange"), payload.get("marketType"), payload.get("symbol"))
        account = self._account(str(payload["accountId"])) if payload.get("accountId") else None
        return {"exchange": instrument[0], "marketType": instrument[1], "symbol": instrument[2],
                **self._rules(instrument, account).to_dict()}

    def set_contract_margin(self, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Enter or clear the margin per contract of a market whose source publishes none (D5d)."""
        account = self._account(account_id)
        if account["kind"] != "practice":
            raise conflict("Only practice accounts hold margin", code="TRADING_ORDERS_UNSUPPORTED")
        if account["archived"]:
            raise conflict("Archived accounts cannot change their markets")
        instrument = normalize_instrument(payload.get("exchange"), payload.get("marketType"), payload.get("symbol"))
        rules = self._rules(instrument)
        if not rules.takes_account_margin:
            raise conflict(
                "This market's source publishes its margin" if rules.margin_source == "catalog"
                else "This market does not hold a fixed margin per contract",
                code="TRADING_MARGIN_NOT_APPLICABLE",
            )
        raw = payload.get("marginPerContract")
        margin = None if raw in (None, "") else to_decimal(raw, "marginPerContract", positive=True)
        if margin is not None and margin > MAX_CONTRACT_MARGIN:
            raise invalid("marginPerContract is too large")
        with self.store.transaction() as conn:
            if margin is None and self._holds_market(account_id, instrument):
                raise conflict("Close the position and its orders before clearing the margin",
                               code="TRADING_POSITION_OPEN")
            # Read again under the write lock, so a settings change made meanwhile is kept.
            account = self._account(account_id)
            margins = dict(account["settings"].get(CONTRACT_MARGINS) or {})
            key = _margin_key(instrument)
            if margin is None:
                margins.pop(key, None)
            else:
                margins[key] = dec_str(margin)
            settings = {**_plain_settings(account["settings"]), **({CONTRACT_MARGINS: margins} if margins else {})}
            self.store.update(conn, "accounts", {"settings_json": json.dumps(settings, sort_keys=True)},
                              "id = ?", (account_id,))
        return self.market_rules({"exchange": instrument[0], "marketType": instrument[1],
                                  "symbol": instrument[2], "accountId": account_id})

    def _holds_market(self, account_id: str, instrument: Instrument) -> bool:
        """Whether the account has an open position or a working order in ``instrument``."""
        if any(trade.status == "open" and (trade.exchange, trade.market_type, trade.symbol) == instrument
               for trade in self._trades(account_id)):
            return True
        return any(row["account_id"] == account_id for row in self.store.working_orders_for(*instrument))

    def _current_bar(self, instrument: Instrument, series: KlineSeriesIdentity | None, at_ms: int, now: int) -> bool:
        """Whether the candle opened at ``at_ms`` still carries the market's price.

        A candle from the last two minutes does. So does an older one when the
        market has been closed since (ADR-DATA-002 D2): it has no later price.
        """
        return now - at_ms <= 2 * BAR_MS or closed_between(
            market_calendar(self.market, instrument, series), at_ms + BAR_MS, now - 2 * BAR_MS)

    def _market_closed(self, instrument: Instrument, series: KlineSeriesIdentity | None, now: int) -> bool:
        """Whether the market's session calendar has it closed this minute (ADR-DATA-002 D5a)."""
        minute_ms = now // BAR_MS * BAR_MS
        return closed_between(market_calendar(self.market, instrument, series), minute_ms, now)

    def _reference_price(
        self, instrument: Instrument, series: KlineSeriesIdentity | None, client_price: Decimal | None,
    ) -> tuple[Decimal, str]:
        now = self.clock()
        feed = self._feed(instrument)
        if (feed is not None and feed.status == "live" and feed.series == series
                and now - feed.cursor.observed_ms <= FRESH_PRICE_MS):
            return feed.cursor.last_close, "practice_feed"
        if self.market is not None:
            try:
                bar = self.market.latest_bar(*instrument, **market_series(series))
            except Exception:
                bar = None
            if bar is not None and self._current_bar(instrument, series, int(bar["time"]) * 1000, now):
                return _bar_decimal(bar, "close"), "market_feed"
        if client_price is not None and client_price > 0:
            return client_price, "chart"
        raise TradingAccountError(
            "TRADING_NO_PRICE",
            "No current price is available for this market yet",
            status=409,
        )

    def _seed_cursor(
        self, conn, instrument: Instrument, series: KlineSeriesIdentity | None, price: Decimal, now: int,
    ) -> None:
        bar = None
        if self.market is not None:
            try:
                bar = self.market.latest_bar(*instrument, **market_series(series))
            except Exception:
                bar = None
        minute = now // BAR_MS * 60
        if bar is not None and int(bar["time"]) == minute:
            values = {
                "bar_time": minute,
                "seen_high": max(_bar_decimal(bar, "high"), price),
                "seen_low": min(_bar_decimal(bar, "low"), price),
                "last_close": price,
                "closes_only": 0,
            }
        else:
            values = {
                "bar_time": minute,
                "seen_high": price,
                "seen_low": price,
                "last_close": price,
                "closes_only": 1,
            }
        self.store.upsert_cursor(conn, {
            "exchange": instrument[0],
            "market_type": instrument[1],
            "symbol": instrument[2],
            **values,
            "observed_ms": now,
            "status": "live",
            "detail": "",
            "updated_at_ms": now,
            # Seeding starts a new run of this market, on the series it is ordered on.
            "series_identity": series_text(series),
        })

    def place_order(self, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        # Serialize with the matcher so position and margin checks see the
        # same ledger the order is written against.
        with self.store.transaction() as conn:
            return self._place_order(conn, account_id, payload)

    def _place_order(self, conn, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        account = self._account(account_id)
        if account["kind"] != "practice":
            raise conflict("This account cannot place orders", code="TRADING_ORDERS_UNSUPPORTED")
        client_id = payload.get("clientOrderId")
        previous = None
        placement_key = None
        if client_id is not None:
            if not valid_id(client_id) or not client_id.startswith("ord_") or client_id.endswith("~r"):
                raise invalid("Invalid clientOrderId")
            previous = self.store.order(client_id)
            if previous is not None and previous["account_id"] != account_id:
                raise conflict("Order creation identifier is already in use")
            placement_key = f"practice_order_placement:{client_id}"
        if account["archived"] and previous is None:
            raise conflict("Archived accounts cannot place orders")
        instrument = normalize_instrument(payload.get("exchange"), payload.get("marketType"), payload.get("symbol"))
        series = requested_series(instrument[0], payload.get("identity"))
        side = str(payload.get("side") or "").lower()
        order_type = str(payload.get("type") or "").lower()
        leg = payload.get("positionSide")
        effect = payload.get("positionEffect")
        reduce_only = bool(payload.get("reduceOnly"))
        if leg is not None or effect is not None:
            if leg not in ("LONG", "SHORT") or effect not in ("open", "close"):
                raise invalid("Hedge orders require positionSide and positionEffect")
            expected_side = "buy" if (leg == "LONG") == (effect == "open") else "sell"
            closes_position = effect == "close"
            if (("side" in payload and side != expected_side)
                    or ("reduceOnly" in payload and payload["reduceOnly"] is not closes_position)):
                raise invalid("Order side and reduceOnly must match the hedge intent")
            side, reduce_only = expected_side, closes_position
        if side not in SIDES:
            raise invalid("side must be buy or sell")
        if order_type not in ORDER_TYPES:
            raise invalid("type must be market, limit or stop")
        qty = to_decimal(payload.get("qty"), "qty", positive=True)
        limit_price = optional_decimal(payload.get("limitPrice"), "limitPrice", positive=True)
        stop_price = optional_decimal(payload.get("stopPrice"), "stopPrice", positive=True)
        bracket_stop = optional_decimal(payload.get("bracketStop"), "bracketStop", positive=True)
        bracket_target = optional_decimal(payload.get("bracketTarget"), "bracketTarget", positive=True)
        client_price = optional_decimal(payload.get("referencePrice"), "referencePrice", positive=True)
        fields = {
            "exchange": instrument[0], "market_type": instrument[1], "symbol": instrument[2],
            "side": side, "type": order_type, "qty": qty, "limit_price": limit_price,
            "stop_price": stop_price, "reduce_only": int(reduce_only), "position_side": leg,
            "bracket_stop": bracket_stop, "bracket_target": bracket_target,
        }
        if placement_key is not None:
            # The chart's reference price moves between attempts, so a retry may send another one.
            request = {"series": series_text(series), "tradeId": payload.get("tradeId")}
            if previous is not None:
                metadata = self.store.one("SELECT value FROM meta WHERE key = ?", (placement_key,))
                # Stored amounts are canonical decimal text, so compare in that form.
                stored = lambda value: dec_str(value) if isinstance(value, Decimal) else value
                if metadata is None or any(stored(previous[key]) != stored(value) for key, value in fields.items()):
                    raise conflict("Order creation identifier is already in use")
                placement = json.loads(metadata["value"])
                if placement["request"] != request:
                    raise conflict("Order creation identifier is already in use")
                response = placement["response"]
                # It still waits only if the market has not opened since the order was placed.
                response["waitsForOpen"] = (response["waitsForOpen"] and previous["status"] == "working"
                                            and closed_between(market_calendar(self.market, instrument, series),
                                                               int(previous["created_at_ms"]), self.clock()))
                return {"order": _order_view(previous), **response}

        if order_type == "limit" and limit_price is None:
            raise invalid("limitPrice is required for limit orders")
        if order_type == "stop" and stop_price is None:
            raise invalid("stopPrice is required for stop orders")
        if reduce_only and (bracket_stop is not None or bracket_target is not None):
            raise invalid("reduce-only orders cannot carry a bracket")
        rules = self._rules(instrument, account)
        if account["settings"].get("positionMode") == "HEDGE" and rules.contract:
            if leg is None:
                raise invalid("Hedge orders require positionSide and positionEffect")
        elif leg is not None:
            raise invalid("This market does not accept hedge order intent")

        now = self.clock()
        working_rows = self.store.working_orders_for(*instrument)
        seed_cursor = not working_rows and instrument not in self.working_instruments()
        if not seed_cursor:
            # Every account matches this market on one cursor, so it keeps the
            # series it follows until its last order and position are gone.
            feed = self._feed(instrument)
            followed = feed.series if feed is not None else None
            if series is not None and series != followed:
                raise conflict("This market is already followed on another data series",
                               code="TRADING_SERIES_MISMATCH")
            series = followed
        reference, price_source = self._reference_price(instrument, series, client_price)
        trades = self._trades(account_id)
        target = next((trade for trade in trades if trade.status == "open" and trade.position_side == leg
                       and (trade.exchange, trade.market_type, trade.symbol) == instrument), None)
        position = target.open_qty * target.sign if target else ZERO
        if payload.get("tradeId") is not None and (not reduce_only or not target or payload["tradeId"] != target.id):
            raise conflict("The selected position has already closed", code="TRADING_NOTHING_TO_REDUCE")
        settings = self._settings(account, instrument)
        direction = Decimal(1) if side == "buy" else Decimal(-1)

        if order_type == "stop":
            assert stop_price is not None
            if (side == "buy" and stop_price <= reference) or (side == "sell" and stop_price >= reference):
                raise invalid("Stop price would trigger immediately", code="TRADING_STOP_WOULD_TRIGGER")
        entry_price = {"market": reference, "limit": limit_price, "stop": stop_price}[order_type] or reference
        if bracket_stop is not None and (bracket_stop - entry_price) * direction >= 0:
            raise invalid("Stop-loss must be on the losing side of the entry", code="TRADING_BRACKET_INVALID")
        if bracket_target is not None and (bracket_target - entry_price) * direction <= 0:
            raise invalid("Take-profit must be on the winning side of the entry", code="TRADING_BRACKET_INVALID")
        if reduce_only and (position == 0 or (position > 0) == (direction > 0)):
            raise conflict("There is no position to reduce", code="TRADING_NOTHING_TO_REDUCE")
        if not reduce_only and not settings.allow_short and side == "sell" and position - qty < 0:
            raise conflict("Spot practice cannot sell more than you hold", code="TRADING_INSUFFICIENT_POSITION")
        increases = not reduce_only and (position == 0 or (position > 0) == (direction > 0))
        # Off-grid quantities are refused, except one closing the whole position:
        # it may predate the market's declared grid (ADR-DATA-002 D5c).
        closes_all = not increases and qty == abs(position)
        if not closes_all and (off_grid := rules.quantity_error(qty)):
            raise invalid(off_grid, code="TRADING_QUANTITY_RULE")
        if increases and rules.takes_account_margin and rules.margin_per_contract is None:
            raise conflict("Enter this market's margin per contract first: its data source publishes none",
                           code="TRADING_MARGIN_REQUIRED")
        if increases and not rules.opens_positions:
            # Closing what is already open stays possible.
            raise conflict(
                "Practice accounts cannot open positions in this market: "
                + ("coin-settled contracts are" if rules.account_model == "crypto_inverse"
                   else "contracts without a declared size are") + " not simulated yet",
                code="TRADING_ACCOUNT_MODEL_UNSUPPORTED",
            )
        if increases:
            summary = self.account_summary(account_id)
            # Cash is fully paid, linear contracts use the account's leverage and
            # per-contract markets their margin per contract.
            required = rules.margin(qty, entry_price, Decimal(account["settings"]["leverage"]))
            available = Decimal(summary["available"])
            if required > available:
                raise conflict(
                    f"Not enough available balance (needs {dec_str(required)}, available {dec_str(available)})",
                    code="TRADING_INSUFFICIENT_BALANCE",
                )

        protection_trade_id = target.id if reduce_only and target else None
        order_id = client_id if client_id is not None else self.new_id("ord")
        row = {
            **fields,
            "id": order_id,
            "account_id": account_id,
            "series_identity": series_text(series),
            "oco_group": None,
            "tag": "exit" if reduce_only else "entry",
            "parent_id": None,
            "protection_trade_id": protection_trade_id,
            "status": "working",
            "created_at_ms": now,
            "updated_at_ms": now,
        }
        marketable = order_type == "market" or (
            order_type == "limit" and limit_price is not None
            and ((side == "buy" and limit_price >= reference) or (side == "sell" and limit_price <= reference))
        )
        # Nothing trades while the market is closed: a marketable order waits
        # and fills at the next open (ADR-DATA-002 D5a).
        waits_for_open = marketable and self._market_closed(instrument, series, now)
        marketable = marketable and not waits_for_open
        if seed_cursor:
            self._seed_cursor(conn, instrument, series, reference, now)
        self.store.insert(conn, "orders", row)
        if marketable:
            # A marketable order fills now against the reference price.
            # Other working orders join the session so a fill that closes
            # the position also retires its reduce-only exits.
            order = _working_order(row)
            siblings = [
                _working_order(item) for item in working_rows if item["account_id"] == account_id
            ]
            book = self._buying_power(account, instrument, trades)
            matcher = PracticeMatcher(
                [*siblings, order], position, settings, buying_power=book,
                new_fill_id=lambda: self.new_id("fil"),
                new_order_id=lambda: self.new_id("ord"),
            )
            # Immediate one-way orders keep the admission check above.
            if not matcher.execute(order, reference, now, liquidity="taker", check_buying_power=not book.one_way):
                reason, _ = matcher.result.cancelled[order.id]
                raise conflict(reason, code="TRADING_" + reason.upper())
            self._persist_match(conn, account, instrument, series, matcher, now)
        if seed_cursor:
            # Reload the freshly seeded cursor on next use.
            self._feeds.pop(instrument, None)
        stored = self.store.order(order_id)
        assert stored is not None
        response = {"priceSource": price_source, "referencePrice": dec_str(reference), "waitsForOpen": waits_for_open}
        if placement_key is not None:
            # The placement quote is transient and cannot be reconstructed from the eventual fill price.
            self.store.insert(conn, "meta", {
                "key": placement_key,
                "value": json.dumps({"request": request, "response": response}),
            })
        return {"order": _order_view(stored), **response}

    def cancel_order(self, account_id: str, order_id: str) -> dict[str, Any]:
        with self.store.locked():
            return self._cancel_order(account_id, order_id)

    def _cancel_order(self, account_id: str, order_id: str) -> dict[str, Any]:
        self._account(account_id)
        row = self.store.order(order_id) if valid_id(order_id) else None
        if row is None or row["account_id"] != account_id:
            raise not_found("Order")
        if row["status"] != "working":
            raise conflict("Order is no longer working", code="TRADING_ORDER_NOT_WORKING")
        now = self.clock()
        with self.store.transaction() as conn:
            self.store.update(conn, "orders", {
                "status": "cancelled", "reason": "user_cancelled", "updated_at_ms": now,
                "cancelled_at_ms": now,
            }, "id = ? AND status = 'working'", (order_id,))
        stored = self.store.order(order_id)
        assert stored is not None
        return {"order": _order_view(stored)}

    def list_orders(self, account_id: str, *, status: str | None = None) -> dict[str, Any]:
        self._account(account_id)
        return {"orders": [_order_view(row) for row in self.store.orders(account_id, status=status)]}

    def _persist_match(
        self,
        conn,
        account: dict[str, Any],
        instrument: Instrument,
        series: KlineSeriesIdentity | None,
        matcher: PracticeMatcher,
        now: int,
    ) -> None:
        result = matcher.result
        followed = series_text(series)
        for child in result.created:
            self.store.insert(conn, "orders", {
                "id": child.id,
                "account_id": account["id"],
                "exchange": instrument[0],
                "market_type": instrument[1],
                "symbol": instrument[2],
                "series_identity": followed,
                "side": child.side,
                "type": child.type,
                "qty": child.qty,
                "limit_price": child.limit_price,
                "stop_price": child.stop_price,
                "reduce_only": int(child.reduce_only),
                "position_side": child.position_side,
                "protection_trade_id": child.protection_trade_id,
                "oco_group": child.oco_group,
                "tag": child.tag,
                "parent_id": child.parent_id,
                "bracket_stop": None,
                "bracket_target": None,
                "status": "working",
                "created_at_ms": child.created_at_ms,
                "updated_at_ms": now,
            })
        for fill in result.fills:
            self.store.insert(conn, "fills", {
                "id": fill.fill_id or self.new_id("fil"),
                "position_side": fill.position_side,
                "account_id": account["id"],
                "exchange": instrument[0],
                "market_type": instrument[1],
                "symbol": instrument[2],
                "series_identity": followed,
                "side": fill.side,
                "qty": fill.qty,
                "price": fill.price,
                "fee": fill.fee,
                "fee_currency": account["quote_currency"],
                "liquidity": fill.liquidity,
                "order_id": fill.order_id,
                "ts_ms": fill.ts_ms,
                "source": "practice",
                "created_at_ms": now,
                "note": "",
            })
        for order_id, (price, ts_ms, qty) in result.filled.items():
            self.store.update(conn, "orders", {
                "status": "filled",
                "fill_price": price,
                "filled_qty": qty,
                "filled_at_ms": ts_ms,
                "updated_at_ms": now,
            }, "id = ?", (order_id,))
        for order_id, (reason, ts_ms) in result.cancelled.items():
            self.store.update(conn, "orders", {
                "status": "cancelled", "reason": reason, "updated_at_ms": now,
                "cancelled_at_ms": ts_ms,
            }, "id = ? AND status = 'working'", (order_id,))

    # ── practice feeds ──────────────────────────────────────────
    # The matcher advances a cursor per instrument several times a second.
    # It lives in memory; SQLite is written when the candle, its extremes or
    # the status change, when orders fill, and otherwise every
    # CURSOR_FLUSH_MS. Losing the unflushed tail on a crash only replays a
    # path that produced no fills (every fill is written with its cursor).

    def _feed(self, instrument: Instrument) -> _Feed | None:
        frozen = getattr(self._projection_state, "feeds", None)
        if frozen is not None:
            if instrument not in frozen:
                row = self.store.cursor(*instrument)
                if row is None:
                    frozen[instrument] = None
                else:
                    cursor = _cursor_from_row(row)
                    frozen[instrument] = _Feed(cursor, row["status"], row["detail"],
                        _cursor_key(cursor, row["status"], row["detail"]), int(row["updated_at_ms"]), cursor,
                        series=stored_series(instrument[0], row.get("series_identity")))
            return frozen[instrument]
        with self.store.locked():
            feed = self._feeds.get(instrument)
            if feed is None:
                row = self.store.cursor(*instrument, current=True)
                if row is None:
                    return None
                cursor = _cursor_from_row(row)
                feed = _Feed(
                    cursor=cursor,
                    status=row["status"],
                    detail=row["detail"],
                    flushed=_cursor_key(cursor, row["status"], row["detail"]),
                    flushed_at_ms=int(row["updated_at_ms"]),
                    flushed_cursor=cursor,
                    series=stored_series(instrument[0], row.get("series_identity")),
                )
                self._feeds[instrument] = feed
            return feed

    def _write_feed(self, conn, instrument: Instrument, cursor: Cursor, status: str, detail: str, now: int) -> None:
        self.store.upsert_cursor(conn, {
            "exchange": instrument[0],
            "market_type": instrument[1],
            "symbol": instrument[2],
            "bar_time": cursor.bar_time,
            "seen_high": cursor.seen_high,
            "seen_low": cursor.seen_low,
            "last_close": cursor.last_close,
            "closes_only": int(cursor.closes_only),
            "observed_ms": cursor.observed_ms,
            "status": status,
            "detail": detail,
            "updated_at_ms": now,
        })

    @staticmethod
    def _mark_flushed(feed: _Feed, cursor: Cursor, status: str, detail: str, now: int) -> None:
        feed.cursor, feed.status, feed.detail = cursor, status, detail
        feed.flushed = _cursor_key(cursor, status, detail)
        feed.flushed_at_ms = now
        feed.flushed_cursor = cursor

    @_observed_state
    def apply_market_bars(
        self,
        instrument: Instrument,
        bars: list[dict[str, Any]],
        *,
        observed_ms: int,
        status: str = "live",
        detail: str = "",
    ) -> int:
        """Replay candles for one instrument through every practice account.

        ``bars`` are 1m candles in ascending time starting at or after the
        cursor; the caller guarantees there is no gap. Returns the fill count.
        """
        detail = detail[:500]
        with self.store.locked():
            feed = self._feed(instrument)
            if feed is None:
                return 0
            cursor = feed.cursor
            chunks = []
            calendar = market_calendar(self.market, instrument, feed.series) if bars else None
            for bar in bars:
                bar_time = int(bar["time"])
                bar_end_ms = bar_time * 1000 + BAR_MS - 1
                # A candle after a closure opens with a gap (ADR-DATA-002 D5a).
                after_closure = calendar is not None and bar_time > cursor.bar_time + BAR_MS // 1000 and closed_between(
                    calendar, cursor.bar_time * 1000 + BAR_MS, bar_time * 1000 - 1)
                cursor, chunk = advance_cursor(
                    cursor,
                    bar_time,
                    _bar_decimal(bar, "open"),
                    _bar_decimal(bar, "high"),
                    _bar_decimal(bar, "low"),
                    _bar_decimal(bar, "close"),
                    observed_ms=min(observed_ms, bar_end_ms),
                    after_closure=after_closure,
                )
                if chunk is not None and (len(chunk.points) > 1 or chunk.after_closure):
                    chunks.append(chunk)
            if bars:
                open_ms = cursor.bar_time * 1000
                price_observed_ms = (
                    max(cursor.observed_ms, observed_ms)
                    if self._current_bar(instrument, feed.series, open_ms, observed_ms)
                    else min(cursor.observed_ms, open_ms + BAR_MS - 1)
                )
                cursor = replace(cursor, observed_ms=price_observed_ms)

            now = self.clock()
            due = cursor != feed.flushed_cursor and now - feed.flushed_at_ms >= CURSOR_FLUSH_MS
            candidates = False
            if chunks:
                low = min(min(chunk.points) for chunk in chunks)
                high = max(max(chunk.points) for chunk in chunks)
                candidates = any(reachable(_working_order(row), low, high)
                                 for row in self.store.working_orders_for(*instrument))
            fills = 0
            if candidates or due or _cursor_key(cursor, status, detail) != feed.flushed:
                with self.store.transaction() as conn:
                    if candidates:
                        rows = self.store.working_orders_for(*instrument)
                        for account, matcher in self._match_sessions(instrument, rows):
                            for chunk in chunks:
                                matcher.run(chunk)
                            self._persist_match(conn, account, instrument, feed.series, matcher, now)
                            fills += len(matcher.result.fills)
                    self._write_feed(conn, instrument, cursor, status, detail, now)
                self._mark_flushed(feed, cursor, status, detail, now)
            else:
                feed.cursor, feed.status, feed.detail = cursor, status, detail
            return fills

    def _buying_power(self, account: dict[str, Any], instrument: Instrument, trades: list[Trade]) -> PracticeBuyingPower:
        one_way = account["settings"].get("positionMode") != "HEDGE"
        capital = self._balance(account["id"], trades)
        leverage = Decimal(account["settings"]["leverage"])
        marks_available = True
        committed_ms = 0
        quantities = {}
        trade_ids = {}
        for trade in trades:
            key = (trade.exchange, trade.market_type, trade.symbol)
            if key == instrument and (one_way or trade.position_side):
                committed_ms = max(committed_ms, trade.legs[-1].ts_ms)
            if not trade.open_qty:
                continue
            if key == instrument:
                quantities[trade.position_side] = trade.open_qty * trade.sign
                trade_ids[trade.position_side] = trade.id
                cost = trade.remaining_cost if one_way else trade.open_qty * trade.avg_entry_price
                capital -= trade.sign * cost
            else:
                mark, _, _ = self._trade_mark(trade)
                if mark is None:
                    if not one_way:
                        # Hedge buying power requires marks for all collateral.
                        marks_available = False
                        continue
                    mark = trade.avg_entry_price
                else:
                    capital += trade.unrealized_pnl(mark)
                capital -= self._rules(key, account).margin(trade.open_qty, mark, leverage)
        rules = self._rules(instrument, account)
        return PracticeBuyingPower(capital if marks_available else None,
                                   leverage if rules.leveraged else Decimal(1), quantities, trade_ids, committed_ms,
                                   margin_per_unit=rules.margin_per_unit, one_way=one_way)

    def _match_sessions(
        self, instrument: Instrument, rows: list[dict[str, Any]],
    ) -> list[tuple[dict[str, Any], PracticeMatcher]]:
        by_account: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_account.setdefault(row["account_id"], []).append(row)
        sessions: list[tuple[dict[str, Any], PracticeMatcher]] = []
        for account_id, orders in by_account.items():
            account = self.store.account(account_id)
            if account is None or account["kind"] != "practice":
                continue
            trades = self._trades(account_id)
            book = self._buying_power(account, instrument, trades)
            working = [_working_order(row) for row in orders]
            if book.one_way and any(order.reduce_only for order in working):
                # An old bracket may have only its parent order recorded, and an old late
                # fill may have become the first leg, and so the id, of the exit's trade.
                entries = {}
                for trade in trades:
                    if (trade.exchange, trade.market_type, trade.symbol) == instrument:
                        for leg in trade.legs:
                            if leg.role in {"open", "add"}:
                                entries[leg.order_id] = entries[leg.fill_id] = trade.id
                for order in working:
                    entry = (order.protection_trade_id or "").removesuffix("~r") or order.parent_id
                    if entry:
                        order.protection_trade_id = entries.get(entry, order.protection_trade_id)
            sessions.append((account, PracticeMatcher(
                working,
                ZERO,
                self._settings(account, instrument),
                buying_power=book, new_fill_id=lambda: self.new_id("fil"),
                new_order_id=lambda: self.new_id("ord"),
            )))
        return sessions

    @_observed_state
    def set_feed_status(self, instrument: Instrument, status: str, detail: str = "") -> None:
        detail = detail[:500]
        with self.store.locked():
            feed = self._feed(instrument)
            if feed is None:
                return
            if _cursor_key(feed.cursor, status, detail) == feed.flushed:
                feed.status, feed.detail = status, detail
                return
            now = self.clock()
            with self.store.transaction() as conn:
                self._write_feed(conn, instrument, feed.cursor, status, detail, now)
            self._mark_flushed(feed, feed.cursor, status, detail, now)

    @_observed_state
    def record_feed_timing(self, instrument: Instrument, timing: dict[str, int]) -> None:
        with self.store.locked():
            feed = self._feed(instrument)
            if feed is not None:
                feed.timing = dict(timing)

    def flush_feeds(self) -> None:
        """Write every cursor that changed since its last flush (shutdown)."""
        with self.store.locked():
            pending = [
                (instrument, feed) for instrument, feed in self._feeds.items()
                if feed.cursor != feed.flushed_cursor
            ]
            if not pending:
                return
            now = self.clock()
            with self.store.transaction() as conn:
                for instrument, feed in pending:
                    self._write_feed(conn, instrument, feed.cursor, feed.status, feed.detail, now)
            for _, feed in pending:
                self._mark_flushed(feed, feed.cursor, feed.status, feed.detail, now)

    def working_instruments(self) -> list[Instrument]:
        """Market demand for practice orders and still-open positions.

        Reuse the canonical Decimal trade projection per account, never net
        opposite positions across accounts or infer them from SQLite REAL
        sums. Only the small set of demanded instruments is retained; price
        updates and cursor flushes do not rebuild historical trades.
        """
        with self.store.locked():
            version = self.store.practice_position_version()
            positions = self._practice_position_instruments
            if version is None or version != self._practice_position_version:
                positions = set()
                for account in self.store.accounts():
                    if account["kind"] != "practice":
                        continue
                    positions.update(
                        (trade.exchange, trade.market_type, trade.symbol)
                        for trade in self._trades(account["id"])
                        if trade.status == "open"
                    )
                if version is not None:
                    self._practice_position_instruments = positions
                    self._practice_position_version = version
            return sorted(set(self.store.working_instruments()) | positions)

    def cursor_start_ms(self, instrument: Instrument) -> int | None:
        feed = self._feed(instrument)
        return feed.cursor.bar_time * 1000 if feed is not None else None

    def instrument_series(self, instrument: Instrument) -> KlineSeriesIdentity | None:
        """The kline series the matcher reads for ``instrument``; None is the exchange's own."""
        feed = self._feed(instrument)
        return feed.series if feed is not None else None

    # ══════════════════════════════════════════════════════════
    #  Manual fills
    # ══════════════════════════════════════════════════════════

    def add_fill(self, account_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        account = self._account(account_id)
        if account["kind"] != "manual":
            raise conflict("Fills can only be entered on manual accounts", code="TRADING_MANUAL_ONLY")
        instrument = normalize_instrument(payload.get("exchange"), payload.get("marketType"), payload.get("symbol"))
        series = requested_series(instrument[0], payload.get("identity"))
        side = str(payload.get("side") or "").lower()
        if side not in SIDES:
            raise invalid("side must be buy or sell")
        qty = to_decimal(payload.get("qty"), "qty", positive=True)
        price = to_decimal(payload.get("price"), "price", positive=True)
        fee = optional_decimal(payload.get("fee"), "fee") or ZERO
        if fee < 0:
            raise invalid("fee must not be negative")
        now = self.clock()
        ts = payload.get("tsMs")
        ts_ms = now if ts is None else int(to_decimal(ts, "tsMs", positive=True))
        if ts_ms > now + 60_000:
            raise invalid("fill time cannot be in the future")
        fill_id = self.new_id("fil")
        with self.store.transaction() as conn:
            self.store.insert(conn, "fills", {
                "id": fill_id,
                "account_id": account_id,
                "exchange": instrument[0],
                "market_type": instrument[1],
                "symbol": instrument[2],
                "series_identity": series_text(series),
                "side": side,
                "qty": qty,
                "price": price,
                "fee": fee,
                "fee_currency": account["quote_currency"],
                "liquidity": "manual",
                "order_id": None,
                "ts_ms": ts_ms,
                "source": "manual",
                "created_at_ms": now,
                "note": bounded_text(payload.get("note"), "note", maximum=500),
            })
        row = self.store.fill(fill_id)
        assert row is not None
        return {"fill": _fill_view(row)}

    def delete_fill(self, account_id: str, fill_id: str) -> dict[str, Any]:
        account = self._account(account_id)
        row = self.store.fill(fill_id) if valid_id(fill_id) else None
        if row is None or row["account_id"] != account_id:
            raise not_found("Fill")
        if account["kind"] != "manual" or row["source"] != "manual":
            raise conflict("Only manually entered fills can be deleted", code="TRADING_MANUAL_ONLY")
        with self.store.transaction() as conn:
            conn.execute("DELETE FROM fills WHERE id = ?", (fill_id,))
        return {"deleted": fill_id}

    def list_fills(self, account_id: str) -> dict[str, Any]:
        self._account(account_id)
        return {"fills": [_fill_view(row) for row in reversed(self.store.fills(account_id))]}

    # ══════════════════════════════════════════════════════════
    #  Journal
    # ══════════════════════════════════════════════════════════
