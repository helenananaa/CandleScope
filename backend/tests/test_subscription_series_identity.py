"""A watchlist Full subscription follows the series its row was saved with (ADR-DATA-002).

The exchange's own series keeps the subscription shape and calls it always
had. Another series is stored with the subscription, streamed at the
intervals it is served at, and released as that series; a series that cannot
be followed is refused, never followed as the exchange's own.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from app.data_engine.bar_basis import GATE_INVERSE_CONTRACTS
from app.data_engine.data_manager import DataManager
from app.data_engine.data_manager.models import SeriesKey, StreamInfo, StreamStatus
from app.data_engine.data_manager.subscriptions import SubscriptionService, SubscriptionTier
from tests.test_price_subscription_services import _RecordingSubscriptionDataManager

GATE_INVERSE = "gate:swap.inverse:BTC_USD"
GATE_INVERSE_WIRE = GATE_INVERSE_CONTRACTS.to_dict()


class _SeriesRecorder(_RecordingSubscriptionDataManager):
    """Also records the series each stream call names (``None`` for the exchange's own)."""

    def __init__(self) -> None:
        super().__init__()
        self.series: list[tuple[str, str, object]] = []
        self.held_intents: set[str] = set()

    def register_storage_intent(self, symbol, interval="*", *, source, **kwargs):
        self.held_intents.add(source)
        return super().register_storage_intent(symbol, interval, source=source, **kwargs)

    def unregister_storage_intent(self, symbol, interval="*", *, source, **kwargs):
        self.held_intents.discard(source)
        super().unregister_storage_intent(symbol, interval, source=source, **kwargs)

    def unregister_storage_intents_for_source(self, source_prefix):
        self.held_intents = {source for source in self.held_intents if not source.startswith(source_prefix)}
        return super().unregister_storage_intents_for_source(source_prefix)

    async def ensure_stream(self, symbol, interval, exchange="binance", market_type="spot", **kwargs):
        self.series.append(("ensure", interval, kwargs.pop("series_identity", None)))
        await super().ensure_stream(symbol, interval, exchange, market_type, **kwargs)

    async def release_stream(self, symbol, interval, exchange="binance", market_type="spot", **kwargs):
        self.series.append(("release", interval, kwargs.pop("series_identity", None)))
        await super().release_stream(symbol, interval, exchange, market_type, **kwargs)


def _service(tmp_path) -> tuple[SubscriptionService, _SeriesRecorder]:
    dm = _SeriesRecorder()
    service = SubscriptionService(tmp_path / "subs.db")
    service.set_data_manager(dm)
    return service, dm


def test_full_follows_the_saved_series_at_the_intervals_it_is_served_at(tmp_path) -> None:
    async def _run() -> None:
        service, dm = _service(tmp_path)

        result = await service.set_tier(
            GATE_INVERSE, SubscriptionTier.FULL, intervals=["1m", "5m", "15m"], series_identity=GATE_INVERSE_WIRE,
        )

        # Gate serves inverse contracts at 5m only; 1m and 15m would be refused, not served as the default.
        assert dm.series == [("ensure", "5m", GATE_INVERSE_CONTRACTS)]
        assert dm.stream_started == [(
            "gate", "swap.inverse", "BTC_USD", "5m", "subscription", "full", f"watchlist:global:{GATE_INVERSE}",
        )]
        assert result == {"symbol": GATE_INVERSE, "tier": "full", "changed": True,
                          "identity": GATE_INVERSE_WIRE, "series_intervals": ["5m"]}
        entry = service.get(GATE_INVERSE).to_dict()
        assert entry["intervals"] == ["1m", "5m", "15m"]
        assert entry["identity"] == GATE_INVERSE_WIRE and entry["series_intervals"] == ["5m"]
        full_intents = {item["interval"] for item in dm.storage_intents if item["source"].startswith("watchlist-full:")}
        assert full_intents == {"5m"}

        await service.set_tier(GATE_INVERSE, SubscriptionTier.PRICE_ONLY)

        assert dm.series[-1] == ("release", "5m", GATE_INVERSE_CONTRACTS)
        assert "identity" not in service.get(GATE_INVERSE).to_dict()

    asyncio.run(_run())


def test_the_saved_series_survives_a_restart(tmp_path) -> None:
    async def _run() -> None:
        seed, _dm = _service(tmp_path)
        await seed.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE)

        restored, dm = _service(tmp_path)
        await restored.start()

        assert dm.series == [("ensure", "5m", GATE_INVERSE_CONTRACTS)]
        assert restored.get_all()[0]["identity"] == GATE_INVERSE_WIRE

    asyncio.run(_run())


