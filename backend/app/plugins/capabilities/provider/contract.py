"""The provider contribution contract (ADR-DATA-002 D6a/D6b).

Symbol and market-data providers declare markets, series identity, channels,
credentials and quotas here, for Platform v2 manifests and, from ADR-PLUGIN-001
P3, for unified packages. Errors are the plugin core's contribution errors.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from candlescope_plugin_sdk.unified.manifest import SERIES_PROVIDER

from app.plugins.center.contract_helpers import _bounded_int, _exact_keys, _fail

_DOMAIN = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_EXCHANGE_ID = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_MARKET_TYPE_ID = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_INTERVAL_ID = re.compile(r"^[1-9][0-9]{0,5}[smhdwM]$")
_PROVIDER_DATA_PLANE = "candlescope.stream/1"
_PROVIDER_CHANNEL_KINDS = frozenset({"kline", "full_depth"})
_PROVIDER_QUALITY_LEVELS = frozenset(
    {"authoritative", "verified", "best-effort", "synthetic"}
)
# A provider exchange pairs one symbol and one market-data contribution of the
# same contract version. v2 markets declare their series identity (ADR-DATA-002 D6a).
SYMBOL_PROVIDER_KINDS = {"symbol-provider/1": 1, "symbol-provider/2": 2}
MARKET_PROVIDER_KINDS = {"market-data-provider/1": 1, "market-data-provider/2": 2}
_PROVIDER_ASSET_CLASSES = frozenset(
    {"crypto", "stock", "etf", "forex", "index", "commodity", "futures"}
)
_PROVIDER_VOLUME_SEMANTICS = frozenset(
    {"base_asset", "shares", "contract_count", "unavailable"}
)
# SymbolInfo.account_model without its "undeclared" value.
_PROVIDER_ACCOUNT_MODELS = frozenset(
    {"cash", "crypto_linear", "crypto_inverse", "futures_margin"}
)
_IDENTITY_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_VENUE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CURRENCY_ID = re.compile(r"^[A-Z][A-Z0-9]{1,11}$")
# A market-data-provider/2 names the user's keys it needs; the Host gateway adds
# them to the provider's HTTPS requests and the plugin never reads them
# (ADR-DATA-002 D6b).
_PROVIDER_CREDENTIAL_ID = re.compile(r"^[a-z][A-Za-z0-9]{0,31}$")
_PROVIDER_CREDENTIAL_HEADER = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_PROVIDER_CREDENTIAL_QUERY = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_PROVIDER_CREDENTIAL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,31}$")
# Headers a plugin sets itself or the Host transport owns.
_PROVIDER_CREDENTIAL_RESERVED_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "connection",
        "content-length",
        "content-type",
        "cookie",
        "host",
        "if-modified-since",
        "if-none-match",
        "keep-alive",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "user-agent",
    }
)
_PROVIDER_QUOTA_LIMITS = {"ratePerMinute": 60_000, "realtimeSymbols": 10_000}


def _provider_string(
    value: Any,
    *,
    label: str,
    plugin_id: str,
    contribution_id: str,
    maximum: int = 128,
    pattern: re.Pattern[str] | None = None,
) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > maximum
        or (pattern is not None and pattern.fullmatch(value) is None)
    ):
        _fail(
            f"{label} must be a bounded canonical string",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    return value


def _provider_string_list(
    value: Any,
    *,
    label: str,
    plugin_id: str,
    contribution_id: str,
    minimum: int,
    maximum: int,
    pattern: re.Pattern[str] | None = None,
) -> list[str]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        _fail(
            f"{label} must contain {minimum} to {maximum} unique strings",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    result = [
        _provider_string(
            item,
            label=label,
            plugin_id=plugin_id,
            contribution_id=contribution_id,
            maximum=64,
            pattern=pattern,
        )
        for item in value
    ]
    if len(set(result)) != len(result):
        _fail(
            f"{label} must contain {minimum} to {maximum} unique strings",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    return result


def _validate_provider_market_identity(
    raw: dict[str, Any], *, exchange: str, plugin_id: str, contribution_id: str
) -> dict[str, Any]:
    """The series identity one v2 market declares, with SeriesRef defaults filled in."""
    from app.data_engine.series_identity import (
        DEFAULT_PRICE_ADJUSTMENT,
        DEFAULT_SERIES_VARIANT,
        DEFAULT_SESSION_VARIANT,
        DEFAULT_VOLUME_SEMANTICS,
    )

    def text(key: str, default: str | None = None, **kwargs: Any) -> str:
        return _provider_string(
            raw.get(key, default),
            label=f"provider market type {key}",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
            **kwargs,
        )

    def choice(key: str, admitted: frozenset[str], default: str | None = None) -> str:
        value = text(key, default, maximum=32)
        if value not in admitted:
            _fail(
                f"provider market type {key} is unsupported",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        return value

    result: dict[str, Any] = {
        "assetClass": choice("assetClass", _PROVIDER_ASSET_CLASSES),
        "venues": _provider_string_list(
            raw.get("venues", [exchange]),
            label="provider market type venues",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
            minimum=1,
            maximum=64,
            pattern=_VENUE_ID,
        ),
        "seriesVariant": text("seriesVariant", DEFAULT_SERIES_VARIANT, maximum=32, pattern=_IDENTITY_ID),
        "priceAdjustment": text(
            "priceAdjustment", DEFAULT_PRICE_ADJUSTMENT, maximum=32, pattern=_IDENTITY_ID
        ),
        "sessionVariant": text("sessionVariant", DEFAULT_SESSION_VARIANT, maximum=32, pattern=_IDENTITY_ID),
        "volumeSemantics": choice("volumeSemantics", _PROVIDER_VOLUME_SEMANTICS, DEFAULT_VOLUME_SEMANTICS),
    }
    if "currency" in raw:
        result["currency"] = text("currency", maximum=12, pattern=_CURRENCY_ID)
    if "accountModel" in raw:
        result["accountModel"] = choice("accountModel", _PROVIDER_ACCOUNT_MODELS)
    return result


_PROVIDER_MARKET_KEYS = frozenset({"id", "productType", "label", "calendarId", "timezone"})
_PROVIDER_MARKET_V2_KEYS = frozenset(
    {
        "assetClass",
        "venues",
        "currency",
        "accountModel",
        "seriesVariant",
        "priceAdjustment",
        "sessionVariant",
        "volumeSemantics",
    }
)


def _validate_symbol_provider_configuration(
    config: dict[str, Any], *, plugin_id: str, contribution_id: str, version: int = 1
) -> dict[str, Any]:
    _exact_keys(
        config,
        allowed={
            "exchange",
            "displayName",
            "marketTypes",
            "maxPageSize",
            "cacheTtlSeconds",
        },
        required={
            "exchange",
            "displayName",
            "marketTypes",
            "maxPageSize",
            "cacheTtlSeconds",
        },
        label="symbol provider configuration",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
    )
    exchange = _provider_string(
        config["exchange"],
        label="provider exchange",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
        maximum=64,
        pattern=_EXCHANGE_ID,
    )
    display_name = _provider_string(
        config["displayName"],
        label="provider displayName",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
        maximum=128,
    )
    raw_markets = config["marketTypes"]
    if not isinstance(raw_markets, list) or not 1 <= len(raw_markets) <= 16:
        _fail(
            "provider marketTypes must contain 1 to 16 entries",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    markets: list[dict[str, Any]] = []
    for raw in raw_markets:
        if not isinstance(raw, dict):
            _fail(
                "provider market type must be an object",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        _exact_keys(
            raw,
            allowed=_PROVIDER_MARKET_KEYS | (_PROVIDER_MARKET_V2_KEYS if version == 2 else frozenset()),
            required=_PROVIDER_MARKET_KEYS | ({"assetClass"} if version == 2 else frozenset()),
            label="provider market type",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
        market: dict[str, Any] = {
            key: _provider_string(
                raw[key],
                label=f"provider market type {key}",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
                maximum=64,
                pattern=_MARKET_TYPE_ID if key == "id" else None,
            )
            for key in ("id", "productType", "label", "calendarId", "timezone")
        }
        if version == 2:
            market.update(
                _validate_provider_market_identity(
                    raw,
                    exchange=exchange,
                    plugin_id=plugin_id,
                    contribution_id=contribution_id,
                )
            )
        markets.append(market)
    if len({item["id"] for item in markets}) != len(markets):
        _fail(
            "provider marketTypes contain duplicate ids",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    return {
        "exchange": exchange,
        "displayName": display_name,
        "marketTypes": markets,
        "maxPageSize": _bounded_int(
            config["maxPageSize"],
            minimum=1,
            maximum=500,
            label="provider maxPageSize",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        ),
        "cacheTtlSeconds": _bounded_int(
            config["cacheTtlSeconds"],
            minimum=1,
            maximum=86_400,
            label="provider cacheTtlSeconds",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        ),
    }


def _validate_market_provider_channel(
    value: Any, *, plugin_id: str, contribution_id: str
) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(
            "market-data provider channel must be an object",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    _exact_keys(
        value,
        allowed={
            "kind",
            "marketTypes",
            "history",
            "realtime",
            "intervals",
            "delivery",
            "finality",
            "corrections",
            "snapshot",
            "delta",
            "sequence",
            "resync",
            "maxDepthLevels",
            "maxPageSize",
            "maxBatch",
            "pollIntervalMs",
            "ratePerMinute",
            "maxConcurrent",
            "barBasis",
        },
        required={
            "kind",
            "marketTypes",
            "history",
            "realtime",
            "intervals",
            "delivery",
            "finality",
            "corrections",
            "maxPageSize",
            "maxBatch",
            "pollIntervalMs",
            "ratePerMinute",
            "maxConcurrent",
        },
        label="market-data provider channel",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
    )
    kind = _provider_string(
        value["kind"],
        label="market-data provider channel kind",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
        maximum=32,
    )
    if kind not in _PROVIDER_CHANNEL_KINDS:
        _fail(
            "market-data provider channel kind is unsupported",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    for key in ("history", "realtime", "corrections"):
        if not isinstance(value[key], bool):
            _fail(
                f"market-data provider channel {key} must be boolean",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
    if not value["history"] and not value["realtime"]:
        _fail(
            "market-data provider channel must support history or realtime",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    market_types = _provider_string_list(
        value["marketTypes"],
        label="market-data provider marketTypes",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
        minimum=1,
        maximum=16,
        pattern=_MARKET_TYPE_ID,
    )
    intervals = _provider_string_list(
        value["intervals"],
        label="market-data provider intervals",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
        minimum=1 if kind == "kline" else 0,
        maximum=64 if kind == "kline" else 0,
        pattern=_INTERVAL_ID,
    )
    if kind == "kline":
        if (
            value["delivery"] != "append"
            # A string before the set lookup: a list would raise TypeError.
            or not isinstance(value["finality"], str)
            or value["finality"] not in {"explicit", "inferred"}
        ):
            _fail(
                "kline providers require append delivery and declared finality",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        if any(
            key in value
            for key in ("snapshot", "delta", "sequence", "resync", "maxDepthLevels")
        ):
            _fail(
                "kline providers contain full-depth-only fields",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
    else:
        if value["history"] is not False or value["corrections"] is not False:
            _fail(
                "Phase 10 full-depth providers are realtime-only and not correctable",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        if not all(isinstance(value.get(key), bool) for key in ("snapshot", "delta")):
            _fail(
                "full-depth snapshot and delta flags must be boolean",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        if (
            value["delivery"] != "ordered_delta"
            or value["finality"] != "explicit"
            or value["snapshot"] is not True
            or value["delta"] is not True
            or value.get("sequence") != "range"
            or value.get("resync") != "snapshot_replay"
        ):
            _fail(
                "full-depth providers require snapshot, ordered linked deltas, and snapshot replay",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
    result = {
        "kind": kind,
        "marketTypes": market_types,
        "history": value["history"],
        "realtime": value["realtime"],
        "intervals": intervals,
        "delivery": value["delivery"],
        "finality": value["finality"],
        "corrections": value["corrections"],
    }
    if "barBasis" in value:
        from app.data_engine.interval_policy import parse_interval_spec
        basis = value["barBasis"]
        valid = (kind == "kline" and isinstance(basis, dict)
                 and set(basis) <= {"schemaVersion", "intervals", "calendarId"}
                 and type(basis.get("schemaVersion")) is int and basis["schemaVersion"] == 1
                 and isinstance(basis.get("intervals"), dict)
                 and set(basis["intervals"]) == set(intervals))
        if valid:
            valid = all(isinstance(raw, str) and (spec := parse_interval_spec(raw)) is not None
                        and spec.canonical == raw for raw in basis["intervals"].values())
        if not valid:
            _fail("provider barBasis requires version 1 and a canonical basis for every interval",
                  plugin_id=plugin_id, contribution_id=contribution_id)
        result["barBasis"] = {"schemaVersion": 1, "intervals": dict(basis["intervals"])}
        if "calendarId" in basis:
            result["barBasis"]["calendarId"] = _provider_string(
                basis["calendarId"], label="provider barBasis calendarId", plugin_id=plugin_id,
                contribution_id=contribution_id, maximum=160)
    for key, minimum, maximum in (
        ("maxPageSize", 1, 5_000),
        ("maxBatch", 1, 256),
        ("pollIntervalMs", 10, 60_000),
        ("ratePerMinute", 1, 60_000),
        ("maxConcurrent", 1, 32),
    ):
        result[key] = _bounded_int(
            value[key],
            minimum=minimum,
            maximum=maximum,
            label=f"market-data provider {key}",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    if kind == "full_depth":
        result.update(
            {
                "snapshot": value["snapshot"],
                "delta": value["delta"],
                "sequence": value["sequence"],
                "resync": value["resync"],
                "maxDepthLevels": _bounded_int(
                    value.get("maxDepthLevels"),
                    minimum=1,
                    maximum=5_000,
                    label="market-data provider maxDepthLevels",
                    plugin_id=plugin_id,
                    contribution_id=contribution_id,
                ),
            }
        )
    return result


def _validate_market_provider_configuration(
    config: dict[str, Any], *, plugin_id: str, contribution_id: str, version: int = 1
) -> dict[str, Any]:
    _exact_keys(
        config,
        allowed={"exchange", "dataPlane", "channels", "sourceQuality"}
        | ({"credentials", "quotas"} if version == 2 else set()),
        required={"exchange", "dataPlane", "channels", "sourceQuality"},
        label="market-data provider configuration",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
    )
    exchange = _provider_string(
        config["exchange"],
        label="provider exchange",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
        maximum=64,
        pattern=_EXCHANGE_ID,
    )
    if config["dataPlane"] != _PROVIDER_DATA_PLANE:
        _fail(
            "market-data provider dataPlane is unsupported",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    raw_channels = config["channels"]
    if not isinstance(raw_channels, list) or not 1 <= len(raw_channels) <= 16:
        _fail(
            "market-data provider channels must contain 1 to 16 entries",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    channels = [
        _validate_market_provider_channel(
            raw, plugin_id=plugin_id, contribution_id=contribution_id
        )
        for raw in raw_channels
    ]
    channel_keys = [
        (item["kind"], market_type)
        for item in channels
        for market_type in item["marketTypes"]
    ]
    if len(set(channel_keys)) != len(channel_keys):
        _fail(
            "market-data provider channels overlap by kind and market type",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    quality = config["sourceQuality"]
    if not isinstance(quality, dict):
        _fail(
            "market-data provider sourceQuality must be an object",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    _exact_keys(
        quality,
        allowed={"quality", "finality", "timestamp"},
        required={"quality", "finality", "timestamp"},
        label="market-data provider sourceQuality",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
    )
    normalized_quality = {
        key: _provider_string(
            quality[key],
            label=f"market-data provider sourceQuality {key}",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
            maximum=32,
        )
        for key in ("quality", "finality", "timestamp")
    }
    if (
        normalized_quality["quality"] not in _PROVIDER_QUALITY_LEVELS
        or normalized_quality["finality"] not in {"explicit", "inferred"}
        or normalized_quality["timestamp"] not in {"exchange", "provider", "host"}
    ):
        _fail(
            "market-data provider sourceQuality is unsupported",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    result = {
        "exchange": exchange,
        "dataPlane": _PROVIDER_DATA_PLANE,
        "channels": channels,
        "sourceQuality": normalized_quality,
    }
    if "credentials" in config:
        result["credentials"] = validate_provider_credentials(
            config["credentials"], plugin_id=plugin_id, contribution_id=contribution_id
        )
    if "quotas" in config:
        result["quotas"] = _validate_provider_quotas(
            config["quotas"], plugin_id=plugin_id, contribution_id=contribution_id
        )
    return result


def validate_provider_credentials(
    value: Any, *, plugin_id: str, contribution_id: str
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 4:
        _fail(
            "provider credentials must contain 1 to 4 entries",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    result: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            _fail(
                "provider credential must be an object",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        _exact_keys(
            raw,
            allowed={"id", "label", "domains", "inject"},
            required={"id", "label", "domains", "inject"},
            label="provider credential",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
        credential_id = _provider_string(
            raw["id"],
            label="provider credential id",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
            maximum=32,
            pattern=_PROVIDER_CREDENTIAL_ID,
        )
        label = _provider_string(
            raw["label"],
            label="provider credential label",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
            maximum=64,
        )
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in label):
            _fail(
                "provider credential label contains control characters",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        domains = _provider_string_list(
            raw["domains"],
            label="provider credential domains",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
            minimum=1,
            maximum=8,
            pattern=_DOMAIN,
        )
        for domain in domains:
            try:
                ipaddress.ip_address(domain)
            except ValueError:
                continue
            _fail(
                "provider credential domains must be DNS names",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        inject = raw["inject"]
        if not isinstance(inject, dict) or set(inject) not in (
            {"header"},
            {"header", "scheme"},
            {"query"},
        ):
            _fail(
                "provider credential inject names one header (with an optional scheme) or one query parameter",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
        if "header" in inject:
            header = _provider_string(
                inject["header"],
                label="provider credential header",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
                maximum=64,
                pattern=_PROVIDER_CREDENTIAL_HEADER,
            )
            if (
                header in _PROVIDER_CREDENTIAL_RESERVED_HEADERS
                or header.startswith(("proxy-", "sec-"))
            ):
                _fail(
                    "provider credential header is reserved",
                    plugin_id=plugin_id,
                    contribution_id=contribution_id,
                )
            normalized_inject: dict[str, str] = {"header": header}
            if "scheme" in inject:
                normalized_inject["scheme"] = _provider_string(
                    inject["scheme"],
                    label="provider credential scheme",
                    plugin_id=plugin_id,
                    contribution_id=contribution_id,
                    maximum=32,
                    pattern=_PROVIDER_CREDENTIAL_SCHEME,
                )
        else:
            normalized_inject = {
                "query": _provider_string(
                    inject["query"],
                    label="provider credential query parameter",
                    plugin_id=plugin_id,
                    contribution_id=contribution_id,
                    maximum=64,
                    pattern=_PROVIDER_CREDENTIAL_QUERY,
                )
            }
        result.append(
            {
                "id": credential_id,
                "label": label,
                "domains": domains,
                "inject": normalized_inject,
            }
        )
    return result


def _validate_provider_quotas(
    value: Any, *, plugin_id: str, contribution_id: str
) -> dict[str, int]:
    if not isinstance(value, dict) or not value or not set(value) <= set(_PROVIDER_QUOTA_LIMITS):
        _fail(
            "provider quotas declare ratePerMinute, realtimeSymbols or both",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    return {
        key: _bounded_int(
            value[key],
            minimum=1,
            maximum=_PROVIDER_QUOTA_LIMITS[key],
            label=f"provider quotas {key}",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
        for key in sorted(value)
    }


def validate_provider_configuration(
    kind: str, configuration: dict[str, Any], *, plugin_id: str, contribution_id: str
) -> dict[str, Any]:
    """The validated configuration of a symbol or market-data provider."""
    if kind in SYMBOL_PROVIDER_KINDS:
        return _validate_symbol_provider_configuration(
            configuration,
            plugin_id=plugin_id,
            contribution_id=contribution_id,
            version=SYMBOL_PROVIDER_KINDS[kind],
        )
    return _validate_market_provider_configuration(
        configuration,
        plugin_id=plugin_id,
        contribution_id=contribution_id,
        version=MARKET_PROVIDER_KINDS[kind],
    )


def validate_provider_pairs(contributions: tuple[Any, ...], *, plugin_id: str) -> None:
    """Each provider exchange pairs one symbol and one market-data contribution
    of one contract version on one entrypoint. Contributions carry ``id``,
    ``kind``, ``configuration`` and ``entrypoint_id``."""
    symbol_providers = {
        item.configuration["exchange"]: item
        for item in contributions
        if item.kind in SYMBOL_PROVIDER_KINDS
    }
    market_providers = {
        item.configuration["exchange"]: item
        for item in contributions
        if item.kind in MARKET_PROVIDER_KINDS
    }
    provider_entries = [
        item
        for item in contributions
        if item.kind in SYMBOL_PROVIDER_KINDS or item.kind in MARKET_PROVIDER_KINDS
    ]
    if (
        len(symbol_providers)
        != sum(item.kind in SYMBOL_PROVIDER_KINDS for item in provider_entries)
        or len(market_providers)
        != sum(item.kind in MARKET_PROVIDER_KINDS for item in provider_entries)
        or set(symbol_providers) != set(market_providers)
    ):
        contribution = provider_entries[0] if provider_entries else None
        if contribution is not None:
            _fail(
                "each provider exchange requires exactly one symbol and one market-data contribution",
                plugin_id=plugin_id,
                contribution_id=contribution.id,
            )
    for exchange, market_provider in market_providers.items():
        symbol_provider = symbol_providers[exchange]
        if SYMBOL_PROVIDER_KINDS[symbol_provider.kind] != MARKET_PROVIDER_KINDS[market_provider.kind]:
            _fail(
                "a provider exchange pairs symbol and market-data contributions of one contract version",
                plugin_id=plugin_id,
                contribution_id=market_provider.id,
            )
        declared_markets = {
            item["id"] for item in symbol_provider.configuration["marketTypes"]
        }
        channel_markets = {
            market_type
            for channel in market_provider.configuration["channels"]
            for market_type in channel["marketTypes"]
        }
        if (
            not channel_markets <= declared_markets
            or market_provider.entrypoint_id != symbol_provider.entrypoint_id
        ):
            _fail(
                "provider channels must use declared markets and the paired entrypoint",
                plugin_id=plugin_id,
                contribution_id=market_provider.id,
            )


def validate_provider_credential_permissions(
    requests: dict[str, Any], contributions: tuple[Any, ...], *, plugin_id: str
) -> None:
    """Keys a provider declares need a matching secrets.use request.

    ``requests`` maps each requested permission id to its scope; contributions
    carry ``id``, ``kind`` and ``configuration``.

    ``secrets.use`` exists only for these keys. Its scope lists every
    (key, host) pair the key may be sent to, so an update that sends a key to
    another host changes the scope and needs the user's approval again. The
    hosts must be inside the plugin's ``network.connect`` scope.
    """
    declared = [
        (contribution, credential)
        for contribution in contributions
        if contribution.kind in MARKET_PROVIDER_KINDS or contribution.kind == SERIES_PROVIDER
        for credential in contribution.configuration.get("credentials", ())
    ]
    if not declared:
        if "secrets.use" in requests:
            _fail(
                "secrets.use is only for credentials a market-data-provider/2 or series-provider/1 declares",
                plugin_id=plugin_id,
                contribution_id=contributions[0].id if contributions else "permissions",
            )
        return
    first = declared[0][0].id
    ids = [credential["id"] for _, credential in declared]
    targets = [
        ("header", credential["inject"]["header"])
        if "header" in credential["inject"]
        else ("query", credential["inject"]["query"])
        for _, credential in declared
    ]
    if len(set(ids)) != len(ids) or len(set(targets)) != len(targets):
        _fail(
            "provider credential ids, headers and query parameters must be unique within a plugin",
            plugin_id=plugin_id,
            contribution_id=first,
        )
    pairs = {
        (credential["id"], domain)
        for _, credential in declared
        for domain in credential["domains"]
    }
    domains = {domain for _, domain in pairs}
    scope = requests.get("secrets.use")
    requested = scope.get("credentials") if isinstance(scope, dict) else None
    if (
        not isinstance(scope, dict)
        or set(scope) != {"credentials"}
        or not isinstance(requested, list)
        or not all(
            isinstance(item, dict)
            and set(item) == {"id", "domain"}
            and all(isinstance(item[key], str) for key in ("id", "domain"))
            for item in requested
        )
        or len({(item["id"], item["domain"]) for item in requested}) != len(requested)
        or {(item["id"], item["domain"]) for item in requested} != pairs
    ):
        _fail(
            "secrets.use must list exactly each declared provider credential with each of its domains",
            plugin_id=plugin_id,
            contribution_id=first,
        )
    network = requests.get("network.connect")
    if not isinstance(network, dict) or not domains <= set(network.get("domains", ())):
        _fail(
            "provider credential domains must be inside the network.connect scope",
            plugin_id=plugin_id,
            contribution_id=first,
        )
