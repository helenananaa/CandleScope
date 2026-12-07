"""Provider keys and quotas for contract v2 providers (ADR-DATA-002 D6b)."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import json
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest
from candlescope_plugin_sdk.platform_v2 import (
    ActivationRequest,
    HostCallRequest,
    HostHttpRequest,
    InvokeRequest,
    PluginManifest,
    RequestContext,
    descriptor_from_manifest,
)
from candlescope_plugin_sdk.platform_v2.examples.keyed_fx_provider import (
    keyed_fx_provider_manifest,
)
from candlescope_plugin_sdk.platform_v2.examples.mock_exchange_provider import (
    mock_exchange_provider_manifest,
)
from candlescope_plugin_sdk.platform_v2.examples.mock_fx_provider import (
    MockFxProviderPlugin,
    mock_fx_provider_manifest,
)

from fastapi import FastAPI

from app.data_engine.ingestion import IngestionConfig, MarketDataIngress
from app.data_engine.ingestion.models import SessionHealth, StreamDescriptor, StreamType, TransportRequest
from app.data_engine.series_identity import KlineSeriesIdentity
from app.data_sources import credentials as credentials_module
from app.data_sources.credentials import DataSourceCredentialError, DataSourceCredentials
from app.data_sources.registry import plugin_sources, provider_sources
from app.exchanges import get_exchange_registry
from app.host_credentials import CredentialVaultError
from app.plugin_core_v2 import CorePluginError
from app.plugin_core_v2.api import create_core_plugin_router
from app.plugin_core_v2.contracts import core_contributions
from app.plugin_core_v2.errors import core_error
from app.plugin_core_v2.runtime import CorePluginPlatform
from app.plugin_gateway_v2.credentials import ProviderCredentialInjector
from app.plugin_gateway_v2.network import (
    ConnectionControl,
    HostHttpGateway,
    PinnedHttpRequest,
    PinnedHttpResponse,
)
from app.plugin_host.errors import (
    PlatformHostRemoteError,
    PlatformHostRequestError,
    PlatformHostStateError,
)
from app.plugin_installer_v2 import PlatformPluginInstaller, PlatformInstallerError
from app.plugin_provider_v2 import PluginProviderRuntime
from app.plugin_provider_v2.runtime import _InvocationGate, _Pace
from app.plugin_security_v2.audit import AuditLog
from app.plugin_security_v2.capabilities import CapabilityHandleAuthority, CapabilityLease
from app.plugin_security_v2.errors import PlatformSecurityError
from app.plugin_security_v2.grants import GRANT_STORE_FILE_NAME, GrantStore
from app.plugin_security_v2.management import LocalManagementGuard
from tests.plugin_platform_bundle_testkit import (
    KEYED_FX_PROVIDER_MANIFEST,
    build_mock_exchange_provider_bundle,
)


PLUGIN = "candlescope.keyed-fx-provider"
SOURCE = f"{PLUGIN}:keyed-fx"
KEY = "vk+Secret/0123456789=="
PUBLIC_IP = "93.184.216.34"
MINUTE_MS = 60_000
MONDAY_MS = 1_795_392_000_000  # 2026-11-23 00:00 UTC
EURUSD = KlineSeriesIdentity(
    provider_id="keyed-fx",
    venue="mock-ecn",
    asset_class="forex",
    series_variant="ohlcv",
    price_adjustment="raw",
    session_variant="continuous_24x5",
    volume_semantics="base_asset",
)


def _async_test(function):
    @wraps(function)
    def _wrapped(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return _wrapped


@pytest.fixture(autouse=True)
def _no_active_key_store():
    credentials_module.activate(None)
    yield
    credentials_module.activate(None)


def _wire() -> dict[str, Any]:
    return copy.deepcopy(keyed_fx_provider_manifest().to_wire())


def _market(wire: dict[str, Any]) -> dict[str, Any]:
    return wire["contributions"][1]["configuration"]


def _permission(wire: dict[str, Any], permission_id: str) -> dict[str, Any]:
    return next(
        item for item in wire["permissions"]["required"] if item["id"] == permission_id
    )


def _contributions(wire: dict[str, Any] | None = None):
    return core_contributions(PluginManifest.from_wire(wire or _wire()))


def _two_keys(wire: dict[str, Any]) -> None:
    """A bearer token header and a query-parameter key, both on fx.example.com."""
    _market(wire)["credentials"] = [
        {"id": "token", "label": "Token", "domains": ["fx.example.com"],
         "inject": {"header": "authorization", "scheme": "Bearer"}},
        {"id": "apiKey", "label": "API key", "domains": ["fx.example.com"],
         "inject": {"query": "apikey"}},
    ]
    _permission(wire, "secrets.use")["scope"]["credentials"] = [
        {"id": "apiKey", "domain": "fx.example.com"},
        {"id": "token", "domain": "fx.example.com"},
    ]


# -- contract -----------------------------------------------------------------


def test_v2_market_data_declares_keys_and_quotas() -> None:
    market = _contributions()[1].configuration
    assert market["credentials"] == [{
        "id": "apiKey",
        "label": "API key",
        "domains": ["fx.example.com"],
        "inject": {"header": "x-api-key"},
    }]
    assert market["quotas"] == {"ratePerMinute": 120, "realtimeSymbols": 2}
    two = _wire()
    _two_keys(two)
    assert [item["inject"] for item in _contributions(two)[1].configuration["credentials"]] == [
        {"header": "authorization", "scheme": "Bearer"},
        {"query": "apikey"},
    ]


def _set_inject(value):
    return lambda wire: _market(wire)["credentials"][0].__setitem__("inject", value)


@pytest.mark.parametrize(("mutate", "message"), [
    (_set_inject({"header": "user-agent"}), "header is reserved"),
    (_set_inject({"header": "proxy-authorization"}), "header is reserved"),
    (_set_inject({"header": "x-api-key", "query": "key"}), "names one header"),
    (_set_inject({"query": "api key"}), "query parameter must be"),
    (lambda wire: _market(wire)["credentials"][0].__setitem__("domains", ["93.184.216.34"]),
     "must be DNS names"),
    (lambda wire: _market(wire)["credentials"][0].__setitem__("label", "API\nkey"),
     "control characters"),
    (lambda wire: _market(wire).__setitem__("credentials", _market(wire)["credentials"] * 5),
     "1 to 4 entries"),
    (lambda wire: _market(wire).__setitem__(
        "credentials", [_market(wire)["credentials"][0], {
            **_market(wire)["credentials"][0], "inject": {"header": "x-other-key"}}]),
     "unique within a plugin"),
    (lambda wire: _market(wire).__setitem__("quotas", {}), "declare ratePerMinute"),
    (lambda wire: _market(wire).__setitem__("quotas", {"burst": 5}), "declare ratePerMinute"),
    (lambda wire: _market(wire).__setitem__("quotas", {"ratePerMinute": 0}), "ratePerMinute"),
    (lambda wire: _permission(wire, "secrets.use")["scope"].__setitem__("credentials", []),
     "exactly each declared provider credential"),
    (lambda wire: wire["permissions"].__setitem__(
        "required", [_permission(wire, "network.connect")]),
     "exactly each declared provider credential"),
    (lambda wire: _permission(wire, "secrets.use")["scope"].__setitem__(
        "credentials", ["apiKey"]),
     "exactly each declared provider credential"),
    # The key's host changes but the approved pair does not.
    (lambda wire: _market(wire)["credentials"][0].__setitem__("domains", ["api.example.com"]),
     "exactly each declared provider credential"),
    (lambda wire: _permission(wire, "network.connect")["scope"].__setitem__(
        "domains", ["api.example.com"]),
     "inside the network.connect scope"),
])
def test_provider_key_declarations_fail_closed(mutate, message) -> None:
    wire = _wire()
    mutate(wire)
    with pytest.raises(CorePluginError, match=message):
        _contributions(wire)


def test_keys_belong_to_contract_v2_and_secrets_use_to_declared_keys() -> None:
    v1 = copy.deepcopy(mock_exchange_provider_manifest().to_wire())
    v1["contributions"][1]["configuration"]["quotas"] = {"ratePerMinute": 60}
    with pytest.raises(CorePluginError, match="configuration"):
        core_contributions(PluginManifest.from_wire(v1))
    keyless = copy.deepcopy(mock_fx_provider_manifest().to_wire())
    keyless["permissions"]["required"] = [
        {"id": "secrets.use", "scope": {"credentials": [{"id": "apiKey", "domain": "fx.example.com"}]}}
    ]
    with pytest.raises(CorePluginError, match="only for credentials"):
        core_contributions(PluginManifest.from_wire(keyless))


# -- grants -------------------------------------------------------------------


def test_secrets_use_is_grantable_when_the_host_enables_it(tmp_path: Path) -> None:
    manifest = keyed_fx_provider_manifest()
    binding = {
        "bundle_sha256": "sha256:" + "1" * 64,
        "manifest_sha256": "sha256:" + "2" * 64,
        "authorization_identity": "sha256:" + "3" * 64,
    }
    with pytest.raises(PlatformSecurityError) as invalid:
        GrantStore(tmp_path / GRANT_STORE_FILE_NAME, audit_log=AuditLog(tmp_path / "audit"),
                   available_restricted_permissions=("trade.submit",))
    assert invalid.value.code == "PLUGIN_PERMISSION_POLICY_INVALID"
    store = GrantStore(tmp_path / GRANT_STORE_FILE_NAME, audit_log=AuditLog(tmp_path / "audit"),
                       available_restricted_permissions=("secrets.use",))
    store.reconcile(manifest, **binding)
    for permission_id in ("network.connect", "secrets.use"):
        store.grant(manifest, permission_id=permission_id, **binding)
    grants = store.effective_grants(manifest, **binding)
    assert {item.permission_id for item in grants} == {"network.connect", "secrets.use"}

    # The secrets.use lease is found only from a lease of the same activation,
    # and only while the Grant Store still grants it.
    authority = CapabilityHandleAuthority(AuditLog(tmp_path / "authority"), grant_store=store)
    descriptor = descriptor_from_manifest(manifest, entrypoint_id="main")
    leases = {}
    for generation in (1, 2):
        minted = authority.mint_grants(
            manifest=manifest, descriptor=descriptor, entrypoint_id="main",
            instance_id="instance", generation=generation, effective_grants=grants,
        )
        for grant in minted:
            call = HostCallRequest(grant.handle, "network.http.request", {},
                                   RequestContext("market-data", False, generation, "trace"))
            leases[(generation, grant.permission_id)] = authority.validate(
                call, grant, plugin_id=PLUGIN, entrypoint_id="main",
                instance_id="instance", generation=generation,
            )
    assert authority.sibling_lease(leases[(1, "network.connect")], "secrets.use") == (
        leases[(1, "secrets.use")]
    )
    authority.revoke_instance(PLUGIN, "main", "instance", 2)
    assert authority.sibling_lease(leases[(2, "network.connect")], "secrets.use") is None
    before = store.path.read_bytes()
    store.revoke(manifest, permission_id="secrets.use", **binding)
    assert authority.sibling_lease(leases[(1, "network.connect")], "secrets.use") is None
    # A failed uninstall puts the stored grant back: the running plugin's key
    # approval works again without a restart.
    store.path.write_bytes(before)
    assert authority.sibling_lease(leases[(1, "network.connect")], "secrets.use") == (
        leases[(1, "secrets.use")]
    )


# -- gateway ------------------------------------------------------------------


def _lease(permission_id: str, scope: dict[str, Any]) -> CapabilityLease:
    return CapabilityLease(
        f"lease-{permission_id}", PLUGIN, "main", "instance", 1, permission_id, scope, (),
        1, "sha256:" + "1" * 64, "manifest:candlescope", 1, 1.0, 10_000.0,
    )


def _network_scope(*domains: str) -> dict[str, Any]:
    return {
        "schemes": ["https"], "domains": list(domains or ("fx.example.com",)), "ports": [443],
        "methods": ["GET"], "maxRequestBytes": 0, "maxResponseBytes": 4096, "maxRedirects": 2,
        "maxConcurrent": 2, "ratePerMinute": 60,
    }


SECRETS_LEASE = _lease("secrets.use", {"credentials": [
    {"id": "apiKey", "domain": "fx.example.com"},
    {"id": "token", "domain": "fx.example.com"},
]})


class _Transport:
    def __init__(self, *responses: PinnedHttpResponse) -> None:
        self.responses = list(responses)
        self.requests: list[PinnedHttpRequest] = []

    def request(self, request: PinnedHttpRequest, *, resolved_ip: str, timeout_seconds: float,
                max_response_bytes: int, control: ConnectionControl) -> PinnedHttpResponse:
        del resolved_ip, timeout_seconds, max_response_bytes, control
        self.requests.append(request)
        return self.responses.pop(0)


def _gateway(tmp_path: Path, transport: _Transport, *, wire: dict[str, Any] | None = None,
             secrets_lease: CapabilityLease | None = SECRETS_LEASE,
             saved: dict[str, str] | None = None, injector: bool = True):
    sources = provider_sources(PLUGIN, _contributions(wire))
    values = {"apiKey": KEY, "token": "bearer-token-0123"} if saved is None else saved
    audit = AuditLog(tmp_path / "audit")
    gateway = HostHttpGateway(
        audit,
        resolver=lambda host, port: (PUBLIC_IP,),
        transport=transport,
        credentials=ProviderCredentialInjector(
            sibling_lease=lambda lease, permission: secrets_lease,
            sources=lambda plugin_id: sources if plugin_id == PLUGIN else (),
            secret=lambda source_id, field_id: values.get(field_id) if source_id == SOURCE else None,
        ) if injector else None,
    )
    return gateway, audit


def _call(url: str, credentials: Any = ("apiKey",)) -> HostCallRequest:
    params = HostHttpRequest("GET", url, {"accept": "application/json"}).to_host_params()
    if credentials is not None:
        params["credentials"] = list(credentials)
    return HostCallRequest("handle", "network.http.request", params,
                           RequestContext("market-data", False, 1, "trace"))


@_async_test
async def test_gateway_adds_the_saved_key_and_scrubs_its_echoes(tmp_path: Path) -> None:
    body = json.dumps({"echo": KEY, "url": f"/v1/bars?key={quote(KEY, safe='')}"}).encode()
    transport = _Transport(PinnedHttpResponse(200, (("content-type", "application/json"),), body))
    gateway, audit = _gateway(tmp_path, transport)
    result = await gateway.request(
        _call("https://fx.example.com/v1/bars?symbol=EURUSD"),
        _lease("network.connect", _network_scope()),
    )
    [sent] = transport.requests
    assert sent.headers == {"accept": "application/json", "x-api-key": KEY}
    assert sent.target == "/v1/bars?symbol=EURUSD"
    returned = base64.b64decode(result["bodyBase64"])
    assert KEY.encode() not in returned and quote(KEY, safe="").encode() not in returned
    assert json.loads(returned) == {
        "echo": "\x7f" * len(KEY), "url": "/v1/bars?key=" + "\x7f" * len(quote(KEY, safe="")),
    }
    assert len(returned) == len(body)
    events = b"".join(path.read_bytes() for path in audit.directory.glob("*.json"))
    assert KEY.encode() not in events
    assert audit.read_all()[-1].data["credentials"] == ["apiKey"]


@_async_test
async def test_gateway_masks_every_percent_encoding_of_the_key(tmp_path: Path) -> None:
    lower = quote(KEY, safe="").lower()  # vk%2bsecret... with lowercase hex... and letters
    over = "".join(f"%{ord(char):02x}" for char in KEY)  # every character encoded
    mixed = KEY.replace("+", "%2b").replace("/", "%2F")
    body = json.dumps({"a": over, "b": mixed, "c": "keep-me"}).encode()
    transport = _Transport(PinnedHttpResponse(200, (), body))
    gateway, _ = _gateway(tmp_path, transport)
    result = await gateway.request(_call("https://fx.example.com/v1/bars"),
                                   _lease("network.connect", _network_scope()))
    returned = json.loads(base64.b64decode(result["bodyBase64"]))
    assert returned == {"a": "\x7f" * len(over), "b": "\x7f" * len(mixed), "c": "keep-me"}
    assert lower != quote(KEY, safe="")  # the lowercase form differs from quote()


@_async_test
async def test_gateway_masks_json_escaped_echoes_of_the_key(tmp_path: Path) -> None:
    slashed = KEY.replace("/", "\\/")  # PHP-style escaped slashes
    unicode_lower = "".join(f"\\u{ord(char):04x}" for char in KEY)
    unicode_mixed = "".join(f"\\u{ord(char):04X}" if index % 2 else char for index, char in enumerate(KEY))
    body = ('{"a":"%s","b":"%s","c":"%s","d":"keep-me"}' % (slashed, unicode_lower, unicode_mixed)).encode()
    assert json.loads(body)["a"] == json.loads(body)["b"] == json.loads(body)["c"] == KEY
    transport = _Transport(PinnedHttpResponse(200, (), body))
    gateway, _ = _gateway(tmp_path, transport)
    result = await gateway.request(_call("https://fx.example.com/v1/bars"),
                                   _lease("network.connect", _network_scope()))
    returned = json.loads(base64.b64decode(result["bodyBase64"]))
    assert returned["d"] == "keep-me"
    assert all(KEY not in value and set(value) == {"\x7f"} for key, value in returned.items() if key != "d")


@_async_test
async def test_masking_keeps_json_escapes_whole(tmp_path: Path) -> None:
    key = "/vk-Secret-0123"
    rest = key[1:]
    # a: an escaped backslash, then the key; b: the key with its slash escaped;
    # c: both; e: an escaped backslash, then the key with "/" written as \u002F.
    # A mask starts on the escape holding the echo's first byte, never inside it.
    body = (r'{"a":"\\%s","b":"\/%s","c":"\\\/%s","e":"\\u002F%s"}' % (key, rest, rest, rest)).encode()
    assert json.loads(body) == {"a": "\\" + key, "b": key, "c": "\\" + key, "e": "\\u002F" + rest}
    text = b"etag \\\\u002F" + rest.encode()  # the same echo outside JSON
    transport = _Transport(PinnedHttpResponse(200, (), body), PinnedHttpResponse(200, (), text))
    gateway, _ = _gateway(tmp_path, transport, saved={"apiKey": key})
    scope = _lease("network.connect", _network_scope())
    result = await gateway.request(_call("https://fx.example.com/v1/bars"), scope)
    returned = base64.b64decode(result["bodyBase64"])
    assert len(returned) == len(body)
    mask = "\x7f" * len(key)
    assert json.loads(returned) == {
        "a": mask + "\x7f\x7f", "b": mask + "\x7f", "c": "\\" + mask + "\x7f",
        "e": "\x7f" * len(r"\\u002F" + rest),
    }
    result = await gateway.request(_call("https://fx.example.com/v1/bars"), scope)
    assert base64.b64decode(result["bodyBase64"]) == b"etag " + b"\x7f" * (len(text) - 5)


@_async_test
async def test_a_mask_never_starts_inside_a_unicode_escape(tmp_path: Path) -> None:
    key = "41vk-Secret"  # its first bytes are also the end of "\u0041"
    body = (r'{"a":"\u00%s","b":"keep"}' % key).encode()
    assert json.loads(body) == {"a": "A" + key[2:], "b": "keep"}
    transport = _Transport(PinnedHttpResponse(200, (), body))
    gateway, _ = _gateway(tmp_path, transport, saved={"apiKey": key})
    result = await gateway.request(_call("https://fx.example.com/v1/bars"),
                                   _lease("network.connect", _network_scope()))
    returned = base64.b64decode(result["bodyBase64"])
    assert len(returned) == len(body)
    assert json.loads(returned) == {"a": "\x7f" * len(r"\u00" + key), "b": "keep"}


@_async_test
async def test_a_masked_number_fails_to_parse_instead_of_changing(tmp_path: Path) -> None:
    numeric = "12345678"
    body = json.dumps({"volume": 123456789, "note": f"key {numeric}"}).encode()
    transport = _Transport(PinnedHttpResponse(200, (), body))
    gateway, _ = _gateway(tmp_path, transport, saved={"apiKey": numeric})
    result = await gateway.request(_call("https://fx.example.com/v1/bars"),
                                   _lease("network.connect", _network_scope()))
    returned = base64.b64decode(result["bodyBase64"])
    assert numeric.encode() not in returned and len(returned) == len(body)
    with pytest.raises(json.JSONDecodeError):
        json.loads(returned)


@_async_test
async def test_gateway_puts_keys_in_a_scheme_header_and_a_query_parameter(tmp_path: Path) -> None:
    wire = _wire()
    _two_keys(wire)
    transport = _Transport(PinnedHttpResponse(200, (), b"{}"))
    gateway, _ = _gateway(tmp_path, transport, wire=wire)
    await gateway.request(
        _call("https://fx.example.com/v1/bars?symbol=EURUSD", ("token", "apiKey")),
        _lease("network.connect", _network_scope()),
    )
    [sent] = transport.requests
    assert sent.headers["authorization"] == "Bearer bearer-token-0123"
    assert parse_qs(urlsplit(sent.target).query) == {"symbol": ["EURUSD"], "apikey": [KEY]}
    with pytest.raises(PlatformSecurityError) as conflict:
        await gateway.request(
            _call("https://fx.example.com/v1/bars?apikey=mine", ("apiKey",)),
            _lease("network.connect", _network_scope()),
        )
    assert conflict.value.code == "PLUGIN_CREDENTIAL_CONFLICT"
    assert len(transport.requests) == 1


@pytest.mark.parametrize(("case", "code"), [
    ("no secrets lease", "PLUGIN_CREDENTIAL_NOT_GRANTED"),
    ("narrower lease", "PLUGIN_CREDENTIAL_NOT_GRANTED"),
    ("undeclared key", "PLUGIN_CREDENTIAL_UNKNOWN"),
    ("other host", "PLUGIN_CREDENTIAL_DOMAIN_DENIED"),
    ("nothing saved", "PLUGIN_CREDENTIAL_MISSING"),
    ("saved outside the format", "PLUGIN_CREDENTIAL_INVALID"),
    ("no injector", "PLUGIN_CREDENTIAL_UNAVAILABLE"),
    ("empty list", "PLUGIN_NETWORK_PARAMS_INVALID"),
])
@_async_test
async def test_gateway_refuses_keys_it_cannot_send(tmp_path: Path, case: str, code: str) -> None:
    transport = _Transport()
    options: dict[str, Any] = {}
    url, credentials = "https://fx.example.com/v1/bars", ("apiKey",)
    if case == "no secrets lease":
        options["secrets_lease"] = None
    elif case == "narrower lease":
        options["secrets_lease"] = _lease("secrets.use", {"credentials": [
            {"id": "token", "domain": "fx.example.com"}]})
    elif case == "undeclared key":
        credentials = ("other",)
    elif case == "other host":
        url = "https://api.example.com/v1/bars"
    elif case == "nothing saved":
        options["saved"] = {}
    elif case == "saved outside the format":
        options["saved"] = {"apiKey": 'vk"edited-0123'}  # edited in the password store
    elif case == "no injector":
        options["injector"] = False
    elif case == "empty list":
        credentials = ()
    gateway, _ = _gateway(tmp_path, transport, **options)
    with pytest.raises(PlatformSecurityError) as refused:
        await gateway.request(
            _call(url, credentials),
            _lease("network.connect", _network_scope("fx.example.com", "api.example.com")),
        )
    assert refused.value.code == code
    assert transport.requests == []


@_async_test
async def test_a_key_is_sent_only_to_hosts_approved_for_that_key(tmp_path: Path) -> None:
    wire = _wire()
    _market(wire)["credentials"][0]["domains"] = ["fx.example.com", "api.example.com"]
    _permission(wire, "network.connect")["scope"]["domains"] = ["fx.example.com", "api.example.com"]
    _permission(wire, "secrets.use")["scope"]["credentials"] = [
        {"id": "apiKey", "domain": "api.example.com"}, {"id": "apiKey", "domain": "fx.example.com"},
    ]
    transport = _Transport(PinnedHttpResponse(200, (), b"{}"))
    gateway, _ = _gateway(
        tmp_path, transport, wire=wire,
        secrets_lease=_lease("secrets.use", {"credentials": [{"id": "apiKey", "domain": "fx.example.com"}]}),
    )
    scope = _lease("network.connect", _network_scope("fx.example.com", "api.example.com"))
    with pytest.raises(PlatformSecurityError) as refused:
        await gateway.request(_call("https://api.example.com/v1/bars"), scope)
    assert refused.value.code == "PLUGIN_CREDENTIAL_NOT_GRANTED"
    await gateway.request(_call("https://fx.example.com/v1/bars"), scope)
    assert [item.host for item in transport.requests] == ["fx.example.com"]


@_async_test
async def test_keyed_requests_do_not_follow_redirects(tmp_path: Path) -> None:
    moved = PinnedHttpResponse(302, (("location", "https://fx.example.com/v2/bars"),), b"")
    transport = _Transport(moved, moved, PinnedHttpResponse(200, (), b"{}"))
    gateway, _ = _gateway(tmp_path, transport)
    with pytest.raises(PlatformSecurityError) as refused:
        await gateway.request(_call("https://fx.example.com/v1/bars"),
                              _lease("network.connect", _network_scope()))
    assert refused.value.code == "PLUGIN_NETWORK_REDIRECT_DENIED"
    assert len(transport.requests) == 1
    # Keyless requests still follow them.
    assert (await gateway.request(_call("https://fx.example.com/v1/bars", None),
                                  _lease("network.connect", _network_scope())))["redirects"] == 1


# -- Settings → Data sources -------------------------------------------------


class _Vault:
    def __init__(self) -> None:
        self.records: dict[str, str] = {}

    def store(self, record: str, secret: str) -> None:
        if record in self.records:
            raise CredentialVaultError("CREDENTIAL_STORE_FAILED")
        self.records[record] = secret

    def read(self, record: str) -> str:
        if record not in self.records:
            raise CredentialVaultError("CREDENTIAL_NOT_FOUND")
        return self.records[record]

    def delete(self, record: str) -> None:
        self.records.pop(record, None)


def _key_store(tmp_path: Path) -> tuple[DataSourceCredentials, _Vault]:
    vault = _Vault()
    owner = DataSourceCredentials(
        tmp_path / "data-sources", vault_factory=lambda root: vault,
        environment=lambda name: "", platform_supported=True, clock=lambda: 1_700_000_000,
    )
    owner.load()
    credentials_module.activate(owner)
    return owner, vault


async def _never(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
    raise AssertionError("no provider call expected")


@_async_test
async def test_registered_provider_keys_are_listed_saved_and_removable_after_uninstall(
    tmp_path: Path,
) -> None:
    owner, vault = _key_store(tmp_path)
    runtime = PluginProviderRuntime(invoke=_never)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_contributions())
        status = owner.status()
        assert [item["id"] for item in status["sources"]] == ["twelvedata", "alpaca"]
        assert status["pluginSources"] == [{
            "id": SOURCE, "pluginId": PLUGIN, "exchange": "keyed-fx", "name": "Keyed FX",
            "registered": True, "quotas": {"ratePerMinute": 120, "realtimeSymbols": 2},
            "fields": [{"id": "apiKey", "label": "API key", "declared": True, "saved": False, "savedHint": None,
                        "savedAtMs": None, "savedError": None, "active": None, "activeHint": None}],
        }]
        for invalid in ("short", 'abcd"efgh', "abcd\\efgh"):
            with pytest.raises(DataSourceCredentialError, match="CREDENTIAL_VALUE_INVALID"):
                owner.save(SOURCE, "apiKey", invalid)
        owner.save(SOURCE, "apiKey", KEY)
        [field] = owner.status()["pluginSources"][0]["fields"]
        assert (field["saved"], field["active"], field["activeHint"]) == (True, "saved", KEY[-4:])
        assert credentials_module.saved_secret(SOURCE, "apiKey") == KEY
        assert KEY not in json.dumps(owner.status())

        await runtime.clear_plugin(PLUGIN, reason="test")
        assert plugin_sources(PLUGIN) == ()
        [orphan] = owner.status()["pluginSources"]
        assert (orphan["registered"], orphan["name"], orphan["fields"][0]["label"]) == (
            False, "keyed-fx", None)
        with pytest.raises(DataSourceCredentialError, match="DATA_SOURCE_FIELD_UNKNOWN"):
            owner.save(SOURCE, "apiKey", KEY)
        owner.remove(SOURCE, "apiKey")
        assert owner.status()["pluginSources"] == [] and vault.records == {}
        with pytest.raises(DataSourceCredentialError, match="DATA_SOURCE_FIELD_UNKNOWN"):
            owner.remove(SOURCE, "apiKey")
    finally:
        await runtime.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_keys_stay_usable_while_the_plugin_closes_its_streams() -> None:
    runtime = PluginProviderRuntime(invoke=_never)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_contributions())
        [provider] = runtime._plugins[PLUGIN]
        seen: list[list[str]] = []
        shutdown = provider.shutdown

        async def closing(reason: str) -> None:
            # A keyed stream.close may send a request that needs the key.
            seen.append([source.id for source in plugin_sources(PLUGIN)])
            await shutdown(reason)

        provider.shutdown = closing  # type: ignore[method-assign]
        await runtime.clear_plugin(PLUGIN, reason="disabled")
        assert seen == [[SOURCE]]
        assert plugin_sources(PLUGIN) == ()
    finally:
        await runtime.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_a_cancelled_caller_leaves_the_teardown_running() -> None:
    runtime = PluginProviderRuntime(invoke=_never)
    registry = get_exchange_registry()
    stuck = asyncio.Event()
    try:
        runtime.register_plugin(_contributions())
        [provider] = runtime._plugins[PLUGIN]
        shutdown = provider.shutdown

        async def slow(reason: str) -> None:
            await stuck.wait()
            await shutdown(reason)

        provider.shutdown = slow  # type: ignore[method-assign]
        clearing = asyncio.create_task(runtime.clear_plugin(PLUGIN, reason="disabled"))
        await asyncio.sleep(0.01)
        clearing.cancel()
        await asyncio.gather(clearing, return_exceptions=True)
        assert "keyed-fx" not in runtime.registered_exchanges()
        assert [source.id for source in plugin_sources(PLUGIN)] == [SOURCE]  # still shutting down
        stuck.set()
        for _ in range(500):
            if plugin_sources(PLUGIN) == ():
                break
            await asyncio.sleep(0.01)
        assert plugin_sources(PLUGIN) == ()
        with pytest.raises(KeyError):
            registry.get_plugin("keyed-fx")
    finally:
        stuck.set()
        await runtime.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_cancelled_teardown_keeps_keys_until_running_closes_finish(monkeypatch) -> None:
    import app.plugin_provider_v2.runtime as provider_runtime

    sidecar = _FxSidecar()
    closing, release = asyncio.Event(), asyncio.Event()

    async def invoke(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.close":
            closing.set()
            await release.wait()
        return await sidecar.invoke(contribution, payload)

    events: list[str] = []
    unregister = provider_runtime.unregister_plugin_sources

    def recording(plugin_id: str) -> None:
        events.append("unregistered")
        unregister(plugin_id)

    monkeypatch.setattr(provider_runtime, "unregister_plugin_sources", recording)
    runtime = PluginProviderRuntime(invoke=invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=2))))
        provider = registry.get_plugin("mock-fx")
        euro = provider.create_stream_session(IngestionConfig(proxy_mode="none"), _fx_descriptor("EURUSD", "mock-ecn"))
        await euro._open_provider_stream(resync=False)
        clearing = asyncio.create_task(runtime.clear_plugin(provider.plugin_id, reason="platform-stop"))
        await asyncio.wait_for(closing.wait(), timeout=5)
        clearing.cancel()
        await asyncio.gather(clearing, return_exceptions=True)
        assert events == []  # the close still running may need the plugin's keys
        # A retry (the next reconcile) waits for that close before the caller
        # can stop the sidecar.
        retry = asyncio.create_task(runtime.clear_plugin(provider.plugin_id, reason="platform-stop"))
        await asyncio.sleep(0.05)
        assert not retry.done()
        assert events == []
        release.set()
        await asyncio.wait_for(retry, timeout=5)
        assert events[:1] == ["unregistered"]
        assert [name for name, _ in sidecar.calls].count("stream.close") == 1
    finally:
        release.set()
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_teardown_cancelled_before_shutdown_starts_still_closes_streams() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=2))))
        provider = registry.get_plugin("mock-fx")
        euro = provider.create_stream_session(IngestionConfig(proxy_mode="none"), _fx_descriptor("EURUSD", "mock-ecn"))
        await euro._open_provider_stream(resync=False)
        clearing = asyncio.create_task(runtime.clear_plugin(provider.plugin_id, reason="reconcile"))
        await asyncio.sleep(0)  # the teardown is scheduled, its shutdown not started
        clearing.cancel()
        await asyncio.gather(clearing, return_exceptions=True)
        # The next reconcile retries: it returns only once the stream is closed.
        await asyncio.wait_for(runtime.clear_plugin(provider.plugin_id, reason="reconcile"), timeout=5)
        assert [name for name, _ in sidecar.calls].count("stream.close") == 1
        with pytest.raises(KeyError):
            registry.get_plugin("mock-fx")
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_session_made_before_removal_refuses_to_start() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=2))))
        provider = registry.get_plugin("mock-fx")
        # A subscription made the session, then paused before starting it.
        session = provider.create_stream_session(
            IngestionConfig(proxy_mode="none"), _fx_descriptor("EURUSD", "mock-ecn"))
        await runtime.clear_plugin(provider.plugin_id, reason="disabled")
        with pytest.raises(KeyError, match="being removed"):
            await session.start()  # the subscription fails and ingress rolls it back
        assert "stream.open" not in [name for name, _ in sidecar.calls]
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_provider_being_removed_is_sent_only_stream_closes() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=2))))
        provider = registry.get_plugin("mock-fx")
        provider.retire()
        with pytest.raises(ValueError, match="being removed"):
            await provider.fetch_history(TransportRequest(
                descriptor=_fx_descriptor("EURUSD", "mock-ecn"), limit=2,
                start_ms=MONDAY_MS, end_ms=MONDAY_MS + MINUTE_MS))
        with pytest.raises(ValueError, match="being removed"):
            await provider.list_symbols("forex")
        assert sidecar.calls == []  # nothing that could use the plugin's keys
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_running_stream_stops_quietly_when_removal_starts() -> None:
    sidecar = _FxSidecar()
    polling, go = asyncio.Event(), asyncio.Event()

    async def invoke(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.poll" and not polling.is_set():
            polling.set()
            await go.wait()  # the first poll is in flight when removal starts
        return await sidecar.invoke(contribution, payload)

    runtime = PluginProviderRuntime(invoke=invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=2))))
        provider = registry.get_plugin("mock-fx")
        # One counted failure would report the session unhealthy.
        config = IngestionConfig(proxy_mode="none", ws_consecutive_failure_threshold=1)
        session = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        healths: list[SessionHealth] = []

        async def observed(health: SessionHealth, reason: str) -> None:
            healths.append(health)

        session.on_health_change(observed)
        await session.start()
        await asyncio.wait_for(polling.wait(), timeout=5)
        provider.retire()
        go.set()
        await asyncio.wait_for(asyncio.shield(session._task), timeout=5)
        # The next poll was refused: the session closed its stream and stopped
        # without a health change that would start an HTTP fallback.
        assert SessionHealth.UNHEALTHY not in healths
        assert healths[-1] == SessionHealth.CONNECTED
        calls = [name for name, _ in sidecar.calls]
        assert calls.count("stream.poll") == 1 and calls.count("stream.close") == 1
    finally:
        go.set()
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_no_realtime_stream_opens_while_a_provider_is_removed() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    ingress = MarketDataIngress(IngestionConfig(proxy_mode="none"))
    release = asyncio.Event()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=2))))
        provider = registry.get_plugin("mock-fx")
        shutdown = provider.shutdown

        async def draining(reason: str) -> None:
            await release.wait()
            await shutdown(reason)

        provider.shutdown = draining  # type: ignore[method-assign]
        clearing = asyncio.create_task(runtime.clear_plugin(provider.plugin_id, reason="disabled"))
        await asyncio.sleep(0)
        # A chart subscribes while the provider is shutting down. It fails as it
        # would once the exchange is gone, not as a pipeline stuck on HTTP polls.
        with pytest.raises(KeyError, match="being removed"):
            await ingress.add_stream(_fx_descriptor("EURUSD", "mock-ecn"))
        assert ingress._pipelines == {}
        release.set()
        await clearing
        assert "stream.open" not in [name for name, _ in sidecar.calls]
    finally:
        release.set()
        await ingress.stop()
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_an_open_waiting_its_turn_is_refused_once_removal_starts() -> None:
    sidecar = _FxSidecar()
    holding, release = asyncio.Event(), asyncio.Event()
    opens = 0

    async def invoke(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal opens
        if payload["operation"] == "stream.open":
            opens += 1
            if opens == 1:
                holding.set()
                await release.wait()  # holds the channel's only slot
        return await sidecar.invoke(contribution, payload)

    wire = _fx_with_quotas(realtimeSymbols=2, ratePerMinute=6_000)
    wire["contributions"][1]["configuration"]["channels"][0]["maxConcurrent"] = 1
    runtime = PluginProviderRuntime(invoke=invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(PluginManifest.from_wire(wire)))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        first = asyncio.create_task(euro._open_provider_stream(resync=False))
        await asyncio.wait_for(holding.wait(), timeout=5)
        waiting = asyncio.create_task(yen._open_provider_stream(resync=False))
        await asyncio.sleep(0.05)  # the yen open waits in the gate for the slot
        [gate] = {id(g): g for g in provider._channel_gates.values() if g._waiting}.values()
        clocks = (gate._pace.next_allowed, provider._quota.next_allowed)
        provider.retire()  # removal starts while the open waits for its turn
        release.set()
        await first
        with pytest.raises(ValueError, match="being removed"):
            await waiting
        # Refused when handed its turn: it charged neither clock, so a close
        # queued behind it is not delayed.
        assert (gate._pace.next_allowed, provider._quota.next_allowed) == clocks
        assert [name for name, _ in sidecar.calls].count("stream.open") == 1
        assert provider._realtime_pending == {}
    finally:
        release.set()
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_key_an_update_drops_stays_listed_until_removed(tmp_path: Path) -> None:
    owner, _ = _key_store(tmp_path)
    runtime = PluginProviderRuntime(invoke=_never)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_contributions())
        owner.save(SOURCE, "apiKey", KEY)
        await runtime.clear_plugin(PLUGIN, reason="update")
        registry.unregister("keyed-fx")
        renamed = _wire()
        _market(renamed)["credentials"][0]["id"] = "vendorKey"
        _permission(renamed, "secrets.use")["scope"]["credentials"][0]["id"] = "vendorKey"
        runtime.register_plugin(_contributions(renamed))
        [source] = owner.status()["pluginSources"]
        assert source["registered"] is True
        assert [(item["id"], item["declared"], item["saved"]) for item in source["fields"]] == [
            ("vendorKey", True, False), ("apiKey", False, True),
        ]
        owner.remove(SOURCE, "apiKey")
        assert [item["id"] for item in owner.status()["pluginSources"][0]["fields"]] == ["vendorKey"]
    finally:
        await runtime.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_saving_a_plugin_key_through_the_settings_route_succeeds(tmp_path, monkeypatch) -> None:
    import httpx
    from fastapi import FastAPI

    from app.data_sources.api import router
    from app.plugin_security_v2.management import LocalManagementGuard

    vault = _Vault()
    # The real environment reader: plugin keys have no environment variable to read.
    owner = DataSourceCredentials(tmp_path / "data-sources", vault_factory=lambda root: vault,
                                  platform_supported=True)
    owner.load()
    guard = LocalManagementGuard(
        ("http://127.0.0.1:5173",),
        session_token="d6b-session-token-0123456789abcdef",
        csrf_token="d6b-csrf-token-0123456789abcdefghij",
    )
    app = FastAPI()
    app.state.plugin_platform_v2_management_guard = guard
    app.state.data_source_credentials = owner
    app.include_router(router, prefix="/api/v1")
    runtime = PluginProviderRuntime(invoke=_never)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_contributions())
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 61236))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as api:
            base = "/api/v1/data-sources"
            saved = await api.post(f"{base}/{SOURCE}/credentials/apiKey", json={"value": KEY},
                                   headers=guard.trusted_headers(user_action="data-sources.save"))
            assert saved.status_code == 200 and KEY not in saved.text
            assert saved.json()["pluginSources"][0]["fields"][0]["active"] == "saved"
            checked = await api.post(f"{base}/{SOURCE}/check",
                                     headers=guard.trusted_headers(user_action="data-sources.check"))
            assert checked.json()["error"]["code"] == "DATA_SOURCE_CHECK_UNSUPPORTED"
    finally:
        await runtime.stop()
        registry.unregister("keyed-fx")


# -- quotas -------------------------------------------------------------------


class _FxSidecar:
    def __init__(self) -> None:
        self.plugin = MockFxProviderPlugin()
        self.plugin.activate(ActivationRequest("quota-test", 1, ()))
        self.calls: list[tuple[str, bool]] = []
        self.inside_quota = False

    async def invoke(self, contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((payload["operation"], self.inside_quota))
        result = self.plugin.invoke(InvokeRequest(
            contribution_id=contribution.id, input=payload,
            request_context=RequestContext(contribution.id, False, 1, "quota-test"),
        ))
        assert isinstance(result, dict)
        return result


def _fx_with_quotas(**quotas: int) -> dict[str, Any]:
    wire = copy.deepcopy(mock_fx_provider_manifest().to_wire())
    channel = wire["contributions"][1]["configuration"]["channels"][0]
    channel["realtime"] = True
    wire["contributions"][1]["configuration"]["quotas"] = quotas
    return wire


def _fx_descriptor(symbol: str, venue: str, interval: str = "1m") -> StreamDescriptor:
    identity = KlineSeriesIdentity(**{**EURUSD.to_dict(), "provider_id": "mock-fx", "venue": venue})
    return StreamDescriptor(symbol, StreamType.KLINE, interval=interval, exchange="mock-fx",
                            market_type="forex", series_identity=identity)


@_async_test
async def test_the_rate_quota_paces_reads_the_host_starts() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(ratePerMinute=6_000))))
        provider = registry.get_plugin("mock-fx")
        for gate in provider._channel_gates.values():
            async def observed(callback, *, quota=None, ready=None, real_run=gate.run):
                async def inside():
                    sidecar.inside_quota = quota is not None and quota is provider._quota
                    try:
                        return await callback()
                    finally:
                        sidecar.inside_quota = False
                return await real_run(inside, quota=quota, ready=ready)

            gate.run = observed  # type: ignore[method-assign]
        await provider.list_symbols("forex")
        await provider.fetch_history(TransportRequest(
            descriptor=_fx_descriptor("EURUSD", "mock-ecn"), limit=2,
            start_ms=MONDAY_MS, end_ms=MONDAY_MS + MINUTE_MS,
        ))
        session = provider.create_stream_session(IngestionConfig(proxy_mode="none"),
                                                 _fx_descriptor("EURUSD", "mock-ecn"))
        await session._open_provider_stream(resync=False)
        await session.stop()
        assert sidecar.calls == [
            ("symbols.list", False), ("history.read", True),
            ("stream.open", True), ("stream.close", False),
        ]
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_reads_queued_behind_a_busy_channel_still_keep_the_quota_pace() -> None:
    wire = _fx_with_quotas(ratePerMinute=600)  # one read per 0.1 s
    channel = wire["contributions"][1]["configuration"]["channels"][0]
    channel["maxConcurrent"], channel["ratePerMinute"] = 1, 60_000
    sidecar = _FxSidecar()
    dispatched: list[float] = []
    loop = asyncio.get_running_loop()

    async def slow_first(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "history.read":
            dispatched.append(loop.time())
            if len(dispatched) == 1:
                await asyncio.sleep(0.35)
        return await sidecar.invoke(contribution, payload)

    runtime = PluginProviderRuntime(invoke=slow_first)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(PluginManifest.from_wire(wire)))
        provider = registry.get_plugin("mock-fx")
        await provider.list_symbols("forex")
        request = TransportRequest(descriptor=_fx_descriptor("EURUSD", "mock-ecn"), limit=2,
                                   start_ms=MONDAY_MS, end_ms=MONDAY_MS + MINUTE_MS)
        await asyncio.gather(*(provider.fetch_history(request) for _ in range(4)))
        gaps = [later - earlier for earlier, later in zip(dispatched, dispatched[1:])]
        assert len(dispatched) == 4 and min(gaps) >= 0.09, gaps
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_call_starts_only_when_its_channel_and_the_quota_both_allow_it() -> None:
    quota = _Pace(1_200)  # 50 ms across the provider
    paced = _InvocationGate(rate_per_minute=600, max_concurrent=8)  # 100 ms on this channel
    other = _InvocationGate(rate_per_minute=60_000, max_concurrent=8)
    loop = asyncio.get_running_loop()
    starts: list[tuple[str, float]] = []

    def call(name: str):
        async def callback() -> dict[str, Any]:
            starts.append((name, loop.time()))
            return {}
        return callback

    # Another channel's read takes the first quota slot; this channel's two
    # reads must still keep its own spacing between them.
    await asyncio.gather(
        other.run(call("other"), quota=quota),
        paced.run(call("paced"), quota=quota),
        paced.run(call("paced"), quota=quota),
    )
    paced_starts = [at for name, at in starts if name == "paced"]
    every_start = sorted(at for _, at in starts)
    assert paced_starts[1] - paced_starts[0] >= 0.09, starts
    assert min(b - a for a, b in zip(every_start, every_start[1:])) >= 0.045, starts


@_async_test
async def test_a_call_waiting_for_its_channel_does_not_hold_the_quota() -> None:
    quota = _Pace(1_200)  # 50 ms across the provider
    slow = _InvocationGate(rate_per_minute=60, max_concurrent=8)  # 1 s on this channel
    fast = _InvocationGate(rate_per_minute=60_000, max_concurrent=8)
    loop = asyncio.get_running_loop()
    starts: list[tuple[str, float]] = []

    def call(name: str):
        async def callback() -> dict[str, Any]:
            starts.append((name, loop.time()))
            return {}
        return callback

    await slow.run(call("slow"), quota=quota)
    waiting = [asyncio.create_task(slow.run(call("slow"), quota=quota))]
    await asyncio.sleep(0.06)
    assert len(starts) == 1  # the second slow call is still waiting for its channel
    waiting.append(asyncio.create_task(fast.run(call("fast"), quota=quota)))
    await asyncio.sleep(0.005)
    waiting.append(asyncio.create_task(fast.run(call("fast"), quota=quota)))
    await asyncio.sleep(0.005)
    time.sleep(1.0)  # the event loop stalls past every planned start
    await asyncio.gather(*waiting)
    # The free channel's call is not held behind the slow one ...
    assert [name for name, _ in starts[:2]] == ["slow", "fast"], starts
    # ... and after the stall the calls still start a quota interval apart.
    every_start = sorted(at for _, at in starts)
    assert min(b - a for a, b in zip(every_start, every_start[1:])) >= 0.045, starts


@_async_test
async def test_a_waiting_call_holds_no_channel_slot() -> None:
    quota = _Pace(1)  # one charged call a minute
    gate = _InvocationGate(rate_per_minute=60_000, max_concurrent=1)

    async def done() -> dict[str, Any]:
        return {}

    await gate.run(done, quota=quota)
    waiting = asyncio.create_task(gate.run(done, quota=quota))
    await asyncio.sleep(0.01)
    try:
        # A poll or close is not charged and gets the only slot right away.
        assert await asyncio.wait_for(gate.run(done), timeout=1) == {}
        assert not waiting.done()
    finally:
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting

    # Nor does a call waiting for its channel's spacing.
    spaced = _InvocationGate(rate_per_minute=60, max_concurrent=1)
    await spaced.run(done)
    waiting = asyncio.create_task(spaced.run(done))
    await asyncio.sleep(0.01)
    try:
        assert spaced._running == 0
    finally:
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting


@_async_test
async def test_calls_start_in_arrival_order_on_a_single_slot_channel() -> None:
    gate = _InvocationGate(rate_per_minute=1_200, max_concurrent=1)  # 50 ms
    starts: list[str] = []

    def call(name: str):
        async def callback() -> dict[str, Any]:
            starts.append(name)
            return {}
        return callback

    await gate.run(call("poll 0"))
    waiting = [asyncio.create_task(gate.run(call("close")))]
    for index in range(1, 6):
        await asyncio.sleep(0.01)  # newer polls keep arriving while the close waits
        waiting.append(asyncio.create_task(gate.run(call(f"poll {index}"))))
    await asyncio.gather(*waiting)
    assert starts == ["poll 0", "close", *(f"poll {index}" for index in range(1, 6))]


@_async_test
async def test_a_cancelled_waiting_call_leaves_the_gate_usable() -> None:
    gate = _InvocationGate(rate_per_minute=1_200, max_concurrent=1)  # 50 ms

    async def done() -> dict[str, Any]:
        return {}

    await gate.run(done)
    cancelled = asyncio.create_task(gate.run(done))
    await asyncio.sleep(0.01)
    cancelled.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await cancelled
    assert not gate._waiting and gate._running == 0
    assert await asyncio.wait_for(gate.run(done), timeout=1) == {}

    # Cancelled after it was handed its turn but before it started: it used
    # no slot, no spacing and no quota.
    quota = _Pace(1_200)
    handed = asyncio.create_task(gate.run(done, quota=quota))
    await asyncio.sleep(0)  # it waits for the channel's spacing
    gate._pace.next_allowed = 0.0
    gate._admit()
    assert gate._handoff and gate._running == 0
    handed.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await handed
    assert not gate._handoff and gate._running == 0 and not gate._waiting
    assert gate._pace.next_allowed == 0.0 and quota.next_allowed == 0.0


@_async_test
async def test_a_stall_between_turn_and_start_keeps_the_quota_spacing() -> None:
    quota = _Pace(1_200)  # 50 ms across the provider
    first = _InvocationGate(rate_per_minute=60_000, max_concurrent=8)
    second = _InvocationGate(rate_per_minute=60_000, max_concurrent=8)
    loop = asyncio.get_running_loop()
    starts: list[float] = []

    async def started() -> dict[str, Any]:
        starts.append(loop.time())
        return {}

    await first.run(started, quota=quota)
    real_admit = first._admit

    def stalling() -> None:
        queued = len(first._waiting)
        real_admit()
        if len(first._waiting) < queued:
            time.sleep(0.1)  # the loop stalls after a call is handed its turn

    first._admit = stalling  # type: ignore[method-assign]
    await asyncio.gather(first.run(started, quota=quota), second.run(started, quota=quota))
    assert min(b - a for a, b in zip(starts, starts[1:])) >= 0.045, starts


@_async_test
async def test_a_coarse_clock_delays_starts_instead_of_bunching_them(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.plugin_provider_v2 import runtime as provider_runtime

    tick = 0.015625  # a Windows-like monotonic clock

    def coarse() -> float:
        return int(time.monotonic() / tick) * tick

    monkeypatch.setattr(provider_runtime, "time", SimpleNamespace(monotonic=coarse, time=time.time))
    monkeypatch.setattr(provider_runtime, "_CLOCK_TICK", tick)
    gate = _InvocationGate(rate_per_minute=60_000, max_concurrent=8)  # 1 ms, finer than a tick
    quota = _Pace(60_000)
    starts: list[float] = []
    wakeups = 0
    real_on_timer = gate._on_timer

    def counted() -> None:
        nonlocal wakeups
        wakeups += 1
        real_on_timer()

    gate._on_timer = counted  # type: ignore[method-assign]

    async def started() -> dict[str, Any]:
        starts.append(coarse())  # the clock the gate itself reads
        return {}

    await asyncio.gather(*(gate.run(started, quota=quota) for _ in range(12)))
    # On the gate's clock, starts are at least one interval apart (here: never
    # two in one tick), and early timers cause no busy wakeups between them.
    # That clock is the contract: no gate reading a 16 ms clock can see a
    # finer gap, so two starts may still straddle one tick in real time.
    assert min(b - a for a, b in zip(starts, starts[1:])) >= 0.001, starts
    assert wakeups <= 2 * len(starts), wakeups


@_async_test
async def test_an_early_timer_admits_nothing_until_the_clock_moves(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.plugin_provider_v2 import runtime as provider_runtime

    clock = [100.0]
    monkeypatch.setattr(provider_runtime, "time",
                        SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    gate = _InvocationGate(rate_per_minute=60_000, max_concurrent=8)  # 1 ms

    async def done() -> dict[str, Any]:
        return {}

    await gate.run(done)  # starts at 100.0; the next may start at 100.001
    waiting = asyncio.create_task(gate.run(done))
    await asyncio.sleep(0)
    try:
        first = gate._timer
        assert len(gate._waiting) == 1 and first is not None
        first.cancel()  # the loop delivers this timer ...
        gate._on_timer()  # ... early: the clock still reads 100.0
        replacement = gate._timer
        assert len(gate._waiting) == 1 and not gate._handoff
        assert replacement is not None and replacement is not first and not replacement.cancelled()
        clock[0] = 100.015625  # the clock's next tick
        # Only the replacement timer, delivered by the loop, can admit the call now.
        assert await asyncio.wait_for(waiting, timeout=1) == {}
    finally:
        waiting.cancel()
        if gate._timer is not None:
            gate._timer.cancel()


@_async_test
async def test_one_timer_wakes_a_queued_channel() -> None:
    gate = _InvocationGate(rate_per_minute=60, max_concurrent=1)  # 1 s

    async def done() -> dict[str, Any]:
        return {}

    await gate.run(done)
    waiting = [asyncio.create_task(gate.run(done))]
    await asyncio.sleep(0)
    timer = gate._timer
    assert timer is not None
    waiting += [asyncio.create_task(gate.run(done)) for _ in range(99)]
    await asyncio.sleep(0)
    try:
        assert len(gate._waiting) == 100
        # Later arrivals keep the one timer rather than replacing it.
        assert gate._timer is timer and not timer.cancelled()
    finally:
        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
    assert not gate._waiting


@_async_test
async def test_a_closing_stream_keeps_its_realtime_slot_until_closed() -> None:
    sidecar = _FxSidecar()
    release = asyncio.Event()

    async def slow_close(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.close":
            await release.wait()
        return await sidecar.invoke(contribution, payload)

    runtime = PluginProviderRuntime(invoke=slow_close)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        await euro._open_provider_stream(resync=False)
        closing = asyncio.create_task(euro.stop())
        await asyncio.sleep(0.01)
        with pytest.raises(ValueError, match="allows 1 symbols at once"):
            await yen._open_provider_stream(resync=False)
        release.set()
        await closing
        await yen._open_provider_stream(resync=False)
        await yen.stop()
    finally:
        release.set()
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_stream_counts_from_scheduling_its_close_until_it_closes() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        await euro._open_provider_stream(resync=False)
        closing = asyncio.create_task(euro._close_provider_stream())
        await asyncio.sleep(0)  # the close is scheduled; its task has not run yet
        assert euro._closing is not None and not euro._closing.done()
        with pytest.raises(ValueError, match="allows 1 symbols at once"):
            provider._reserve_realtime_symbol(("forex", yen._provider_descriptor.symbol))
        await closing
        await yen._open_provider_stream(resync=False)
        await yen.stop()
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_stopping_a_feed_lets_its_stream_close_finish() -> None:
    sidecar = _FxSidecar()
    closing = asyncio.Event()
    release = asyncio.Event()

    async def invoke(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.poll":
            raise RuntimeError("feed dropped")
        if payload["operation"] == "stream.close":
            closing.set()
            await release.wait()
        return await sidecar.invoke(contribution, payload)

    runtime = PluginProviderRuntime(invoke=invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        await euro.start()
        await asyncio.wait_for(closing.wait(), timeout=5)  # the poll failed; closing
        stopping = asyncio.create_task(euro.stop())
        await asyncio.sleep(0.01)
        assert not stopping.done()  # stop() waits for the close, not cancels it
        release.set()
        await asyncio.wait_for(stopping, timeout=5)
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        await yen._open_provider_stream(resync=False)
        await yen.stop()
        assert [name for name, _ in sidecar.calls].count("stream.close") == 2
    finally:
        release.set()
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
@pytest.mark.parametrize("failure", ["raises", "invalid"])
async def test_a_failed_close_keeps_the_realtime_slot_until_the_provider_stops(failure: str) -> None:
    sidecar = _FxSidecar()

    async def failing_close(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.close" and payload["providerStreamId"] and sidecar.fail_close:
            if failure == "raises":
                raise RuntimeError("provider did not answer")
            return {"closed": "maybe"}
        return await sidecar.invoke(contribution, payload)

    sidecar.fail_close = True  # type: ignore[attr-defined]
    runtime = PluginProviderRuntime(invoke=failing_close)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        await euro._open_provider_stream(resync=False)
        await euro.stop()  # the close fails; the provider may still hold the stream
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        with pytest.raises(ValueError, match="allows 1 symbols at once"):
            await yen._open_provider_stream(resync=False)
        await provider.shutdown("plugin restarted")
        sidecar.fail_close = False  # type: ignore[attr-defined]
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        await yen._open_provider_stream(resync=False)
        await yen.stop()
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
@pytest.mark.parametrize("refusal", [
    PlatformHostRemoteError("PLUGIN_UPSTREAM_UNAVAILABLE", "vendor refused the stream"),  # by the provider
    PlatformHostRequestError("PLUGIN_PLATFORM_BUSY", "too many requests in flight"),  # before sending
    PlatformHostStateError("PLUGIN_PLATFORM_NOT_RUNNING", "entrypoint is not running"),
    core_error("PLUGIN_CORE_NOT_ACTIVE", "plugin is not active"),
], ids=["provider", "request", "state", "inactive"])
async def test_an_open_the_provider_refused_holds_no_slot(refusal: Exception) -> None:
    sidecar = _FxSidecar()
    refuse = [True]

    async def invoke(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.open" and refuse:
            refuse.clear()
            raise refusal
        return await sidecar.invoke(contribution, payload)

    runtime = PluginProviderRuntime(invoke=invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        with pytest.raises(type(refusal)):
            await euro._open_provider_stream(resync=False)
        await yen._open_provider_stream(resync=False)
        await yen.stop()
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
@pytest.mark.parametrize("failure", ["raises", "invalid", "rejected result"])
async def test_an_unconfirmed_open_keeps_its_slot_until_the_provider_stops(failure: str) -> None:
    sidecar = _FxSidecar()
    fail = [True]

    async def invoke(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.open" and fail:
            fail.clear()
            if failure == "raises":
                raise RuntimeError("the sidecar connection dropped after the request")
            if failure == "rejected result":
                # The provider opened the stream, but the SDK refused its reply.
                raise PlatformHostRemoteError("PLUGIN_PLATFORM_RPC_ERROR", "invalid result", details={
                    "remoteCode": "INVALID_CONTRACT", "data": {"path": "invoke.result.generation"}})
            return {"opened": "maybe"}
        return await sidecar.invoke(contribution, payload)

    runtime = PluginProviderRuntime(invoke=invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        with pytest.raises(Exception):
            await euro._open_provider_stream(resync=False)
        # The provider may have opened a stream the Host cannot name or close.
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        with pytest.raises(ValueError, match="allows 1 symbols at once"):
            await yen._open_provider_stream(resync=False)
        await provider.shutdown("plugin restarted")
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        await yen._open_provider_stream(resync=False)
        await yen.stop()
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_restarted_sidecar_frees_the_slots_it_could_not_confirm() -> None:
    sidecar = _FxSidecar()
    activation = [1]
    fail = [True]

    async def invoke(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.open" and fail:
            fail.clear()
            raise RuntimeError("the sidecar exited before answering")
        return await sidecar.invoke(contribution, payload)

    runtime = PluginProviderRuntime(invoke=invoke, instance=lambda contribution: activation[0])
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        with pytest.raises(RuntimeError):
            await euro._open_provider_stream(resync=False)
        with pytest.raises(ValueError, match="allows 1 symbols at once"):
            await yen._open_provider_stream(resync=False)
        activation[0] = 2  # the sidecar restarted without the provider shutting down
        await yen._open_provider_stream(resync=False)
        await yen.stop()
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_sidecar_that_stopped_holds_no_slot() -> None:
    sidecar = _FxSidecar()
    activation: list[int | None] = [1]
    fail = [True]

    async def invoke(contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        if payload["operation"] == "stream.open" and fail:
            fail.clear()
            activation[0] = None  # the sidecar exited during the open
            raise RuntimeError("the sidecar exited before answering")
        activation[0] = 2  # the next call starts it again
        return await sidecar.invoke(contribution, payload)

    runtime = PluginProviderRuntime(invoke=invoke, instance=lambda contribution: activation[0])
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        with pytest.raises(RuntimeError):
            await euro._open_provider_stream(resync=False)
        await yen._open_provider_stream(resync=False)  # reaches the sidecar, which restarts
        await yen.stop()
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_an_open_cancelled_before_it_is_sent_holds_no_slot() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(ratePerMinute=1, realtimeSymbols=2))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        euro = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        await euro._open_provider_stream(resync=False)  # spends this minute's quota
        waiting = asyncio.create_task(yen._open_provider_stream(resync=False))
        await asyncio.sleep(0.05)
        assert not waiting.done()  # queued for the quota; nothing sent yet
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        assert [name for name, _ in sidecar.calls].count("stream.open") == 1
        held = {key for key in (euro.realtime_symbol,) if key} | set(provider._realtime_pending)
        assert held | set(provider._realtime_unclosed) == {euro.realtime_symbol}
        await euro.stop()
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_the_realtime_quota_caps_symbols_with_open_streams() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(core_contributions(
            PluginManifest.from_wire(_fx_with_quotas(realtimeSymbols=1))))
        provider = registry.get_plugin("mock-fx")
        config = IngestionConfig(proxy_mode="none")
        minute = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn"))
        daily = provider.create_stream_session(config, _fx_descriptor("EURUSD", "mock-ecn", "1d"))
        yen = provider.create_stream_session(config, _fx_descriptor("USDJPY", "mock-otc"))
        await minute._open_provider_stream(resync=False)
        # Another interval of the same symbol shares its slot.
        await daily._open_provider_stream(resync=False)
        with pytest.raises(ValueError, match="allows 1 symbols at once"):
            await yen._open_provider_stream(resync=False)
        await minute.stop()
        with pytest.raises(ValueError, match="allows 1 symbols at once"):
            await yen._open_provider_stream(resync=False)
        await daily.stop()
        await yen._open_provider_stream(resync=False)
        await yen.stop()
        assert [name for name, _ in sidecar.calls].count("stream.open") == 3
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


# -- installed provider -------------------------------------------------------


@_async_test
async def test_an_installed_provider_reads_history_with_the_users_key(tmp_path: Path) -> None:
    fixture = build_mock_exchange_provider_bundle(
        tmp_path / "bundle", manifest_path=KEYED_FX_PROVIDER_MANIFEST
    )
    root = tmp_path / "managed"
    audit = AuditLog(root / "audit-v2" / "events")
    installer = PlatformPluginInstaller(
        root=root, host_version="0.4.0",
        grant_store=GrantStore(root / GRANT_STORE_FILE_NAME, audit_log=audit,
                               available_restricted_permissions=("secrets.use",)),
    )
    installed = installer.install(
        fixture.bundle.path, expected_sha256=fixture.bundle.sha256, enabled=True,
    )
    assert installed.state == "staged"
    for permission_id in ("network.connect", "secrets.use"):
        installer.grant_permission(PLUGIN, permission_id)
    assert installer.enable(PLUGIN).state == "active"

    bars = [
        {"t": MONDAY_MS + index * MINUTE_MS, "o": 1.08, "h": 1.09, "l": 1.07, "c": 1.085, "v": 12}
        for index in range(3)
    ]
    transport = _Transport(PinnedHttpResponse(
        200, (("content-type", "application/json"),),
        json.dumps({"bars": bars, "account": KEY}).encode(),
    ))
    platform = CorePluginPlatform(
        root=root, host_name="CandleScope", host_version="0.4.0",
        network_resolver=lambda host, port: (PUBLIC_IP,), network_transport=transport,
    )
    await platform.start()
    owner, _ = _key_store(tmp_path)
    registry = get_exchange_registry()
    try:
        assert platform.providers.registered_exchanges() == ("keyed-fx",)
        assert [item["id"] for item in owner.status()["pluginSources"]] == [SOURCE]
        provider = registry.get_plugin("keyed-fx")
        request = TransportRequest(
            descriptor=StreamDescriptor("EURUSD", StreamType.KLINE, interval="1m",
                                        exchange="keyed-fx", market_type="forex",
                                        series_identity=EURUSD),
            limit=3, start_ms=MONDAY_MS, end_ms=MONDAY_MS + 2 * MINUTE_MS,
        )
        # Nothing saved yet: the gateway refuses and nothing reaches the vendor.
        with pytest.raises(PlatformHostRemoteError) as missing:
            await provider.fetch_history(request)
        assert missing.value.details["remoteCode"] == "PLUGIN_CREDENTIAL_MISSING"
        assert transport.requests == []

        owner.save(SOURCE, "apiKey", KEY)
        messages = await provider.fetch_history(request)
        assert [item.payload["payload"]["openTimeMs"] for item in messages] == [
            bar["t"] for bar in bars
        ]
        [sent] = transport.requests
        assert sent.host == "fx.example.com"
        assert sent.headers["x-api-key"] == KEY
        # Slots the Host cannot confirm are scoped to this sidecar activation.
        market = provider._market_contribution
        activation = platform._provider_activation(market)
        assert isinstance(activation, int) and activation > 0
        assert platform._provider_activation(market) == platform.manager.supervisor(
            market.plugin_id, market.entrypoint_id).generation
        assert parse_qs(urlsplit(sent.target).query) == {
            "symbol": ["EURUSD"], "interval": ["1m"], "limit": ["3"],
            "start": [str(MONDAY_MS)], "end": [str(MONDAY_MS + 2 * MINUTE_MS)],
        }
        events = b"".join(path.read_bytes() for path in (root / "audit-v2" / "events").glob("*.json"))
        assert KEY.encode() not in events
    finally:
        await platform.stop()
        registry.unregister("keyed-fx")

    # Uninstalling keeps the saved key but not the approval to use it.
    installer.uninstall(PLUGIN)
    reinstalled = installer.install(
        fixture.bundle.path, expected_sha256=fixture.bundle.sha256, enabled=True,
    )
    assert reinstalled.state == "staged"
    decisions = {
        item.permission_id: item.decision
        for item in installer.grant_store.load().by_id()[PLUGIN].permissions
    }
    assert decisions == {"network.connect": "granted", "secrets.use": "revoked"}
    assert credentials_module.saved_secret(SOURCE, "apiKey") == KEY


async def _keyed_platform(tmp_path: Path) -> tuple[PlatformPluginInstaller, CorePluginPlatform]:
    installer = _keyed_installer(tmp_path)
    assert installer.enable(PLUGIN).state == "active"
    platform = CorePluginPlatform(
        root=tmp_path / "managed", host_name="CandleScope", host_version="0.4.0",
        network_resolver=lambda host, port: (PUBLIC_IP,),
        network_transport=_Transport(PinnedHttpResponse(200, (), b"{}")),
    )
    await platform.start()
    return installer, platform


def _management_client(platform: CorePluginPlatform) -> tuple[httpx.AsyncClient, LocalManagementGuard]:
    guard = LocalManagementGuard(
        ("http://127.0.0.1:5173",),
        session_token="d6b-session-token-0123456789abcdef",
        csrf_token="d6b-csrf-token-0123456789abcdefghi",
    )
    app = FastAPI()
    app.state.plugin_platform_v2 = platform
    app.state.plugin_platform_v2_management_guard = guard
    app.include_router(create_core_plugin_router())
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 43209)),
        base_url="http://127.0.0.1",
    )
    return client, guard


@pytest.mark.parametrize("fails", [False, True])
@_async_test
async def test_uninstall_closes_provider_streams_before_revoking_the_key(
    tmp_path: Path, fails: bool
) -> None:
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    seen: list[str] = []
    clear = platform.providers.clear_plugin

    async def recording(plugin_id: str, *, reason: str) -> None:
        if platform.providers.registered_exchanges():
            # A stream close sent now may need the key: is it still approved?
            seen.append(_decisions(installer)["secrets.use"])
        await clear(plugin_id, reason=reason)

    platform.providers.clear_plugin = recording  # type: ignore[method-assign]
    if fails:
        def broken(plugin_id: str) -> None:
            raise RuntimeError("registry write failed")

        platform.installer.uninstall = broken  # type: ignore[method-assign]
    client, guard = _management_client(platform)
    try:
        async with client:
            response = await client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            )
        assert seen == ["granted"]
        if fails:
            assert response.status_code >= 400
            # Still installed: reconciling started it again, provider too.
            assert platform.providers.registered_exchanges() == ("keyed-fx",)
            assert _decisions(installer)["secrets.use"] == "granted"
        else:
            assert response.status_code == 200
            assert platform.providers.registered_exchanges() == ()
            assert _decisions(installer)["secrets.use"] == "revoked"
    finally:
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_slow_stream_closes_do_not_hold_up_revoking_the_key(tmp_path: Path, monkeypatch) -> None:
    import app.plugin_core_v2.runtime as core_runtime

    monkeypatch.setattr(core_runtime, "PROVIDER_REMOVAL_GRACE_SECONDS", 0.1)
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    release = asyncio.Event()
    provider = registry.get_plugin("keyed-fx")
    shutdown = provider.shutdown

    async def slow(reason: str) -> None:
        await release.wait()  # stream closes stuck behind a slow channel
        await shutdown(reason)

    provider.shutdown = slow  # type: ignore[method-assign]
    client, guard = _management_client(platform)
    try:
        async with client:
            request = asyncio.create_task(client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            ))
            for _ in range(500):
                if _decisions(installer)["secrets.use"] == "revoked" or request.done():
                    break
                await asyncio.sleep(0.01)
            # After the grace period the key approval goes, closes or not.
            assert _decisions(installer)["secrets.use"] == "revoked"
            assert not request.done()  # reconciling still waits for the teardown
            release.set()
            response = await asyncio.wait_for(request, timeout=10)
        assert response.status_code == 200
        assert platform.providers.registered_exchanges() == ()
    finally:
        release.set()
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_the_grace_period_counts_waiting_for_another_reconcile(tmp_path: Path, monkeypatch) -> None:
    import app.plugin_core_v2.runtime as core_runtime

    monkeypatch.setattr(core_runtime, "PROVIDER_REMOVAL_GRACE_SECONDS", 0.1)
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    client, guard = _management_client(platform)
    held = False
    try:
        await platform._reconcile_lock.acquire()  # another plugin is reconciling
        held = True
        async with client:
            request = asyncio.create_task(client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            ))
            for _ in range(500):
                if _decisions(installer)["secrets.use"] == "revoked" or request.done():
                    break
                await asyncio.sleep(0.01)
            assert _decisions(installer)["secrets.use"] == "revoked"
            platform._reconcile_lock.release()
            held = False
            response = await asyncio.wait_for(request, timeout=10)
        assert response.status_code == 200
        assert platform.providers.registered_exchanges() == ()
    finally:
        if held:
            platform._reconcile_lock.release()
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_an_uninstall_abandoned_before_its_turn_changes_nothing(tmp_path: Path) -> None:
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    client, guard = _management_client(platform)
    lock = platform.marketplace.cutover_lock
    held = False
    try:
        await lock.acquire()  # an update is cutting over
        held = True
        async with client:
            request = asyncio.create_task(client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            ))
            await asyncio.sleep(0.1)
            request.cancel()  # the request goes away while it waits its turn
            await asyncio.gather(request, return_exceptions=True)
        lock.release()
        held = False
        await asyncio.sleep(0.1)
        assert not lock.locked()
        assert _decisions(installer)["secrets.use"] == "granted"
        assert platform.providers.registered_exchanges() == ("keyed-fx",)
    finally:
        if held:
            lock.release()
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_a_failed_uninstall_leaves_a_plugin_without_providers_running(tmp_path: Path) -> None:
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    reconciled: list[str] = []

    async def reconcile(plugin_id: str) -> None:
        reconciled.append(plugin_id)

    def broken(plugin_id: str) -> None:
        raise RuntimeError("installer lock busy")

    platform.providers.has_providers = lambda plugin_id: False  # type: ignore[method-assign]
    platform.reconcile_plugin = reconcile  # type: ignore[method-assign]
    platform.installer.uninstall = broken  # type: ignore[method-assign]
    client, guard = _management_client(platform)
    try:
        async with client:
            response = await client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            )
        assert response.status_code >= 400
        assert reconciled == []  # nothing to put back: its work keeps running
    finally:
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_a_failed_uninstall_that_changed_the_registry_reconciles(tmp_path: Path) -> None:
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    reconciled: list[str] = []
    real_reconcile = platform.reconcile_plugin

    async def reconcile(plugin_id: str) -> None:
        reconciled.append(plugin_id)
        await real_reconcile(plugin_id)

    uninstall = platform.installer.uninstall

    def half_done(plugin_id: str) -> None:
        uninstall(plugin_id)
        raise OSError("read-only storage")  # removed, then cleanup failed

    platform.providers.has_providers = lambda plugin_id: False  # type: ignore[method-assign]
    platform.reconcile_plugin = reconcile  # type: ignore[method-assign]
    platform.installer.uninstall = half_done  # type: ignore[method-assign]
    client, guard = _management_client(platform)
    try:
        async with client:
            response = await client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            )
        assert response.status_code >= 400
        # The registry no longer lists it, so the runtime stops it too.
        assert reconciled == [PLUGIN]
        assert not any(owner[0] == PLUGIN for owner in platform.manager.owner_keys())
    finally:
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_uninstall_does_not_need_the_installers_whole_root_checks(tmp_path: Path) -> None:
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()

    def unsafe(plugin_id: str) -> None:
        raise RuntimeError("staging directory is a symlink")  # unrelated to uninstall

    platform.installer.capture_activation_state = unsafe  # type: ignore[method-assign]
    client, guard = _management_client(platform)
    try:
        async with client:
            response = await client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            )
        assert response.status_code == 200
        assert _decisions(installer)["secrets.use"] == "revoked"
    finally:
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_an_unreadable_registry_refuses_uninstall_before_anything_stops(tmp_path: Path) -> None:
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    client, guard = _management_client(platform)
    try:
        platform.installer.registry_path.write_text("{not json", encoding="utf-8")
        async with client:
            response = await client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            )
        assert response.status_code >= 400
        assert platform.providers.registered_exchanges() == ("keyed-fx",)
        assert any(owner[0] == PLUGIN for owner in platform.manager.owner_keys())
    finally:
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_removing_providers_reports_what_it_retired_under_the_lock(tmp_path: Path) -> None:
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    try:
        async with platform._reconcile_lock:  # another reconcile is replacing them
            await platform.providers.clear_plugin(PLUGIN, reason="plugin-reconcile")
            removing = asyncio.create_task(
                platform.remove_providers(PLUGIN, reason="plugin-uninstall"))
            await asyncio.sleep(0.05)
            platform.providers.register_plugin(platform._plugin_contributions[PLUGIN])
        # It retired the replacements, so a failed uninstall must put them back.
        assert await asyncio.wait_for(removing, timeout=5) is True
        assert platform.providers.registered_exchanges() == ()
    finally:
        await platform.stop()
        registry.unregister("keyed-fx")


@_async_test
async def test_an_uninstall_whose_request_goes_away_still_finishes(tmp_path: Path) -> None:
    installer, platform = await _keyed_platform(tmp_path)
    registry = get_exchange_registry()
    started, release = threading.Event(), threading.Event()
    uninstall = platform.installer.uninstall

    def slow(plugin_id: str) -> Any:
        started.set()
        release.wait(10)
        return uninstall(plugin_id)

    platform.installer.uninstall = slow  # type: ignore[method-assign]
    client, guard = _management_client(platform)
    try:
        async with client:
            request = asyncio.create_task(client.post(
                f"/api/v2/plugins/manage/{PLUGIN}/uninstall",
                headers=guard.trusted_headers(user_action="uninstall-keyed"),
            ))
            for _ in range(500):
                if started.is_set() or request.done():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set(), request.result() if request.done() else "never started"
            request.cancel()  # the request goes away while the installer works
            await asyncio.gather(request, return_exceptions=True)
            release.set()
            for _ in range(500):
                if (_decisions(installer)["secrets.use"] == "revoked"
                        and not platform.manager.owner_keys()):
                    break
                await asyncio.sleep(0.01)
        # The uninstall committed and the runtime agrees: nothing left running.
        assert _decisions(installer)["secrets.use"] == "revoked"
        assert platform.providers.registered_exchanges() == ()
        assert not any(owner[0] == PLUGIN for owner in platform.manager.owner_keys())
    finally:
        release.set()
        await platform.stop()
        registry.unregister("keyed-fx")


def _keyed_installer(tmp_path: Path) -> PlatformPluginInstaller:
    fixture = build_mock_exchange_provider_bundle(
        tmp_path / "bundle", manifest_path=KEYED_FX_PROVIDER_MANIFEST
    )
    root = tmp_path / "managed"
    installer = PlatformPluginInstaller(
        root=root, host_version="0.4.0",
        grant_store=GrantStore(root / GRANT_STORE_FILE_NAME,
                               audit_log=AuditLog(root / "audit-v2" / "events"),
                               available_restricted_permissions=("secrets.use",)),
    )
    installer.install(fixture.bundle.path, expected_sha256=fixture.bundle.sha256)
    for permission_id in ("network.connect", "secrets.use"):
        installer.grant_permission(PLUGIN, permission_id)
    return installer


def _decisions(installer: PlatformPluginInstaller) -> dict[str, str]:
    record = installer.grant_store.load().by_id()[PLUGIN]
    return {item.permission_id: item.decision for item in record.permissions}


def test_a_provider_whose_files_are_broken_can_still_be_uninstalled(tmp_path, monkeypatch) -> None:
    installer = _keyed_installer(tmp_path)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise PlatformInstallerError("installation files are damaged")

    monkeypatch.setattr(installer, "_verify_installation", broken)
    installer.uninstall(PLUGIN)
    assert [item["pluginId"] for item in installer.list_plugins()] == []
    assert _decisions(installer) == {"network.connect": "granted", "secrets.use": "revoked"}


def test_a_failed_uninstall_keeps_the_key_approval(tmp_path, monkeypatch) -> None:
    installer = _keyed_installer(tmp_path)

    def disk_full(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(installer, "_commit_registry_change", disk_full)
    with pytest.raises(OSError):
        installer.uninstall(PLUGIN)
    assert [item["pluginId"] for item in installer.list_plugins()] == [PLUGIN]
    assert _decisions(installer) == {"network.connect": "granted", "secrets.use": "granted"}
    assert not installer.state_transaction_path.exists()
