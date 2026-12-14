from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from candlescope_plugin_sdk import (
    FEATURE_BATCH_EXECUTION_V1,
    FEATURE_RENDER_LINE_SERIES_V1,
    Bar,
    ExecuteBatchRequest,
    ExecuteBatchResult,
    LanguageDescriptor,
    LinePoint,
    LineSeries,
    RenderOutput,
    RuntimeDescriptor,
)

from app.indicator.runtime_routes import (
    IndicatorRuntimeRoute,
    IndicatorRuntimeRoutes,
)
from app.indicator.runtime_service import (
    IndicatorRuntimeRequest,
    IndicatorRuntimeService,
    build_indicator_runtime_service_from_environment,
)
from app.plugins.host.errors import PlatformHostTransportError
from app.plugins.lifecycle.store import LifecycleError


def _descriptor(
    *,
    languages: tuple[str, ...] = ("fixture",),
    features: tuple[str, ...] = (
        FEATURE_BATCH_EXECUTION_V1,
        FEATURE_RENDER_LINE_SERIES_V1,
    ),
) -> RuntimeDescriptor:
    return RuntimeDescriptor(
        id="fixture.runtime",
        name="Fixture Test Runtime",
        version="1.0.0",
        package="fixture-test-runtime",
        languages=tuple(
            LanguageDescriptor(id=item, name=item.title()) for item in languages
        ),
        features=features,
        required_host_features=(),
    )


def _result(value: float = 2.0) -> ExecuteBatchResult:
    return ExecuteBatchResult(
        ok=True,
        output=RenderOutput(
            series=(
                LineSeries(
                    id="value",
                    title="Value",
                    points=(LinePoint(time=1, value=value),),
                ),
            ),
        ),
    )


@dataclass
class _Host:
    runtime_descriptor: RuntimeDescriptor = field(default_factory=_descriptor)
    result: ExecuteBatchResult = field(default_factory=_result)
    error: Exception | None = None
    descriptor_error: Exception | None = None
    requests: list[tuple[str, ExecuteBatchRequest]] = field(default_factory=list)

    async def descriptor(self, runtime_id: str) -> RuntimeDescriptor:
        assert runtime_id == "fixture.runtime"
        if self.descriptor_error is not None:
            raise self.descriptor_error
        return self.runtime_descriptor

    async def execute_batch(
        self,
        runtime_id: str,
        request: ExecuteBatchRequest,
        *,
        complete_output: bool = False,
    ) -> ExecuteBatchResult:
        self.requests.append((runtime_id, request))
        if self.error is not None:
            raise self.error
        return self.result


def _routes() -> IndicatorRuntimeRoutes:
    return IndicatorRuntimeRoutes(
        (
            IndicatorRuntimeRoute(
                language="fixture",
                mode="sidecar",
                runtime_id="fixture.runtime",
            ),
        )
    )


def _request(*, transport: str = "http.compute") -> IndicatorRuntimeRequest:
    return IndicatorRuntimeRequest(
        language="fixture",
        source="plot(close)",
        exchange="binance",
        market_type="spot",
        symbol="BTCUSDT",
        interval="1m",
        bars=(
            {
                "time": 1,
                "open": 1,
                "high": 2,
                "low": 0.5,
                "close": 1.5,
                "volume": 10,
                "is_closed": False,
            },
        ),
        params={"length": 2},
        options={"securityMode": "safe"},
        transport=transport,
    )


def test_diagnostics_do_not_expose_the_route_file_path(tmp_path: Path) -> None:
    routes = IndicatorRuntimeRoutes(
        (IndicatorRuntimeRoute(language="fixture", mode="sidecar", runtime_id="fixture.runtime"),),
        source=tmp_path / "private" / "routes.json",
    )

    snapshot = IndicatorRuntimeService(routes).snapshot()

    assert snapshot["source"] == "configured-file"
    assert str(tmp_path) not in str(snapshot)