def test_exchange_own_series_keeps_its_entry_and_calls(tmp_path) -> None:
    async def _run() -> None:
        service, dm = _service(tmp_path)
        default = {"provider_id": "okx", "venue": "okx", "volume_semantics": "base_asset"}

        result = await service.set_tier(
            "okx:spot:BTC-USDT", SubscriptionTier.FULL, intervals=["1h"], series_identity=default,
        )

        assert result == {"symbol": "okx:spot:BTC-USDT", "tier": "full", "changed": True}
        assert dm.series == [("ensure", "1h", None)]
        assert set(service.get("okx:spot:BTC-USDT").to_dict()) == {"symbol", "tier", "added_at", "intervals"}
        with sqlite3.connect(tmp_path / "subs.db") as conn:
            assert conn.execute("SELECT series_identity_json FROM subscriptions").fetchone() == ("",)

    asyncio.run(_run())


def test_moving_to_another_series_starts_it_before_releasing_the_old_one(tmp_path) -> None:
    async def _run() -> None:
        service, dm = _service(tmp_path)
        await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"])

        result = await service.set_tier(
            GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE,
        )

        assert result["changed"] is True
        assert dm.series == [("ensure", "5m", None), ("ensure", "5m", GATE_INVERSE_CONTRACTS),
                             ("release", "5m", None)]
        # Both series use the same storage intent source; it stays registered for the new one.
        assert dm.storage_intents[-1]["source"] == f"watchlist-full:{GATE_INVERSE}:5m"

        unchanged = await service.set_tier(
            GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE,
        )
        assert unchanged == {"symbol": GATE_INVERSE, "tier": "full", "changed": False,
                             "identity": GATE_INVERSE_WIRE, "series_intervals": ["5m"]}
        assert dm.series[-1] == ("ensure", "5m", GATE_INVERSE_CONTRACTS)

    asyncio.run(_run())


@pytest.mark.parametrize(("identity", "intervals", "message"), [
    ({**GATE_INVERSE_WIRE, "contract": "x"}, ["5m"], "identity is invalid"),
    (GATE_INVERSE_WIRE, ["1m", "15m"], "cannot be followed live at 1m, 15m"),
])
def test_a_series_it_cannot_follow_is_refused_and_the_old_subscription_stands(
    tmp_path, identity, intervals, message,
) -> None:
    async def _run() -> None:
        service, dm = _service(tmp_path)
        await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE)

        with pytest.raises(ValueError, match=message):
            await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=intervals, series_identity=identity)

        assert dm.series == [("ensure", "5m", GATE_INVERSE_CONTRACTS)]
        assert service.get(GATE_INVERSE).to_dict()["series_intervals"] == ["5m"]

    asyncio.run(_run())


