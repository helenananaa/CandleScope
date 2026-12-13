import json
import random
from types import SimpleNamespace

import pytest

from app.backtest.strategy import qualified_json
from app.backtest.strategy.direct_observation import small_text, encode_output
from app.backtest.strategy.python_provider import _to_host_output, _target_state_hash
from app.backtest.strategy.protocol import canonical_hash, ProviderCapabilities
from app.backtest.colocated import _GuardedProvider


@pytest.mark.parametrize("native", [False, True])
def test_qualified_native_bytes_match_stdlib_for_ascii_and_integer_trees(monkeypatch, native):
    monkeypatch.setattr(qualified_json, "_ENABLED", native)
    rng = random.Random(20260912)
    values = [None, True, False, 0, -(2**63), 2**64-1, 2**100, "".join(map(chr, range(127)))]
    for _ in range(1000):
        text = "".join(chr(rng.randrange(127)) for _ in range(rng.randrange(20)))
        value = {"z": [rng.choice(values), text], text: {"sequence": rng.randrange(2**53)}}
        expected = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
        assert qualified_json.encode_ascii_tree(value) == expected
    assert not small_text("\x7f")
    assert not small_text("中")


def test_missing_native_module_uses_identical_reference_bytes(monkeypatch):
    monkeypatch.setattr(qualified_json, "orjson", None)
    value = {"a": [None, 10, "quoted\"\n"]}
    assert qualified_json.encode_ascii_tree(value) == json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def test_native_sdk_output_matches_sdk_encoder():
    from candlescope_backtest_sdk import TargetPosition, Signal, OrderIntent
    from candlescope_backtest_sdk.models import encode_output as reference
    for output in (TargetPosition("1.000"), TargetPosition("-0.01"), Signal("LONG"),
                   OrderIntent("BUY", "MARKET", "1")):
        for sequence in (1, 100000, 2**53-1):
            assert encode_output(sequence, output)[0] == reference(sequence, output)


def test_target_hash_reuse_keeps_detached_payload_and_extra_fields():
    _target_state_hash.cache_clear()
    wire = {"kind":"TARGET_POSITION", "payload":{"quantity":"1"}, "outputHash":"sdk-hash"}
    first = _to_host_output(1, wire)
    first.payload["quantity"] = "poison"
    second = _to_host_output(2, wire)
    assert second.payload == {"quantity":"1", "targetExposure":"1"}
    assert second.state_hash == canonical_hash(second.payload)
    assert _target_state_hash.cache_info().hits == 1
    extra = _to_host_output(3, {**wire, "payload":{"quantity":"1", "reason":"x"}})
    assert extra.state_hash == canonical_hash(extra.payload)
    assert extra.state_hash != second.state_hash


def test_owned_capability_cache_invalidates_at_prepare_and_restore():
    class Provider:
        count = 0
        features = ("close",)
        def describe(self):
            self.count += 1
            return ProviderCapabilities(required_features=self.features)
        def prepare(self, _):
            self.features = ("open",)
        def restore(self, _):
            self.features = ("volume",)
        def step(self, _):
            assert deadline.value > 0
            return 1
    provider = Provider()
    deadline = SimpleNamespace(value=0)
    guarded = _GuardedProvider(provider, deadline, 1, 1)
    for _ in range(100):
        assert guarded.describe().required_features == ("close",)
    assert provider.count == 1
    guarded.prepare({})
    assert guarded.describe().required_features == ("open",)
    guarded.restore({})
    assert guarded.describe().required_features == ("volume",)
    assert provider.count == 3
    step = guarded.step
    assert guarded.step is step and step(None) == 1
    assert deadline.value == 0


def test_empty_decision_codec_preserves_exact_legacy_chain_bytes():
    from app.simulation.kernel import _empty_decision_hash
    from app.market_dataset.snapshot import sha256_hex
    rng = random.Random(1024)
    prior = "sha256:GENESIS"
    for i in range(1000):
        sequence = rng.randrange(-2**100, 2**100)
        stamp = rng.randrange(-2**60, 2**60)
        if i % 25 == 0:
            prior = "legacy-中-\x7f-\n-\""
        expected = "sha256:" + sha256_hex({"previous":prior,
            "decision":{"sequence":sequence, "watermark_ms":stamp, "intents":[]}})
        assert _empty_decision_hash(prior, sequence, stamp) == expected
        prior = expected


