import random
from dataclasses import replace

import pytest
from app.replay import trade_summary
from app.replay.broker.models import (
    TOUCH_OR_TAPE_EXECUTION_MODE,
    OrderSide,
    PositionMode,
    PositionSide,
)

from tests.fixtures.replay.broker_fakes import request
from tests.test_replay_execution_tape import _broker, _trade


@pytest.mark.parametrize("side", [None, OrderSide.BUY, OrderSide.SELL])
@pytest.mark.parametrize("seed", range(4))
def test_summary_matches_scalar_full_checkpoint_and_avoids_reducers(
    side, seed, monkeypatch
):
    scalar, summary = _broker(minutes=10), _broker(minutes=10)
    for broker in (scalar, summary):
        if side:
            broker.place_order(
                request(client_order_id="position", side=side), command_id="open"
            )
        broker.apply_trade(_trade(0))
    rng = random.Random(seed)
    trades = [
        replace(
            _trade(
                i,
                price=str(rng.randrange(70, 130)),
                quantity="0.125",
                time_offset_ms=(i // 25) * (120000 if seed == 3 else 60000) + 1000,
            ),
            is_buyer_maker=bool(i % 2),
            last_trade_id=10000 + i + i % 3,
        )
        for i in range(1, 100)
    ]
    for trade in trades:
        scalar.apply_source_event(trade)

    def forbidden(*args, **kwargs):
        raise AssertionError("summary called a per-trade reducer")

    monkeypatch.setattr(summary, "apply_source_event", forbidden)
    monkeypatch.setattr(summary, "apply_source_events_final_state", forbidden)
    account_calls = []
    account_from = summary._account_from

    def count_accounts(*args):
        account_calls.append(1)
        return account_from(*args)

    monkeypatch.setattr(summary, "_account_from", count_accounts)
    # Split inside a forming candle, then span several candle boundaries.
    assert trade_summary.apply(summary, trades[:7])
    assert trade_summary.apply(summary, trades[7:])
    assert len(account_calls) == 2
    assert summary.snapshot() == scalar.snapshot()


def test_partial_limit_keeps_reservation_and_rejects_interior_cross():
    scalar, summary = _broker(), _broker()
    for broker in (scalar, summary):
        broker.place_order(
            request(client_order_id="rest", order_type="LIMIT", limit_price="99"),
            command_id="rest",
        )
        broker.apply_trade(_trade(0, price="98", quantity="0.5"))
        assert broker.open_orders[0].status.value == "PARTIALLY_FILLED"
    # Equality does not cross a tape limit. A later cross must not be hidden
    # by a safe closing price, even inside one timestamp.
    safe = [_trade(i, price=str(99 + i % 3)) for i in range(1, 6)]
    for trade in safe:
        scalar.apply_trade(trade)
    assert trade_summary.apply(summary, safe)
    assert summary.snapshot() == scalar.snapshot()
    crossing = [_trade(i, price="98" if i == 7 else "100", time_offset_ms=6000)
                for i in range(6, 10)]
    with pytest.raises(ValueError, match="interaction-free"):
        trade_summary.apply(summary, crossing)
    assert summary.snapshot() == scalar.snapshot()


def test_unusual_precision_uses_exact_fallback():
    scalar, summary = _broker(), _broker()
    trades = [_trade(i, price="100.0000000000001") for i in range(4)]
    for trade in trades:
        scalar.apply_source_event(trade)
    assert trade_summary.apply(summary, trades) is False
    assert summary.snapshot() == scalar.snapshot()


def test_market_summary_cache_is_bounded_and_shared_without_accounts():
    trade_summary._CACHE.clear()
    broker = _broker()
    trades = [_trade(i) for i in range(4)]
    first = trade_summary.prepare(trades, broker._bar_builder)
    assert trade_summary.prepare(trades, _broker()._bar_builder) is first
    for i in range(20):
        trade_summary.prepare([_trade(i, price=str(100 + i))], broker._bar_builder)
    assert len(trade_summary._CACHE) == trade_summary.CACHE_BLOCKS


@pytest.mark.anyio
@pytest.mark.parametrize("count", [1023, 1024, 2049])
async def test_prepared_summary_preserves_chain_and_only_folds_large_blocks_off_loop(count):
    import threading
    from types import SimpleNamespace
    from app.replay.source_chain import next_source_chain_hash

    trades = tuple(_trade(i, price=str(100 + i % 9), time_offset_ms=(i // 3) * 200)
                   for i in range(count))
    seed = "sha256:" + "0" * 64
    expected = seed
    reference = _broker()
    for i, trade in enumerate(trades, 1):
        expected = next_source_chain_hash(expected, trade, i)
        reference.apply_source_event(trade)
    main = threading.get_ident()
    threads = set()

    def chain(previous, event, sequence):
        threads.add(threading.get_ident())
        return next_source_chain_hash(previous, event, sequence)

    actor = SimpleNamespace(
        _source=SimpleNamespace(cursor=lambda: SimpleNamespace(source_sequence=0)),
        _reducer=_broker(), _event_chain_hash=seed, _next_chain_hash=chain,
        _invalidate_component_state=lambda: None, _metrics={"events_processed": 0},
        _clock=SimpleNamespace(advance_to=lambda _: None),
    )
    end = SimpleNamespace(fork=lambda: SimpleNamespace(exhausted=lambda: False))
    prepared = SimpleNamespace(trades=trades, end=end)
    assert await trade_summary.advance(actor, trades[-1].trade_time_ms, count, prepared=prepared) == count
    assert len(threads) == 1 and (main in threads) == (count < 1024)
    assert actor._event_chain_hash == expected
    assert actor._reducer.snapshot() == reference.snapshot()


@pytest.mark.parametrize("quantities", [("1", "0"), ("0", "2"), ("1", "1"), ("1", "2")])
def test_hedge_summary_preserves_two_entries_and_gross_legs(quantities):
    brokers = [_broker(minutes=10), _broker(minutes=10)]
    for broker in brokers:
        config = replace(broker.config, position_mode=PositionMode.HEDGE)
        broker.__init__(config=config, bar_builder=broker._bar_builder, execution_mode=TOUCH_OR_TAPE_EXECUTION_MODE)
        for i, (quantity, side, leg) in enumerate(zip(
            quantities, (OrderSide.BUY, OrderSide.SELL), (PositionSide.LONG, PositionSide.SHORT), strict=True
        )):
            if quantity != "0":
                broker.place_order(replace(request(client_order_id=str(i), side=side, quantity=quantity),
                                           position_side=leg), command_id=str(i))
            broker.apply_trade(_trade(i, price=str(100 + i * 10), quantity="10"))
    scalar, summary = brokers
    trades = [_trade(i, price=str(90 + (i * 17) % 45), time_offset_ms=i * 1000)
              for i in range(2, 100)]
    for trade in trades:
        scalar.apply_source_event(trade)
    assert trade_summary.apply(summary, trades)
    assert summary.snapshot() == scalar.snapshot()
