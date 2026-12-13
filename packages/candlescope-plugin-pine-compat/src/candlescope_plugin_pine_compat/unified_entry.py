"""Pine entry for the unified lifecycle. The engine and render model are shared."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from candlescope_plugin_sdk import (
    KNOWN_FEATURES_V1,
    PROTOCOL_V1,
    Bar,
    ExecuteBatchRequest,
    HandshakeRequest,
    MarketContext,
    ProtocolError,
    RuntimeDispatcher,
)
from candlescope_plugin_sdk.constants import (
    METHOD_ANALYZE,
    METHOD_DESCRIBE,
    METHOD_EXECUTE_BATCH,
    METHOD_HANDSHAKE,
    METHOD_RELEASE_STREAM,
)
from candlescope_plugin_sdk.platform_v2 import RpcError
from candlescope_plugin_sdk.unified.chart import validate_chart_frame, validate_chart_result

from .runtime import PineCompatRuntimePlugin

PROTOCOL = "candlescope.unified-entry/1"
MAX_BYTES = 64 * 1024 * 1024
MAX_LINE = 64 * 1024
# Host exchange operations and the script runtime methods that serve them.
METHODS = {
    "describe": METHOD_DESCRIBE,
    "analyze": METHOD_ANALYZE,
    "calculate": METHOD_EXECUTE_BATCH,
    "release": METHOD_RELEASE_STREAM,
}


def compute_chart(engine, params):
    scope, bars, value = params["scope"], params["bars"], params["input"]
    validate_chart_frame(scope, bars)
    if not isinstance(value, dict) or set(value) != {"source", "parameters"}:
        raise ValueError("Pine chart computation requires source and parameters")
    if any(bar["volume"] is None for bar in bars):
        raise ValueError("Pine requires volume on each supplied chart bar")
    # A scoped frame is a self-contained preview. Host request.* data providers,
    # live sessions and account bindings are not available through this call.
    request = ExecuteBatchRequest(
        source=value["source"],
        context=MarketContext(
            exchange="candlescope",
            market_type="spot",
            symbol=scope["symbol"],
            interval=scope["interval"],
        ),
        bars=tuple(
            Bar(
                time=bar["openTimeMs"],
                open=bar["open"],
                high=bar["high"],
                low=bar["low"],
                close=bar["close"],
                volume=bar["volume"],
                is_closed=bar["closed"],
            )
            for bar in bars
        ),
        params=value["parameters"],
    )
    result = engine.execute_batch(request)
    if not result.ok or result.output is None:
        raise ValueError("Pine rejected the scoped chart computation")
    collections = result.output.collections
    if (
        len(result.output.series) != 1
        or result.output.series[0].series_type != "line"
        or (collections is not None and set(collections.to_wire()) - {"lines"})
    ):
        raise ValueError("Scoped point results require one Pine line without graphics")
    times = {bar["openTimeMs"] for bar in bars}
    output = {
        "points": [
            {"timeMs": point.time * 1000, "value": point.value}
            for point in result.output.series[0].points
            if point.value is not None
        ]
    }
    validate_chart_result(output, times)
    return output


def _file_operation(dispatcher, name, scratch):
    if not isinstance(name, str) or not re.fullmatch(r"[a-f0-9]{32}", name):
        raise ValueError("invalid Pine exchange id")
    with (scratch / f"{name}.input").open("rb") as source:
        raw = source.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Pine input exceeds 64 MiB")
    request = json.loads(raw)
    operation, payload = request["operation"], request["payload"]
    method = METHODS.get(operation)
    if method is None:
        raise ValueError("unsupported Pine operation")
    if not dispatcher.handshake_complete:
        # This entry is the dispatcher's only host and accepts every feature
        # Pine declares. The handshake loads the engine, as describe did.
        dispatcher.dispatch(
            METHOD_HANDSHAKE,
            HandshakeRequest(
                protocols=(PROTOCOL_V1,),
                host_name=PROTOCOL,
                host_version="1",
                host_features=KNOWN_FEATURES_V1,
            ).to_wire(),
        )
    # A live stream may send only the bars after those Pine already holds
    # (barsPatch). The dispatcher rebuilds the complete window from the held
    # bars, refuses a base it does not hold (BARS_PATCH_BASE_UNKNOWN) without
    # running Pine, and answers with barsRevision; with a matching outputPatch
    # base, Pine may answer with an output patch. Nonstandard bar axes, forming
    # bars, parameters, requested contexts and session options stay intact.
    result = dispatcher.dispatch(method, payload)
    size = 0
    with (scratch / f"{name}.output").open("xb") as output:
        for chunk in json.JSONEncoder(
            ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).iterencode(result):
            block = chunk.encode()
            size += len(block)
            if size > MAX_BYTES:
                raise ValueError("Pine output exceeds 64 MiB")
            output.write(block)
    return {"exchangeId": name, "size": size}


def rpc_error(exc):
    """The error frame for a failed request."""
    if isinstance(exc, ProtocolError):
        # Keeps the symbolic code, such as BARS_PATCH_BASE_UNKNOWN, which asks
        # the host to resend every bar.
        return RpcError(exc.rpc_code, exc.message[:1024] or exc.code, exc.code)
    return RpcError(-32000, str(exc)[:1024] or type(exc).__name__, "PINE_REQUEST_FAILED")


def main():
    engine = dispatcher = None
    context = None
    # The scratch directory is owned by this activation. The caller cannot
    # specify a path in a message, only the random name of one Host exchange.
    scratch = Path.cwd() / ".pine-exchange"
    try:
        while line := sys.stdin.buffer.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                return 2
            frame = json.loads(line)
            if frame["method"] == "cancel":
                continue
            reply = {"jsonrpc": "2.0", "id": frame["id"], "generation": frame["generation"]}
            try:
                params = frame["params"]
                if frame["method"] == "activate":
                    identity = params["identity"]
                    if (
                        context is not None
                        or params["protocol"] != PROTOCOL
                        or identity["generation"] != frame["generation"]
                    ):
                        raise ValueError("invalid Pine activation")
                    storage = Path(params["storage"])
                    engine = PineCompatRuntimePlugin(
                        journal_path=storage / "observations-v1.sqlite3"
                    )
                    dispatcher = RuntimeDispatcher(engine)
                    context = identity
                    reply["result"] = {"protocol": PROTOCOL, "identity": identity}
                elif engine is None or frame["generation"] != context["generation"]:
                    raise ValueError("Pine activation is not current")
                elif frame["method"] == "pine.exchange":
                    reply["result"] = _file_operation(dispatcher, params["exchangeId"], scratch)
                elif frame["method"] == "chart.compute":
                    reply["result"] = compute_chart(engine, params)
                else:
                    raise ValueError("unsupported unified Pine entry method")
            except Exception as exc:  # noqa: BLE001 -- return failures as protocol frames
                reply["error"] = rpc_error(exc).to_wire()
            print(json.dumps(reply, ensure_ascii=False, allow_nan=False), flush=True)
    finally:
        if engine is not None:
            engine.shutdown()
    return 0
