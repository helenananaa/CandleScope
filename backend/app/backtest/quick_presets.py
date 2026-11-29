"""Versioned quick presets for chart-first backtests.

The UI selects one stable preset id. Run creation still expands every field so
the immutable Run contract remains self-contained.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from app.data_engine.history.exchange_date_calendar import CN_A_SHARE_DAILY_CALENDAR_ID
from app.simulation.a_share_rules import MARKET_RULES as A_SHARE_RULES, listing_board
from app.simulation.execution_realism import EXECUTION_REALISM_V2


_QUICK_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "CRYPTO_PERP_STANDARD_V1",
        "revision": "1",
        "label": "标准永续合约",
        "market_types": ["usdm", "futures", "swap", "linear_perpetual"],
        "account_model": "LINEAR_PERP_ONE_WAY_V1",
        "sizing_policy": "EQUITY_PERCENT_V1",
        "equity_percent": "10",
        "initial_cash": "10000",
        "leverage": "1",
        "fee_source": "exchange-market-preset",
        "fee_bps": "4",
        "slippage_bps": "1",
        "execution_model_revision": EXECUTION_REALISM_V2,
        "contract_data_mode": "LEGACY_FIXED_V1",
        "funding_mode": "OFF",
    },
    {
        "id": "CRYPTO_SPOT_STANDARD_V1",
        "revision": "2",
        "label": "标准现货",
        "market_types": ["spot"],
        "account_model": "SPOT_CASH_V1",
        "sizing_policy": "EQUITY_PERCENT_V1",
        "equity_percent": "10",
        "initial_cash": "10000",
        "leverage": "1",
        "fee_source": "exchange-market-preset",
        "fee_bps": "10",
        "slippage_bps": "1",
        "execution_model_revision": EXECUTION_REALISM_V2,
        "contract_data_mode": "LEGACY_FIXED_V1",
        "funding_mode": "OFF",
    },
    {
        # ADR-DATA-002 D2h: A-share datasets (chosen by calendar, not market type). Half the
        # account per position fits a lot of the dearest stocks and leaves cash for gaps and costs.
        "id": "CN_A_SHARE_STANDARD_V1",
        "revision": "1",
        "label": "A 股标准",
        "market_types": [],
        "account_model": "SPOT_CASH_V1",
        "market_rules": A_SHARE_RULES,
        "sizing_policy": "EQUITY_PERCENT_V1",
        "equity_percent": "50",
        "initial_cash": "1000000",
        "leverage": "1",
        "fee_source": "cn-a-share-preset",
        "fee_bps": "2.5",
        "slippage_bps": "1",
        "execution_model_revision": EXECUTION_REALISM_V2,
        "contract_data_mode": "LEGACY_FIXED_V1",
        "funding_mode": "OFF",
    },
)


def list_quick_presets() -> list[dict[str, Any]]:
    """Return defensive copies so callers cannot mutate the frozen catalog."""

    return deepcopy(list(_QUICK_PRESETS))


def quick_preset_for_market(market_type: str) -> dict[str, Any]:
    normalized = str(market_type or "").strip().lower()
    for preset in _QUICK_PRESETS:
        if normalized in preset["market_types"]:
            return deepcopy(preset)
    return deepcopy(_QUICK_PRESETS[0])


def a_share_dataset(calendar_id: str | None, quote_asset: str | None, symbol: str) -> bool:
    """ADR-DATA-002 D2h: A-share market rules apply to stocks on the A-share calendar priced in yuan or undeclared."""
    return (calendar_id == CN_A_SHARE_DAILY_CALENDAR_ID and quote_asset in {None, "CNY"}
            and listing_board(symbol) is not None)


def quick_preset_for_dataset(market_type: str, calendar_id: str | None, quote_asset: str | None = None,
                             symbol: str = "") -> dict[str, Any]:
    """A dataset's preset: its trading calendar's market, else its market type's."""
    if a_share_dataset(calendar_id, quote_asset, symbol):
        return deepcopy(next(preset for preset in _QUICK_PRESETS if preset["id"] == "CN_A_SHARE_STANDARD_V1"))
    return quick_preset_for_market(market_type)
