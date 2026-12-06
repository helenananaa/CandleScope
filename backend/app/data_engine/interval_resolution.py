"""Exchange-aware native/derived interval resolution.

Timeline semantics belong to :mod:`app.data_engine.interval_policy`.  This
module adds the orthogonal question of whether one exchange/market/purpose can
request that semantic interval natively, or which supported native interval
can reconstruct it exactly.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

from app.data_engine.interval_policy import (
    IntervalAlignment,
    IntervalSpec,
    interval_tiles,
    intervals_equivalent,
    parse_interval_spec,
)
from app.data_engine.market_data.models import MarketChannel
from app.data_engine.series_identity import KlineSeriesIdentity
from app.exchanges import bootstrap_default_adapters, get_exchange_registry
from app.exchanges.registry import read_capabilities


# Market types older clients send for a venue's perpetual market. A venue
# that declares a market of the same name keeps it (generic CCXT "swap").
LEGACY_MARKET_ALIASES = {"swap": "futures", "perpetual": "futures"}


class IntervalPurpose(str, Enum):
    HISTORY = "history"
    REALTIME = "realtime"


class IntervalRouteKind(str, Enum):
    NATIVE = "native"
    DERIVED = "derived"
    TRADE = "trade"


class IntervalResolutionErrorCode(str, Enum):
    INVALID_INTERVAL = "invalid_interval"
    UNKNOWN_EXCHANGE = "unknown_exchange"
    KLINE_CHANNEL_UNAVAILABLE = "kline_channel_unavailable"
    PURPOSE_UNSUPPORTED = "purpose_unsupported"
    NO_NATIVE_INTERVALS = "no_native_intervals"
    NO_EXACT_BASE = "no_exact_base"
    SERIES_IDENTITY_UNSUPPORTED = "series_identity_unsupported"
    NATIVE_BASIS_UNKNOWN = "native_bar_basis_unknown"
    HISTORY_COMPOSITION_UNAVAILABLE = "history_composition_unavailable"


class IntervalResolutionError(ValueError):
    """Typed, fail-closed interval resolution failure."""

    def __init__(
        self,
        code: IntervalResolutionErrorCode,
        message: str,
        *,
        exchange: str,
        market_type: str,
        interval: str,
        purpose: IntervalPurpose,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exchange = exchange
        self.market_type = market_type
        self.interval = interval
        self.purpose = purpose

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code.value,
            "message": str(self),
            "exchange": self.exchange,
            "market_type": self.market_type,
            "interval": self.interval,
            "purpose": self.purpose.value,
        }


@dataclass(frozen=True, slots=True)
class IntervalRoute:
    exchange: str
    market_type: str
    requested_interval: str
    canonical_interval: str
    purpose: IntervalPurpose
    kind: IntervalRouteKind
    spec: IntervalSpec
    native_interval: str | None = None
    base_interval: str | None = None
    required_identity: KlineSeriesIdentity | None = None

    def require_series_identity(self, identity: KlineSeriesIdentity) -> None:
        if self.required_identity is not None and identity != self.required_identity:
            raise IntervalResolutionError(
                IntervalResolutionErrorCode.SERIES_IDENTITY_UNSUPPORTED,
                f"{self.exchange}/{self.market_type}/{self.canonical_interval} requires "
                f"volume_semantics={self.required_identity.volume_semantics}",
                exchange=self.exchange, market_type=self.market_type,
                interval=self.canonical_interval, purpose=self.purpose,
            )

    @property
    def source_interval(self) -> str:
        if self.kind is IntervalRouteKind.TRADE:
            return self.canonical_interval
        source = (
            self.native_interval
            if self.kind is IntervalRouteKind.NATIVE
            else self.base_interval
        )
        if source is None:  # guarded by IntervalResolver construction
            raise RuntimeError("resolved interval route has no source interval")
        return source

    @property
    def is_native(self) -> bool:
        return self.kind is IntervalRouteKind.NATIVE


class CapabilityRegistry(Protocol):
    def get_capabilities(self, exchange: str) -> Any: ...


class IntervalResolver:
    """Resolve a semantic interval against one exchange capability document."""

    def __init__(self, registry: CapabilityRegistry | None = None) -> None:
        self._registry = registry

    def require_history_composition(self, *, exchange, market_type, interval,
                                    contract_id, identity=None, enabled=True):
        declaration = self.history_composition_routes(exchange=exchange,
            market_type=market_type, interval=interval)
        spec = parse_interval_spec(interval)
        if (not enabled or not isinstance(contract_id, str) or not contract_id
                or declaration is None or declaration[0].contract_id != contract_id
                or spec is None or spec.phase_ms
                or (identity is not None and not identity.is_legacy_default_for(exchange))):
            raise IntervalResolutionError(
                IntervalResolutionErrorCode.HISTORY_COMPOSITION_UNAVAILABLE,
                'Qualified composed history is unavailable for this request',
                exchange=exchange, market_type=market_type, interval=interval,
                purpose=IntervalPurpose.HISTORY)
        return declaration

    def history_composition_routes(self, *, exchange: str, market_type: str,
                                   interval: str):
        """Return a provider's composition contract and qualified native grids.

        This does not admit any new chart interval or prove data availability.
        Missing/legacy contracts keep the existing single-base route. Consumers
        must enforce the policy's default identity scope and final read fences.
        """
        from app.exchanges.models import HistoryCompositionPolicy

        target = self.resolve(exchange=exchange, market_type=market_type,
                              interval=interval, purpose=IntervalPurpose.HISTORY)
        if (target.kind is not IntervalRouteKind.DERIVED
                or target.spec.alignment is not IntervalAlignment.FIXED_EPOCH):
            return None
        capabilities = self._get_capabilities(target.exchange,
            market_type=target.market_type, interval=target.canonical_interval,
            purpose=IntervalPurpose.HISTORY)
        channel_for = getattr(capabilities, "channel_capability", None)
        channel = channel_for(MarketChannel.KLINE, target.market_type) if callable(channel_for) else None
        policy = getattr(channel, "history_composition", None)
        if not isinstance(policy, HistoryCompositionPolicy) or not channel.history:
            return None
        natives = self._native_intervals(capabilities, exchange=target.exchange,
            market_type=target.market_type, interval=target.canonical_interval,
            purpose=IntervalPurpose.HISTORY)
        routes, precedence_routes = [], []
        for value in natives:
            spec = parse_interval_spec(value)
            if (spec is None or spec.alignment is not IntervalAlignment.FIXED_EPOCH
                    or spec.phase_ms or not policy.min_width_ms <= spec.nominal_ms <= policy.max_width_ms
                    or spec.nominal_ms >= target.spec.nominal_ms):
                continue
            try:
                source = self.resolve(exchange=target.exchange, market_type=target.market_type,
                                      interval=value, purpose=IntervalPurpose.HISTORY)
            except IntervalResolutionError:
                # An unrelated native declaration cannot broaden admission or
                # prevent a supported source from being used.
                continue
            if source.kind is IntervalRouteKind.NATIVE and source.required_identity is None:
                precedence_routes.append(source)
                if value in policy.native_intervals:
                    routes.append(source)
        if not routes or len(precedence_routes) > 16:
            return None
        return policy, tuple(routes), tuple(precedence_routes)

    def resolve(
        self,
        *,
        exchange: str,
        market_type: str,
        interval: str,
        purpose: IntervalPurpose | str,
    ) -> IntervalRoute:
        normalized_exchange = str(exchange or "").strip().lower()
        normalized_market = str(market_type or "").strip().lower()
        requested_interval = str(interval or "").strip()
        normalized_purpose = (
            purpose
            if isinstance(purpose, IntervalPurpose)
            else IntervalPurpose(str(purpose).strip().lower())
        )
        spec = parse_interval_spec(requested_interval)
        if spec is None:
            raise self._error(
                IntervalResolutionErrorCode.INVALID_INTERVAL,
                f"Invalid interval: {requested_interval!r}",
                exchange=normalized_exchange,
                market_type=normalized_market,
                interval=requested_interval,
                purpose=normalized_purpose,
            )

        capabilities = self._get_capabilities(
            normalized_exchange,
            market_type=normalized_market,
            interval=requested_interval,
            purpose=normalized_purpose,
        )
        native_intervals = self._native_intervals(
            capabilities,
            exchange=normalized_exchange,
            market_type=normalized_market,
            interval=requested_interval,
            purpose=normalized_purpose,
        )

        from app.data_engine.bar_basis import native_bar_spec
        declared = {}
        session_intervals = set()
        identity_intervals = {}
        for value in native_intervals:
            lookup = getattr(capabilities, "bar_spec", None)
            contract = lookup(normalized_market, value, normalized_purpose.value) if callable(lookup) else native_bar_spec(normalized_exchange, normalized_market, value, normalized_purpose.value)
            if contract.qualification != "unknown" and contract.basis_interval:
                declared[value] = contract.basis_interval
                if contract.calendar_id:
                    session_intervals.add(value)
                if contract.required_identity is not None:
                    identity_intervals[value] = contract.required_identity
        for native_interval, basis_interval in declared.items():
            if intervals_equivalent(requested_interval, basis_interval):
                return IntervalRoute(
                    exchange=normalized_exchange,
                    market_type=normalized_market,
                    requested_interval=requested_interval,
                    canonical_interval=spec.canonical,
                    purpose=normalized_purpose,
                    kind=IntervalRouteKind.NATIVE,
                    spec=spec,
                    native_interval=native_interval,
                    required_identity=identity_intervals.get(native_interval),
                )

        if any(intervals_equivalent(requested_interval, value) and value not in declared
               for value in native_intervals):
            # A raw provider label with unknown boundaries may already have
            # stored rows. Do not silently replace it with an event-time
            # reduction under the same canonical series identity.
            raise self._error(IntervalResolutionErrorCode.NATIVE_BASIS_UNKNOWN,
                f"Native candle boundaries have not been declared for {normalized_exchange}/{normalized_market}/{requested_interval}",
                exchange=normalized_exchange, market_type=normalized_market,
                interval=requested_interval, purpose=normalized_purpose)

        best_base: tuple[str, IntervalSpec] | None = None
        for native_interval, basis_interval in declared.items():
            # A session bar's label alone does not prove it covers an entire
            # continuous target window. Keep native session bars available;
            # do not turn their gaps into a complete 24/7 derived candle.
            if native_interval in session_intervals or native_interval in identity_intervals:
                continue
            native_spec = parse_interval_spec(basis_interval)
            if (
                native_spec is None
                or native_spec.nominal_ms >= spec.nominal_ms
                or not interval_tiles(native_spec, spec)
            ):
                continue
            if best_base is None or native_spec.nominal_ms > best_base[1].nominal_ms:
                best_base = (native_interval, native_spec)

        if best_base is None:
            from app.exchanges.trade_candles import supports_trade_candles
            if spec.alignment is IntervalAlignment.FIXED_EPOCH and supports_trade_candles(normalized_exchange, normalized_market):
                # The admitted trade route uses exchange event timestamps;
                # it does not inherit an unqualified native-candle calendar.
                return IntervalRoute(
                    exchange=normalized_exchange, market_type=normalized_market,
                    requested_interval=requested_interval, canonical_interval=spec.canonical,
                    purpose=normalized_purpose, kind=IntervalRouteKind.TRADE, spec=spec,
                )
            if not declared:
                raise self._error(IntervalResolutionErrorCode.NATIVE_BASIS_UNKNOWN,
                    f"Native candle boundaries have not been declared for {normalized_exchange}/{normalized_market}",
                    exchange=normalized_exchange, market_type=normalized_market,
                    interval=requested_interval, purpose=normalized_purpose)
            raise self._error(
                IntervalResolutionErrorCode.NO_EXACT_BASE,
                (
                    f"No supported native K-line interval can exactly reconstruct "
                    f"{requested_interval!r} for {normalized_exchange}/{normalized_market} "
                    f"{normalized_purpose.value}"
                ),
                exchange=normalized_exchange,
                market_type=normalized_market,
                interval=requested_interval,
                purpose=normalized_purpose,
            )

        return IntervalRoute(
            exchange=normalized_exchange,
            market_type=normalized_market,
            requested_interval=requested_interval,
            canonical_interval=spec.canonical,
            purpose=normalized_purpose,
            kind=IntervalRouteKind.DERIVED,
            spec=spec,
            base_interval=best_base[0],
        )

    def _get_capabilities(
        self,
        exchange: str,
        *,
        market_type: str,
        interval: str,
        purpose: IntervalPurpose,
    ) -> Any:
        registry = self._registry
        if registry is None:
            bootstrap_default_adapters()
            registry = get_exchange_registry()
        try:
            return read_capabilities(registry, exchange)
        except KeyError as exc:
            raise self._error(
                IntervalResolutionErrorCode.UNKNOWN_EXCHANGE,
                f"Unknown exchange: {exchange!r}",
                exchange=exchange,
                market_type=market_type,
                interval=interval,
                purpose=purpose,
            ) from exc

    def _native_intervals(
        self,
        capabilities: Any,
        *,
        exchange: str,
        market_type: str,
        interval: str,
        purpose: IntervalPurpose,
    ) -> tuple[str, ...]:
        schema_version = int(getattr(capabilities, "capability_schema_version", 1))
        # A provider's declared market identity wins over legacy venue aliases.
        # Generic CCXT plugins may expose a real "swap" market alongside spot.
        declared_markets = {
            str(
                market.get("market_type", "")
                if isinstance(market, dict)
                else getattr(market, "market_type", "")
            ).strip().lower()
            for market in (getattr(capabilities, "markets", ()) or ())
        }
        capability_market = market_type
        if market_type not in declared_markets:
            capability_market = LEGACY_MARKET_ALIASES.get(market_type, market_type)
        channel_resolver = getattr(capabilities, "channel_capability", None)
        channel = (
            channel_resolver(MarketChannel.KLINE, capability_market)
            if callable(channel_resolver)
            else None
        )
        if schema_version >= 2:
            if channel is None:
                raise self._error(
                    IntervalResolutionErrorCode.KLINE_CHANNEL_UNAVAILABLE,
                    f"K-line channel is unavailable for market {market_type!r}",
                    exchange=exchange,
                    market_type=market_type,
                    interval=interval,
                    purpose=purpose,
                )
            supported = (
                bool(channel.history)
                if purpose is IntervalPurpose.HISTORY
                else bool(channel.realtime)
            )
            if not supported:
                raise self._error(
                    IntervalResolutionErrorCode.PURPOSE_UNSUPPORTED,
                    f"K-line {purpose.value} is unavailable for market {market_type!r}",
                    exchange=exchange,
                    market_type=market_type,
                    interval=interval,
                    purpose=purpose,
                )

        interval_resolver = getattr(capabilities, "kline_intervals", None)
        if callable(interval_resolver):
            values = interval_resolver(
                capability_market,
                history=purpose is IntervalPurpose.HISTORY,
            )
        elif schema_version <= 1:
            values = getattr(capabilities, "native_intervals", ()) or ()
        else:
            values = ()
        intervals = _unique_interval_strings(values)
        if not intervals:
            raise self._error(
                IntervalResolutionErrorCode.NO_NATIVE_INTERVALS,
                f"No native K-line intervals declared for market {market_type!r}",
                exchange=exchange,
                market_type=market_type,
                interval=interval,
                purpose=purpose,
            )
        return intervals

    @staticmethod
    def _error(
        code: IntervalResolutionErrorCode,
        message: str,
        *,
        exchange: str,
        market_type: str,
        interval: str,
        purpose: IntervalPurpose,
    ) -> IntervalResolutionError:
        return IntervalResolutionError(
            code,
            message,
            exchange=exchange,
            market_type=market_type,
            interval=interval,
            purpose=purpose,
        )


def _unique_interval_strings(values: Any) -> tuple[str, ...]:
    if isinstance(values, str):
        values = (values,)
    try:
        iterator = iter(values)
    except TypeError:
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for raw in iterator:
        value = str(raw or "").strip()
        if not value or value in seen or parse_interval_spec(value) is None:
            continue
        seen.add(value)
        result.append(value)
    return tuple(result)


__all__ = [
    "IntervalPurpose",
    "IntervalResolutionError",
    "IntervalResolutionErrorCode",
    "IntervalResolver",
    "IntervalRoute",
    "IntervalRouteKind",
]
