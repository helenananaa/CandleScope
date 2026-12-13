import json

import pytest

from app.backtest.checkpoint_codec import checkpoint_json, checkpoint_session
from app.backtest.identity import canonical_json, sha256_hex
from app.backtest.strategy.protocol import StrategyProviderSession, StrategyProviderError


@pytest.mark.parametrize("state", [
    {"unicode": "中文\x7f\ud800", "float": 1e-7, "big": 2**100, "list": [False, None, "x"]},
    {}, [], False, None, "", {"tuple": (1, 2, 3)},
])
def test_checkpoint_fragments_equal_original_bytes_and_hashes(state):
    class Provider:
        def snapshot(self):
            return state
    current = StrategyProviderSession(Provider(), run_id="test")
    expected = current.snapshot()
    snapshot, encoded, size = checkpoint_session(current)
    assert snapshot == expected
    assert encoded == canonical_json(expected)
    assert size == len(canonical_json(state or {}).encode("utf-8"))
    payload = {"provider": snapshot, "engine": {"a": [1, "中文"]}, "sequence": 9}
    actual = checkpoint_json(payload, encoded)
    assert actual == canonical_json(payload)
    assert sha256_hex(actual) == sha256_hex(payload)


def test_provider_payload_is_captured_and_encoded_once(monkeypatch):
    state = {"big": ["a"] * 10000}
    captures = []
    class Provider:
        def snapshot(self):
            captures.append(1)
            return state
    dumps, encodings = json.dumps, []
    def tracked(value, *args, **kwargs):
        if value is state:
            encodings.append(1)
        return dumps(value, *args, **kwargs)
    monkeypatch.setattr(json, "dumps", tracked)
    snapshot, encoded, _ = checkpoint_session(StrategyProviderSession(Provider(), run_id="test"))
    checkpoint_json({"provider": snapshot}, encoded)
    assert len(captures) == len(encodings) == 1


@pytest.mark.parametrize("state", [{"bad": float("nan")}, {"bad": object()}])
def test_encoding_keeps_strict_provider_errors(state):
    class Provider:
        def snapshot(self):
            return state
    current = StrategyProviderSession(Provider(), run_id="test")
    with pytest.raises((TypeError, ValueError)) as original:
        current.snapshot()
    with pytest.raises(type(original.value)):
        checkpoint_session(current)


@pytest.mark.parametrize("reuse", ["0", "1"])
def test_history_logical_size_matches_expanded_utf8(reuse, monkeypatch):
    from app.backtest.checkpoint_history import CHUNK_SIZE, HistoryEncoder

    monkeypatch.setenv("BACKTEST_REUSE_HISTORY_JSON_ENABLED", reuse)
    encoder = HistoryEncoder(dict)
    items = []
    for count in (0, 1, CHUNK_SIZE, CHUNK_SIZE + 3, CHUNK_SIZE * 2):
        items.extend({"x": i, "tag": "价\u007f"} for i in range(len(items), count))
        encoder.begin()
        encoded = encoder("fills", items)
        assert len(canonical_json(encoded).encode()) + encoder.logical_extra == len(canonical_json(items).encode())


def test_chunk_publication_reparses_a_replaced_manifest():
    from app.backtest.checkpoint_history import ENCODING, HistoryEncoder, publish_chunks
    history = HistoryEncoder(dict)
    payload = {"historyEncoding": ENCODING, "checkpointMode": "BAR",
               "engine": {"orders": history("orders", []), "fills": history("fills", [])}}
    chunks = history.publication(canonical_json(payload), payload)
    payload["engine"]["orders"]["chunks"].append("bad")
    with pytest.raises(ValueError, match="chunk address"):
        publish_chunks(None, {"history_chunks": chunks, "payload_json": canonical_json(payload)})


@pytest.mark.parametrize("mode", ["BAR", "TRADE_TAPE", "DUAL_CLOCK"])
@pytest.mark.parametrize("reuse", ["0", "1"])
def test_checkpoint_curve_keeps_daily_close_mutable_and_restores_exact_bytes(tmp_path, monkeypatch, mode, reuse):
    from app.backtest.checkpoint_history import (
        BAR_CURVE_ENCODING, CHUNK_SIZE, HistoryEncoder, TRADE_CURVE_ENCODING, history_engine,
        trade_history_encoder,
    )
    from app.backtest.errors import BacktestError
    from app.simulation import DualClockSimulationKernel, SimulationKernel
    from app.simulation.trade_kernel import TradeSimulationKernel
    from tests.test_trade_strategy_performance import repository

    monkeypatch.setenv("BACKTEST_REUSE_HISTORY_JSON_ENABLED", reuse)
    monkeypatch.setenv("BACKTEST_EXTENDED_TRADE_HISTORY_ENABLED", "1")
    options = {"equity_curve_mode": "UTC_DAILY_CLOSE_V1"}
    if mode == "BAR":
        kernel = SimulationKernel(**options)
        history = HistoryEncoder(kernel._record_encoder)
    else:
        kernel = DualClockSimulationKernel("1m", **options) if mode == "DUAL_CLOCK" else TradeSimulationKernel(**options)
        history = trade_history_encoder()
    engine = kernel.execution if mode == "DUAL_CLOCK" else kernel
    repo = repository(tmp_path)
    try:
        for sequence, count in enumerate((256, 257, 512, 512, 513), 1):
            for day in range(len(engine.equity_curve), count):
                engine._record_equity_point({"event_time_ms": day * 86400000, "equity": str(day)})
            engine._record_equity_point({"event_time_ms": (count - 1) * 86400000 + sequence,
                                         "equity": str(sequence), "note": "收盘"})
            history.begin()
            full = {"checkpointMode": mode, "provider": {}, "engine": kernel.snapshot()}
            payload = {**full, "engine": kernel.snapshot(history_encoder=history)}
            extra = history.attach(payload, engine.equity_curve)
            raw = checkpoint_json(payload, "{}", history=history)
            assert raw == canonical_json(payload)
            assert len(raw.encode()) + extra == len(canonical_json(full).encode())
            curve = history_engine(payload)["equity_curve"]
            if count <= CHUNK_SIZE:
                assert type(curve) is list
            else:
                assert payload["historyEncoding"] == (BAR_CURVE_ENCODING if mode == "BAR" else TRADE_CURVE_ENCODING)
                assert len(curve["chunks"]) == (count - 1) // CHUNK_SIZE
                assert curve["tail"][-1] == engine.equity_curve[-1]
            assert len(history.pending) == int(count in (257, 513))
            assert repo.save_checkpoint({
                "run_id": "r", "generation": 1, "sequence": sequence, "created_at_ms": sequence,
                "payload_json": raw, "state_hash": "sha256:" + sha256_hex(raw),
                "history_chunks": history.publication(raw, payload),
            })
            history.pending.clear()
            saved = repo.latest_checkpoint("r")
            assert saved["payload_json"] == canonical_json(full)
            assert saved["state_hash"] == "sha256:" + sha256_hex(full)
        repo.connection.execute("DELETE FROM backtest_checkpoint_chunks WHERE run_id='r'")
        with pytest.raises(BacktestError, match="CHECKPOINT_CORRUPT"):
            repo.latest_checkpoint("r")
    finally:
        repo.close()