@pytest.mark.anyio
async def test_sidecar_route_sends_the_typed_request() -> None:
    host = _Host()
    service = IndicatorRuntimeService(_routes(), host=host)

    actual = await service.execute(
        _request(),
        adapt_sidecar=lambda result: {
            "ok": result.ok,
            "backend": "sidecar",
        },
    )

    assert actual == {"ok": True, "backend": "sidecar"}
    runtime_id, request = host.requests[0]
    assert runtime_id == "fixture.runtime"
    assert request.context.to_wire() == {
        "exchange": "binance",
        "marketType": "spot",
        "symbol": "BTCUSDT",
        "interval": "1m",
    }
    assert request.bars == (Bar(1, 1, 2, 0.5, 1.5, 10, is_closed=False),)
    assert request.params == {"length": 2}
    assert request.options == {"securityMode": "safe"}
    assert service.snapshot()["counts"] == {"sidecar": 1, "sidecarErrors": 0}


@pytest.mark.anyio
async def test_sidecar_failure_is_public_and_does_not_fallback() -> None:
    host = _Host(
        error=PlatformHostTransportError(
            code="PLUGIN_REQUEST_TIMEOUT",
            message="secret process detail",
            plugin_id="fixture.runtime",
        )
    )
    service = IndicatorRuntimeService(_routes(), host=host)

    payload = await service.execute(
        _request(),
        adapt_sidecar=lambda result: {"ok": result.ok},
    )

    assert payload["ok"] is False
    assert payload["code"] == "INDICATOR_RUNTIME_UNAVAILABLE"
    assert "secret process detail" not in str(payload)
    snapshot = service.snapshot()
    assert snapshot["counts"]["sidecarErrors"] == 1
    # Diagnostics keep the host's stable code, never its message, the source or bars.
    assert snapshot["recent"][-1]["causeCode"] == "PLUGIN_REQUEST_TIMEOUT"
    assert "secret process detail" not in str(snapshot)
    assert "source" not in snapshot["recent"][-1]
    assert "bars" not in snapshot["recent"][-1]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "descriptor, cause_code",
    [
        (_descriptor(languages=("pine",)), "INDICATOR_RUNTIME_LANGUAGE_UNDECLARED"),
        (
            _descriptor(features=(FEATURE_BATCH_EXECUTION_V1,)),
            "INDICATOR_RUNTIME_FEATURES_MISSING",
        ),
    ],
)
async def test_route_descriptor_mismatch_is_unavailable_before_execution(
    descriptor: RuntimeDescriptor,
    cause_code: str,
) -> None:
    host = _Host(runtime_descriptor=descriptor)
    service = IndicatorRuntimeService(_routes(), host=host)
    await service.start()
    snapshot = service.snapshot()
    assert snapshot["started"] is True
    assert snapshot["unavailable"] == [
        {
            "language": "fixture",
            "runtimeId": "fixture.runtime",
            "causeCode": cause_code,
        }
    ]
    catalog = await service.public_catalog()
    assert catalog["languages"][0]["available"] is False
    assert catalog["runtimes"] == []

    payload = await service.execute(
        _request(),
        adapt_sidecar=lambda result: {"ok": result.ok, "backend": "sidecar"},
    )
    assert payload["ok"] is False
    assert payload["code"] == "INDICATOR_RUNTIME_UNAVAILABLE"
    assert host.requests == []