def test_a_stored_series_it_cannot_read_follows_nothing_and_is_kept(tmp_path) -> None:
    async def _run() -> None:
        stored = json.dumps({**GATE_INVERSE_WIRE, "listing": "next-version"})
        SubscriptionService(tmp_path / "subs.db")
        with sqlite3.connect(tmp_path / "subs.db") as conn:
            conn.execute(
                "INSERT INTO subscriptions (symbol, tier, added_at, intervals_json, series_identity_json)"
                " VALUES (?, 'full', 1, '[\"5m\"]', ?)",
                (GATE_INVERSE, stored),
            )

        service, dm = _service(tmp_path)
        await service.start()

        assert dm.series == [] and dm.price_started == [("gate", "swap.inverse", "BTC_USD")]
        assert service.get(GATE_INVERSE).to_dict()["identity_unreadable"] is True
        with sqlite3.connect(tmp_path / "subs.db") as conn:
            assert conn.execute("SELECT series_identity_json FROM subscriptions").fetchone() == (stored,)

        # The watchlist sends its saved series again; nothing was held, so nothing is released.
        await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE)
        assert dm.series == [("ensure", "5m", GATE_INVERSE_CONTRACTS)]

    asyncio.run(_run())


def test_data_manager_streams_the_contract_count_series_and_releases_it(tmp_path, monkeypatch) -> None:
    """Through the real ensure_stream: the default series is refused, the saved one streams."""

    async def _run() -> None:
        dm = DataManager()
        started: list[SeriesKey] = []
        stopped: list[SeriesKey] = []

        async def _ensure_stream(symbol, interval, *, exchange, market_type, series_identity=None):
            key = SeriesKey.create(symbol, interval, exchange=exchange, market_type=market_type,
                                   identity=series_identity)
            started.append(key)
            return StreamInfo(key=key, status=StreamStatus.ACTIVE)

        async def _stop_stream(symbol, interval, *, exchange, market_type, series_identity=None):
            stopped.append(SeriesKey.create(symbol, interval, exchange=exchange, market_type=market_type,
                                            identity=series_identity))

        async def _seed(*args, **kwargs) -> None:
            return None

        monkeypatch.setattr(dm.coordinator, "ensure_stream", _ensure_stream)
        monkeypatch.setattr(dm.coordinator, "stop_stream", _stop_stream)
        monkeypatch.setattr(dm.warm_start, "seed_if_needed", _seed)

        async def _price_stream(*args, **kwargs) -> None:
            return None

        monkeypatch.setattr(dm, "ensure_price_stream", _price_stream)
        monkeypatch.setattr(dm, "stop_price_stream", _price_stream)
        service = SubscriptionService(tmp_path / "subs.db")
        service.set_data_manager(dm)

        # What the watchlist sent before: the exchange's own series, which Gate refuses at 5m.
        with pytest.raises(ValueError, match="volume_semantics=contract_count"):
            await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"])
        await service.set_tier(GATE_INVERSE, SubscriptionTier.NONE)
        started.clear()

        await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE)

        contracts = SeriesKey.create("BTC_USD", "5m", exchange="gate", market_type="swap.inverse",
                                     identity=GATE_INVERSE_CONTRACTS)
        assert started == [contracts]
        assert set(dm._stream_leases) == {contracts}

        await service.set_tier(GATE_INVERSE, SubscriptionTier.PRICE_ONLY)

        assert stopped == [contracts] and dm._stream_leases == {}

    asyncio.run(_run())


def test_a_downgrade_during_a_series_switch_waits_and_releases_the_new_series(tmp_path) -> None:
    """Removing a row while its Full subscription moves to the saved series leaves nothing held."""

    async def _run() -> None:
        service, dm = _service(tmp_path)
        await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"])
        starting = asyncio.Event()
        proceed = asyncio.Event()
        ensure = dm.ensure_stream

        async def _slow_ensure(*args, **kwargs):
            if kwargs.get("series_identity") is not None:
                starting.set()
                await proceed.wait()
            await ensure(*args, **kwargs)

        dm.ensure_stream = _slow_ensure
        switch = asyncio.create_task(service.set_tier(
            GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE,
        ))
        await starting.wait()
        # What POST /subscriptions/sync does for a row that left the watchlist.
        service.sync_watchlist_storage_intents(set())
        downgrade = asyncio.create_task(service.set_tier(GATE_INVERSE, SubscriptionTier.NONE, storage_intent=False))
        await asyncio.sleep(0)
        proceed.set()
        await switch
        await downgrade

        assert service.get_tier(GATE_INVERSE) == SubscriptionTier.NONE
        assert dm.series == [("ensure", "5m", None), ("ensure", "5m", GATE_INVERSE_CONTRACTS),
                             ("release", "5m", None), ("release", "5m", GATE_INVERSE_CONTRACTS)]
        # The removed row keeps no retention intent.
        assert dm.held_intents == set()

    asyncio.run(_run())


