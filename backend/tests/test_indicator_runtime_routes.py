from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.indicator.runtime_routes import (
    INDICATOR_RUNTIME_ROUTES_ENV,
    IndicatorRuntimeRoute,
    IndicatorRuntimeRoutesError,
    IndicatorRuntimeRoutesRetiredModeError,
    default_indicator_runtime_routes_path,
    load_indicator_runtime_routes,
    load_indicator_runtime_routes_from_environment,
)
from app.indicator.custom_store import CustomIndicatorStore
from app.indicator.range_result_service import IndicatorRangeResultService


def _write(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_default_routes_offer_supported_script_languages(
    tmp_path: Path,
) -> None:
    routes = load_indicator_runtime_routes_from_environment(
        {"LOCALAPPDATA": str(tmp_path)}
    )

    assert routes.source is None
    assert routes.to_wire() == {
        "schemaVersion": 1,
        "routes": [
            {
                "language": "pine",
                "mode": "sidecar",
                "runtimeId": "candlescope.pine-compat",
            },
            {
                "language": "python",
                "mode": "sidecar",
                "runtimeId": "candlescope.python-indicator",
            },
        ],
    }
    assert (
        default_indicator_runtime_routes_path({"LOCALAPPDATA": str(tmp_path)}).name
        == "indicator-runtime-routes.json"
    )


def test_explicit_routes_support_independent_language_rollouts(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path / "routes.json",
        {
            "schemaVersion": 1,
            "routes": [
                {"language": "fixture", "mode": "sidecar", "runtimeId": "fixture.runtime"},
                {"language": "pine", "mode": "sidecar", "runtimeId": "pine.compat"},
            ],
        },
    )

    routes = load_indicator_runtime_routes_from_environment(
        {INDICATOR_RUNTIME_ROUTES_ENV: str(path)}
    )

    assert routes.source == path.resolve()
    assert routes.for_language("fixture").runtime_id == "fixture.runtime"
    assert routes.for_language("pine").mode == "sidecar"


def test_packaged_defaults_add_python_only_without_user_route_configuration(tmp_path):
    env={"CANDLE_DATA_DIR": str(tmp_path)}
    packaged=_write(tmp_path/'packaged-routes.json', {'schemaVersion':1,'routes':[
        {'language':'python','mode':'sidecar','runtimeId':'candlescope.python-indicator'}]})
    env['CANDLESCOPE_BUNDLED_INDICATOR_RUNTIME_ROUTES']=str(packaged)
    assert load_indicator_runtime_routes_from_environment(env).for_language('python').runtime_id=='candlescope.python-indicator'
    profile=default_indicator_runtime_routes_path(env);profile.parent.mkdir(parents=True,exist_ok=True)
    _write(profile,{'schemaVersion':1,'routes':[{'language':'pine','mode':'sidecar','runtimeId':'candlescope.pine-compat'}]})
    assert load_indicator_runtime_routes_from_environment(env).for_language('pine').runtime_id=='candlescope.pine-compat'
    with pytest.raises(IndicatorRuntimeRoutesError):load_indicator_runtime_routes_from_environment(env).for_language('python')
    env[INDICATOR_RUNTIME_ROUTES_ENV]=str(packaged)
    assert load_indicator_runtime_routes_from_environment(env).for_language('python').runtime_id=='candlescope.python-indicator'


@pytest.mark.parametrize('contents',[None,'not json','{"schemaVersion":1,"routes":[]}'])
def test_missing_or_damaged_packaged_routes_fail_closed(tmp_path,contents):
    path=tmp_path/'packaged-routes.json'
    if contents is not None:path.write_text(contents)
    with pytest.raises(IndicatorRuntimeRoutesError):
        load_indicator_runtime_routes_from_environment({'CANDLE_DATA_DIR':str(tmp_path),
            'CANDLESCOPE_BUNDLED_INDICATOR_RUNTIME_ROUTES':str(path)})


@pytest.mark.parametrize(
    "value, message",
    [
        (
            {"schemaVersion": 2, "routes": []},
            "schemaVersion must be 1",
        ),
        (
            {
                "schemaVersion": 1,
                "routes": [
                    {"language": "pine", "mode": "sidecar", "runtimeId": "a.runtime"},
                    {"language": "pine", "mode": "sidecar", "runtimeId": "b.runtime"},
                ],
            },
            "duplicate languages",
        ),
        (
            # Pyne is refused as a language before its mode is read.
            {
                "schemaVersion": 1,
                "routes": [{"language": "pyne", "mode": "legacy"}],
            },
            "unsupported script language",
        ),
        (
            {
                "schemaVersion": 1,
                "routes": [{"language": "pine", "mode": "automatic", "runtimeId": "a.runtime"}],
            },
            "route.mode must be sidecar",
        ),
        (
            {
                "schemaVersion": 1,
                "routes": [{"language": "pine", "mode": "sidecar"}],
            },
            "route.runtimeId must be a lowercase plugin identifier",
        ),
    ],
)
def test_invalid_routes_fail_closed(
    tmp_path: Path,
    value: object,
    message: str,
) -> None:
    path = _write(tmp_path / "routes.json", value)
    with pytest.raises(IndicatorRuntimeRoutesError, match=message):
        load_indicator_runtime_routes(path)


@pytest.mark.parametrize(
    "route",
    [
        {"language": "pine", "mode": "legacy"},
        {"language": "pine", "mode": "shadow", "runtimeId": "candlescope.pine-compat"},
        {"language": "fixture", "mode": "legacy", "runtimeId": "fixture.runtime"},
    ],
)
def test_retired_route_modes_are_refused_with_the_fix(tmp_path: Path, route: dict) -> None:
    """A profile from before the in-process runtime was deleted is refused, not reinterpreted."""
    profile = {"CANDLE_DATA_DIR": str(tmp_path)}
    path = default_indicator_runtime_routes_path(profile)
    path.parent.mkdir(parents=True)
    _write(path, {"schemaVersion": 1, "routes": [
        {"language": "python", "mode": "sidecar", "runtimeId": "candlescope.python-indicator"},
        route,
    ]})
    before = path.read_bytes()

    with pytest.raises(IndicatorRuntimeRoutesRetiredModeError) as raised:
        load_indicator_runtime_routes_from_environment(profile)

    message = str(raised.value)
    assert repr(route["mode"]) in message and repr(route["language"]) in message
    assert '"sidecar"' in message and '"runtimeId"' in message
    assert str(tmp_path) not in message
    assert raised.value.source == "profile"
    assert path.read_bytes() == before
    with pytest.raises(IndicatorRuntimeRoutesRetiredModeError) as built:
        IndicatorRuntimeRoute(route["language"], route["mode"], route.get("runtimeId"))
    assert built.value.source is None


def test_a_pyne_route_is_refused_before_retired_modes_in_the_same_file(tmp_path: Path) -> None:
    path = _write(tmp_path / "routes.json", {"schemaVersion": 1, "routes": [
        {"language": "pine", "mode": "legacy"},
        {"language": "pyne", "mode": "sidecar", "runtimeId": "candlescope.pyne"},
    ]})
    with pytest.raises(IndicatorRuntimeRoutesError, match="unsupported script language: pyne") as raised:
        load_indicator_runtime_routes(path)
    assert not isinstance(raised.value, IndicatorRuntimeRoutesRetiredModeError)


def test_retired_route_error_names_the_file_that_selected_it(tmp_path: Path) -> None:
    retired = {"schemaVersion": 1, "routes": [{"language": "pine", "mode": "legacy"}]}
    custom = _write(tmp_path / "custom-routes.json", retired)
    with pytest.raises(IndicatorRuntimeRoutesRetiredModeError) as override:
        load_indicator_runtime_routes_from_environment(
            {"CANDLE_DATA_DIR": str(tmp_path / "profile"), INDICATOR_RUNTIME_ROUTES_ENV: str(custom)}
        )
    assert override.value.source == "override"
    with pytest.raises(IndicatorRuntimeRoutesRetiredModeError) as packaged:
        load_indicator_runtime_routes_from_environment(
            {"CANDLE_DATA_DIR": str(tmp_path / "profile"),
             "CANDLESCOPE_BUNDLED_INDICATOR_RUNTIME_ROUTES": str(custom)}
        )
    assert packaged.value.source == "packaged"


def test_explicit_missing_or_empty_override_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(IndicatorRuntimeRoutesError, match="does not exist"):
        load_indicator_runtime_routes_from_environment(
            {INDICATOR_RUNTIME_ROUTES_ENV: str(tmp_path / "missing.json")}
        )
    with pytest.raises(IndicatorRuntimeRoutesError, match="must not be empty"):
        load_indicator_runtime_routes_from_environment(
            {INDICATOR_RUNTIME_ROUTES_ENV: "  "}
        )


def test_duplicate_json_keys_and_unknown_fields_are_rejected(
    tmp_path: Path,
) -> None:
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text(
        '{"schemaVersion":1,"schemaVersion":1,"routes":[]}',
        encoding="utf-8",
    )
    with pytest.raises(IndicatorRuntimeRoutesError, match="duplicate JSON object key"):
        load_indicator_runtime_routes(duplicate)

    unknown = _write(
        tmp_path / "unknown.json",
        {
            "schemaVersion": 1,
            "routes": [{"language": "pine", "mode": "sidecar", "command": "x"}],
        },
    )
    with pytest.raises(IndicatorRuntimeRoutesError, match="unsupported fields"):
        load_indicator_runtime_routes(unknown)


def test_custom_indicator_persists_non_default_language(tmp_path: Path) -> None:
    store = CustomIndicatorStore(tmp_path / "custom.json")
    record = store.upsert(
        {
            "name": "Community Script",
            "script": "community source",
            "language": "community-lang",
        }
    )

    assert record["language"] == "community-lang"
    assert store.get(record["id"])["language"] == "community-lang"
    with pytest.raises(ValueError, match="language"):
        store.upsert(
            {
                "name": "Invalid",
                "script": "source",
                "language": "bad language!",
            }
        )


def test_script_range_cache_identity_is_isolated_by_language() -> None:
    meta = {
        "kind": "script",
        "exchange": "binance",
        "market_type": "spot",
        "symbol": "BTCUSDT",
        "interval": "1m",
        "name": "Same Source",
        "scriptHash": "sha256:same-source",
        "params": {"length": 10},
    }

    pine_identity = IndicatorRangeResultService.identity_from_meta(
        {
            **meta,
            "language": "pine",
        }
    )
    community_identity = IndicatorRangeResultService.identity_from_meta(
        {
            **meta,
            "language": "community-lang",
        }
    )

    assert pine_identity != community_identity
    assert pine_identity == IndicatorRangeResultService.identity_from_meta(meta)
