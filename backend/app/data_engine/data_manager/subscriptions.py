"""Subscription models and persistence for DataManager-owned workflows."""
from __future__ import annotations

import asyncio
import enum
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from app.core.async_cleanup import finish_cleanup
from app.core.executors import run_storage
from app.data_engine.interval_policy import parse_custom_interval
from app.data_engine.series_identity import KlineSeriesIdentity, requested_series_identity
from app.exchanges.history_identity import supports_history_identity, supports_realtime_identity
from app.exchanges.symbols import normalize_symbol as normalize_exchange_symbol

from .stream_policy import StreamEnsurePlanner

logger = logging.getLogger("data_manager.subscriptions")


class SubscriptionDataManagerLike(Protocol):
    """Minimal DataManager contract used by SubscriptionService."""

    async def ensure_stream(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        series_identity: KlineSeriesIdentity | None = None,
        focus_scope: str = "foreground",
        subscription_tier: str | None = None,
        consumer_id: str | None = None,
    ) -> Any:
        ...

    async def release_stream(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        series_identity: KlineSeriesIdentity | None = None,
        consumer_id: str | None = None,
        focus_scope: str = "foreground",
        subscription_tier: str | None = None,
    ) -> None:
        ...

    async def stop_stream(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> None:
        ...

    def get_all_streams(self) -> list[Any]:
        ...

    async def ensure_price_stream(
        self,
        symbol: str,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> Any:
        ...

    async def stop_price_stream(
        self,
        symbol: str,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> None:
        ...

    def register_storage_intent(
        self,
        symbol: str,
        interval: str = "*",
        *,
        source: str,
        exchange: str = "binance",
        market_type: str = "spot",
        priority: str = "weak",
        storage_allowed: bool = True,
        frontend_cache_allowed: bool = False,
        stream_required: bool = False,
        keep_rows: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    def unregister_storage_intent(
        self,
        symbol: str,
        interval: str = "*",
        *,
        source: str,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> None:
        ...

    def unregister_storage_intents_for_source(self, source_prefix: str) -> int:
        ...


class SubscriptionTier(str, enum.Enum):
    """Resource tier for a watched symbol."""

    FULL = "full"
    PRICE_ONLY = "price"
    NONE = "none"


def _infer_exchange_from_symbol(symbol: str, fallback: str = "binance") -> str:
    normalized = str(symbol or "").upper().strip()
    if not normalized:
        return fallback
    if "-" in normalized:
        return "okx"
    return fallback


def parse_subscription_key(key: str) -> tuple[str, str, str]:
    """Parse a subscription key to (exchange, market_type, normalized_symbol)."""
    # Split only the routing prefix. Provider-native symbols may themselves
    # contain a colon (for example Twelve Data's ``AAPL:NASDAQ``).
    parts = [part.strip() for part in key.split(":", 2) if part.strip()]
    if len(parts) >= 3:
        exchange = parts[0].lower()
        market_type = parts[1].lower()
        raw_symbol = normalize_exchange_symbol(
            parts[2],
            exchange=exchange,
            market_type=market_type,
        )
        return exchange, market_type, raw_symbol
    if len(parts) == 2:
        market_type = parts[0].lower()
        raw_symbol = parts[1].upper()
        exchange = _infer_exchange_from_symbol(raw_symbol)
        raw_symbol = normalize_exchange_symbol(
            raw_symbol,
            exchange=exchange,
            market_type=market_type,
        )
        return exchange, market_type, raw_symbol
    raw_symbol = key.upper().strip()
    exchange = _infer_exchange_from_symbol(raw_symbol)
    raw_symbol = normalize_exchange_symbol(raw_symbol, exchange=exchange, market_type="spot")
    return exchange, "spot", raw_symbol


def format_subscription_key(
    exchange: str,
    market_type: str,
    symbol: str,
    *,
    legacy_binance: bool = True,
) -> str:
    """Format a normalized subscription key.

    ``legacy_binance`` keeps existing persisted/watchlist Binance keys in the
    historical two-part shape (``spot:BTCUSDT``) while all other exchanges use
    the explicit three-part shape.
    """
    normalized_exchange = str(exchange or "binance").strip().lower()
    normalized_market = str(market_type or "spot").strip().lower()
    normalized_symbol = normalize_exchange_symbol(
        symbol,
        exchange=normalized_exchange,
        market_type=normalized_market,
    )
    if legacy_binance and normalized_exchange == "binance":
        return f"{normalized_market}:{normalized_symbol}"
    return f"{normalized_exchange}:{normalized_market}:{normalized_symbol}"


def normalize_subscription_key(symbol: str) -> str:
    """Normalize a user symbol into the persisted subscription key."""
    exchange, market_type, raw_symbol = parse_subscription_key(symbol)
    return format_subscription_key(exchange, market_type, raw_symbol)


def normalize_subscription_intervals(intervals: Any) -> list[str]:
    """Normalize persisted/requested intervals while keeping stable order."""
    if intervals is None:
        return []
    if isinstance(intervals, str):
        candidates: list[Any] = [intervals]
    elif isinstance(intervals, (list, tuple, set)):
        candidates = list(intervals)
    else:
        return []

    seen: set[str] = set()
    normalized: list[str] = []
    for item in candidates:
        interval = str(item or "").strip()
        if not interval or interval in seen:
            continue
        if parse_custom_interval(interval) is None:
            continue
        seen.add(interval)
        normalized.append(interval)
    return normalized


FULL_TIER_SOFT_LIMIT = 5
LEGACY_FULL_INTERVALS = ["1m"]


def effective_full_intervals(intervals: Any) -> list[str]:
    normalized = normalize_subscription_intervals(intervals)
    return normalized or list(LEGACY_FULL_INTERVALS)


def series_full_intervals(
    key: str,
    intervals: Any,
    identity: KlineSeriesIdentity,
) -> list[str]:
    """The requested intervals another series can be followed at.

    A series other than the exchange's own (ADR-DATA-002) is often served at
    fewer intervals: Gate's inverse contracts only at 5m, a stock listing only
    at the intervals its provider admits. The host refuses the rest instead of
    serving the exchange's own series, so a Full subscription follows the
    intervals this series streams live, through the same realtime planner
    ``ensure_stream`` runs, and also serves history at, which warm-up and the
    watchlist's preload read.
    """
    exchange, market_type, symbol = parse_subscription_key(key)
    planner = StreamEnsurePlanner()
    followed: list[str] = []
    streams: set[str] = set()
    for interval in effective_full_intervals(intervals):
        try:
            plan = planner.plan(symbol, interval, exchange=exchange, market_type=market_type, series_identity=identity)
        except ValueError:
            continue
        # Two spellings of one interval (5m, 300s) are one stream and one
        # lease, so the followed list keeps the stream's own spelling.
        canonical = plan.requested.interval
        if canonical in streams:
            continue
        checks = {"exchange": exchange, "market_type": market_type, "interval": canonical, "identity": identity}
        if supports_realtime_identity(**checks) and supports_history_identity(**checks):
            streams.add(canonical)
            followed.append(canonical)
    return followed


@dataclass(slots=True)
class SymbolSubscription:
    symbol: str
    tier: SubscriptionTier = SubscriptionTier.NONE
    added_at: int = 0
    intervals: list[str] | None = None
    # The series a Full subscription follows; ``None`` for the exchange's own.
    series_identity: KlineSeriesIdentity | None = None
    # A stored series this version cannot read (one a newer version saved, say).
    # The subscription then follows nothing, never the exchange's own series.
    unreadable_identity: str | None = None
    # Intervals ``series_identity`` is followed at, worked out once so the
    # streams released are the ones that were ensured.
    series_intervals: list[str] | None = None

    def __post_init__(self) -> None:
        self.intervals = normalize_subscription_intervals(self.intervals)

    def full_intervals(self) -> list[str]:
        """The intervals whose streams this subscription holds while it is Full."""
        if self.tier != SubscriptionTier.FULL or self.unreadable_identity is not None:
            return []
        if self.series_identity is None:
            return effective_full_intervals(self.intervals)
        if self.series_intervals is None:
            self.series_intervals = series_full_intervals(self.symbol, self.intervals, self.series_identity)
        return list(self.series_intervals)

    def to_dict(self) -> dict:
        result = {
            "symbol": self.symbol,
            "tier": self.tier.value,
            "added_at": self.added_at,
            "intervals": list(self.intervals or []),
        }
        # Absent for the exchange's own series, so those entries read as before.
        if self.series_identity is not None:
            result["identity"] = self.series_identity.to_dict()
            result["series_intervals"] = self.full_intervals()
        if self.unreadable_identity is not None:
            result["identity_unreadable"] = True
        return result

    def identity_json(self) -> str:
        if self.unreadable_identity is not None:
            return self.unreadable_identity
        if self.series_identity is None:
            return ""
        return json.dumps(self.series_identity.to_dict(), separators=(",", ":"), sort_keys=True)


def _identity_kwargs(identity: KlineSeriesIdentity | None) -> dict[str, KlineSeriesIdentity]:
    # Absent for the exchange's own series, so those calls stay as they were.
    return {} if identity is None else {"series_identity": identity}


def _series_label(identity: KlineSeriesIdentity) -> str:
    return f"{identity.provider_id}/{identity.venue}, {identity.volume_semantics} volume"


class SubscriptionService:
    """Persist and activate watchlist subscription tiers.

    PRICE and FULL tiers both activate DataManager-owned price streams.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._subs: dict[str, SymbolSubscription] = {}
        self._watchlist_intents: set[str] = set()
        self._data_manager: SubscriptionDataManagerLike | None = None
        # One change per symbol at a time: a change reads the subscription,
        # waits on streams, then writes it, so an overlapping change (a
        # watchlist downgrade during a Full start) would act on a stale one.
        self._symbol_locks: dict[str, asyncio.Lock] = {}
        self._init_db()
        self._load_from_db()

    def set_data_manager(self, dm: SubscriptionDataManagerLike) -> None:
        self._data_manager = dm

    def normalize_symbol(self, symbol: str) -> str:
        return normalize_subscription_key(symbol)

    async def start(self) -> None:
        """Restore FULL subscriptions and watched price streams."""
        for key in list(self._subs):
            async with self._symbol_lock(key):
                sub = self._subs.get(key)
                if sub is None:
                    continue
                try:
                    self._register_watchlist_storage_intent(key, sub.tier, sub.full_intervals())
                    if sub.tier == SubscriptionTier.FULL:
                        await self._activate_full(
                            key, sub.full_intervals(), series_identity=sub.series_identity, activate_price=True,
                        )
                    elif sub.tier == SubscriptionTier.PRICE_ONLY:
                        await self._activate_price(key)
                except Exception as exc:
                    logger.warning("Failed to restore subscription for %s: %s", key, exc)

    def _symbol_lock(self, key: str) -> asyncio.Lock:
        return self._symbol_locks.setdefault(key, asyncio.Lock())

    async def set_tier(
        self,
        symbol: str,
        tier: SubscriptionTier,
        *,
        intervals: Any | None = None,
        consumer_id: str | None = None,
        storage_intent: bool = True,
        series_identity: Any = None,
        only_if_missing: bool = False,
    ) -> dict:
        """Set a symbol's tier.

        ``series_identity`` is the snake_case series a Full subscription
        follows (ADR-DATA-002); absent, or the exchange's own, keeps the
        exchange's own series. Other tiers follow no candle series.
        ``storage_intent=False`` means the symbol has left the watchlist, so
        its retention intents go too. With ``only_if_missing``, an existing
        subscription (even an explicit NONE) is never overwritten.

        A change that has started runs to the end even if its caller is
        cancelled, so the stored subscription always names the streams it holds.
        """
        key = self.normalize_symbol(symbol)
        async with self._symbol_lock(key):
            if only_if_missing and key in self._subs:
                return {"symbol": key, "tier": self.get_tier(key).value, "changed": False}
            return await finish_cleanup(self._commit_tier(
                key,
                tier,
                intervals=intervals,
                consumer_id=consumer_id,
                storage_intent=storage_intent,
                series_identity=series_identity,
            ))

    async def _commit_tier(self, key: str, tier: SubscriptionTier, **options) -> dict:
        """Restore the last committed subscription under the same symbol lock."""
        previous = self._subs.get(key)
        had_intent = key in self._watchlist_intents
        try:
            return await self._set_tier(key, tier, **options)
        except sqlite3.Error:
            attempted = self._subs.get(key)
            if attempted is None or attempted is previous:
                raise
            # The runtime transition succeeded but its SQLite commit did not.
            # Revert the published tier before retry can take the no-change path.
            if previous is None:
                self._subs.pop(key)
            else:
                self._subs[key] = previous
            old_intervals = previous.full_intervals() if previous else []
            old_identity = previous.series_identity if previous else None
            new_intervals = attempted.full_intervals()
            shared = set(old_intervals) & set(new_intervals) if old_identity == attempted.series_identity else set()
            consumer = options.get("consumer_id")
            await self._deactivate_full(
                key, [i for i in new_intervals if i not in shared],
                series_identity=attempted.series_identity, consumer_id=consumer,
            )
            await self._activate_full(
                key, [i for i in old_intervals if i not in shared],
                series_identity=old_identity, consumer_id=consumer,
            )
            if had_intent:
                self._register_watchlist_storage_intent(key, self.get_tier(key), old_intervals)
            else:
                self._unregister_watchlist_storage_intents(key)
            had_price = previous is not None and previous.tier != SubscriptionTier.NONE
            if had_price and tier == SubscriptionTier.NONE:
                await self._activate_price(key)
            elif not had_price and tier != SubscriptionTier.NONE:
                await self._deactivate_price(key)
            raise

    async def _set_tier(
        self,
        key: str,
        tier: SubscriptionTier,
        *,
        intervals: Any | None,
        consumer_id: str | None,
        storage_intent: bool,
        series_identity: Any,
    ) -> dict:
        now_ms = int(time.time() * 1000)

        old_sub = self._subs.get(key)
        old_tier = old_sub.tier if old_sub else None
        requested_intervals = (
            normalize_subscription_intervals(intervals)
            if intervals is not None
            else list(old_sub.intervals or []) if old_sub is not None else []
        )
        if (
            tier == SubscriptionTier.FULL
            and intervals is not None
            and not requested_intervals
        ):
            raise ValueError("Full subscriptions require at least one valid interval.")
        if (
            tier == SubscriptionTier.FULL
            and intervals is None
            and old_tier != SubscriptionTier.FULL
        ):
            raise ValueError("Full subscriptions require intervals.")
        next_intervals = requested_intervals if tier == SubscriptionTier.FULL else []
        old_intervals = list(old_sub.intervals or []) if old_sub is not None else []
        exchange, market_type, _raw_symbol = parse_subscription_key(key)
        try:
            next_identity = (
                requested_series_identity(exchange, series_identity)
                if tier == SubscriptionTier.FULL else None
            )
        except ValueError as exc:
            raise ValueError(f"Subscription identity is invalid: {exc}") from None
        sub = SymbolSubscription(
            symbol=key,
            tier=tier,
            added_at=old_sub.added_at if old_sub else now_ms,
            intervals=next_intervals,
            series_identity=next_identity,
        )
        next_full = sub.full_intervals()
        if next_identity is not None and not next_full:
            # Refused before anything is released, so the current subscription stands.
            raise ValueError(
                f"This series ({_series_label(next_identity)}) cannot be followed live at "
                f"{', '.join(next_intervals)} on {exchange} {market_type}."
            )
        old_full = old_sub.full_intervals() if old_sub is not None else []
        same_series = old_sub is not None and old_sub.unreadable_identity is None and (
            old_sub.series_identity == next_identity
        )
        if old_tier == tier and same_series and (intervals is None or old_intervals == next_intervals):
            if storage_intent:
                self._register_watchlist_storage_intent(key, tier, old_full)
            else:
                self._unregister_watchlist_storage_intents(key)
            if tier == SubscriptionTier.FULL:
                await self._activate_full(
                    key,
                    old_full,
                    series_identity=old_sub.series_identity,
                    consumer_id=consumer_id,
                    reacquiring=True,
                )
                await self._activate_price(key)
            elif tier == SubscriptionTier.PRICE_ONLY:
                await self._activate_price(key)
            return {"symbol": key, "tier": tier.value, "changed": False, **self._series_fields(old_sub)}

        if old_tier == SubscriptionTier.FULL and tier == SubscriptionTier.FULL:
            await self._sync_full_intervals(
                key,
                old_intervals=old_full,
                old_identity=old_sub.series_identity,
                next_intervals=next_full,
                next_identity=next_identity,
                same_series=same_series,
                consumer_id=consumer_id,
            )
        elif old_tier == SubscriptionTier.FULL:
            await self._deactivate_full(
                key,
                old_full,
                series_identity=old_sub.series_identity,
                consumer_id=consumer_id,
            )
        if old_tier in (SubscriptionTier.FULL, SubscriptionTier.PRICE_ONLY) and tier == SubscriptionTier.NONE:
            await self._deactivate_price(key)

        warning = None
        if tier == SubscriptionTier.FULL:
            if old_tier != SubscriptionTier.FULL:
                await self._activate_full(
                    key,
                    next_full,
                    series_identity=next_identity,
                    consumer_id=consumer_id,
                    activate_price=True,
                )
            else:
                await self._activate_price(key)
            full_count = sum(1 for item in self._subs.values() if item.tier == SubscriptionTier.FULL) + (
                0 if old_tier == SubscriptionTier.FULL else 1
            )
            if full_count > FULL_TIER_SOFT_LIMIT:
                warning = (
                    f"已有 {full_count} 个品种设为完全订阅，"
                    f"建议不超过 {FULL_TIER_SOFT_LIMIT} 个以节省内存和带宽。"
                )
        elif tier == SubscriptionTier.PRICE_ONLY:
            await self._activate_price(key)

        if storage_intent:
            self._register_watchlist_storage_intent(key, tier, next_full)
        else:
            self._unregister_watchlist_storage_intents(key)
        self._subs[key] = sub
        if not storage_intent and tier == SubscriptionTier.NONE:
            # Removing an active row releases it. Re-adding it later is a new
            # subscription, unlike choosing Off while keeping the row.
            await run_storage(self._delete_from_db, key)
            self._subs.pop(key)
        else:
            await run_storage(self._save_to_db, key, sub)

        result = {"symbol": key, "tier": tier.value, "changed": True, **self._series_fields(sub)}
        if warning:
            result["warning"] = warning
        return result

    @staticmethod
    def _series_fields(sub: SymbolSubscription) -> dict[str, Any]:
        """The series fields of a subscription's entry; none for the exchange's own."""
        entry = sub.to_dict()
        return {name: entry[name] for name in ("identity", "series_intervals", "identity_unreadable") if name in entry}

    async def remove(self, symbol: str) -> None:
        key = self.normalize_symbol(symbol)
        async with self._symbol_lock(key):
            await finish_cleanup(self._remove(key))

    async def _remove(self, key: str) -> None:
        old_sub = self._subs.get(key)
        if old_sub is not None:
            self._unregister_watchlist_storage_intents(key)
        if old_sub is not None and old_sub.tier == SubscriptionTier.FULL:
            await self._deactivate_full(key, old_sub.full_intervals(), series_identity=old_sub.series_identity)
        if old_sub is not None and old_sub.tier in (SubscriptionTier.FULL, SubscriptionTier.PRICE_ONLY):
            await self._deactivate_price(key)
        self._subs.pop(key, None)
        await run_storage(self._delete_from_db, key)

    def get(self, symbol: str) -> SymbolSubscription | None:
        return self._subs.get(self.normalize_symbol(symbol))

    def get_tier(self, symbol: str) -> SubscriptionTier:
        sub = self.get(symbol)
        return sub.tier if sub is not None else SubscriptionTier.NONE

    def get_all(self) -> list[dict]:
        return [sub.to_dict() for sub in self._subs.values()]

    def get_full_count(self) -> int:
        return sum(1 for sub in self._subs.values() if sub.tier == SubscriptionTier.FULL)

    def sync_watchlist_storage_intents(self, symbols: set[str]) -> None:
        """Keep storage intents aligned with the current frontend watchlist set."""
        normalized = {self.normalize_symbol(symbol) for symbol in symbols if str(symbol or "").strip()}
        for key in normalized:
            sub = self._subs.get(key)
            self._register_watchlist_storage_intent(
                key,
                sub.tier if sub is not None else SubscriptionTier.NONE,
                sub.full_intervals() if sub is not None else [],
            )
        for key in list(self._subs):
            if key not in normalized:
                self._unregister_watchlist_storage_intents(key)

    async def _activate_full(
        self,
        key: str,
        intervals: list[str],
        *,
        series_identity: KlineSeriesIdentity | None = None,
        consumer_id: str | None = None,
        reacquiring: bool = False,
        activate_price: bool = False,
    ) -> None:
        if self._data_manager is None:
            return
        exchange, market_type, raw_symbol = parse_subscription_key(key)
        consumer = self._subscription_consumer_id(key, consumer_id)
        acquired: list[str] = []
        previous = self._subs.get(key)
        previous_intervals = previous.full_intervals() if previous else []
        try:
            for interval in intervals:
                await self._data_manager.ensure_stream(
                    raw_symbol,
                    interval,
                    exchange=exchange,
                    market_type=market_type,
                    **_identity_kwargs(series_identity),
                    focus_scope="subscription",
                    subscription_tier=SubscriptionTier.FULL.value,
                    consumer_id=consumer,
                )
                acquired.append(interval)
                self._register_watchlist_full_storage_intent(key, interval)
            if activate_price:
                await self._activate_price(key)
        except BaseException:
            # A repeated ensure for the existing consumer owns no new leases.
            if not reacquiring:
                for interval in reversed(acquired):
                    try:
                        await self._deactivate_full(
                            key, [interval], series_identity=series_identity, consumer_id=consumer_id,
                        )
                    except Exception:
                        logger.exception("Failed to roll back %s %s", key, interval)
                    if interval in previous_intervals:
                        self._register_watchlist_full_storage_intent(key, interval)
            raise

    async def _deactivate_full(
        self,
        key: str,
        intervals: list[str],
        *,
        series_identity: KlineSeriesIdentity | None = None,
        consumer_id: str | None = None,
    ) -> None:
        if self._data_manager is None:
            return
        exchange, market_type, raw_symbol = parse_subscription_key(key)
        consumer = self._subscription_consumer_id(key, consumer_id)
        for interval in intervals:
            self._unregister_watchlist_full_storage_intent(key, interval)
            await self._data_manager.release_stream(
                raw_symbol,
                interval,
                exchange=exchange,
                market_type=market_type,
                **_identity_kwargs(series_identity),
                focus_scope="subscription",
                subscription_tier=SubscriptionTier.FULL.value,
                consumer_id=consumer,
            )

    async def _sync_full_intervals(
        self,
        key: str,
        *,
        old_intervals: list[str],
        old_identity: KlineSeriesIdentity | None,
        next_intervals: list[str],
        next_identity: KlineSeriesIdentity | None,
        same_series: bool,
        consumer_id: str | None = None,
    ) -> None:
        if not same_series:
            # Another series shares no stream with the old one. Start it first:
            # if it fails, the old series keeps streaming as the stored
            # subscription says. The caller registers the new storage intents.
            if next_intervals:
                await self._activate_full(key, next_intervals, series_identity=next_identity, consumer_id=consumer_id)
            if old_intervals:
                await self._deactivate_full(key, old_intervals, series_identity=old_identity, consumer_id=consumer_id)
            return
        old_set = set(old_intervals)
        next_set = set(next_intervals)
        removed = [interval for interval in old_intervals if interval not in next_set]
        added = [interval for interval in next_intervals if interval not in old_set]
        if added:
            await self._activate_full(key, added, series_identity=next_identity, consumer_id=consumer_id)
        if removed:
            await self._deactivate_full(key, removed, series_identity=old_identity, consumer_id=consumer_id)

    @staticmethod
    def _subscription_consumer_id(key: str, consumer_id: str | None) -> str:
        return f"watchlist:global:{key}"

    async def _activate_price(self, key: str) -> None:
        if self._data_manager is None:
            return
        exchange, market_type, raw_symbol = parse_subscription_key(key)
        await self._data_manager.ensure_price_stream(
            raw_symbol,
            exchange=exchange,
            market_type=market_type,
        )

    async def _deactivate_price(self, key: str) -> None:
        if self._data_manager is None:
            return
        exchange, market_type, raw_symbol = parse_subscription_key(key)
        await self._data_manager.stop_price_stream(
            raw_symbol,
            exchange=exchange,
            market_type=market_type,
        )

    def _register_watchlist_storage_intent(
        self,
        key: str,
        tier: SubscriptionTier,
        full_intervals: list[str],
    ) -> None:
        if self._data_manager is None:
            return
        exchange, market_type, raw_symbol = parse_subscription_key(key)
        priority = {
            SubscriptionTier.FULL: "strong",
            SubscriptionTier.PRICE_ONLY: "normal",
            SubscriptionTier.NONE: "weak",
        }.get(tier, "weak")
        register = getattr(self._data_manager, "register_storage_intent", None)
        if callable(register):
            self._watchlist_intents.add(key)
            register(
                raw_symbol,
                "*",
                exchange=exchange,
                market_type=market_type,
                source=f"watchlist:{key}",
                priority=priority,
                storage_allowed=True,
                frontend_cache_allowed=False,
                stream_required=False,
                detail={"tier": tier.value, "scope": "watchlist"},
            )
        record_access = getattr(
            self._data_manager,
            "record_cache_access_deferred",
            None,
        ) or getattr(self._data_manager, "record_cache_access", None)
        if callable(record_access):
            record_access(
                raw_symbol,
                "*",
                exchange=exchange,
                market_type=market_type,
                action="watchlist-tier",
                source=tier.value,
                detail={"tier": tier.value, "scope": "watchlist"},
            )
        if tier == SubscriptionTier.FULL:
            for interval in full_intervals:
                self._register_watchlist_full_storage_intent(key, interval)

    def _register_watchlist_full_storage_intent(self, key: str, interval: str) -> None:
        if self._data_manager is None:
            return
        exchange, market_type, raw_symbol = parse_subscription_key(key)
        register = getattr(self._data_manager, "register_storage_intent", None)
        if not callable(register):
            return
        register(
            raw_symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            source=f"watchlist-full:{key}:{interval}",
            priority="strong",
            storage_allowed=True,
            frontend_cache_allowed=True,
            stream_required=True,
            detail={"tier": SubscriptionTier.FULL.value, "scope": "watchlist-full"},
        )

    def _unregister_watchlist_full_storage_intent(self, key: str, interval: str) -> None:
        if self._data_manager is None:
            return
        exchange, market_type, raw_symbol = parse_subscription_key(key)
        unregister = getattr(self._data_manager, "unregister_storage_intent", None)
        if not callable(unregister):
            return
        unregister(
            raw_symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            source=f"watchlist-full:{key}:{interval}",
        )

    def _unregister_watchlist_storage_intents(self, key: str) -> None:
        if self._data_manager is None:
            return
        unregister = getattr(self._data_manager, "unregister_storage_intents_for_source", None)
        if not callable(unregister):
            return
        self._watchlist_intents.discard(key)
        unregister(f"watchlist:{key}")
        unregister(f"watchlist-full:{key}:")

    def _init_db(self) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    symbol   TEXT PRIMARY KEY,
                    tier     TEXT NOT NULL DEFAULT 'none',
                    added_at INTEGER NOT NULL DEFAULT 0,
                    intervals_json TEXT NOT NULL DEFAULT '[]',
                    series_identity_json TEXT NOT NULL DEFAULT ''
                )
            """)
            columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(subscriptions)").fetchall()
            }
            if "intervals_json" not in columns:
                conn.execute(
                    "ALTER TABLE subscriptions "
                    "ADD COLUMN intervals_json TEXT NOT NULL DEFAULT '[]'"
                )
            # Empty for the exchange's own series, which every older row follows.
            if "series_identity_json" not in columns:
                conn.execute(
                    "ALTER TABLE subscriptions "
                    "ADD COLUMN series_identity_json TEXT NOT NULL DEFAULT ''"
                )
            conn.commit()

    def _load_from_db(self) -> None:
        with sqlite3.connect(self._db_path) as conn:
            rows = conn.execute(
                "SELECT symbol, tier, added_at, intervals_json, series_identity_json FROM subscriptions"
            ).fetchall()
        rewrites: list[tuple[str, str, int, str, str, str]] = []
        for symbol, tier_str, added_at, intervals_json, identity_json in rows:
            try:
                tier = SubscriptionTier(tier_str)
            except ValueError:
                tier = SubscriptionTier.NONE
            try:
                raw_intervals = json.loads(intervals_json or "[]")
            except (TypeError, json.JSONDecodeError):
                raw_intervals = []
            intervals = normalize_subscription_intervals(raw_intervals)
            stored_intervals = intervals if tier == SubscriptionTier.FULL else []
            normalized = self.normalize_symbol(symbol)
            series_identity, unreadable_identity = (
                self._read_identity(normalized, identity_json)
                if tier == SubscriptionTier.FULL else (None, None)
            )
            sub = SymbolSubscription(
                symbol=normalized,
                tier=tier,
                added_at=added_at,
                intervals=stored_intervals,
                series_identity=series_identity,
                unreadable_identity=unreadable_identity,
            )
            self._subs[normalized] = sub
            normalized_intervals_json = json.dumps(stored_intervals, separators=(",", ":"))
            normalized_identity_json = sub.identity_json()
            if (
                normalized != symbol
                or normalized_intervals_json != (intervals_json or "[]")
                or normalized_identity_json != (identity_json or "")
            ):
                rewrites.append((
                    normalized,
                    tier.value,
                    added_at,
                    normalized_intervals_json,
                    normalized_identity_json,
                    symbol,
                ))
        if rewrites:
            with sqlite3.connect(self._db_path) as conn:
                for normalized, tier_value, added_at, intervals_json, identity_json, original in rewrites:
                    conn.execute("DELETE FROM subscriptions WHERE symbol = ?", (original,))
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO subscriptions
                            (symbol, tier, added_at, intervals_json, series_identity_json)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (normalized, tier_value, added_at, intervals_json, identity_json),
                    )
                conn.commit()

    @staticmethod
    def _read_identity(key: str, raw: str | None) -> tuple[KlineSeriesIdentity | None, str | None]:
        """A stored Full series, or the stored text when this version cannot read it."""
        text = (raw or "").strip()
        if not text:
            return None, None
        exchange = parse_subscription_key(key)[0]
        try:
            return requested_series_identity(exchange, json.loads(text)), None
        except ValueError as exc:
            logger.warning("Subscription %s keeps a series this version cannot read: %s", key, exc)
            return None, text

    def _save_to_db(self, symbol: str, sub: SymbolSubscription) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO subscriptions
                    (symbol, tier, added_at, intervals_json, series_identity_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    sub.symbol,
                    sub.tier.value,
                    sub.added_at,
                    json.dumps(list(sub.intervals or []), separators=(",", ":")),
                    sub.identity_json(),
                ),
            )
            conn.commit()

    def _delete_from_db(self, symbol: str) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("DELETE FROM subscriptions WHERE symbol = ?", (symbol,))
            conn.commit()