def test_a_cancelled_series_switch_still_finishes_so_nothing_is_left_held(tmp_path) -> None:
    async def _run() -> None:
        service, dm = _service(tmp_path)
        await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"])
        releasing = asyncio.Event()
        proceed = asyncio.Event()
        release = dm.release_stream

        async def _slow_release(*args, **kwargs):
            releasing.set()
            await proceed.wait()
            await release(*args, **kwargs)

        dm.release_stream = _slow_release
        switch = asyncio.create_task(service.set_tier(
            GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE,
        ))
        await releasing.wait()
        switch.cancel()
        await asyncio.sleep(0)
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await switch

        # The stored subscription names the new series, so the next change releases it.
        assert service.get(GATE_INVERSE).to_dict()["identity"] == GATE_INVERSE_WIRE
        dm.release_stream = release
        await service.set_tier(GATE_INVERSE, SubscriptionTier.NONE)
        assert dm.series == [("ensure", "5m", None), ("ensure", "5m", GATE_INVERSE_CONTRACTS),
                             ("release", "5m", None), ("release", "5m", GATE_INVERSE_CONTRACTS)]

    asyncio.run(_run())


def test_two_spellings_of_one_interval_are_one_followed_stream(tmp_path) -> None:
    async def _run() -> None:
        service, dm = _service(tmp_path)

        result = await service.set_tier(
            GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m", "300s"], series_identity=GATE_INVERSE_WIRE,
        )
        assert result["series_intervals"] == ["5m"]

        await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE)
        await service.set_tier(GATE_INVERSE, SubscriptionTier.FULL, intervals=["300s"], series_identity=GATE_INVERSE_WIRE)

        # Changing the spelling releases nothing: the one stream is still followed.
        assert dm.series == [("ensure", "5m", GATE_INVERSE_CONTRACTS)]

    asyncio.run(_run())


def test_watchlist_sync_keeps_a_full_choice_made_while_it_waited(tmp_path) -> None:
    """Sync read the tier before Full committed; its Price registration must not undo Full."""

    async def _run() -> None:
        service, dm = _service(tmp_path)
        starting = asyncio.Event()
        proceed = asyncio.Event()
        ensure = dm.ensure_stream

        async def _slow_ensure(*args, **kwargs):
            starting.set()
            await proceed.wait()
            await ensure(*args, **kwargs)

        dm.ensure_stream = _slow_ensure
        full = asyncio.create_task(service.set_tier(
            GATE_INVERSE, SubscriptionTier.FULL, intervals=["5m"], series_identity=GATE_INVERSE_WIRE,
        ))
        await starting.wait()
        assert service.get_tier(GATE_INVERSE) == SubscriptionTier.NONE
        register = asyncio.create_task(service.set_tier(
            GATE_INVERSE, SubscriptionTier.PRICE_ONLY, only_if_tier=SubscriptionTier.NONE,
        ))
        await asyncio.sleep(0)
        proceed.set()
        await full

        assert (await register)["changed"] is False
        assert service.get_tier(GATE_INVERSE) == SubscriptionTier.FULL
        assert dm.series == [("ensure", "5m", GATE_INVERSE_CONTRACTS)]

    asyncio.run(_run())