def test_bar_input_native_hash_is_exact_and_rejects_incompatible_values(monkeypatch):
    monkeypatch.setattr(qualified_json, "_ENABLED", True)
    bar = {"open":"100.1", "high":"102", "close":"101", "flag":True, "time":123}
    for features in (None, {}, {"close":"101"}):
        encoded = qualified_json.try_bar_input_bytes(1, 123, bar, None, features)
        if qualified_json.orjson is not None:
            assert encoded == json.dumps({"sequence":1,"watermark":123,"bar":bar,
                "trade":None,"features":features},sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    for invalid in (1e-7, float("nan"), {"nested":1}, "中", "\x7f", 2**100):
        assert qualified_json.try_bar_input_bytes(1, 123, {"close":invalid}, None, {}) is None
    assert qualified_json.try_bar_input_bytes(1, 123, bar, {}, {}) is None


def test_trade_frame_bytes_match_protocol_or_defer_to_reference(monkeypatch):
    monkeypatch.setattr(qualified_json, "_ENABLED", True)
    bar = {"close": "101.00", "volume": "10", "authority": "OBSERVATION_ONLY"}
    trade = {"source_sequence": 9, "price": "101.00", "qty": "1", "maker": False}
    encoded = qualified_json.try_bar_input_bytes(9, 500, bar, trade, None)
    if qualified_json.orjson is not None:
        assert encoded == json.dumps(
            dict(sequence=9, watermark=500, bar=bar, trade=trade, features=None),
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode()
    for invalid in (1.0, float("inf"), [], "非", "\x7f", 2**80):
        assert qualified_json.try_bar_input_bytes(9, 500, bar, {**trade, "extra": invalid}, {}) is None


def test_tape_event_sizes_match_canonical_wire_for_exact_and_unsupported_inputs(monkeypatch):
    from decimal import Decimal
    from app.backtest.identity import canonical_json
    from app.backtest.service import _event_wire_bytes
    from app.market_dataset.snapshot import MarketEvent

    values = [None, True, False, -(2**63), 2**63-1, 0, 11, -1000, "", "".join(map(chr, range(128))),
              "中文", 2**120, "x"*4097, Decimal("1.20"), {"a": "nested"}, [1]]
    rng = random.Random(822)
    rows = [MarketEvent(i, i*1000, "TRADES", {
        "price": str(i), 'a"\\\n': value, "nested": rng.choice(values),
    }) for i, value in enumerate(values)]
    # Leave DEL to the explicit escaping probes above. It requires the
    # reference encoder on the portable orjson path.
    rows.extend(MarketEvent(i, i*1000, "TRADES", {f"k-{j}": rng.choice(values[:9])
                                                    for j in range(i%34)}) for i in range(200))
    material = [dict(sequence=e.sequence, role=e.role, event_time_ms=e.event_time_ms,
                     payload=e.payload) for e in rows]
    monkeypatch.setattr(qualified_json, "_ENABLED", True)
    for counter in (qualified_json.event_wire_size, qualified_json.portable_event_size):
        if counter is None or (counter is qualified_json.portable_event_size and qualified_json.orjson is None):
            continue
        matches = 0
        for row, value in zip(rows, material, strict=True):
            size = counter(row.payload, row.sequence, row.event_time_ms, row.role)
            if size is not None:
                matches += 1
                assert size == len(canonical_json(value).encode("utf-8"))
        assert matches >= 180
        monkeypatch.setattr(qualified_json, "event_wire_size", counter)
        assert _event_wire_bytes(tuple(rows)) == len(canonical_json(material).encode("utf-8"))


def test_frame_primitive_checks_agree_with_portable_encoder(monkeypatch):
    native = qualified_json._frame_inputs
    if native is None:
        pytest.skip("optional tape extension not installed")
    for trade in (None, {}, {"v": False}, {"id": 5}, {"a": 1.1}, {"a": []}, {1: "test"}, "trades"):
        for features in (None, {}, {"a": "x"}, {"a": 1}, {"a": None}, []):
            for bar in ({"close": "123.4500"}, {"open": 1.1}, {"foo": None}, {3: False}):
                assert native(bar, trade, features) == qualified_json._portable_frame_inputs(bar, trade, features)
    for name in ("abc", '"\x00\x1f', "雪", "\x7f", 2**120, 1.0, None):
        args = (1, 60000, {"close": name}, {"price": name}, {"key": "value"})
        monkeypatch.setattr(qualified_json, "_frame_inputs", native)
        actual = qualified_json.try_bar_input_bytes(*args)
        monkeypatch.setattr(qualified_json, "_frame_inputs", None)
        assert actual == qualified_json.try_bar_input_bytes(*args)


def test_repeated_trade_fold_preserves_decimal_context_and_still_checks_boundaries():
    from decimal import Decimal, localcontext
    from app.market_dataset.snapshot import MarketDatasetError, MarketEvent
    from app.simulation.trade_bar_builder import TradeBarBuilder

    def event(i, time_ms, price="101.50", qty="0.123456"):
        return MarketEvent(i, time_ms, "TRADES", dict(source_event_kind="AGG_TRADE", price=price, qty=qty))

    with localcontext() as ctx:
        ctx.prec = 5
        builder = TradeBarBuilder("1m")
        assert builder.push(event(1, 0)) == ()
        volume = Decimal("0.123456")
        for i in range(2, 500):
            assert builder.push(event(i, i)) == ()
            volume += Decimal("0.123456")
        assert builder.snapshot()["volume"] == str(volume)
        with pytest.raises(MarketDatasetError):
            builder.push(event(500, 500, qty="-1"))
        assert builder.push(event(501, 60000))[0].payload["volume"] == str(volume)
        assert builder.snapshot()["volume"] == "0.123456"
        assert builder.close_before(120000)
        with pytest.raises(MarketDatasetError, match="confirmed"):
            builder.push(event(502, 119999))


def test_native_observation_hash_matches_protocol_and_honors_account(monkeypatch):
    from app.backtest.strategy.host_adapter import StrategyHostAdapter

    native = qualified_json.frame_digest
    if native is None:
        pytest.skip("optional observation digest not installed")
    monkeypatch.setattr(qualified_json, "_ENABLED", True)
    rng = random.Random(823)
    adapter = StrategyHostAdapter(SimpleNamespace(run_id="test"), inline=True)
    values = [None, True, False, 0, 1, 2**53 - 1, "", "abc", "0.010000", "-1E+6"]
    for i in range(250):
        bar = {"hi": str(i), "close": "1.200", "quantity": rng.choice(values)}
        names = [f"trade_{j}" for j in range(i % 17)]
        rng.shuffle(names)
        trade = {k: rng.choice(values) for k in names} if i % 7 else None
        features = {"close": "1.200"} if i % 3 else None
        body = dict(sequence=i, watermark=i // 4, bar=bar, features=features, trade=trade)
        assert native(i, i // 4, bar, trade, features) == canonical_hash(body)
        for account in (None, {"margin": "101.200"}):
            frame = adapter.frame(sequence=i, event_time_ms=i // 4, watermark_ms=i // 4,
                                  phase="EVALUATION", market={}, bar=bar, trade=trade,
                                  features=features, account_view=account)
            expected = {**body, "account": account} if account else body
            assert frame.input_hash == canonical_hash(expected)
    for item in ('"', "\\", "\x00", "\x7f", "\n", "雪", -1, 2**64, 1.5, ["nested"], "x" * 1024):
        assert native(1, 1, {"close": item}, None, None) is None
        frame = adapter.frame(sequence=1, event_time_ms=1, watermark_ms=1,
                              phase="EVALUATION", market={}, bar={"close": item})
        assert frame.input_hash == canonical_hash(
            dict(sequence=1, watermark=1, bar={"close": item}, trade=None, features=None)
        )
    for item in ({"y": {}}, {f"k{i}": i for i in range(17)}):
        assert native(10, 10, item, None, None) is None
    assert native(True, 1, {}, None, None) is None
    assert native(1, 2**70, {}, None, None) is None


def test_native_empty_decision_matches_decimal_reference_across_contexts(monkeypatch):
    from decimal import localcontext
    from app.market_dataset.snapshot import MarketEvent
    from app.simulation import trade_kernel as kernel

    native = kernel._empty_trade_digest
    if native is None:
        pytest.skip("optional trade decision digest not installed")
    for prior in ("sha256:GENESIS", "sha256:" + "f" * 64, 'value"雪'):
        for price in ("100.0100", "1.000000023e-10", "0.000001", "1e10"):
            event = MarketEvent(700, 12345, "TRADES", {"price": price, "qty": "0.1234567890123"})
            with localcontext() as ctx:
                ctx.prec = 7
                ctx.capitals = 0
                expected = canonical_hash({
                    "previous": prior,
                    "decision": dict(derived_bar=kernel.derived_bar_feature((event,)),
                                     intents=[], sequence=700, watermark_ms=12345),
                })
                for digest in (native, None):
                    monkeypatch.setattr(kernel, "_empty_trade_digest", digest)
                    assert kernel._empty_trade_hash(prior, event) == expected


@pytest.mark.parametrize("native", [True, False])
def test_result_hashes_reuse_exact_decimal_wires_and_preserve_fallback(native, monkeypatch):
    from decimal import Decimal
    from app.market_dataset.snapshot import canonical_json, sha256_hex
    from app.simulation import result_hashes as result

    if not native:
        monkeypatch.setattr(result, "_tree", None)
    identity = {"fidelity_mode": "AGG_TRADE_EXECUTION", "report_label": "TEST", "queue_exact": False}
    for value in [Decimal("0.00000100"), Decimal("-0.00"), Decimal("1.00E+12"), True, None,
                  "a\\b\n\"", 2**63, "中", "\x7f", 2**110, 0.125]:
        fills = [{"mark": value, "amount": Decimal("0.00400")}]
        ledger = {"count": 1, "orders": [{"order_id": "a", "qty": value}]}
        for doc in (fills, ledger):
            raw = result._financial_bytes(doc)
            if raw is not None:
                assert raw == canonical_json(doc).encode()
            assert result.financial_hash(doc) == sha256_hex(doc)
        expected = (
            sha256_hex(fills), sha256_hex(ledger),
            sha256_hex({**identity, "fills": fills, "ledger": ledger}),
        )
        assert result.result_hashes(fills, ledger, identity) == expected
        assert result.result_hashes(fills, ledger, identity, fill_hash="inner") == ("inner", *expected[1:])


def test_result_hash_streams_without_building_a_second_financial_tree(monkeypatch):
    from decimal import Decimal
    from app.simulation import result_hashes as result
    from app.market_dataset.snapshot import sha256_hex

    if result._tree is None or result.orjson is None:
        pytest.skip("optional result hash accelerator not installed")
    identity = {"fidelity_mode": "BAR_APPROX", "report_label": "APPROXIMATE"}
    fills = [{"sequence": i, "qty": Decimal("0.1000"), "maker": bool(i % 2)} for i in range(1024)]
    ledger = {"account": {"cash": Decimal("1E-7")}, "balance": "1000.000"}
    report = sha256_hex({**identity, "fills": fills, "ledger": ledger})
    monkeypatch.setattr(result, "sha256_hex", lambda value: pytest.fail("unexpected report encoding"))
    assert result.result_hashes(fills, ledger, identity) == (sha256_hex(fills), sha256_hex(ledger), report)

@pytest.mark.parametrize("native", [False, True])
def test_flat_market_events_are_detached_and_preserve_trace_hashes(monkeypatch, native):
    from dataclasses import asdict
    from decimal import Decimal
    from app.market_dataset.snapshot import MarketEvent, sha256_hex
    from app.simulation import kernel, result_hashes
    from app.simulation.execution_realism import source_event_trace

    if not native:
        monkeypatch.setattr(kernel, "record_fields", None)
        monkeypatch.setattr(result_hashes, "_tree", None)
    for extra in (True, None, 3400000000, "10.00000000", "非 ASCII", "\x7f", "a\nb",
                  {"nested": [True, 3]}, Decimal("0.1000"), 2**75, 1.25):
        event = MarketEvent(712, 1733011200101, "TRADES", {
            "source_sequence": 3289928354, "price": "96407.99000000", "qty": "0.00179000",
            "is_buyer_maker": True, "extra": extra,
        })
        row = kernel._flat_record(event)
        assert row == asdict(event) and row["payload"] is not event.payload
        assert source_event_trace(event, source_kind="AGG_TRADE")["source_event_hash"] == (
            "sha256:" + sha256_hex(asdict(event))
        )
        row["payload"]["price"] = "mutated"
        assert event.payload["price"] == "96407.99000000"
        if isinstance(extra, dict):
            row["payload"]["extra"]["nested"].clear()
            assert extra["nested"] == [True, 3]


def test_sensitivity_metrics_release_expanded_financial_rows():
    from decimal import Decimal
    import weakref
    from app.simulation.cost_sensitivity import _SensitivityResult, _scenario_wire
    from app.market_dataset.snapshot import sha256_hex

    class Row(dict):
        pass

    fills = [Row(qty=Decimal("0.10000000"), price=Decimal("12.30"))]
    ledger = {"account": Row(equity="8005.000"), "open_order_count": 11, "fee_total": "0.003"}
    proof = [weakref.ref(fills[0]), weakref.ref(ledger["account"])]
    hashes = {"fill": sha256_hex(fills), "ledger": sha256_hex(ledger)}
    result = _SensitivityResult.from_rows(fills, ledger)
    del fills, ledger
    assert all(ref() is None for ref in proof)
    row = _scenario_wire("TEST", {}, result)
    assert row["hashes"] == hashes
    assert row["metrics"] == {"fill_count": 1, "open_order_count": 11, "fee_total": "0.003",
                              "ending_equity": "8005.000"}
