"""Bridge public Platform v2 providers into the existing exchange/Data Engine truth path."""

from __future__ import annotations

import asyncio
import time
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from candlescope_plugin_sdk.platform_v2 import (
    PROVIDER_SYMBOLS_PAGE_V1,
    PROVIDER_SYMBOLS_PAGE_V2,
    ProviderHistoryRequest,
    ProviderStreamDescriptor,
    ProviderSymbolsRequest,
    validate_provider_history_page,
    validate_provider_stream_close,
    validate_provider_stream_open,
    validate_provider_symbols_page,
)

from app.data_engine.ingestion.models import (
    DataSource,
    RawMessage,
    StreamDescriptor,
    StreamType,
    TransportRequest,
)
from app.data_engine.history.calendar import get_history_calendar_registry
from app.data_engine.market_data import DeliveryClass, MarketChannel, TransportMode
from app.data_engine.series_identity import KlineSeriesIdentity
from app.exchanges import (
    ExchangeCapabilities,
    ExchangeMarket,
    HistoryAvailabilityPolicy,
    HistoryCadence,
    HistoryEmptyPageSemantics,
    MarketChannelCapability,
    RateLimitOverride,
    RateLimitPolicy,
    RealtimePolicy,
    ReverseTimePaginationPolicy,
    SymbolInfo,
    bootstrap_default_adapters,
    get_exchange_registry,
)
from app.exchanges.plugin import DefaultSymbolNormalizer
from app.data_sources.registry import (
    provider_sources,
    register_plugin_sources,
    unregister_plugin_sources,
)
from app.plugins.capabilities.provider.contract import MARKET_PROVIDER_KINDS, SYMBOL_PROVIDER_KINDS
from app.plugins.center.errors import CorePluginError
from app.plugins.host.errors import (
    PlatformHostRemoteError,
    PlatformHostRequestError,
    PlatformHostStateError,
)

from .normalizer import ProviderNormalizer
from .session import ProviderStreamSession


InvokeContribution = Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]]
# The running sidecar activation behind a contribution (any value that changes
# when the sidecar restarts or reactivates), or None while none runs.
InstanceLookup = Callable[[Any], Any]
# Without a lookup, every call counts as the same activation.
_ONE_ACTIVATION = "untracked"


def _result_rejected(exc: PlatformHostRemoteError) -> bool:
    """The SDK refused the provider's result after the provider ran (it was not
    a JSON object), so the call may have taken effect."""
    data = exc.details.get("data")
    path = data.get("path") if isinstance(data, dict) else None
    return isinstance(path, str) and path.startswith("invoke.result")
SymbolRefresher = Callable[[str], Awaitable[dict[str, int]]]
SymbolEvictor = Callable[[str], None]


# The event loop may fire a timer up to one clock tick early. The gate never
# counts that as on time; it sets its next timer at least one tick ahead, so a
# coarse clock (about 16 ms on Windows) delays a start instead of spinning.
_CLOCK_TICK = time.get_clock_info("monotonic").resolution


class _ProviderRemoved(ValueError):
    """A call other than ``stream.close`` reached a provider being removed."""

    def __init__(self) -> None:
        super().__init__("provider is being removed")


class _Pace:
    """Minimum spacing between call starts."""

    def __init__(self, rate_per_minute: int) -> None:
        self.interval = 60.0 / max(1, rate_per_minute)
        self.next_allowed = 0.0

    def allows(self, now: float) -> bool:
        return self.next_allowed <= now


