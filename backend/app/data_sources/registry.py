"""Data sources that take a user's own key (ADR-DATA-002 §8).

Built-in sources are listed here. A contract v2 provider plugin adds its own
while it is registered: each key its ``market-data-provider/2`` declares is a
field of the source ``<plugin id>:<exchange>`` (D6b).
"""
from __future__ import annotations

import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from candlescope_plugin_sdk.unified.manifest import SERIES_PROVIDER

_PRINTABLE = re.compile(r"^[\x21-\x7e]+$")


@dataclass(frozen=True)
class CredentialField:
    id: str
    # The environment variable that configured this field before the vault;
    # plugin fields have none.
    environment: str | None
    min_length: int = 4
    max_length: int = 256
    # Plugin fields: the name the plugin shows, the hosts the key is sent to,
    # and where the gateway puts it (a header, with an optional scheme, or a
    # query parameter).
    label: str | None = None
    domains: tuple[str, ...] = ()
    header: str | None = None
    scheme: str | None = None
    query: str | None = None
    # Characters a key may not contain. Plugin keys exclude the two JSON must
    # escape, so the gateway can recognise every JSON echo of a key.
    forbidden: str = ""

    def valid(self, value: object) -> bool:
        return (isinstance(value, str) and self.min_length <= len(value) <= self.max_length
                and _PRINTABLE.fullmatch(value) is not None
                and not any(char in value for char in self.forbidden))


@dataclass(frozen=True)
class DataSource:
    id: str
    name: str
    fields: tuple[CredentialField, ...]
    signup_url: str | None
    plugin_id: str | None = None
    exchange: str | None = None
    quotas: Mapping[str, int] | None = None

    def field(self, field_id: str) -> CredentialField | None:
        return next((field for field in self.fields if field.id == field_id), None)


DATA_SOURCES: dict[str, DataSource] = {
    "twelvedata": DataSource(
        id="twelvedata",
        name="Twelve Data",
        # Real keys are 32 characters; Twelve Data's public "demo" key is 4.
        fields=(CredentialField(id="apiKey", environment="INGESTION_TWELVE_DATA_API_KEY", min_length=4),),
        signup_url="https://twelvedata.com/pricing",
    ),
    # ADR-DATA-002 §7.6: a key pair, sent as two request headers.
    "alpaca": DataSource(
        id="alpaca",
        name="Alpaca",
        fields=(
            CredentialField(id="keyId", environment="INGESTION_ALPACA_API_KEY_ID", min_length=8),
            CredentialField(id="secretKey", environment="INGESTION_ALPACA_API_SECRET_KEY", min_length=8),
        ),
        signup_url="https://alpaca.markets/data",
    ),
}

# Plugin keys are at least 8 characters, so scrubbing one out of a response
# cannot hit ordinary short words.
PLUGIN_KEY_MIN_LENGTH = 8
PLUGIN_KEY_MAX_LENGTH = 1024
PLUGIN_KEY_FORBIDDEN = '"\\'

_PLUGIN_SOURCES: dict[str, tuple[DataSource, ...]] = {}
_PLUGIN_LOCK = threading.Lock()


def plugin_source_id(plugin_id: str, exchange: str) -> str:
    return f"{plugin_id}:{exchange}"


def series_source_id(plugin_id: str, contribution_id: str, isolation_id: str | None = None) -> str:
    # Exchange ids cannot contain a dot, even across a package upgrade.
    prefix = f"local.{isolation_id}." if isolation_id else ""
    return plugin_source_id(plugin_id, f"{prefix}series.{contribution_id}")


def is_plugin_source_id(source_id: str) -> bool:
    return ":" in source_id


def provider_sources(plugin_id: str, contributions: Iterable[Any]) -> tuple[DataSource, ...]:
    """The data sources a plugin's v2 provider contributions declare keys for."""
    values = tuple(contributions)
    names = {
        item.configuration["exchange"]: item.configuration["displayName"]
        for item in values
        if item.kind == "symbol-provider/2"
    }
    sources = []
    for item in values:
        config = item.configuration
        if item.kind not in ("market-data-provider/2", SERIES_PROVIDER) or not config.get("credentials"):
            continue
        series = item.kind == SERIES_PROVIDER
        namespace = getattr(item, "isolation_id", None)
        exchange = f"series.{item.id}" if series else config["exchange"]
        source_id = plugin_source_id(plugin_id, f"local.{namespace}.{exchange}" if namespace else exchange)
        sources.append(DataSource(
            id=source_id,
            name=config["title"] if series else names.get(exchange, exchange),
            fields=tuple(
                CredentialField(
                    id=credential["id"],
                    environment=None,
                    min_length=PLUGIN_KEY_MIN_LENGTH,
                    max_length=PLUGIN_KEY_MAX_LENGTH,
                    label=credential["label"],
                    domains=tuple(credential["domains"]),
                    header=credential["inject"].get("header"),
                    scheme=credential["inject"].get("scheme"),
                    query=credential["inject"].get("query"),
                    forbidden=PLUGIN_KEY_FORBIDDEN,
                )
                for credential in config["credentials"]
            ),
            signup_url=None,
            plugin_id=plugin_id,
            exchange=exchange,
            quotas=dict(config["quotas"]) if config.get("quotas") else None,
        ))
    return tuple(sources)


def register_plugin_sources(plugin_id: str, sources: Iterable[DataSource]) -> None:
    values = tuple(sources)
    with _PLUGIN_LOCK:
        if values:
            _PLUGIN_SOURCES[plugin_id] = values
        else:
            _PLUGIN_SOURCES.pop(plugin_id, None)


def unregister_plugin_sources(plugin_id: str) -> None:
    with _PLUGIN_LOCK:
        _PLUGIN_SOURCES.pop(plugin_id, None)


def plugin_sources(plugin_id: str | None = None) -> tuple[DataSource, ...]:
    with _PLUGIN_LOCK:
        if plugin_id is not None:
            return _PLUGIN_SOURCES.get(plugin_id, ())
        return tuple(source for key in sorted(_PLUGIN_SOURCES) for source in _PLUGIN_SOURCES[key])


def data_source(source_id: str) -> DataSource | None:
    source = DATA_SOURCES.get(source_id)
    if source is not None:
        return source
    return next((item for item in plugin_sources() if item.id == source_id), None)


def credential_field(source_id: str, field_id: str) -> tuple[DataSource, CredentialField] | None:
    source = data_source(source_id)
    field = source.field(field_id) if source else None
    return (source, field) if source and field else None
