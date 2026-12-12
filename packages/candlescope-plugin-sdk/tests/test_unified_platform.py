"""A Platform v2 plugin served as a unified sidecar entry (ADR-PLUGIN-001 P3)."""

from __future__ import annotations

from candlescope_plugin_sdk.platform_v2 import ProviderStreamDescriptor
from candlescope_plugin_sdk.platform_v2.examples.keyed_fx_provider import KeyedFxProviderPlugin
from candlescope_plugin_sdk.platform_v2.examples.mock_fx_provider import MockFxProviderPlugin
from candlescope_plugin_sdk.platform_v2.server import PlatformJsonLineServer
from candlescope_plugin_sdk.unified.platform import PROTOCOL, UnifiedPlatformDispatcher

IDENTITY = {
    "pluginId": "candlescope.mock-fx-provider",
    "version": "0.1.0",
    "packageSha256": "sha256:" + "a" * 64,
    "generation": 3,
    "entryId": "provider",
    "instanceId": "b" * 32,
}


def server(plugin):
    value = PlatformJsonLineServer(plugin)
    value.dispatcher = UnifiedPlatformDispatcher(plugin)
    return value


def frame(method, params, *, ident=1, generation=3):
    return {"jsonrpc": "2.0", "id": ident, "method": method, "generation": generation, "params": params}


def activate(capabilities=None, **changes):
    params = {"protocol": PROTOCOL, "identity": dict(IDENTITY), "storage": "/tmp/storage"}
    if capabilities is not None:
        params["capabilities"] = capabilities
    params.update(changes)
    return params


def test_the_unified_activate_replaces_the_handshake_and_names_the_identity():
    host = server(MockFxProviderPlugin())
    [early] = host.handle_message(frame("invoke", {}))
    assert early["error"]["data"]["code"] == "ACTIVATION_REQUIRED"
    [reply] = host.handle_message(frame("activate", activate([])))
    assert reply["result"] == {"protocol": PROTOCOL, "identity": IDENTITY}
    [again] = host.handle_message(frame("activate", activate([]), ident=2))
    assert again["error"]["data"]["code"] == "ACTIVATION_STATE_INVALID"
    # Contributions are invoked with the Platform v2 invoke frame.
    [listed] = host.handle_message(frame("invoke", {
        "contributionId": "symbols",
        "input": {"operation": "symbols.list", "marketType": "forex", "limit": 10},
        "requestContext": {"contributionId": "symbols", "userAction": False, "generation": 3,
                           "traceId": "trace"},
    }, ident=3))
    assert [row["symbol"] for row in listed["result"]["symbols"]][:1] == ["EURUSD"]


def test_activation_needs_the_generation_and_the_grants_the_descriptor_names():
    host = server(MockFxProviderPlugin())
    [stale] = host.handle_message(frame("activate", activate([]), generation=4))
    assert stale["error"]["data"]["code"] == "GENERATION_MISMATCH"
    [wrong] = host.handle_message(frame("activate", activate([], protocol="other")))
    assert wrong["error"]["data"]["code"] == "ACTIVATION_INVALID"
    keyed = server(KeyedFxProviderPlugin())
    [missing] = keyed.handle_message(frame("activate", activate([])))
    assert missing["error"]["data"]["code"] == "CAPABILITY_GRANTS_INVALID"
    grants = [
        {"handle": "caph_network", "permissionId": "network.connect", "scope": {}},
        {"handle": "caph_secrets", "permissionId": "secrets.use", "scope": {}},
    ]
    [reply] = keyed.handle_message(frame("activate", activate(grants)))
    assert reply["result"]["protocol"] == PROTOCOL


def test_an_entry_keeps_only_the_package_grants_its_descriptor_names():
    # The host grants a package's capabilities to each of its contribution entries.
    host = server(MockFxProviderPlugin())
    grants = [{"handle": "caph_network", "permissionId": "network.connect", "scope": {}}]
    [reply] = host.handle_message(frame("activate", activate(grants)))
    assert reply["result"]["protocol"] == PROTOCOL
    assert host.dispatcher._capabilities == {}


def test_a_host_reply_to_a_call_dropped_by_cancel_is_discarded():
    keyed = server(KeyedFxProviderPlugin())
    grants = [
        {"handle": "caph_network", "permissionId": "network.connect", "scope": {}},
        {"handle": "caph_secrets", "permissionId": "secrets.use", "scope": {}},
    ]
    keyed.handle_message(frame("activate", activate(grants)))
    descriptor = ProviderStreamDescriptor("keyed-fx", "forex", "kline", "EURUSD", "1m")
    context = {"contributionId": "market-data", "userAction": False, "generation": 3,
               "traceId": "trace"}
    [host_call] = keyed.handle_message(frame("invoke", {
        "contributionId": "market-data",
        "input": {"operation": "history.read", "descriptor": descriptor.to_wire(),
                  "startMs": 1_700_000_000_000, "endMs": 1_700_000_120_000, "limit": 3},
        "requestContext": context,
    }, ident=7))
    assert host_call["method"] == "host.call"
    # The chart closed: the host cancels while it is still answering the call.
    cancelled = keyed.handle_message(frame("cancel", {"requestId": 7}, ident=8))
    assert [item.get("result") for item in cancelled][-1] == {"cancelled": True, "requestId": 7}
    late = {"jsonrpc": "2.0", "id": host_call["id"], "generation": 3,
            "error": {"code": -32010, "message": "refused", "data": {"code": "CAPABILITY_HANDLE_INVALID"}}}
    assert keyed.handle_message(late) == ()
    # Only once: an unknown reply is still a protocol error.
    [again] = keyed.handle_message(late)
    assert again["error"]["data"]["code"] == "HOST_CALL_NOT_PENDING"


def test_late_replies_are_discarded_across_every_call_in_flight():
    from candlescope_plugin_sdk.unified.platform import UNIFIED_MAX_IN_FLIGHT

    keyed = server(KeyedFxProviderPlugin())
    grants = [
        {"handle": "caph_network", "permissionId": "network.connect", "scope": {}},
        {"handle": "caph_secrets", "permissionId": "secrets.use", "scope": {}},
    ]
    keyed.handle_message(frame("activate", activate(grants)))
    descriptor = ProviderStreamDescriptor("keyed-fx", "forex", "kline", "EURUSD", "1m")
    host_calls = []
    for index in range(UNIFIED_MAX_IN_FLIGHT):
        [host_call] = keyed.handle_message(frame("invoke", {
            "contributionId": "market-data",
            "input": {"operation": "history.read", "descriptor": descriptor.to_wire(),
                      "startMs": 1_700_000_000_000, "endMs": 1_700_000_120_000, "limit": 3},
            "requestContext": {"contributionId": "market-data", "userAction": False,
                               "generation": 3, "traceId": f"trace-{index}"},
        }, ident=1000 + index))
        host_calls.append(host_call["id"])
    # Every chart closes before the host answers any of their calls.
    for index in range(UNIFIED_MAX_IN_FLIGHT):
        keyed.handle_message(frame("cancel", {"requestId": 1000 + index}, ident=5000 + index))
    for host_call_id in host_calls:
        late = {"jsonrpc": "2.0", "id": host_call_id, "generation": 3,
                "error": {"code": -32010, "message": "refused",
                          "data": {"code": "CAPABILITY_HANDLE_INVALID"}}}
        assert keyed.handle_message(late) == ()