class _InvocationGate:
    """Starts calls in arrival order, at most ``max_concurrent`` at a time and
    one pace interval apart.

    A call charged to a provider ``quota`` also waits for it; while it does,
    later calls the quota does not charge go ahead. One call at a time is
    handed its turn, and it reads and advances both clocks itself as it
    starts, so neither a stall before it starts nor a cancellation there
    costs or breaks the spacing. Waiting calls hold no slot, and one timer per
    gate wakes it, not one per waiting call.
    """

    def __init__(self, *, rate_per_minute: int, max_concurrent: int) -> None:
        self._pace = _Pace(rate_per_minute)
        self._limit = max(1, max_concurrent)
        self._running = 0
        self._waiting: deque[tuple[asyncio.Future[None], _Pace | None]] = deque()
        self._handoff = False
        self._timer: asyncio.TimerHandle | None = None
        self._timer_at = 0.0

    async def run(
        self,
        callback: Callable[[], Awaitable[dict[str, Any]]],
        *,
        quota: _Pace | None = None,
        ready: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """``ready`` runs when the call is handed its turn; if it raises, the
        call gives the turn back without charging either clock."""
        loop = asyncio.get_running_loop()
        first = True
        while True:
            turn: asyncio.Future[None] = loop.create_future()
            entry = (turn, quota)
            if first:
                self._waiting.append(entry)
            else:
                self._waiting.appendleft(entry)  # keep this call's place
            self._admit()
            try:
                await turn
            except BaseException:
                if turn.done() and not turn.cancelled():
                    self._handoff = False  # handed its turn, cancelled before starting
                    self._admit()
                else:
                    self._waiting.remove(entry)
                raise
            self._handoff = False
            if ready is not None:
                try:
                    ready()
                except BaseException:
                    self._admit()
                    raise
            now = time.monotonic()
            if self._pace.allows(now) and (quota is None or quota.allows(now)):
                break
            first = False  # another channel used the quota during the handover
        self._pace.next_allowed = now + self._pace.interval
        if quota is not None:
            quota.next_allowed = now + quota.interval
        self._running += 1
        self._admit()
        try:
            return await callback()
        finally:
            self._running -= 1
            self._admit()

    def _admit(self) -> None:
        """Hand the first call that may start now its turn, or set the timer."""
        if self._handoff or self._running >= self._limit:
            return  # the handover or a finishing call admits again
        now = time.monotonic()
        if not self._pace.allows(now):
            if self._waiting:
                self._arm(self._pace.next_allowed, now)
            return
        for entry in self._waiting:
            turn, quota = entry
            if not turn.done() and (quota is None or quota.allows(now)):
                self._waiting.remove(entry)
                self._handoff = True
                turn.set_result(None)
                return
        # Every call still waiting is charged, and the quota is spent.
        waits = [
            entry[1].next_allowed
            for entry in self._waiting
            if entry[1] is not None and not entry[0].done()
        ]
        if waits:
            self._arm(min(waits), now)

    def _arm(self, wake: float, now: float) -> None:
        if self._timer is not None and self._timer_at <= wake:
            return  # an earlier wakeup is already set and will look again
        if self._timer is not None:
            self._timer.cancel()
        self._timer_at = wake
        self._timer = asyncio.get_running_loop().call_later(
            max(wake - now, _CLOCK_TICK), self._on_timer
        )

    def _on_timer(self) -> None:
        self._timer = None
        self._admit()


def unregistered_provider_calendars(contributions: Iterable[Any]) -> list[str]:
    """The trading calendars v2 provider markets name, their own and any bar
    basis override, that no plugin registered. They must exist before a series
    can be planned; builtin plugins register theirs in the bootstrap."""
    bootstrap_default_adapters()
    calendars = get_history_calendar_registry()
    declared = set()
    for item in contributions:
        if SYMBOL_PROVIDER_KINDS.get(item.kind) == 2:
            declared |= {
                market["calendarId"] for market in item.configuration["marketTypes"]
            }
        elif MARKET_PROVIDER_KINDS.get(item.kind) == 2:
            declared |= {
                channel["barBasis"]["calendarId"]
                for channel in item.configuration["channels"]
                if "calendarId" in channel.get("barBasis", {})
            }
    return sorted(
        calendar_id for calendar_id in declared if calendars.get(calendar_id) is None
    )


class _ProviderProtocol:
    """Explicit no-network protocol; Host transport dispatches provider calls directly."""

    def rest_request(self, req: Any, config: Any | None = None) -> None:
        return None

    def ws_connection(self, descriptor: Any, config: Any | None = None) -> Any:
        raise RuntimeError("provider streams do not expose a WebSocket endpoint")

    def rest_base_urls(
        self, market_type: str = "spot", config: Any | None = None
    ) -> list[str]:
        return []

    def ws_base_urls(self, descriptor: Any, config: Any | None = None) -> list[str]:
        return []

    def rest_path(self, stream_type: Any, market_type: str = "spot") -> None:
        return None

    def build_http_params(self, req: Any) -> dict[str, Any]:
        return {}

    def build_ws_subscription(self, descriptor: Any) -> Any:
        raise RuntimeError("provider streams do not expose a WebSocket subscription")

    def extract_http_rows(self, payload: Any, stream_type: Any) -> list[Any]:
        return list(payload) if isinstance(payload, list) else [payload]

    def build_combined_subscribe(self, descriptors: list[Any]) -> dict[str, Any]:
        return {}

    def payload_matches_descriptor(self, payload: Any, descriptor: Any) -> bool:
        return False

    def sanitize_http_urls(self, urls: list[str]) -> list[str]:
        return []

    def sanitize_ws_urls(self, urls: list[str]) -> list[str]:
        return []


class ProviderExchangePlugin:
    """Exchange-plugin facade backed by two paired public contributions."""

    def __init__(
        self,
        *,
        symbol_contribution: Any,
        market_contribution: Any,
        invoke: InvokeContribution,
        instance: InstanceLookup | None = None,
    ) -> None:
        self._symbol_contribution = symbol_contribution
        self._instance = instance or (lambda contribution: _ONE_ACTIVATION)
        self._market_contribution = market_contribution
        self._symbol_config = symbol_contribution.configuration
        self._market_config = market_contribution.configuration
        self._invoke = invoke
        self.id = self._symbol_config["exchange"]
        self.name = self._symbol_config["displayName"]
        self.plugin_id = symbol_contribution.plugin_id
        # v1 markets are crypto series on the exchange's default identity; a v2
        # market declares its own (ADR-DATA-002 D6a).
        self._contract_version = SYMBOL_PROVIDER_KINDS[symbol_contribution.kind]
        self._markets = {item["id"]: item for item in self._symbol_config["marketTypes"]}
        self._protocol = _ProviderProtocol()
        self._symbol_normalizer = DefaultSymbolNormalizer()
        self._sessions: weakref.WeakSet[ProviderStreamSession] = weakref.WeakSet()
        self._symbol_pages: dict[str, tuple[float, tuple[dict[str, Any], ...]]] = {}
        # v2 multi-venue markets: symbol -> venue, refreshed with each catalog page set.
        self._symbol_venues: dict[str, dict[str, str]] = {}
        self._symbol_locks = {
            item["id"]: asyncio.Lock() for item in self._symbol_config["marketTypes"]
        }
        self._symbol_gate = _InvocationGate(rate_per_minute=600, max_concurrent=2)
        # D6b quotas: one pace, at dispatch, for the history pages and stream
        # opens the Host starts across markets and channels, and a cap on
        # symbols with an open realtime stream. The provider keeps its own
        # background polling within what is left.
        quotas = self._market_config.get("quotas", {})
        self._quota = (
            _Pace(quotas["ratePerMinute"]) if "ratePerMinute" in quotas else None
        )
        self._realtime_symbol_limit: int | None = quotas.get("realtimeSymbols")
        self._realtime_pending: dict[tuple[str, str], int] = {}
        self._retired = False
        # Symbols whose stream.open or stream.close the Host could not confirm:
        # the sidecar activation it was sent to may still hold the stream, so the
        # symbol keeps its slot while that activation runs (until the provider
        # shuts down when the activation is unknown).
        self._realtime_unclosed: dict[tuple[str, str], Any] = {}
        self._channel_gates = {
            (channel["kind"], market_type): _InvocationGate(
                rate_per_minute=channel["ratePerMinute"],
                max_concurrent=channel["maxConcurrent"],
            )
            for channel in self._market_config["channels"]
            for market_type in channel["marketTypes"]
        }
        self._capabilities = self._build_capabilities()

    def adapter(self) -> ProviderExchangePlugin:
        return self

    def capabilities(self) -> ExchangeCapabilities:
        return self._capabilities

    def protocol(self) -> _ProviderProtocol:
        return self._protocol

    def normalizer(
        self, config: Any, descriptor: StreamDescriptor
    ) -> ProviderNormalizer:
        return ProviderNormalizer(descriptor)

    def symbol_normalizer(self) -> DefaultSymbolNormalizer:
        return self._symbol_normalizer

    # Its calls go through the plugin gateway's pinned connections, never a
    # proxy route: in proxy-pool mode the data engine chooses, charges and
    # scores no route for them.
    bypasses_proxy_pool = True

    def provider_rate_limit_endpoint(self, req: Any) -> str:
        """The quota endpoint the data engine charges a provider call to."""
        return f"plugin-provider:{req.descriptor.stream_type.value}"

    def rate_limit_policy(self, config: Any | None = None) -> RateLimitPolicy:
        channels = self._market_config["channels"]
        max_concurrent = min(channel["maxConcurrent"] for channel in channels)
        slowest_rate = min(channel["ratePerMinute"] for channel in channels)
        overrides: dict[str, RateLimitOverride] = {}
        for market in self._symbol_config["marketTypes"]:
            overrides[market["id"]] = RateLimitOverride(
                concurrency=max_concurrent,
                delay_seconds=60.0 / slowest_rate,
            )
        return RateLimitPolicy(
            default_concurrency=max_concurrent,
            default_delay_seconds=60.0 / slowest_rate,
            market_overrides=overrides,
        )

    def pagination_policy(
        self, config: Any | None = None
    ) -> ReverseTimePaginationPolicy:
        return ReverseTimePaginationPolicy()

    def realtime_policy(self) -> RealtimePolicy:
        return RealtimePolicy()

    def price_stream_type(self, market_type: str = "spot") -> StreamType:
        return StreamType.KLINE

    async def list_symbols(self, market_type: str = "") -> list[SymbolInfo]:
        market_types = (
            [market_type]
            if market_type
            else [item["id"] for item in self._symbol_config["marketTypes"]]
        )
        result: list[SymbolInfo] = []
        for current_market in market_types:
            result.extend(await self._list_market_symbols(current_market))
        return result

    async def _list_market_symbols(self, market_type: str) -> list[SymbolInfo]:
        declared = {item["id"] for item in self._symbol_config["marketTypes"]}
        if market_type not in declared:
            return []
        cached = self._cached_symbol_page(market_type)
        if cached is not None:
            return [self._symbol_info(item) for item in cached]
        async with self._symbol_locks[market_type]:
            cached = self._cached_symbol_page(market_type)
            if cached is not None:
                return [self._symbol_info(item) for item in cached]
            rows = await self._fetch_market_symbols(market_type)
            expires_at = time.monotonic() + float(
                self._symbol_config["cacheTtlSeconds"]
            )
            frozen_rows = tuple(dict(item) for item in rows)
            self._symbol_pages[market_type] = (expires_at, frozen_rows)
            if self._contract_version == 2:
                default_venue = self._markets[market_type]["venues"][0]
                self._symbol_venues[market_type] = {
                    item["symbol"]: item.get("venue", default_venue) for item in frozen_rows
                }
            return [self._symbol_info(item) for item in frozen_rows]

    def _cached_symbol_page(
        self, market_type: str
    ) -> tuple[dict[str, Any], ...] | None:
        cached = self._symbol_pages.get(market_type)
        if cached is None:
            return None
        expires_at, rows = cached
        if time.monotonic() >= expires_at:
            self._symbol_pages.pop(market_type, None)
            return None
        return rows

    async def _fetch_market_symbols(self, market_type: str) -> list[dict[str, Any]]:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        rows: list[dict[str, Any]] = []
        page_size = self._symbol_config["maxPageSize"]
        for _ in range(256):
            request = ProviderSymbolsRequest(market_type=market_type, limit=page_size)
            payload = {
                "operation": "symbols.list",
                "marketType": request.market_type,
                "limit": request.limit,
                **({"cursor": cursor} if cursor is not None else {}),
            }
            # Symbol pages stay outside the provider quota: a catalog refresh
            # must finish within its own deadline even on a low quota.
            raw = await self._symbol_gate.run(
                lambda payload=payload: self._invoke_checked(
                    self._symbol_contribution, payload, timeout=30.0
                ),
                ready=self._refuse_if_retired,
            )
            page = validate_provider_symbols_page(
                raw,
                expected_exchange=self.id,
                expected_market_type=market_type,
                max_rows=page_size,
                expected_schema=(
                    PROVIDER_SYMBOLS_PAGE_V2
                    if self._contract_version == 2
                    else PROVIDER_SYMBOLS_PAGE_V1
                ),
            )
            page_rows = page["symbols"]
            if self._contract_version == 2:
                self._check_v2_symbol_rows(market_type, page_rows)
            if rows and page_rows and page_rows[0]["symbol"] <= rows[-1]["symbol"]:
                raise ValueError("provider symbol pages are not globally ordered")
            rows.extend(page_rows)
            if page["exhausted"]:
                break
            next_cursor = page["nextCursor"]
            if (
                not page_rows
                or next_cursor is None
                or next_cursor == cursor
                or next_cursor in seen_cursors
            ):
                raise ValueError("provider symbol pagination did not advance")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            raise ValueError("provider symbol pagination exceeded the Host page budget")
        return rows

    def _check_v2_symbol_rows(
        self, market_type: str, rows: list[dict[str, Any]]
    ) -> None:
        market = self._markets[market_type]
        venues = market["venues"]
        for row in rows:
            venue = row.get("venue")
            if venue is None and len(venues) > 1:
                raise ValueError(
                    "provider symbols must name their venue in a market with several venues"
                )
            if venue is not None and venue not in venues:
                raise ValueError("provider symbol venue is not declared by its market")
            if "marginPerContract" in row and market.get("accountModel") != "futures_margin":
                raise ValueError("marginPerContract belongs to futures_margin markets only")

    def _market_identity(self, market: dict[str, Any], venue: str) -> KlineSeriesIdentity:
        return KlineSeriesIdentity(
            provider_id=self.id,
            venue=venue,
            asset_class=market["assetClass"],
            series_variant=market["seriesVariant"],
            price_adjustment=market["priceAdjustment"],
            session_variant=market["sessionVariant"],
            volume_semantics=market["volumeSemantics"],
        )

    async def _symbol_series(self, market_type: str, symbol: str) -> KlineSeriesIdentity:
        """The one series a v2 provider symbol belongs to."""
        market = self._markets[market_type]
        venues = market["venues"]
        if len(venues) == 1:
            return self._market_identity(market, venues[0])
        if self._cached_symbol_page(market_type) is None:
            # Refreshes the venue index, which is read even if that catalog
            # expires before this lookup.
            await self._list_market_symbols(market_type)
        normalized = self._symbol_normalizer.normalize(symbol, market_type)
        venue = self._symbol_venues.get(market_type, {}).get(normalized)
        if venue is None:
            raise KeyError(f"provider does not list {market_type}:{normalized}")
        return self._market_identity(market, venue)

    async def _require_symbol_series(self, descriptor: StreamDescriptor) -> None:
        """Refuse a v2 K-line request for any series but the symbol's own.

        The provider answers by symbol alone, so bars fetched for another
        venue, or for the exchange's default identity, would be stored as a
        second copy of the same series. Such a request fails like any failing
        source; symbol rows carry the right identity, so only a caller that
        omits or misnames it gets here.
        """
        if self._contract_version != 2 or descriptor.stream_type != StreamType.KLINE:
            return
        expected = await self._symbol_series(descriptor.market_type, descriptor.symbol)
        requested = descriptor.series_identity or KlineSeriesIdentity.for_exchange(self.id)
        if requested != expected:
            raise ValueError(
                f"{descriptor.symbol} is served as series {expected.storage_values}, "
                f"not {requested.storage_values}"
            )

    def supports_history_identity(
        self,
        *,
        market_type: str,
        interval: str,
        identity: KlineSeriesIdentity,
    ) -> bool:
        """Accept a series a v2 market declares; v1 serves only the default one.

        This check has no symbol, so it admits any declared venue; history and
        stream requests check the symbol's own venue before they reach the
        provider.
        """
        market = self._markets.get(market_type)
        if self._contract_version != 2 or market is None:
            return False
        if identity.venue not in market["venues"]:
            return False
        if identity != self._market_identity(market, identity.venue):
            return False
        return any(
            channel["kind"] == "kline"
            and channel["history"]
            and market_type in channel["marketTypes"]
            and interval in channel["intervals"]
            for channel in self._market_config["channels"]
        )

    async def fetch_history(self, req: TransportRequest) -> list[RawMessage]:
        provider_descriptor = self._provider_descriptor(req.descriptor)
        channel = self._channel_for(req.descriptor, require_history=True)
        await self._require_symbol_series(req.descriptor)
        limit = min(int(req.limit), int(channel["maxPageSize"]))
        request = ProviderHistoryRequest(
            descriptor=provider_descriptor,
            start_ms=req.start_ms,
            end_ms=req.end_ms,
            limit=limit,
        )
        payload = {
            "operation": "history.read",
            "descriptor": provider_descriptor.to_wire(),
            "startMs": request.start_ms,
            "endMs": request.end_ms,
            "limit": request.limit,
        }
        raw = await self._invoke_market(channel, payload, timeout=30.0)
        page = validate_provider_history_page(raw, request=request, max_rows=limit)
        now_ms = int(time.time() * 1_000)
        return [
            RawMessage(
                payload={
                    "eventType": "history.bar",
                    "payload": row,
                    "sourceQuality": page["sourceQuality"],
                },
                source=DataSource.PLUGIN,
                stream_type=req.descriptor.stream_type,
                received_at_ms=now_ms,
                endpoint=f"plugin://{self.plugin_id}/{self._market_contribution.id}",
                request_limit=limit,
            )
            for row in page["rows"]
        ]

    def supports_provider_stream(self, descriptor: StreamDescriptor) -> bool:
        try:
            self._channel_for(descriptor, require_realtime=True)
        except (KeyError, ValueError):
            return False
        return True

    def create_stream_session(
        self, config: Any, descriptor: StreamDescriptor
    ) -> ProviderStreamSession:
        if self._retired:
            # No new subscription binds to a provider being removed: it fails
            # as it would a moment later, once the exchange is unregistered.
            raise KeyError(f"Exchange is being removed: {self.id}")
        channel = self._channel_for(descriptor, require_realtime=True)
        provider_descriptor = self._provider_descriptor(descriptor)

        symbol = (descriptor.market_type, provider_descriptor.symbol)

        async def invoke(payload: dict[str, Any]) -> dict[str, Any]:
            operation = payload.get("operation")
            if operation == "stream.open":
                await self._require_symbol_series(descriptor)
                if self._retired:
                    raise _ProviderRemoved()
                self._reserve_realtime_symbol(symbol)
            elif operation == "stream.close":
                # The stream counts until the provider has closed it.
                self._realtime_pending[symbol] = self._realtime_pending.get(symbol, 0) + 1
            else:
                return await self._invoke_market(
                    channel, payload, market_type=descriptor.market_type
                )
            sent = False
            settled = False

            def on_send() -> None:
                nonlocal sent
                sent = True

            try:
                result = await self._invoke_market(
                    channel, payload, market_type=descriptor.market_type, on_send=on_send
                )
                if operation == "stream.close":
                    # Any valid reply means the stream is gone: `closed` is false
                    # when the provider had already dropped it.
                    validate_provider_stream_close(
                        result, expected_provider_stream_id=payload.get("providerStreamId")
                    )
                else:
                    validate_provider_stream_open(
                        result, expected_host_stream_id=payload.get("hostStreamId")
                    )
                settled = True
                return result
            except PlatformHostRemoteError as exc:
                # The provider answered with an error: a failed open opened nothing.
                settled = operation == "stream.open" and not _result_rejected(exc)
                raise
            except (
                PlatformHostRequestError,
                PlatformHostStateError,
                CorePluginError,
                _ProviderRemoved,
            ):
                # Refused before the request reached the sidecar.
                settled = operation == "stream.open"
                raise
            except asyncio.CancelledError:
                settled = operation == "stream.open" and not sent
                raise
            finally:
                activation = self._instance(self._market_contribution)
                if not settled and activation is not None:
                    # The provider may hold a stream the Host cannot name or close;
                    # a sidecar that is no longer running holds none.
                    self._realtime_unclosed[symbol] = activation
                # An opened stream is recorded by the session before it next yields.
                self._realtime_pending[symbol] -= 1
                if not self._realtime_pending[symbol]:
                    del self._realtime_pending[symbol]

        session = ProviderStreamSession(
            config=config,
            descriptor=descriptor,
            provider_descriptor=provider_descriptor,
            channel_configuration=channel,
            invoke=invoke,
        )
        self._sessions.add(session)
        return session

    def _reserve_realtime_symbol(self, symbol: tuple[str, str]) -> None:
        limit = self._realtime_symbol_limit
        if limit is not None:
            # A restarted or reactivated sidecar holds none of the streams the
            # Host could not confirm before.
            current = self._instance(self._market_contribution)
            self._realtime_unclosed = {
                key: instance
                for key, instance in self._realtime_unclosed.items()
                if instance == current
            }
            held = {
                key
                for key in (session.realtime_symbol for session in self._sessions)
                if key is not None
            } | set(self._realtime_pending) | set(self._realtime_unclosed)
            if symbol not in held and len(held) >= limit:
                raise ValueError(
                    f"provider realtime quota allows {limit} symbols at once"
                )
        self._realtime_pending[symbol] = self._realtime_pending.get(symbol, 0) + 1

    def retire(self) -> None:
        """Refuse new realtime streams: the provider is being removed, and a
        stream opened while it shuts down would never be closed. A session made
        before removal that has not started yet refuses to start."""
        self._retired = True
        for session in self._sessions:
            session.refuse_start(f"Exchange is being removed: {self.id}")

    async def abandon(self, reason: str) -> None:
        """Its removal was cut short: pending stream closes are dropped and the
        sessions report disconnected."""
        await asyncio.gather(
            *(session.abandon(reason) for session in tuple(self._sessions)),
            return_exceptions=True,
        )
        self._sessions.clear()

    async def shutdown(self, reason: str) -> None:
        await asyncio.gather(
            *(session.invalidate(reason) for session in tuple(self._sessions)),
            return_exceptions=True,
        )
        self._sessions.clear()
        self._symbol_pages.clear()
        self._symbol_venues.clear()
        self._realtime_unclosed.clear()

    async def _invoke_market(
        self,
        channel: dict[str, Any],
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
        market_type: str | None = None,
        on_send: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        selected_market = market_type or payload.get("descriptor", {}).get(
            "marketType", channel["marketTypes"][0]
        )
        gate = self._channel_gates[(channel["kind"], selected_market)]
        wait_ms = payload.get("waitMs", 0)
        effective_timeout = timeout or max(10.0, float(wait_ms) / 1_000 + 5.0)

        async def dispatch() -> dict[str, Any]:
            if on_send is not None:
                on_send()
            return await self._invoke_checked(
                self._market_contribution, payload, timeout=effective_timeout
            )

        operation = payload.get("operation")
        charged = operation in {"history.read", "stream.open"}
        return await gate.run(
            dispatch,
            quota=self._quota if charged else None,
            # Checked when the call is handed its turn, so a call that waited
            # while removal started is refused before it charges either clock.
            ready=None if operation == "stream.close" else self._refuse_if_retired,
        )

    def _refuse_if_retired(self) -> None:
        """Once removal starts the Host sends the provider only stream closes:
        a stream opened now might never be closed, and nothing else needs the
        plugin's keys."""
        if self._retired:
            raise _ProviderRemoved()

    async def _invoke_checked(
        self, contribution: Any, payload: dict[str, Any], *, timeout: float
    ) -> dict[str, Any]:
        value = await asyncio.wait_for(
            self._invoke(contribution, payload), timeout=timeout
        )
        if not isinstance(value, dict):
            raise ValueError("provider invocation must return an object")
        return value

    def _channel_for(
        self,
        descriptor: StreamDescriptor,
        *,
        require_history: bool = False,
        require_realtime: bool = False,
    ) -> dict[str, Any]:
        kind = self._provider_channel(descriptor.stream_type)
        for channel in self._market_config["channels"]:
            if (
                kind != channel["kind"]
                or descriptor.market_type not in channel["marketTypes"]
            ):
                continue
            if require_history and not channel["history"]:
                break
            if require_realtime and not channel["realtime"]:
                break
            if kind == "kline" and descriptor.interval not in channel["intervals"]:
                break
            return channel
        raise KeyError(f"provider does not support {descriptor.key}")

    def _provider_descriptor(
        self, descriptor: StreamDescriptor
    ) -> ProviderStreamDescriptor:
        return ProviderStreamDescriptor(
            exchange=self.id,
            market_type=descriptor.market_type,
            channel=self._provider_channel(descriptor.stream_type),
            symbol=self._symbol_normalizer.normalize(
                descriptor.symbol, descriptor.market_type
            ),
            interval=descriptor.interval,
        )

    @staticmethod
    def _provider_channel(stream_type: StreamType) -> str:
        if stream_type == StreamType.KLINE:
            return "kline"
        if stream_type == StreamType.FULL_DEPTH:
            return "full_depth"
        raise ValueError("Phase 10 providers support kline and full_depth only")

    def _build_capabilities(self) -> ExchangeCapabilities:
        from app.data_engine.bar_basis import NativeBarSpec
        markets = [
            ExchangeMarket(
                market_type=item["id"],
                product_type=item["productType"],
                label=item["label"],
                calendar_id=item["calendarId"],
                timezone=item["timezone"],
            )
            for item in self._symbol_config["marketTypes"]
        ]
        channels: list[MarketChannelCapability] = []
        native_bar_specs: list[NativeBarSpec] = []
        intervals: set[str] = set()
        for item in self._market_config["channels"]:
            if item["kind"] == "kline":
                intervals.update(item["intervals"])
                declaration = item.get("barBasis")
                if declaration:
                    native_bar_specs.extend(
                        NativeBarSpec(self.id, market, "kline", purpose, interval, basis,
                                      "declared", self._market_contribution.full_id,
                                      protocol_version="candlescope.stream/1;bar-basis/1",
                                      calendar_id=declaration.get("calendarId"))
                        for market in item["marketTypes"]
                        for purpose in ("history", "realtime") if item[purpose]
                        for interval, basis in declaration["intervals"].items()
                    )
                available_fields = (
                    "open_time",
                    "close_time",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "is_closed",
                    "is_correction",
                    "finality",
                    "source_quality",
                )
                history_policy = (
                    HistoryAvailabilityPolicy(
                        cadence=HistoryCadence.REGULAR,
                        empty_page_semantics=HistoryEmptyPageSemantics.TERMINAL_EXHAUSTION,
                        max_page_size=item["maxPageSize"],
                    )
                    if item["history"]
                    else None
                )
                channels.append(
                    MarketChannelCapability(
                        channel=MarketChannel.KLINE,
                        market_types=tuple(item["marketTypes"]),
                        realtime=item["realtime"],
                        history=item["history"],
                        realtime_transports=(TransportMode.PLUGIN_STREAM,)
                        if item["realtime"]
                        else (),
                        history_transports=(TransportMode.PLUGIN_STREAM,)
                        if item["history"]
                        else (),
                        delivery=DeliveryClass.APPEND,
                        sequence="timestamp",
                        params={"interval": list(item["intervals"])},
                        available_fields=available_fields,
                        unavailable_fields=(
                            "quote_volume",
                            "trades",
                            "taker_buy_base",
                            "taker_buy_quote",
                        ),
                        connection_model="plugin_sidecar",
                        limits={"history.max_limit": item["maxPageSize"]},
                        known_limitations=(
                            f"source quality: {self._market_config['sourceQuality']['quality']}",
                        ),
                        history_policy=history_policy,
                    )
                )
            else:
                channels.append(
                    MarketChannelCapability(
                        channel=MarketChannel.FULL_DEPTH,
                        market_types=tuple(item["marketTypes"]),
                        realtime=True,
                        realtime_transports=(TransportMode.PLUGIN_STREAM,),
                        delivery=DeliveryClass.ORDERED_DELTA,
                        snapshot=True,
                        delta=True,
                        sequence="range",
                        resync="snapshot_replay",
                        params={"max_depth_levels": item["maxDepthLevels"]},
                        available_fields=(
                            "kind",
                            "last_update_id",
                            "first_update_id",
                            "final_update_id",
                            "previous_final_update_id",
                            "bids",
                            "asks",
                            "source_quality",
                        ),
                        connection_model="plugin_sidecar",
                    )
                )
        return ExchangeCapabilities(
            exchange=self.id,
            name=self.name,
            plugin_api_version="1.0",
            capability_schema_version=3,
            markets=markets,
            native_intervals=sorted(intervals),
            native_bar_specs=native_bar_specs,
            supports_symbol_search=True,
            ws_connection_model="plugin_sidecar",
            protocol_features=["platform-v2-provider", "candlescope.stream/1"],
            known_limitations=["public market data only; no account or trading APIs"],
            channels=channels,
        )

    def _symbol_info(self, item: dict[str, Any]) -> SymbolInfo:
        declared: dict[str, Any] = {}
        market = self._markets.get(item["marketType"])
        if self._contract_version == 2 and market is not None:
            identity = self._market_identity(market, item.get("venue", market["venues"][0]))
            declared = {
                **identity.to_dict(),
                "display_name": item.get("displayName", ""),
                "currency": item.get("currency", market.get("currency", "")),
                "account_model": market.get("accountModel", ""),
                "margin_per_contract": item.get("marginPerContract", ""),
            }
        return SymbolInfo(
            symbol=item["symbol"],
            base_asset=item["baseAsset"],
            quote_asset=item["quoteAsset"],
            status=item["status"],
            exchange=item["exchange"],
            market_type=item["marketType"],
            product_type=item["productType"],
            contract_type=item.get("contractType", ""),
            raw=dict(item),
            listed_at_ms=item.get("listedAtMs"),
            continuous_trading_at_ms=item.get("continuousTradingAtMs"),
            delisted_at_ms=item.get("delistedAtMs"),
            expiry_at_ms=item.get("expiryAtMs"),
            price_tick_size=item.get("priceTickSize", ""),
            contract_multiplier=item.get("contractMultiplier", ""),
            contract_value_model=item.get("contractValueModel", ""),
            quantity_step=item.get("quantityStep", ""),
            min_quantity=item.get("minQuantity", ""),
            quantity_origin=item.get("quantityOrigin", ""),
            quantity_rule_model=item.get("quantityRuleModel", ""),
            **declared,
        )

    # Legacy adapter facade. Provider transport dispatch never calls these URLs.
    def get_http_base_urls(
        self, market_type: str = "spot", config: Any | None = None
    ) -> list[str]:
        return []

    def get_ws_base_urls(
        self, market_type: str = "spot", config: Any | None = None
    ) -> list[str]:
        return []

    def get_rest_path(self, stream_type: StreamType, market_type: str = "spot") -> None:
        return None

    def build_http_params(self, req: TransportRequest) -> dict[str, Any]:
        return {}

    def build_ws_stream_name(self, descriptor: StreamDescriptor) -> str:
        return ""

    def build_ws_subscription(self, descriptor: StreamDescriptor) -> Any:
        raise RuntimeError("provider streams do not use WebSocket subscriptions")

    def get_multi_symbol_ticker_stream_name(self, market_type: str = "spot") -> None:
        return None

    def supports_ws_streaming(self, market_type: str = "spot") -> bool:
        return False

    def extract_http_rows(self, payload: Any, stream_type: StreamType) -> list[Any]:
        return list(payload) if isinstance(payload, list) else [payload]


class PluginProviderRuntime:
    """Own dynamic registry entries and tear them down before sidecars disappear."""

    def __init__(
        self,
        *,
        invoke: InvokeContribution,
        instance: InstanceLookup | None = None,
        registry_source: str = "platform-v2",
    ) -> None:
        self._instance = instance
        self._invoke = invoke
        # Names the owning lifecycle in exchange registry entries.
        self._registry_source = registry_source
        self._plugins: dict[str, tuple[ProviderExchangePlugin, ...]] = {}
        # Teardowns still running, by plugin. A cancelled caller leaves its
        # teardown running, and a retry joins it.
        self._teardowns: dict[str, asyncio.Future[None]] = {}
        # The providers each teardown is removing.
        self._tearing: dict[str, tuple[ProviderExchangePlugin, ...]] = {}
        # Abandonments still running, by plugin: a cancelled caller leaves its
        # abandonment running too, and a retry or stop joins it.
        self._abandoning: dict[str, asyncio.Future[None]] = {}
        self._symbol_refresher: SymbolRefresher | None = None
        self._symbol_evictor: SymbolEvictor | None = None

    def bind_symbol_refresher(
        self,
        refresher: SymbolRefresher,
        *,
        evictor: SymbolEvictor | None = None,
    ) -> None:
        self._symbol_refresher = refresher
        self._symbol_evictor = evictor

    def register_plugin(self, contributions: Iterable[Any]) -> None:
        values = tuple(contributions)
        if not values:
            return
        plugin_id = values[0].plugin_id
        symbols = {
            item.configuration["exchange"]: item
            for item in values
            if item.kind in SYMBOL_PROVIDER_KINDS
        }
        markets = {
            item.configuration["exchange"]: item
            for item in values
            if item.kind in MARKET_PROVIDER_KINDS
        }
        if not symbols and not markets:
            # A scalar series can need credentials without owning an exchange.
            # The same clear_plugin teardown releases them after the last call.
            sources = provider_sources(plugin_id, values)
            if sources:
                register_plugin_sources(plugin_id, sources)
            return
        if plugin_id in self._plugins:
            raise ValueError(f"provider plugin is already registered: {plugin_id}")
        bootstrap_default_adapters()
        registry = get_exchange_registry()
        collisions = sorted(exchange for exchange in symbols if registry.has(exchange))
        if collisions:
            raise ValueError(
                "provider exchange IDs collide with registered exchanges: "
                + ", ".join(collisions)
            )
        unknown = unregistered_provider_calendars(
            (*symbols.values(), *markets.values())
        )
        if unknown:
            raise ValueError(
                "provider markets name unregistered trading calendars: "
                + ", ".join(unknown)
            )
        providers = tuple(
            ProviderExchangePlugin(
                symbol_contribution=symbols[exchange],
                market_contribution=markets[exchange],
                invoke=self._invoke,
                instance=self._instance,
            )
            for exchange in sorted(symbols)
        )
        registered: list[ProviderExchangePlugin] = []
        try:
            for provider in providers:
                registry.register(provider, source=f"{self._registry_source}:{plugin_id}")
                registered.append(provider)
        except Exception:
            for provider in reversed(registered):
                registry.unregister(provider.id, expected_plugin=provider)
            raise
        self._plugins[plugin_id] = providers
        # Keys the user can save for this plugin in Settings → Data sources.
        register_plugin_sources(plugin_id, provider_sources(plugin_id, values))

    async def refresh_plugin_symbols(self, plugin_id: str) -> dict[str, int]:
        if self._symbol_refresher is None:
            return {}
        counts: dict[str, int] = {}
        for provider in self._plugins.get(plugin_id, ()):
            counts.update(await self._symbol_refresher(provider.id))
        return counts

    async def clear_plugin(self, plugin_id: str, *, reason: str) -> None:
        teardown = self._teardowns.get(plugin_id)
        if teardown is None:
            providers = self._plugins.pop(plugin_id, ())
            for provider in providers:
                provider.retire()
            teardown = asyncio.ensure_future(
                self._tear_down(plugin_id, providers, reason)
            )
            self._teardowns[plugin_id] = teardown
            self._tearing[plugin_id] = providers

            def finished(done: asyncio.Future[None]) -> None:
                if self._teardowns.get(plugin_id) is done:
                    del self._teardowns[plugin_id]
                    self._tearing.pop(plugin_id, None)

            teardown.add_done_callback(finished)
        # Cancelling the caller does not stop the teardown: the sidecar's
        # streams are closed and the keys go only once nothing needs them.
        await asyncio.shield(teardown)

    async def abandon_teardown(self, plugin_id: str) -> None:
        """Cancel a teardown its owner stopped waiting for: its exchange ids and
        keys are still released, its pending stream closes are dropped, and its
        sessions report disconnected."""
        abandoning = self._abandoning.get(plugin_id)
        if abandoning is None:
            teardown = self._teardowns.get(plugin_id)
            if teardown is None:
                return
            abandoning = asyncio.ensure_future(
                self._abandon(teardown, self._tearing.get(plugin_id, ()))
            )
            self._abandoning[plugin_id] = abandoning

            def forget(done: asyncio.Future[None]) -> None:
                if self._abandoning.get(plugin_id) is done:
                    del self._abandoning[plugin_id]

            abandoning.add_done_callback(forget)
        await asyncio.shield(abandoning)

    @staticmethod
    async def _abandon(
        teardown: asyncio.Future[None], providers: tuple[ProviderExchangePlugin, ...]
    ) -> None:
        teardown.cancel()
        await asyncio.wait({teardown})
        await asyncio.gather(
            *(provider.abandon("provider-removal-overdue") for provider in providers),
            return_exceptions=True,
        )

    async def _tear_down(
        self,
        plugin_id: str,
        providers: tuple[ProviderExchangePlugin, ...],
        reason: str,
    ) -> None:
        try:
            await asyncio.gather(
                *(provider.shutdown(reason) for provider in providers),
                return_exceptions=True,
            )
        finally:
            # The keys go after the streams are closed (a stream close may still
            # send a keyed request), unless the plugin was registered again.
            if plugin_id not in self._plugins:
                unregister_plugin_sources(plugin_id)
            registry = get_exchange_registry()
            for provider in providers:
                removed = registry.unregister(provider.id, expected_plugin=provider)
                if removed and self._symbol_evictor is not None:
                    self._symbol_evictor(provider.id)

    def has_providers(self, plugin_id: str) -> bool:
        return bool(self._plugins.get(plugin_id))

    async def stop(self) -> None:
        for plugin_id in tuple(self._plugins):
            await self.clear_plugin(plugin_id, reason="platform-stop")
        for teardown in tuple(self._teardowns.values()):
            await asyncio.shield(teardown)
        for abandoning in tuple(self._abandoning.values()):
            await asyncio.shield(abandoning)

    def registered_exchanges(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                provider.id
                for providers in self._plugins.values()
                for provider in providers
            )
        )

    def diagnostics(self) -> dict[str, Any]:
        return {
            "schemaVersion": "candlescope.plugin-provider-runtime/1",
            "registeredExchanges": list(self.registered_exchanges()),
            "plugins": {
                plugin_id: [provider.id for provider in providers]
                for plugin_id, providers in sorted(self._plugins.items())
            },
        }
