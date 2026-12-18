"""The JSONL sidecar transport every plugin sidecar runs on.

Unified entries, providers and script runtimes talk to their sidecars through
``PlatformV2Transport``. These tests drive it directly against a fault-injectable
sidecar: framing, limits, generations, Host calls, cancellation and stderr.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from candlescope_plugin_sdk.platform_v2 import (
    CONTROL_TRANSPORT_V1,
    HOST_API_V1,
    PLUGIN_PROTOCOL_V2,
    ActivationRequest,
    CapabilityGrant,
    HandshakeRequest,
    HostCallRequest,
    InvokeRequest,
    RequestContext,
)
from candlescope_plugin_sdk.platform_v2.constants import (
    METHOD_ACTIVATE,
    METHOD_DEACTIVATE,
    METHOD_DESCRIBE,
    METHOD_HANDSHAKE,
    METHOD_HEALTH_CHECK,
    METHOD_INVOKE,
    METHOD_PREPARE_UPGRADE,
    METHOD_SHUTDOWN,
)

from app.plugins.host import (
    PlatformHostRemoteError,
    PlatformHostRequestError,
    PlatformHostTransportError,
    PlatformV2Transport,
    SidecarProcessSpec,
)


FIXTURE_DIRECTORY = Path(__file__).parent / "fixtures" / "plugin_platform_v2"
FAKE_PLATFORM = FIXTURE_DIRECTORY / "fake_platform_sidecar.py"
HELLO_PLUGIN = "candlescope.hello-command"
HELLO_ID = "hello"
HOST_CALL_PLUGIN = "candlescope.host-call"
HOST_CALL_ID = "hello"
NOTIFY = CapabilityGrant(handle="cap-notify", permission_id="notifications.show")
TIMEOUT = 2.0

HostCall = Callable[[HostCallRequest], Awaitable[dict[str, Any]]]


def _spec(mode: str, **overrides: object) -> SidecarProcessSpec:
    values: dict[str, object] = {
        "identity": f"{HELLO_PLUGIN}:main",
        "executable": Path(sys.executable).resolve(),
        "arguments": ("-u", str(FAKE_PLATFORM), mode),
        "working_directory": FIXTURE_DIRECTORY,
    }
    values.update(overrides)
    return SidecarProcessSpec(**values)


def _transport(
    mode: str = "good",
    *,
    host_call_handler: HostCall | None = None,
    max_in_flight: int = 32,
    max_host_calls: int = 8,
    **spec: object,
) -> PlatformV2Transport:
    plugin_id = HOST_CALL_PLUGIN if mode.startswith("host-call") else HELLO_PLUGIN
    return PlatformV2Transport(
        _spec(mode, identity=f"{plugin_id}:main", **spec),
        plugin_id=plugin_id,
        entrypoint_id="main",
        host_call_handler=host_call_handler,
        max_in_flight=max_in_flight,
        max_host_calls=max_host_calls,
    )


async def _handshake(
    transport: PlatformV2Transport, *, host_apis: tuple[str, ...] = ()
) -> None:
    await transport.start()
    request = HandshakeRequest(
        protocols=(PLUGIN_PROTOCOL_V2,),
        host_name="CandleScope",
        host_version="0.4.0",
        entrypoint_id="main",
        host_apis=host_apis,
        transports=(CONTROL_TRANSPORT_V1,),
    )
    await transport.request(
        METHOD_HANDSHAKE, request.to_wire(), generation=0, timeout=TIMEOUT
    )
    await transport.request(METHOD_DESCRIBE, {}, generation=0, timeout=TIMEOUT)


async def _activate(
    transport: PlatformV2Transport,
    generation: int,
    capabilities: tuple[CapabilityGrant, ...] = (),
) -> None:
    transport.set_active_generation(generation)
    activation = ActivationRequest(f"instance-{generation}", generation, capabilities)
    result = await transport.request(
        METHOD_ACTIVATE, activation.to_wire(), generation=generation, timeout=TIMEOUT
    )
    assert result == {
        "ok": True,
        "instanceId": f"instance-{generation}",
        "generation": generation,
    }


async def _deactivate(transport: PlatformV2Transport, generation: int) -> None:
    transport.set_active_generation(0)
    await transport.request(
        METHOD_DEACTIVATE,
        {"reason": "test"},
        generation=generation,
        timeout=TIMEOUT,
    )


@contextlib.asynccontextmanager
async def _session(
    mode: str = "good",
    *,
    capabilities: tuple[CapabilityGrant, ...] = (),
    **options: Any,
) -> AsyncIterator[PlatformV2Transport]:
    transport = _transport(mode, **options)
    try:
        await _handshake(
            transport,
            host_apis=(HOST_API_V1,) if mode.startswith("host-call") else (),
        )
        await _activate(transport, 1, capabilities)
        yield transport
    finally:
        await transport.close()


async def _invoke(
    transport: PlatformV2Transport,
    contribution_id: str,
    input_value: dict[str, Any],
    *,
    trace_id: str,
    generation: int = 1,
    timeout: float = TIMEOUT,
) -> dict[str, Any]:
    context = RequestContext(
        contribution_id=contribution_id,
        user_action=True,
        generation=generation,
        trace_id=trace_id,
    )
    return await transport.request(
        METHOD_INVOKE,
        InvokeRequest(contribution_id, input_value, context).to_wire(),
        generation=generation,
        timeout=timeout,
    )


async def _until(condition: Callable[[], bool], what: str) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{what} did not happen")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("arguments", "not-a-tuple"),
        ("max_message_bytes", 1024.5),
        ("max_stderr_bytes", True),
        ("max_processes", True),
        ("trust_level", "internet-trusted"),
        ("failure_classifier", "unknown"),
        ("terminate_on_cancel", "yes"),
    ],
)
def test_sidecar_process_spec_rejects_ambiguous_runtime_values(
    field: str, value: object
) -> None:
    with pytest.raises(ValueError):
        _spec("good", **{field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_in_flight", True),
        ("max_in_flight", 0),
        ("max_host_calls", True),
        ("max_host_calls", 33),
    ],
)
def test_transport_limits_reject_ambiguous_values(field: str, value: object) -> None:
    with pytest.raises(ValueError):
        _transport(**{field: value})


def test_untrusted_sidecar_requires_an_os_sandbox_policy() -> None:
    with pytest.raises(ValueError, match="OS sandbox"):
        _spec("good", trust_level="untrusted")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("crash-start", "PLUGIN_PLATFORM_EXITED"),
        ("stdout-pollution", "PLUGIN_PLATFORM_RESPONSE_INVALID_JSON"),
        ("invalid-utf8", "PLUGIN_PLATFORM_RESPONSE_INVALID_JSON"),
        ("oversize", "PLUGIN_PLATFORM_RESPONSE_TOO_LARGE"),
        ("duplicate-key", "PLUGIN_PLATFORM_RESPONSE_INVALID_JSON"),
        ("wrong-id", "PLUGIN_PLATFORM_PROTOCOL_VIOLATION"),
    ],
)
async def test_startup_process_and_wire_faults_fail_closed(
    mode: str, code: str
) -> None:
    transport = _transport(mode, max_message_bytes=1024)
    try:
        with pytest.raises(PlatformHostTransportError) as captured:
            await _handshake(transport)
        assert captured.value.code == code
        assert transport.fatal_error is not None
        assert transport.fatal_error.code == code
        with pytest.raises(PlatformHostTransportError) as after:
            await transport.request(
                METHOD_HEALTH_CHECK, {}, generation=0, timeout=TIMEOUT
            )
        assert after.value.code == code
    finally:
        await transport.close()


@pytest.mark.anyio
async def test_plugin_business_rejection_reaches_the_caller_and_keeps_the_session() -> None:
    # The SDK hello plugin rejects an empty name as a contract error: the Host
    # passes that code through as a remote error, not a transport failure, and
    # the same session serves the next valid invoke.
    async with _session() as transport:
        with pytest.raises(PlatformHostRemoteError) as rejected:
            await _invoke(transport, HELLO_ID, {"name": ""}, trace_id="business-error")
        assert rejected.value.details["remoteCode"] == "INVALID_CONTRACT"
        assert not isinstance(rejected.value, PlatformHostTransportError)
        assert transport.fatal_error is None
        again = await _invoke(
            transport, HELLO_ID, {"name": "again"}, trace_id="business-after"
        )
        assert again["message"] == "Hello, again!"


@pytest.mark.anyio
async def test_oversized_outbound_request_is_never_written_and_fails_closed() -> None:
    # The Host encodes each frame against its message limit before writing. A
    # request over the limit never reaches the plugin and publishes no result;
    # the session ends, so a later invoke cannot run on it.
    async with _session(max_message_bytes=16 * 1024) as transport:
        small = await _invoke(
            transport, HELLO_ID, {"name": "small"}, trace_id="oversize-before"
        )
        assert small["message"] == "Hello, small!"
        written = transport.snapshot()["requests"]
        with pytest.raises(PlatformHostTransportError) as captured:
            await _invoke(
                transport,
                HELLO_ID,
                {"name": "x" * (32 * 1024)},
                trace_id="oversize-request",
            )
        assert captured.value.code == "PLUGIN_PLATFORM_WRITE_FAILED"
        assert captured.value.details == {"cause": "MESSAGE_TOO_LARGE"}
        assert transport.fatal_error is not None
        assert transport.snapshot()["pending"] == 0
        with pytest.raises(PlatformHostTransportError) as after:
            await _invoke(transport, HELLO_ID, {"name": "after"}, trace_id="after")
        assert after.value.code == "PLUGIN_PLATFORM_WRITE_FAILED"
        assert transport.snapshot()["requests"] == written + 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("hang-invoke", "PLUGIN_PLATFORM_TIMEOUT"),
        ("crash-invoke", "PLUGIN_PLATFORM_EXITED"),
        ("stale-invoke", "PLUGIN_PLATFORM_PROTOCOL_VIOLATION"),
    ],
)
async def test_active_transport_faults_never_publish_a_business_result(
    mode: str,
    code: str,
) -> None:
    async with _session(mode) as transport:
        with pytest.raises(PlatformHostTransportError) as captured:
            await _invoke(
                transport,
                HELLO_ID,
                {"name": "must not publish"},
                trace_id=f"fault-{mode}",
                timeout=0.5,
            )
        assert captured.value.code == code
        assert transport.fatal_error is not None
        with pytest.raises(PlatformHostTransportError):
            await _invoke(transport, HELLO_ID, {}, trace_id=f"after-{mode}")


@pytest.mark.anyio
async def test_a_late_response_to_a_cancelled_request_is_counted_not_delivered() -> None:
    # The sidecar holds the invoke response until it is deactivated. The caller
    # gives up first; the response that arrives afterwards matches no pending
    # request, so it is counted and dropped instead of failing the session.
    async with _session("late-success-after-deactivate") as transport:
        pending = asyncio.create_task(
            _invoke(transport, HELLO_ID, {"name": "late"}, trace_id="late-response")
        )
        await _until(lambda: transport.snapshot()["pending"] == 1, "invoke pending")
        pending.cancel()
        outcome = await asyncio.gather(pending, return_exceptions=True)
        assert isinstance(outcome[0], asyncio.CancelledError)

        await _deactivate(transport, 1)
        await _until(
            lambda: transport.snapshot()["lateResponses"] == 1, "late response"
        )
        assert transport.fatal_error is None
        assert transport.snapshot()["pending"] == 0


@pytest.mark.anyio
async def test_lifecycle_requests_quiesce_deactivate_and_shut_down() -> None:
    # prepareUpgrade quiesces the sidecar: the deferred invoke it still held is
    # answered as cancelled. Then deactivate and shutdown, and the process ends
    # without failing the transport.
    async with _session() as transport:
        deferred = asyncio.create_task(
            _invoke(
                transport, HELLO_ID, {"name": "held", "defer": True}, trace_id="held"
            )
        )
        await _until(lambda: transport.snapshot()["pending"] == 1, "deferred invoke")
        upgrade = await transport.request(
            METHOD_PREPARE_UPGRADE, {}, generation=1, timeout=TIMEOUT
        )
        assert upgrade == {"ok": True}
        outcome = await asyncio.gather(deferred, return_exceptions=True)
        assert isinstance(outcome[0], PlatformHostRemoteError)
        assert outcome[0].details["remoteCode"] == "REQUEST_CANCELLED"

        await _deactivate(transport, 1)
        transport.expect_process_exit()
        shutdown = await transport.request(
            METHOD_SHUTDOWN, {}, generation=0, timeout=TIMEOUT
        )
        assert shutdown == {"ok": True}
        await _until(lambda: transport.snapshot()["pid"] is None, "sidecar exit")
        assert transport.fatal_error is None


@pytest.mark.anyio
async def test_bidirectional_host_call_supports_reentrant_host_requests() -> None:
    holder: dict[str, PlatformV2Transport] = {}

    async def handler(call: HostCallRequest) -> dict[str, Any]:
        assert call.method == "notifications.show"
        assert call.capability_handle == "cap-notify"
        health = await holder["transport"].request(
            METHOD_HEALTH_CHECK, {}, generation=1, timeout=TIMEOUT
        )
        return {"shown": True, "health": health["status"]}

    async with _session(
        "host-call", host_call_handler=handler, capabilities=(NOTIFY,)
    ) as transport:
        holder["transport"] = transport
        result = await _invoke(transport, HOST_CALL_ID, {}, trace_id="reentrant")
        assert result == {
            "notified": True,
            "receipt": {"shown": True, "health": "ready"},
            "token": "notify:reentrant",
        }
        assert transport.snapshot()["hostCalls"] == 1


@pytest.mark.anyio
async def test_a_host_call_without_a_handler_is_refused_and_keeps_the_session() -> None:
    # The sidecar holds a granted handle and sends the host.call; with no handler
    # the transport itself refuses it, and the plugin sees the refusal.
    async with _session("host-call", capabilities=(NOTIFY,)) as transport:
        result = await _invoke(transport, HOST_CALL_ID, {}, trace_id="no-handler")
        assert result == {
            "notified": False,
            "error": "CAPABILITY_HANDLE_INVALID",
            "token": "notify:no-handler",
        }
        assert transport.snapshot()["hostCalls"] == 1
        assert transport.fatal_error is None
        assert await transport.request(
            METHOD_HEALTH_CHECK, {}, generation=1, timeout=TIMEOUT
        ) == {"status": "ready"}


@pytest.mark.anyio
async def test_a_host_call_chain_runs_sequentially_in_one_invocation() -> None:
    calls: list[HostCallRequest] = []

    async def handler(call: HostCallRequest) -> dict[str, Any]:
        calls.append(call)
        return {"shown": True, "call": len(calls)}

    async with _session(
        "host-call-chain", host_call_handler=handler, capabilities=(NOTIFY,)
    ) as transport:
        result = await _invoke(transport, HOST_CALL_ID, {}, trace_id="sequence")
        assert result == {
            "notified": True,
            "receipt": {"shown": True, "call": 2},
            "token": "notify:sequence:chain",
        }
        assert len(calls) == 2
        assert calls[0].request_context == calls[1].request_context
        assert transport.snapshot()["hostCalls"] == 2


@pytest.mark.anyio
async def test_a_reused_host_call_id_fails_the_session() -> None:
    # The sidecar sends the same host.call twice while the first is still in
    # flight. The transport closes the session instead of answering twice.
    async def handler(call: HostCallRequest) -> dict[str, Any]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with _session(
        "host-call-duplicate-id", host_call_handler=handler, capabilities=(NOTIFY,)
    ) as transport:
        with pytest.raises(PlatformHostTransportError) as reused:
            await _invoke(transport, HOST_CALL_ID, {}, trace_id="duplicate-id")
        assert reused.value.code == "PLUGIN_PLATFORM_PROTOCOL_VIOLATION"
        assert set(reused.value.details) == {"requestId"}


@pytest.mark.anyio
async def test_a_host_call_result_is_dropped_once_its_generation_ends() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(call: HostCallRequest) -> dict[str, Any]:
        entered.set()
        await release.wait()
        return {"sensitiveReceipt": "must-not-cross-revocation"}

    async with _session(
        "host-call", host_call_handler=handler, capabilities=(NOTIFY,)
    ) as transport:
        pending = asyncio.create_task(
            _invoke(transport, HOST_CALL_ID, {}, trace_id="revoked")
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=TIMEOUT)
            await _deactivate(transport, 1)
            outcome = await asyncio.gather(pending, return_exceptions=True)
            assert isinstance(outcome[0], PlatformHostRemoteError)

            release.set()
            await _until(
                lambda: transport.snapshot()["hostCallsPending"] == 0,
                "revoked Host call settling",
            )
            assert transport.fatal_error is None

            await _activate(transport, 2, (NOTIFY,))
            result = await _invoke(
                transport, HOST_CALL_ID, {}, trace_id="reactivated", generation=2
            )
            assert result["notified"] is True
            assert result["receipt"] == {"sensitiveReceipt": "must-not-cross-revocation"}
        finally:
            release.set()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.anyio
async def test_close_cancels_a_pending_host_call_without_deadlock() -> None:
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def handler(call: HostCallRequest) -> dict[str, Any]:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    transport = _transport("host-call", host_call_handler=handler)
    await _handshake(transport, host_apis=(HOST_API_V1,))
    await _activate(transport, 1, (NOTIFY,))
    pending = asyncio.create_task(
        _invoke(transport, HOST_CALL_ID, {}, trace_id="close-host-call")
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=TIMEOUT)
        await asyncio.wait_for(transport.close(), timeout=TIMEOUT)
        outcome = await asyncio.gather(pending, return_exceptions=True)
        assert isinstance(outcome[0], PlatformHostTransportError)
        assert outcome[0].code == "PLUGIN_PLATFORM_SESSION_CLOSED"
        assert cancelled.is_set()
        assert transport.snapshot()["pid"] is None
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await transport.close()


@pytest.mark.anyio
async def test_concurrent_requests_share_one_reader_without_response_cross_talk() -> (
    None
):
    async with _session() as transport:
        results = await asyncio.gather(
            *(
                _invoke(
                    transport,
                    HELLO_ID,
                    {"name": f"request-{index}"},
                    trace_id=f"concurrent-{index}",
                )
                for index in range(24)
            )
        )
        assert [item["message"] for item in results] == [
            f"Hello, request-{index}!" for index in range(24)
        ]
        assert transport.snapshot()["pending"] == 0


@pytest.mark.anyio
async def test_host_call_limit_fails_the_session_without_spawning_rejection_queue() -> (
    None
):
    entered = asyncio.Event()

    async def handler(call: HostCallRequest) -> dict[str, Any]:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with _session(
        "host-call",
        host_call_handler=handler,
        capabilities=(NOTIFY,),
        max_in_flight=4,
        max_host_calls=1,
    ) as transport:
        first = asyncio.create_task(
            _invoke(transport, HOST_CALL_ID, {}, trace_id="limit-first")
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=TIMEOUT)
            with pytest.raises(PlatformHostTransportError) as overflow:
                await _invoke(transport, HOST_CALL_ID, {}, trace_id="limit-second")
            assert overflow.value.code == "PLUGIN_PLATFORM_PROTOCOL_VIOLATION"
            assert overflow.value.details == {"maxHostCalls": 1}
            outcome = await asyncio.gather(first, return_exceptions=True)
            assert isinstance(outcome[0], PlatformHostTransportError)
            assert transport.snapshot()["hostCalls"] == 1
        finally:
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)


@pytest.mark.anyio
async def test_in_flight_capacity_fails_fast_without_an_unbounded_waiter_queue() -> (
    None
):
    async with _session(max_in_flight=2, max_host_calls=2) as transport:
        pending = [
            asyncio.create_task(
                _invoke(
                    transport,
                    HELLO_ID,
                    {"name": f"pending-{index}", "defer": True},
                    trace_id=f"capacity-{index}",
                )
            )
            for index in range(2)
        ]
        try:
            await _until(
                lambda: transport.snapshot()["pending"] == 2, "in-flight capacity"
            )
            with pytest.raises(PlatformHostRequestError) as full:
                await _invoke(transport, HELLO_ID, {}, trace_id="capacity-overflow")
            assert full.value.code == "PLUGIN_PLATFORM_IN_FLIGHT_LIMIT"
            assert transport.fatal_error is None
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.anyio
async def test_stderr_is_bounded_and_ambient_secrets_do_not_cross_process_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The probe exits with code 97 when it can see the Host's secret.
    monkeypatch.setenv("CANDLESCOPE_TEST_SECRET", "must-not-cross-boundary")
    async with _session("environment-probe") as probe:
        assert probe.fatal_error is None

    flood = _transport("stderr-flood", max_stderr_bytes=1024)
    try:
        with pytest.raises(PlatformHostTransportError) as overflow:
            await _handshake(flood)
        assert overflow.value.code == "PLUGIN_PLATFORM_STDERR_LIMIT_EXCEEDED"
        tail = flood.snapshot(include_stderr=True)["stderrTail"]
        assert len(tail.encode("utf-8")) <= 1024
        assert set(tail) <= {"S"}
        assert "stderrTail" not in flood.snapshot()
    finally:
        await flood.close()

    crashed = _transport("stderr-crash-start", max_stderr_bytes=1024)
    try:
        with pytest.raises(PlatformHostTransportError):
            await _handshake(crashed)
        tail = crashed.snapshot(include_stderr=True)["stderrTail"]
        assert 0 < len(tail.encode("utf-8")) <= 1024
    finally:
        await crashed.close()
