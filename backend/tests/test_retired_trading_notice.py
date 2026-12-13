"""Installs that used the retired Platform v2 Paper or Live Broker are told so (ADR-PLUGIN-001 Q2).

Nothing starts either feature any more. Their state and audit files stay on disk, and the
notice names where; reading the switches and the folders never writes anything.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from app.plugin_core_v2 import bootstrap
from app.plugin_core_v2.bootstrap import build_core_plugin_platform_from_environment
from app.plugin_core_v2.runtime import DisabledCorePluginPlatform
from app.plugin_lifecycle.retired_trading import (
    LIVE_BROKER_FOUNDATION_ENV,
    PAPER_TRADING_ENV,
    RETIRED_TRADING_CODE,
    retired_trading_log_line,
    retired_trading_notice,
)


def _tree(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*")) if root.exists() else []


def _paper_state(root: Path, accounts: dict) -> None:
    (root / "paper-v1").mkdir(parents=True, exist_ok=True)
    (root / "paper-v1" / "paper-state-v1.json").write_text(
        json.dumps({
            "schemaVersion": 1,
            "killSwitch": False,
            "accounts": accounts,
            "idempotency": {},
            "cancelIdempotency": {},
        }),
        encoding="utf-8",
    )


def test_an_install_that_never_used_either_feature_gets_no_notice(tmp_path: Path) -> None:
    assert retired_trading_notice({}, tmp_path) is None
    assert retired_trading_notice({PAPER_TRADING_ENV: "0", LIVE_BROKER_FOUNDATION_ENV: "off"}, tmp_path) is None
    # Paper state without accounts is not evidence: the old kill-switch command
    # could write it while Paper was off.
    _paper_state(tmp_path, {})
    assert retired_trading_notice({}, tmp_path) is None
    (tmp_path / "paper-v1" / "paper-state-v1.json").write_text("{damaged", encoding="utf-8")
    assert retired_trading_notice({}, tmp_path) is None
    (tmp_path / "paper-v1" / "paper-state-v1.json").write_text("[" * 100_000, encoding="utf-8")
    assert retired_trading_notice({}, tmp_path) is None


def test_live_broker_users_are_pointed_at_the_shared_audit_log(tmp_path: Path) -> None:
    broker = tmp_path / "live-broker-v1"
    broker.mkdir()
    (broker / "broker-state-v1.json").write_text("{}", encoding="utf-8")
    (tmp_path / "audit-v2" / "events").mkdir(parents=True)
    # Deeply nested damaged Paper state does not stop the Broker from being reported.
    (tmp_path / "paper-v1").mkdir()
    (tmp_path / "paper-v1" / "paper-state-v1.json").write_text("[" * 100_000, encoding="utf-8")

    notice = retired_trading_notice({}, tmp_path)

    assert notice is not None
    assert notice["paths"] == ["live-broker-v1", "paper-v1", "audit-v2/events"]


def test_paper_accounts_left_after_the_switch_was_removed_are_reported(tmp_path: Path) -> None:
    _paper_state(tmp_path, {"broker/account": {"cash": "1000"}})
    (tmp_path / "audit-v2" / "events").mkdir(parents=True)
    before = _tree(tmp_path)

    notice = retired_trading_notice({}, tmp_path)

    assert notice is not None
    assert notice["switches"] == []
    assert notice["paths"] == ["paper-v1", "audit-v2/events"]
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("value", ["1", "true", " YES ", "on"])
def test_a_switch_that_would_have_started_a_feature_is_reported(tmp_path: Path, value: str) -> None:
    notice = retired_trading_notice({PAPER_TRADING_ENV: value}, tmp_path)
    assert notice is not None
    assert notice["code"] == RETIRED_TRADING_CODE
    assert notice["switches"] == [PAPER_TRADING_ENV]
    assert notice["paths"] == []
    assert _tree(tmp_path) == []


def test_broker_state_left_by_an_earlier_run_is_reported_with_the_kept_folders(tmp_path: Path) -> None:
    broker = tmp_path / "live-broker-v1"
    broker.mkdir()
    (broker / "broker-state-v1.json").write_text("{}", encoding="utf-8")
    (tmp_path / "paper-v1").mkdir()
    # Paper's order events went to the platform's shared audit log.
    (tmp_path / "audit-v2" / "events").mkdir(parents=True)
    before = _tree(tmp_path)

    notice = retired_trading_notice({}, tmp_path)

    assert notice is not None
    assert notice["switches"] == []
    # The catalog is public: folders are named relative to the platform root.
    assert notice["paths"] == ["live-broker-v1", "paper-v1", "audit-v2/events"]
    assert str(tmp_path) not in repr(notice)
    line = retired_trading_log_line(notice, tmp_path)
    assert str(broker) in line and str(tmp_path / "audit-v2" / "events") in line
    assert _tree(tmp_path) == before


def test_the_notice_reaches_the_plugin_catalog_and_nothing_starts(tmp_path: Path) -> None:
    root = tmp_path / "platform"
    broker = root / "live-broker-v1"
    broker.mkdir(parents=True)
    (broker / "broker-state-v1.json").write_text("{}", encoding="utf-8")

    platform = build_core_plugin_platform_from_environment(
        host_name="CandleScope",
        host_version="0.4.0",
        environ={
            "CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED": "1",
            "CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT": str(root),
            LIVE_BROKER_FOUNDATION_ENV: "1",
        },
    )

    notices = platform.catalog()["platform"]["notices"]
    assert [item["code"] for item in notices] == [RETIRED_TRADING_CODE]
    assert notices[0]["switches"] == [LIVE_BROKER_FOUNDATION_ENV]
    assert notices[0]["paths"] == ["live-broker-v1"]
    assert not hasattr(platform, "live_broker")
    assert not hasattr(platform, "paper")
    assert _tree(broker) == ["broker-state-v1.json"]


def test_an_install_that_turned_platform_v2_off_is_still_told(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "platform"
    broker = root / "live-broker-v1"
    broker.mkdir(parents=True)
    (broker / "broker-state-v1.json").write_text("{}", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="app.plugin_core_v2.bootstrap"):
        platform = build_core_plugin_platform_from_environment(
            host_name="CandleScope",
            host_version="0.4.0",
            environ={
                "CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED": "0",
                "CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT": str(root),
            },
        )

    assert isinstance(platform, DisabledCorePluginPlatform)
    assert [item["paths"] for item in platform.catalog()["platform"]["notices"]] == [["live-broker-v1"]]
    assert str(broker.resolve()) in caplog.text
    assert _tree(broker) == ["broker-state-v1.json"]


def test_a_root_that_cannot_be_worked_out_still_reports_the_switches(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As Path.expanduser() does for a removed account's ~user on POSIX.
    def no_home(_environ):
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(bootstrap, "default_platform_root", no_home)
    with caplog.at_level(logging.WARNING, logger="app.plugin_core_v2.bootstrap"):
        platform = build_core_plugin_platform_from_environment(
            host_name="CandleScope",
            host_version="0.4.0",
            environ={"CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED": "0", PAPER_TRADING_ENV: "1"},
        )

    assert isinstance(platform, DisabledCorePluginPlatform)
    notices = platform.catalog()["platform"]["notices"]
    assert [(item["switches"], item["paths"]) for item in notices] == [([PAPER_TRADING_ENV], [])]
    assert "could not be worked out" in caplog.text


def test_a_clean_install_has_no_notices_in_its_catalog(tmp_path: Path) -> None:
    platform = build_core_plugin_platform_from_environment(
        host_name="CandleScope",
        host_version="0.4.0",
        environ={
            "CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED": "1",
            "CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT": str(tmp_path / "platform"),
        },
    )
    assert "notices" not in platform.catalog()["platform"]