@pytest.mark.anyio
async def test_public_catalog_is_descriptor_and_route_driven() -> None:
    descriptor = RuntimeDescriptor(
        id="fixture.runtime",
        name="Community Multi Runtime",
        version="1.2.3",
        package="community-multi-runtime",
        languages=(
            LanguageDescriptor(
                id="fixture",
                name="Fixture",
                extensions=(".fixture",),
                aliases=("fixture",),
            ),
            LanguageDescriptor(
                id="community-lang",
                name="Community Lang",
                extensions=(".community",),
                aliases=("community",),
            ),
        ),
        features=(
            FEATURE_BATCH_EXECUTION_V1,
            FEATURE_RENDER_LINE_SERIES_V1,
        ),
        required_host_features=(FEATURE_BATCH_EXECUTION_V1,),
        meta={"ui": {"languages": {"community-lang": {"monacoLanguage": "plaintext"}}}},
    )
    routes = IndicatorRuntimeRoutes(
        (
            IndicatorRuntimeRoute(
                language="fixture",
                mode="sidecar",
                runtime_id="fixture.runtime",
            ),
            IndicatorRuntimeRoute(
                language="community-lang",
                mode="sidecar",
                runtime_id="fixture.runtime",
            ),
        )
    )
    service = IndicatorRuntimeService(routes, host=_Host(runtime_descriptor=descriptor))

    catalog = await service.public_catalog()

    assert catalog == {
        "schemaVersion": 1,
        "defaultLanguage": "pine",
        "languages": [
            {
                "id": "fixture",
                "name": "Fixture",
                "extensions": [".fixture"],
                "aliases": ["fixture"],
                "runtimeId": "fixture.runtime",
                "routeMode": "sidecar",
                "available": True,
                "features": [
                    FEATURE_BATCH_EXECUTION_V1,
                    FEATURE_RENDER_LINE_SERIES_V1,
                ],
            },
            {
                "id": "community-lang",
                "name": "Community Lang",
                "extensions": [".community"],
                "aliases": ["community"],
                "runtimeId": "fixture.runtime",
                "routeMode": "sidecar",
                "available": True,
                "features": [
                    FEATURE_BATCH_EXECUTION_V1,
                    FEATURE_RENDER_LINE_SERIES_V1,
                ],
            },
        ],
        "runtimes": [descriptor.to_wire()],
    }
    assert "source" not in str(catalog)
    assert "command" not in str(catalog)
    assert "pid" not in str(catalog)


@pytest.mark.anyio
async def test_unregistered_sidecar_does_not_block_startup() -> None:
    # What ScriptRuntimeHost raises when the package is not installed or enabled.
    missing = LifecycleError("Enable or restore the unified fixture package")
    service = IndicatorRuntimeService(
        _routes(),
        host=_Host(descriptor_error=missing, error=missing),
    )

    await service.start()
    catalog = service.compatibility_source_catalog()

    assert catalog["languages"] == [
        {
            "id": "fixture",
            "name": "fixture",
            "extensions": [],
            "aliases": [],
            "runtimeId": "fixture.runtime",
            "routeMode": "sidecar",
            "available": False,
            "features": [],
        }
    ]
    assert catalog["runtimes"] == []

    payload = await service.execute(
        _request(),
        adapt_sidecar=lambda result: {"ok": result.ok},
    )
    assert payload["ok"] is False
    assert payload["code"] == "INDICATOR_RUNTIME_UNAVAILABLE"


@pytest.mark.anyio
async def test_public_catalog_sanitizes_plugin_host_start_failure() -> None:
    service = IndicatorRuntimeService(
        _routes(),
        host=_Host(
            descriptor_error=PlatformHostTransportError(
                code="PLUGIN_PROCESS_EXITED",
                message="private stderr and executable path",
                plugin_id="fixture.runtime",
            )
        ),
    )

    catalog = await service.public_catalog()

    assert catalog["languages"] == [
        {
            "id": "fixture",
            "name": "fixture",
            "extensions": [],
            "aliases": [],
            "runtimeId": "fixture.runtime",
            "routeMode": "sidecar",
            "available": False,
            "features": [],
        }
    ]
    assert catalog["runtimes"] == []
    assert "private stderr" not in str(catalog)
    assert "executable path" not in str(catalog)


def test_product_runtime_service_routes_every_language_to_a_sidecar(
    tmp_path: Path,
) -> None:
    service = build_indicator_runtime_service_from_environment(
        host=_Host(),
        environ={"CANDLE_DATA_DIR": str(tmp_path)},
    )

    assert {route.mode for route in service.routes.routes} == {"sidecar"}
    assert service.route_for("pine").runtime_id == "candlescope.pine-compat"
    assert set(service.snapshot()["counts"]) == {"sidecar", "sidecarErrors"}


@pytest.mark.anyio
async def test_missing_plugin_host_starts_degraded_and_keeps_sidecar_fail_closed() -> None:
    service = IndicatorRuntimeService(_routes(), host=None)
    await service.start()
    catalog = await service.public_catalog()
    assert catalog["languages"][0]["available"] is False
    assert service.snapshot()["unavailable"][0]["causeCode"] == "PLUGIN_HOST_UNAVAILABLE"

    payload = await service.execute(
        _request(),
        adapt_sidecar=lambda result: {"ok": True},
    )
    assert payload["ok"] is False
    assert payload["code"] == "INDICATOR_RUNTIME_UNAVAILABLE"
