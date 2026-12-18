"""Exact batch valuation versus the retained arbitrary-integer scanner."""

from dataclasses import replace
from decimal import Decimal, localcontext
import random

import pytest

from app.replay.training.multi_interval import ordered_equity_summary
from app.replay.training.portfolio_prices import PortfolioPrices
from tests.test_replay_multi_interval import leg


@pytest.mark.parametrize("quantity", ["0.015", "0", "100000000000000000000"])
def test_batch_matches_integer_scanner_with_gaps_and_repeated_cohorts(quantity):
    rng = random.Random(9313)
    events = [
        (
            i // 7 * 3 + 100,
            30,
            str(rng.randrange(8)),
            i,
            Decimal(rng.randrange(-200000, 200001)) / 1000,
        )
        for i in range(12000)
    ]
    index = PortfolioPrices.build(events)
    scalar = replace(index, market_arrays=None)
    positions = [
        leg(str(i), "LONG" if i % 2 else "SHORT", quantity=quantity) for i in range(8)
    ]
    for start, end in ((99, 5300), (700, 2900), (2900, 2900), (4999, 6000)):
        prices = {str(i): Decimal("100.0001") for i in range(8)}
        for event in index.events:
            if event[0] <= start:
                prices[event[2]] = event[4]
        kwargs = dict(
            cash=Decimal("12345.00001"),
            legs=positions,
            initial_prices=prices,
            start=start,
            end=end,
            delta=77,
        )
        assert index.summary(**kwargs) == scalar.summary(**kwargs)
    arrays = index.market_arrays
    assert all(not a.flags.writeable for a in (*arrays[:4], *arrays[4]))


def test_batch_initial_prices_override_market_prefix_and_tied_minimum_is_first():
    # The account's pinned basis need not equal the preceding archive price.
    events = [(i, 30, "a", i, Decimal(90 if i % 2 else 110)) for i in range(1000)]
    index = PortfolioPrices.build(events)
    kwargs = dict(
        cash=Decimal(1000),
        legs=[leg("a")],
        initial_prices={"a": Decimal(105)},
        start=100,
        end=900,
    )
    actual = index.summary(**kwargs)
    assert actual == replace(index, market_arrays=None).summary(**kwargs)
    assert actual["trough_time_ms"] == 101


def test_int64_guard_falls_back_before_overflow(monkeypatch):
    index = PortfolioPrices.build(
        [(i, 30, "a", i, Decimal(10000000000 + i)) for i in range(1000)]
    )
    kwargs = dict(
        cash=Decimal(1000),
        legs=[leg("a", quantity="10000000000")],
        initial_prices={"a": Decimal(100)},
        start=0,
        end=999,
    )
    expected = replace(index, market_arrays=None).summary(**kwargs)
    original = PortfolioPrices._batch_summary
    results = []

    def checked(self, *args):
        result = original(self, *args)
        results.append(result)
        return result

    monkeypatch.setattr(PortfolioPrices, "_batch_summary", checked)
    assert index.summary(**kwargs) == expected
    assert results == [None]


def test_small_weight_on_coarse_price_track_keeps_its_moves():
    # #931: one price scale for every track truncated a's integer weight
    # int(0.001) to 0, so a's moves were lost (last stayed 10000.0000).
    legs = [
        leg("a", quantity="0.001", entry="100000.5"),
        leg("b", quantity="10", entry="0.5123"),
    ]
    summary = ordered_equity_summary(
        cash=Decimal(10000),
        legs=legs,
        initial_prices={"a": Decimal("100000.5"), "b": Decimal("0.5123")},
        events=[
            (1, 0, "a", 1, Decimal("200000.5")),
            (2, 0, "a", 2, Decimal("50000.5")),
            (3, 0, "b", 3, Decimal("0.6123")),
        ],
        sample_times={1, 2, 3},
    )
    assert summary["integer_path"] is True
    assert summary["points"] == [
        (1, "10100.0000"), (2, "9950.0000"), (3, "9951.0000"),
    ]
    assert (
        summary["first"], summary["last"], summary["peak"], summary["trough"],
        summary["max_drawdown"], summary["trough_time_ms"],
    ) == ("10000.0000", "9951.0000", "10100.0000", "9950.0000", "150.0000", 2)


