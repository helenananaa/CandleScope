"""Provider keys and quotas for contract v2 providers (ADR-DATA-002 D6b)."""
from __future__ import annotations

import asyncio
import base64
import copy
import json
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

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

from app.data_engine.ingestion import IngestionConfig
from app.data_engine.ingestion.models import StreamDescriptor, StreamType, TransportRequest
from app.data_engine.series_identity import KlineSeriesIdentity
from app.data_sources import credentials as credentials_module
from app.data_sources.credentials import DataSourceCredentialError, DataSourceCredentials
from app.data_sources.registry import plugin_sources, provider_sources
from app.exchanges import get_exchange_registry
from app.host_credentials import CredentialVaultError
from app.plugin_core_v2 import CorePluginError
from app.plugin_core_v2.contracts import core_contributions
from app.plugin_core_v2.runtime import CorePluginPlatform
from app.plugin_gateway_v2.credentials import ProviderCredentialInjector
from app.plugin_gateway_v2.network import (
    ConnectionControl,
    HostHttpGateway,
    PinnedHttpRequest,
    PinnedHttpResponse,
)
from app.plugin_host.errors import PlatformHostRemoteError
from app.plugin_installer_v2 import PlatformPluginInstaller
from app.plugin_provider_v2 import PluginProviderRuntime
from app.plugin_security_v2.audit import AuditLog
from app.plugin_security_v2.capabilities import CapabilityHandleAuthority, CapabilityLease
from app.plugin_security_v2.errors import PlatformSecurityError
from app.plugin_security_v2.grants import GRANT_STORE_FILE_NAME, GrantStore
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
    _permission(wire, "secrets.use")["scope"]["credentials"] = ["apiKey", "token"]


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
     "exactly the declared provider credentials"),
    (lambda wire: wire["permissions"].__setitem__(
        "required", [_permission(wire, "network.connect")]),
     "exactly the declared provider credentials"),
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
        {"id": "secrets.use", "scope": {"credentials": ["apiKey"], "domains": ["fx.example.com"]}}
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

    # The secrets.use lease is found only from a lease of the same activation.
    authority = CapabilityHandleAuthority(AuditLog(tmp_path / "authority"))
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


SECRETS_LEASE = _lease("secrets.use", {"credentials": ["apiKey", "token"],
                                       "domains": ["fx.example.com"]})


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
    assert json.loads(returned) == {"echo": "[redacted]", "url": "/v1/bars?key=[redacted]"}
    events = b"".join(path.read_bytes() for path in audit.directory.glob("*.json"))
    assert KEY.encode() not in events
    assert audit.read_all()[-1].data["credentials"] == ["apiKey"]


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
        options["secrets_lease"] = _lease("secrets.use", {"credentials": ["token"],
                                                          "domains": ["fx.example.com"]})
    elif case == "undeclared key":
        credentials = ("other",)
    elif case == "other host":
        url = "https://api.example.com/v1/bars"
    elif case == "nothing saved":
        options["saved"] = {}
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
        assert [item["id"] for item in status["sources"]] == ["twelvedata"]
        assert status["pluginSources"] == [{
            "id": SOURCE, "pluginId": PLUGIN, "exchange": "keyed-fx", "name": "Keyed FX",
            "registered": True, "quotas": {"ratePerMinute": 120, "realtimeSymbols": 2},
            "fields": [{"id": "apiKey", "label": "API key", "saved": False, "savedHint": None,
                        "savedAtMs": None, "savedError": None, "active": None, "activeHint": None}],
        }]
        with pytest.raises(DataSourceCredentialError, match="CREDENTIAL_VALUE_INVALID"):
            owner.save(SOURCE, "apiKey", "short")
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
        gate = provider._quota_gate
        real_run = gate.run

        async def observed(callback):
            async def inside():
                sidecar.inside_quota = True
                try:
                    return await callback()
                finally:
                    sidecar.inside_quota = False
            return await real_run(inside)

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
            ("symbols.list", True), ("history.read", True),
            ("stream.open", True), ("stream.close", False),
        ]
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
        assert parse_qs(urlsplit(sent.target).query) == {
            "symbol": ["EURUSD"], "interval": ["1m"], "limit": ["3"],
            "start": [str(MONDAY_MS)], "end": [str(MONDAY_MS + 2 * MINUTE_MS)],
        }
        events = b"".join(path.read_bytes() for path in (root / "audit-v2" / "events").glob("*.json"))
        assert KEY.encode() not in events
    finally:
        await platform.stop()
        registry.unregister("keyed-fx")