def _random_portfolio(rng):
    """Mixed price/quantity decimals that stay inside the exact integer domain."""
    tracks, legs, prices, events = [], [], {}, []
    for index in range(rng.randint(1, 8)):
        track = f"t{index}"
        low, high, places, quantity_places = rng.choice((
            (20000, 120000, rng.randint(0, 2), rng.randint(0, 4)),
            (1, 500, rng.randint(0, 4), rng.randint(0, 3)),
            (0, 2, rng.randint(3, 6), rng.randint(0, 2)),
        ))

        def price(places=places, low=low, high=high):
            units = rng.randrange(max(1, low * 10**places), high * 10**places + 1)
            return Decimal(units).scaleb(-places)

        tracks.append((track, price, places))
        prices[track] = price()
        for _ in range(rng.choice((0, 1, 1, 2))):
            position = leg(
                track,
                rng.choice(("LONG", "SHORT")),
                quantity=str(
                    Decimal(rng.randint(1, 10**quantity_places * 50)).scaleb(
                        -quantity_places
                    )
                ),
                entry=str(price()),
            )
            contract_size = rng.choice(("1", "1", "0.1", "0.01", "10", "100"))
            rule = replace(position.rule, contract_size=contract_size)
            legs.append(replace(position, rule=rule))
    at = 0
    for sequence in range(rng.choice((rng.randint(1, 40), rng.randint(256, 600)))):
        at += rng.choice((0, 0, 1, 1, 2, 7))
        track, price, places = rng.choice(tracks)
        # Coarser spellings inside one track vary its own price exponent too.
        value = price()
        if rng.random() < 0.3:
            value = value.quantize(Decimal(1).scaleb(-rng.randint(0, places)))
        events.append((at, rng.choice((20, 30)), track, sequence, value))
    cash = Decimal(rng.randint(10**5, 10**8)).scaleb(-rng.randint(1, 4))
    return cash, legs, prices, events


def test_mixed_decimal_portfolios_match_decimal_reference_at_every_cohort():
    rng = random.Random(931)
    truncating = 0
    for _trial in range(300):
        cash, legs, initial_prices, events = _random_portfolio(rng)
        ordered = sorted(events, key=lambda event: event[:4])
        with localcontext() as context:
            context.prec = 60
            prices = dict(initial_prices)

            def value():
                return cash + sum(
                    (
                        (prices[p.track_id] - p.entry)
                        * p.quantity
                        * Decimal(p.rule.contract_size)
                        * (1 if p.side == "LONG" else -1)
                        for p in legs
                    ),
                    Decimal(0),
                )

            first = value()
            observed = []
            for i, (at, _phase, track, _sequence, price) in enumerate(ordered):
                prices[track] = price
                if i + 1 == len(ordered) or ordered[i + 1][0] != at:
                    observed.append((at, value()))
            # #931 keeps the value scale, so summaries the old common price
            # scale got right stay byte-identical.
            weights = {
                track: sum(
                    (p.weight for p in legs if p.track_id == track), Decimal(0)
                )
                for track in initial_prices
            }
            intercept = cash - sum((p.entry * p.weight for p in legs), Decimal(0))
            all_prices = [*initial_prices.items(), *((e[2], e[4]) for e in events)]
            exponent = min(
                intercept.as_tuple().exponent,
                *(
                    weights[track].as_tuple().exponent + price.as_tuple().exponent
                    for track, price in all_prices
                ),
            )
            common = min(price.as_tuple().exponent for _, price in all_prices)
            moved = {e[2] for e in events if e[4] != initial_prices[e[2]]}
            truncating += any(
                weights[track].scaleb(common - exponent) % 1 for track in moved
            )

            def spell(amount):
                return str(amount.quantize(Decimal(1).scaleb(exponent)))

            peak = trough = first
            drawdown, trough_time = Decimal(0), None
            for at, amount in observed:
                peak = max(peak, amount)
                if amount < trough:
                    trough, trough_time = amount, at
                drawdown = max(drawdown, peak - amount)
            expected = dict(
                first=spell(first), last=spell(observed[-1][1]), peak=spell(peak),
                trough=spell(trough), max_drawdown=spell(drawdown),
                trough_time_ms=trough_time, events=len(events),
            )
            points = [(at, spell(amount)) for at, amount in observed]

        summary = ordered_equity_summary(
            cash=cash,
            legs=legs,
            initial_prices=initial_prices,
            events=events,
            sample_times={at for at, *_ in events},
        )
        assert summary["integer_path"] is True
        assert summary["points"] == points
        assert {key: summary[key] for key in expected} == expected
        # The packed market path scales all tracks together and spells values
        # at its own exponent; it must agree on every value as well.
        packed = PortfolioPrices.build(events).summary(
            cash=cash,
            legs=legs,
            initial_prices=initial_prices,
            start=ordered[0][0] - 1,
            end=ordered[-1][0],
        )
        for key in ("first", "last", "peak", "trough", "max_drawdown"):
            assert Decimal(packed[key]) == Decimal(expected[key]), key
        assert packed["trough_time_ms"] == trough_time
    # The generator must keep reaching the #931 trigger.
    assert truncating >= 60
