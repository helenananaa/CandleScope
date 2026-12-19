"""Bounded source receipts only; full cold recovery is a separate consumer gate."""

from dataclasses import replace, FrozenInstanceError
import json

import pytest

from app.data_engine.aggregation.blocks import BlockUnavailable, BlockRevisionChanged
from app.data_engine.aggregation.source_window import (
    SourceWindowVersion,
    MAX_SOURCE_DATA_BYTES,
)
from app.data_engine.ingestion.models import (
    MarketEvent,
    StreamType,
    DataSource,
    StreamDescriptor,
)
from app.data_engine.storage import klines_repo, kline_sources, source_retention

W = 60000
DESC = StreamDescriptor(
    "BTCUSDT", StreamType.KLINE, interval="1m", market_type="futures"
)
KEY = kline_sources.series(DESC)


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", tmp_path / "source.sqlite")
    klines_repo.init_klines_storage()


def record(
    index,
    *,
    quote=2.0,
    closed=True,
    sequence=None,
    conn=None,
    high=20.0,
    source=DataSource.WEBSOCKET,
    watermark=None,
):
    opened = index * W
    seq = opened + W + 1 if sequence is None else sequence
    envelope = dict(
        open="10",
        high=str(high),
        low="5",
        close="11",
        volume="1",
        quoteVolume=str(quote),
        trades=1,
        takerBuyBaseVolume="0.5",
        takerBuyQuoteVolume="1",
        closeTime=opened + W - 1,
        eventTime=seq,
    )
    data = dict(
        interval="1m",
        open_time=opened,
        close_time=opened + W - 1,
        is_closed=closed,
        open=10.0,
        high=high,
        low=5.0,
        close=11.0,
        volume=1.0,
        quote_volume=quote,
        trades=1,
        taker_buy_base=0.5,
        taker_buy_quote=1.0,
        source_candle=envelope,
    )
    event = MarketEvent(
        event_type=StreamType.KLINE,
        symbol="BTCUSDT",
        event_time_ms=seq,
        received_at_ms=seq + 1,
        source=source,
        exchange="binance",
        market_type="futures",
        data=data,
    )
    return kline_sources.record(event, DESC, _connection=conn, rest_watermark=watermark)


def test_large_source_only_window_reads_finite_immutable_pages_and_no_canonical_rows(
    database, monkeypatch
):
    with klines_repo._connect() as conn:
        kline_sources._schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        for i in range(257):
            record(i, conn=conn)
        conn.commit()
    version = kline_sources.capture_source_window(KEY, 0, 257 * W, W)
    assert version.closed_count == version.revision_sum == 257
    statements = []
    connect = klines_repo._connect

    def traced():
        conn = connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(klines_repo, "_connect", traced)
    pages = []
    position = 0
    while position is not None:
        page = kline_sources.read_source_window_page(version, position)
        pages.append(page)
        position = page.next_position_ms
    assert [len(p.components) for p in pages] == [128, 128, 1]
    assert [x["data"]["open_time"] for p in pages for x in p.components] == list(
        range(0, 257 * W, W)
    )
    with pytest.raises(TypeError):
        pages[0].components[0]["data"]["volume"] = 999
    with pytest.raises(FrozenInstanceError):
        version.revision_sum = 999
    selects = [s for s in statements if "o.data_json" in s]
    assert len(selects) == 3 and all("LIMIT 128" in s for s in selects)
    assert not klines_repo.query_klines("BTCUSDT", "1m", market_type="futures")


def test_partial_source_window_keeps_gap_and_excludes_future_forming_tail(database):
    record(0)
    record(1, closed=False)
    record(2)
    record(3, closed=False)
    version = kline_sources.capture_source_window(KEY, 0, 7 * W, W)
    assert (
        version.through_ms == 3 * W
        and version.closed_count == version.revision_sum == 2
    )
    page = kline_sources.read_source_window_page(version, max_rows=1)
    assert [x["data"]["open_time"] for x in page.components] == [0]
    assert page.next_position_ms == W
    page = kline_sources.read_source_window_page(
        version, page.next_position_ms, max_rows=1
    )
    assert [x["data"]["open_time"] for x in page.components] == [
        2 * W
    ] and page.next_position_ms is None
    # Former gap becomes confirmed, so old source content proof is stale.
    record(1, closed=True, sequence=9 * W)
    with pytest.raises(BlockRevisionChanged):
        kline_sources.read_source_window_page(version)


def test_stale_duplicate_identical_and_unrelated_activity_do_not_invalidate_content(
    database,
):
    first = record(0)
    record(1)
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    record(0, sequence=4 * W)  # Identical values, newer selected observation.
    record(0, quote=999, sequence=1)  # Audited, but not selected.
    record(9)
    with klines_repo._connect() as conn:
        assert kline_sources.source_window_current(conn, version)
    assert kline_sources.rest_watermark() > version.revision_sum
    assert kline_sources.read_source_window_page(version).version == version
    kline_sources.acknowledge(first["ref"])
    source_retention.compact(retention_days=1, now_ms=3 * 86400000)
    with klines_repo._connect() as conn:
        assert kline_sources.source_window_current(conn, version)


def test_opposite_corrections_change_proof_even_when_total_is_equal(database):
    record(0)
    record(1)
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    record(0, quote=1.0, sequence=4 * W)
    record(1, quote=3.0, sequence=4 * W)
    new = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    assert (
        new.closed_count == version.closed_count
        and new.revision_sum == version.revision_sum + 2
    )
    with pytest.raises(BlockRevisionChanged):
        kline_sources.read_source_window_page(version)
    assert (
        sum(
            x["data"]["quote_volume"]
            for x in kline_sources.read_source_window_page(new).components
        )
        == 4
    )


def test_source_transaction_rollback_does_not_expire_committed_receipt(database):
    record(0)
    version = kline_sources.capture_source_window(KEY, 0, W, W)
    with klines_repo._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        record(0, quote=1.0, sequence=4 * W, conn=conn)
        assert not kline_sources.source_window_current(conn, version)
        conn.rollback()
        assert kline_sources.source_window_current(conn, version)
    assert (
        kline_sources.read_source_window_page(version).components[0]["data"][
            "quote_volume"
        ]
        == 2
    )


def test_change_after_page_read_is_rejected_before_return(database, monkeypatch):
    record(0)
    record(1)
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    current = kline_sources.source_window_current
    calls = []

    def check(conn, proof):
        calls.append(1)
        if len(calls) == 2:
            record(0, quote=1.0, sequence=4 * W)
        return current(conn, proof)

    monkeypatch.setattr(kline_sources, "source_window_current", check)
    with pytest.raises(BlockRevisionChanged):
        kline_sources.read_source_window_page(version)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "variant", ["oversize", "malformed", "off-grid", "unclosed-json", "close-time"]
)
def test_unusable_selected_json_never_becomes_a_successful_page(database, variant):
    record(0)
    version = kline_sources.capture_source_window(KEY, 0, W, W)
    with klines_repo._connect() as conn:
        row = conn.execute(
            "SELECT data_json FROM kline_source_observations WHERE id=1"
        ).fetchone()
        data = json.loads(row[0])
        if variant == "oversize":
            data["extra"] = "x" * MAX_SOURCE_DATA_BYTES
        elif variant == "off-grid":
            data["open_time"] = 1
        elif variant == "unclosed-json":
            data["is_closed"] = False
        elif variant == "close-time":
            data["close_time"] += 1
        payload = "{" if variant == "malformed" else json.dumps(data)
        conn.execute(
            "UPDATE kline_source_observations SET data_json=? WHERE id=1", (payload,)
        )
        conn.commit()
    with pytest.raises(BlockUnavailable):
        kline_sources.read_source_window_page(version)


@pytest.mark.parametrize("max_rows", [0, 129, True, -1])
def test_page_limit_is_enforced_before_read(database, max_rows):
    record(0)
    version = kline_sources.capture_source_window(KEY, 0, W, W)
    with pytest.raises(ValueError):
        kline_sources.read_source_window_page(version, max_rows=max_rows)


@pytest.mark.parametrize(
    "args",
    [
        (KEY, 0, 65537 * W, W),
        ("x" * 1025, 0, W, W),
        ("[]", 0, W, W),
        (KEY, 1, W, W),
        (KEY, 0, W, 1000),
        (KEY, 0, True, W),
        (KEY, 0, W, True),
    ],
)
def test_invalid_or_unbounded_window_is_rejected(database, args):
    with pytest.raises(ValueError):
        kline_sources.capture_source_window(*args)


def test_empty_window_does_not_manufacture_zero_data(database):
    record(1, closed=False)
    with pytest.raises(BlockUnavailable):
        kline_sources.capture_source_window(KEY, 0, 2 * W, W)


def test_missing_source_journal_is_unavailable_without_creating_schema(database):
    with pytest.raises(BlockUnavailable):
        kline_sources.capture_source_window(KEY, 0, W, W)
    with klines_repo._connect() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='kline_source_heads'"
            ).fetchone()
            is None
        )


def incoming(index, *, quote=2.0, closed=True, ref=None):
    from app.data_engine.bar_aggregator.models import (
        BarInput,
        BarInputSource,
        MergeMode,
    )
    from app.data_engine.market_data.kline_metrics import declared_enhanced_fields

    values = dict(
        open=10.0,
        high=20.0,
        low=5.0,
        close=11.0,
        volume=1.0,
        quote_volume=quote,
        trades=1,
        taker_buy_base=0.5,
        taker_buy_quote=1.0,
    )
    return BarInput(
        symbol="BTCUSDT",
        exchange="binance",
        market_type="futures",
        source_interval="1m",
        source=BarInputSource.CORRECTION,
        merge_mode=MergeMode.COMPONENT,
        open_time_ms=index * W,
        close_time_ms=(index + 1) * W - 1,
        is_closed=closed,
        enhanced_fields=declared_enhanced_fields("binance", "futures", values),
        extra={"source_ref": ref or dict(series=KEY, open_time=index * W, revision=1)},
        **values,
    )


def fold(count, index=0, *, cancel=None, source=None):
    from threading import Event
    from app.data_engine.storage.source_window_summary import fold_source_window

    return fold_source_window(
        KEY, 0, count * W, W, source or incoming(index), cancel or Event()
    )


def test_folding_large_source_only_window_keeps_summary_and_one_leaf(database):
    from app.data_engine.bar_aggregator.bar_state import ComponentSnapshotOHLCVMerge

    with klines_repo._connect() as conn:
        kline_sources._schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        for i in range(2048):
            record(i, conn=conn)
        conn.commit()
    summary = fold(2048)
    assert len(summary.parts) == 1 and summary.pages == 16
    assert summary.estimated_bytes < 32768
    assert not summary.covers(0) and summary.covers(W) and summary.covers(2047 * W)
    result = summary.merge(
        [ComponentSnapshotOHLCVMerge._snapshot_from_input(incoming(0))]
    )
    assert result.count == 2048 and result.values.quote_volume == 4096
    assert result.coverage(0, 2048 * W).closed
    assert not klines_repo.query_klines("BTCUSDT", "1m", market_type="futures")


def test_fold_checks_only_one_canonical_query_per_source_page_and_rejects_late_conflict(
    database, monkeypatch
):
    from contextlib import closing

    with closing(klines_repo._connect()) as conn, conn:
        kline_sources._schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        for i in range(259):
            record(i, conn=conn, quote=1.25 + i * 0.001)
    tail = kline_sources.latest(DESC, 258 * W)["data"]
    klines_repo.upsert_klines("BTCUSDT", "1m", [tail], source="backfill", market_type="futures")
    connect = klines_repo._connect
    canonical_reads = []

    def traced():
        conn = connect()
        conn.set_trace_callback(lambda sql: canonical_reads.append(sql) if "FROM klines WHERE" in sql else None)
        return conn

    monkeypatch.setattr(klines_repo, "_connect", traced)
    summary = fold(259, source=incoming(0, quote=1.25))
    assert len(canonical_reads) == summary.pages == 3
    assert summary.parts[0].count == 258
    assert summary.parts[0].values.trades == 258
    with closing(connect()) as conn, conn:
        conn.execute("UPDATE klines SET high=101 WHERE interval='1m' AND open_time=?", (258 * W,))
    with pytest.raises(BlockRevisionChanged, match="canonical source differs"):
        fold(259, source=incoming(0, quote=1.25))


def test_sparse_closed_runs_merge_interior_forming_hole_in_time_order(database):
    from app.data_engine.bar_aggregator.bar_state import ComponentSnapshotOHLCVMerge

    record(0)
    record(1, closed=False)
    record(2)
    record(3)
    summary = fold(4, index=3)
    assert [part.first for part in summary.parts] == [0, 2 * W]
    hole = replace(incoming(1, closed=False), close=19.0)
    latest = replace(incoming(3), close=12.0)
    rows = [ComponentSnapshotOHLCVMerge._snapshot_from_input(v) for v in (hole, latest)]
    result = summary.merge(rows)
    assert result.values.open == 10.0 and result.values.close == 12.0
    assert result.count == 4 and result.values.volume == 4
    assert not result.coverage(0, 4 * W).closed
    assert not summary.covers(W)
    with pytest.raises(ValueError):
        summary.merge([ComponentSnapshotOHLCVMerge._snapshot_from_input(incoming(2))])


def test_folding_rejects_correction_after_final_page_and_cancel(database, monkeypatch):
    from threading import Event

    record(0)
    record(1)
    read = kline_sources.read_source_window_page

    def changed(*a, **kw):
        page = read(*a, **kw)
        record(1, quote=1.0, sequence=4 * W)
        return page

    monkeypatch.setattr(kline_sources, "read_source_window_page", changed)
    with pytest.raises(BlockRevisionChanged):
        fold(2)
    cancel = Event()
    cancel.set()
    with pytest.raises(BlockUnavailable, match="cancelled"):
        fold(2, cancel=cancel)


def test_excessive_source_fragmentation_has_explicit_bounded_failure(database):
    from app.data_engine.memory_budget import MemoryBudgetExceeded

    for i in range(0, 70, 2):
        record(i)
    with pytest.raises(MemoryBudgetExceeded, match="fragmented"):
        fold(70)


def test_source_summary_rejects_stale_incoming_ref_or_mismatched_value(database):
    record(0)
    record(1)
    with pytest.raises(BlockRevisionChanged):
        fold(2, source=incoming(0, ref=dict(series=KEY, open_time=0, revision=9)))
    with pytest.raises(BlockUnavailable):
        fold(2, source=incoming(0, quote=999))


@pytest.mark.parametrize("count", [2, 2048, 10007])
def test_default_manager_cold_rebuild_has_no_native_rows_and_compact_durable_proof(
    database, count
):
    import asyncio
    from app.data_engine.data_manager import DataManager

    async def run():
        with klines_repo._connect() as conn:
            kline_sources._schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            for i in range(count):
                record(i, conn=conn)
            conn.commit()
        manager = DataManager()
        manager.set_storage(klines_repo.KlinesRepoAdapter())
        manager._started = True
        aggregator = manager.bar_aggregator
        interval = str(count) + "m"
        aggregator.add_target("BTCUSDT", interval, market_type="futures")
        events = []
        consumer_events = []

        async def consumer(event):
            consumer_events.append((event.event_type.value, event.detail))

        manager.event_bus.subscribe(consumer)

        async def collect(event):
            events.append(event.event_type.value)

        aggregator.publisher.on_bar_event(collect)
        try:
            ref = record(0, quote=1.0, sequence=2 * count * W)["ref"]
            await aggregator.ingest_bar_input(
                "binance",
                "futures",
                "BTCUSDT",
                interval,
                incoming(0, quote=1.0, ref=ref),
            )
            await manager.aggregator_bridge.delivery.flush_pending()
            state = aggregator.get_pipeline(interval).bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            assert state._source_recovery is not None and state._history_prefix is None
            assert len(state.source_snapshots) == len(state.source_refs) == 1
            assert state.quote_volume == 2 * count - 1 and state.tick_count == count
            assert (
                state.preview_input_version == state.preview_computed_version == count
            )
            assert events == ["bar.updated", "bar.closed"]
            assert [event[0] for event in consumer_events] == events
            assert consumer_events[-1][1]["canonical_reconciled"] is False
            assert (
                state.status.value == "closed"
                and state.finality.value == "authoritative"
            )
            stored = klines_repo.query_klines(
                "BTCUSDT", interval, market_type="futures"
            )
            assert len(stored) == 1 and stored[0]["quote_volume"] == 2 * count - 1
            assert stored[0]["source"] == "source_snapshot_verified"
            assert not klines_repo.query_klines("BTCUSDT", "1m", market_type="futures")
            with klines_repo._connect() as conn:
                payloads = [
                    json.loads(r[0])
                    for r in conn.execute("SELECT payload FROM bar_delivery")
                ]
            assert payloads and max(len(json.dumps(p)) for p in payloads) < 6000
            assert all(
                len(p["storage_row"].get("source_refs", [])) <= 1 for p in payloads
            )
            assert manager.memory_budget.snapshot()["reserved_bytes"] == 0
            assert aggregator.memory_usage()["source_recovery_bytes"] > 0
            ref = record(0, quote=3.0, sequence=2 * count * W + 1)["ref"]
            await aggregator.ingest_bar_input(
                "binance",
                "futures",
                "BTCUSDT",
                interval,
                incoming(0, quote=3.0, ref=ref),
            )
            await manager.aggregator_bridge.delivery.flush_pending()
            assert state.quote_volume == 2 * count + 1 and state.tick_count == count
            assert (
                state.preview_input_version
                == state.preview_computed_version
                == count + 1
            )
            assert events == ["bar.updated", "bar.closed", "bar.amended"]
            assert [event[0] for event in consumer_events] == events
            assert consumer_events[-1][1]["canonical_reconciled"] is False
            assert len(state.source_refs) == len(state.source_snapshots) == 1
            stored = klines_repo.query_klines(
                "BTCUSDT", interval, market_type="futures"
            )
            assert len(stored) == 1 and stored[0]["quote_volume"] == 2 * count + 1
        finally:
            await manager.shutdown()

    asyncio.run(run())


def manager_for(interval):
    from app.data_engine.data_manager import DataManager

    manager = DataManager()
    manager.set_storage(klines_repo.KlinesRepoAdapter())
    manager._started = True
    manager.bar_aggregator.add_target("BTCUSDT", interval, market_type="futures")
    return manager


async def feed(manager, interval, value):
    await manager.bar_aggregator.ingest_bar_input(
        "binance", "futures", "BTCUSDT", interval, value
    )
    await manager.aggregator_bridge.delivery.flush_pending()


def test_sparse_cold_builder_keeps_and_then_replaces_interior_forming_hole(
    database, monkeypatch
):
    import asyncio

    clock = [4 * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        for i in (0, 2, 3):
            record(i)
        manager = manager_for("7m")
        try:
            await feed(manager, "7m", incoming(3))
            state = manager.bar_aggregator.get_pipeline("7m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            assert state.status.value == "forming" and state.tick_count == 3
            ref = record(1, closed=False, high=100.0)["ref"]
            await feed(
                manager, "7m", replace(incoming(1, closed=False, ref=ref), high=100.0)
            )
            assert (
                state.status.value == "forming"
                and state.high == 100.0
                and state.close == 11.0
            )
            assert state.tick_count == 4 and state.volume == 4
            assert not klines_repo.query_klines("BTCUSDT", "7m", market_type="futures")
            ref = record(1, closed=True, sequence=4 * W + 10)["ref"]
            await feed(manager, "7m", incoming(1, ref=ref))
            assert (
                state.status.value == "forming"
                and state.high == 20.0
                and state.close == 11.0
            )
            assert (
                state.quote_volume == 8
                and state.tick_count == 4
                and len(state.source_refs) == 1
            )
            for i in (4, 5, 6):
                clock[0] = (i + 1) * W + 1000
                ref = record(i)["ref"]
                await feed(manager, "7m", incoming(i, ref=ref))
            assert state.status.value == "closed" and state.tick_count == 7
            stored = klines_repo.query_klines("BTCUSDT", "7m", market_type="futures")
            assert (
                len(stored) == 1
                and stored[0]["high"] == 20.0
                and stored[0]["quote_volume"] == 14
            )
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("mutation", ["opposite", "target-delete", "source-delete", "permission-upgrade", "permission-upgrade-delete"])
def test_original_writer_rechecks_compact_source_content_and_original_permission_after_enqueue(
    database, monkeypatch, mutation
):
    import asyncio

    async def run():
        for i in range(3):
            record(i)
        if mutation.startswith('permission-upgrade'):
            klines_repo.upsert_klines('ETHUSDT','1m',[dict(open_time=0,close_time=W-1,open=10.,high=20.,low=5.,close=11.,volume=1.,quote_volume=2.,trades=1,taker_buy_base=.5,taker_buy_quote=1.)],market_type='futures')
        manager = manager_for("3m")
        journal = manager.aggregator_bridge.delivery.journal
        enqueue = journal.enqueue

        def changed(event_id, payload):
            result = enqueue(event_id, payload)
            if mutation == "opposite":
                record(1, quote=1.0, sequence=9 * W)
                record(2, quote=3.0, sequence=9 * W)
            elif mutation.startswith('permission-upgrade'):
                from app.data_engine.storage.revisions import Acquisition, acquisition_scope, current_revision
                if mutation.endswith('-delete'):
                    klines_repo.delete_klines('BTCUSDT','3m',market_type='futures')
                watermark = kline_sources.rest_watermark()
                with klines_repo._connect() as conn:
                    head = current_revision(conn)
                with acquisition_scope(Acquisition(head,delete_revision=head)):
                    for index in range(3):
                        record(index,source=DataSource.HTTP_BACKFILL,watermark=watermark,sequence=9*W)
            else:
                klines_repo.delete_klines(
                    "BTCUSDT",
                    "3m" if mutation == "target-delete" else "1m",
                    market_type="futures",
                )
            return result

        monkeypatch.setattr(journal, "enqueue", changed)
        events = []
        recoveries = []

        async def collect(event):
            events.append(event)

        async def recover(error):
            recoveries.append(error)

        manager.event_bus.subscribe(collect, on_recovery=recover)
        try:
            await manager.bar_aggregator.ingest_bar_input(
                "binance", "futures", "BTCUSDT", "3m", incoming(0)
            )
            await manager.aggregator_bridge.delivery.flush()
            if mutation == 'permission-upgrade':
                rows = klines_repo.query_klines('BTCUSDT','3m',market_type='futures')
                assert len(rows) == 1 and rows[0]['quote_volume'] == 6
                with klines_repo._connect() as conn:
                    item = conn.execute('SELECT phase,payload FROM bar_delivery').fetchone()
                assert item['phase'] == 'published'
                assert json.loads(item['payload'])['storage_row']['source_window']['permission_floor'] == 0
                assert not recoveries
                assert sum(e.event_type.value == 'bar.closed' for e in events) == 1
                return
            assert not klines_repo.query_klines("BTCUSDT", "3m", market_type="futures")
            with klines_repo._connect() as conn:
                receipt = conn.execute(
                    "SELECT phase,recovery_required FROM bar_delivery"
                ).fetchone()
            assert receipt["phase"] == "rejected"
            assert recoveries
            assert recoveries[0].to_dict()["reason"] == "source_revision_superseded"
            assert not any(
                e.event_type.value in ("bar.closed", "bar.amended") for e in events
            )
            assert kline_sources.pending(
                DESC
            )  # Rebuild/selection never acknowledges the source owner.
        finally:
            await manager.shutdown()

    asyncio.run(run())


def test_source_content_permission_is_not_renewed_by_identical_replay(database):
    record(0)
    record(1)
    before = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    klines_repo.delete_klines("BTCUSDT", "2m", market_type="futures")
    record(0, sequence=9 * W)
    record(1, sequence=9 * W)
    same = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    assert same.permission_floor == before.permission_floor == 0
    assert same.acquisition_revision > before.acquisition_revision
    with klines_repo._connect() as conn:
        assert kline_sources.source_window_current(conn, same)
        assert not kline_sources.source_window_allows_target(conn, same, "2m")
    # Fresh changed selected values for every component can carry their own
    # actual source-owner permission; an old sibling cannot borrow this floor.
    record(0, quote=1.0, sequence=10 * W)
    partial = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    with klines_repo._connect() as conn:
        assert not kline_sources.source_window_allows_target(conn, partial, "2m")
    record(1, quote=3.0, sequence=10 * W)
    fresh = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    assert fresh.permission_floor == same.acquisition_revision
    with klines_repo._connect() as conn:
        assert kline_sources.source_window_allows_target(conn, fresh, "2m")


@pytest.mark.parametrize(
    "action", ["cancel", "detach", "rebind", "config", "strategy", "input", "permission", "identity", "close"]
)
def test_cold_source_worker_keeps_budget_and_cannot_adopt_after_lifetime_change(
    database, monkeypatch, action
):
    import asyncio, threading
    from app.data_engine.aggregation.blocks import BlockRevisionChanged

    async def run():
        for i in range(3):
            record(i)
        manager = manager_for("3m")
        storage = manager.query_engine.storage
        original = storage.fold_source_window
        entered, released = threading.Event(), threading.Event()

        def blocked(*args):
            entered.set()
            assert released.wait(10)
            return original(*args)

        monkeypatch.setattr(storage, "fold_source_window", blocked)
        value = incoming(0)
        task = asyncio.create_task(
            manager.bar_aggregator.ingest_bar_input(
                "binance", "futures", "BTCUSDT", "3m", value
            )
        )
        closing = None
        try:
            async with asyncio.timeout(5):
                while not entered.is_set() and not task.done():
                    await asyncio.sleep(0.01)
            assert entered.is_set() and not task.done()
            assert manager.memory_budget.snapshot()["reserved_bytes"] >= 4 * 1024 * 1024
            if action == "cancel":
                task.cancel()
            elif action == "detach":
                manager.bar_aggregator.remove_target(
                    "BTCUSDT", "3m", market_type="futures"
                )
            elif action == "rebind":
                manager.set_storage(klines_repo.KlinesRepoAdapter())
            elif action == "config":
                manager.bar_aggregator._cfg = replace(
                    manager.bar_aggregator.config, update_throttle_ms=17
                )
            elif action == "strategy":
                manager.bar_aggregator.get_pipeline(
                    "3m"
                ).bar_state._component_merge_strategy.apply = lambda *a, **kw: None
            elif action == "input":
                value.volume = 999
            elif action == "permission":
                value.extra['source_permission_floor'] = 0
            elif action == "identity":
                value.series_identity = replace(value.identity, provider_id='other')
            else:
                closing = asyncio.create_task(manager.history_prefix_runtime.close())
            await asyncio.sleep(0.02)
            assert (
                not task.done()
                and manager.memory_budget.snapshot()["reserved_bytes"] > 0
            )
            released.set()
            result = (await asyncio.gather(task, return_exceptions=True))[0]
            assert isinstance(result, (asyncio.CancelledError, BlockRevisionChanged)), (
                repr(result)
            )
            if closing is not None:
                await closing
            assert not klines_repo.query_klines("BTCUSDT", "3m", market_type="futures")
            assert (
                manager.bar_aggregator.get_pipeline("3m").bar_state.get_state(
                    "binance", "futures", "BTCUSDT", 0
                )
                is None
            )
            assert manager.memory_budget.snapshot()["reserved_bytes"] == 0
        finally:
            released.set()
            await asyncio.gather(task, return_exceptions=True)
            if closing is not None:
                await asyncio.gather(closing, return_exceptions=True)
            await manager.shutdown()

    asyncio.run(run())


def test_legacy_source_heads_keep_unknown_permission_without_a_read_migration(database):
    record(0)
    record(1)
    with klines_repo._connect() as conn:
        conn.execute("ALTER TABLE kline_source_heads DROP COLUMN permission_floor")
        conn.commit()
    legacy = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    assert legacy.permission_floor == 0
    with klines_repo._connect() as conn:
        assert "permission_floor" not in {
            r[1] for r in conn.execute("PRAGMA table_info(kline_source_heads)")
        }
        assert kline_sources.source_window_allows_target(conn, legacy, "2m")
    klines_repo.delete_klines("BTCUSDT", "2m", market_type="futures")
    after = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    with klines_repo._connect() as conn:
        assert not kline_sources.source_window_allows_target(conn, after, "2m")
    # Only the original next journal write performs its additive migration.
    record(0, sequence=9 * W)
    with klines_repo._connect() as conn:
        assert "permission_floor" in {
            r[1] for r in conn.execute("PRAGMA table_info(kline_source_heads)")
        }
        assert (
            conn.execute(
                "SELECT MIN(permission_floor) FROM kline_source_heads"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM kline_source_observations").fetchone()[0]
            == 3
        )


def test_reconstruction_budget_refusal_leaves_source_receipts_and_no_builder(
    database, monkeypatch
):
    import asyncio
    from app.data_engine.memory_budget import MemoryBudgetExceeded

    async def run():
        record(0)
        record(1)
        manager = manager_for("2m")
        manager.memory_budget.total_bytes = 1024 * 1024

        def legacy(*args):
            raise AssertionError("budget refusal fell back to the full source window")

        monkeypatch.setattr(
            manager.query_engine.storage, "read_source_components", legacy
        )
        try:
            with pytest.raises(MemoryBudgetExceeded):
                await manager.bar_aggregator.ingest_bar_input(
                    "binance", "futures", "BTCUSDT", "2m", incoming(0)
                )
            assert (
                manager.bar_aggregator.get_pipeline("2m").bar_state.get_state(
                    "binance", "futures", "BTCUSDT", 0
                )
                is None
            )
            assert manager.memory_budget.snapshot()["reserved_bytes"] == 0
            assert manager.memory_budget.snapshot()["admission_rejections"] > 0
            assert len(kline_sources.pending(DESC)) == 2
            assert not klines_repo.query_klines("BTCUSDT", "2m", market_type="futures")
        finally:
            await manager.shutdown()

    asyncio.run(run())


def test_cold_builder_compacts_confirmed_live_tail_at_original_128_quantum(
    database, monkeypatch
):
    import asyncio

    clock = [2 * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        record(0)
        record(1)
        manager = manager_for("10007m")
        events = []

        async def collect(event):
            events.append(event.event_type.value)

        manager.bar_aggregator.publisher.on_bar_event(collect)
        try:
            await feed(manager, "10007m", incoming(0))
            state = manager.bar_aggregator.get_pipeline("10007m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            for i in range(2, 131):
                clock[0] = (i + 1) * W + 1000
                ref = record(i)["ref"]
                await feed(manager, "10007m", incoming(i, ref=ref))
                assert len(state.source_snapshots) <= 128
            assert (
                state.status.value == "forming"
                and state.tick_count == 131
                and state.volume == 131
            )
            assert (
                state.quote_volume == 262
                and state._source_recovery.version.through_ms == 130 * W
            )
            assert len(state.source_snapshots) == len(state.source_refs) == 2
            assert events == ["bar.updated"] * 130
            assert manager.memory_budget.snapshot()["reserved_bytes"] == 0
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["journal", "canonical"])
def test_forming_input_cannot_publish_a_stale_selected_source_summary(
    database, monkeypatch, change
):
    import asyncio

    clock = [2 * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        record(0)
        record(1)
        if change == "canonical":
            page = kline_sources.read_source_window_page(
                kline_sources.capture_source_window(KEY, 0, 2 * W, W)
            )
            klines_repo.upsert_klines(
                "BTCUSDT",
                "1m",
                [dict(c["data"]) for c in page.components],
                source="backfill",
                market_type="futures",
            )
        manager = manager_for("5m")
        events = []

        async def collect(event):
            events.append((event.event_type.value, event.bar.high))

        manager.bar_aggregator.publisher.on_bar_event(collect)
        try:
            await feed(manager, "5m", incoming(0))
            state = manager.bar_aggregator.get_pipeline("5m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            assert state.high == 20.0 and state._source_recovery is not None
            if change == "journal":
                record(1, high=100.0, sequence=2 * W + 800)
            else:
                with klines_repo._connect() as conn:
                    conn.execute(
                        "UPDATE klines SET high=100 WHERE interval='1m' AND open_time=?",
                        (W,),
                    )
                    conn.commit()
            ref = record(2, closed=False, sequence=2 * W + 900)["ref"]
            value = incoming(2, closed=False, ref=ref)
            clock[0] += 1000  # Preserve the original 50ms update throttle.
            before = list(events)
            if change == "journal":
                await feed(manager, "5m", value)
                assert state.high == 100.0 and state.tick_count == 3
                assert len(events) == len(before) + 1 and events[-1] == (
                    "bar.updated",
                    100.0,
                )
            else:
                with pytest.raises(BlockRevisionChanged):
                    await feed(manager, "5m", value)
                assert state.high == 20.0 and events == before
            assert not klines_repo.query_klines("BTCUSDT", "5m", market_type="futures")
            assert manager.memory_budget.snapshot()["reserved_bytes"] == 0
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("timing", ["during_fold", "before_adoption"])
@pytest.mark.parametrize("change", ["same_close", "amend", "delete", "second_race"])
def test_native_commit_during_source_handoff_can_restage_only_unchanged_content_once(
    database, monkeypatch, change, timing
):
    import asyncio

    async def run():
        record(0)
        record(1)
        manager = manager_for("3m")
        storage = manager.query_engine.storage
        owner, name = ((kline_sources, "read_source_window_page") if timing == "during_fold"
                       else (storage, "fold_source_window"))
        original = getattr(owner, name)
        versions = []

        def race(*args, **kwargs):
            summary = original(*args, **kwargs)
            versions.append(summary.version)
            if len(versions) == 1:
                row = kline_sources.latest(DESC, W)["data"]
                klines_repo.upsert_klines("BTCUSDT", "1m", [row], source="backfill", market_type="futures")
                if change == "amend":
                    record(1, quote=3., sequence=10 * W)
                if change == "delete":
                    klines_repo.delete_klines("BTCUSDT", "3m", market_type="futures")
            elif change == "second_race":
                row = kline_sources.latest(DESC, 0)["data"]
                klines_repo.upsert_klines("BTCUSDT", "1m", [row], source="backfill", market_type="futures")
            return summary

        monkeypatch.setattr(owner, name, race)
        reader = manager.bar_aggregator.source_recovery_reader
        try:
            stage = reader.stage(incoming(0), 0, 3 * W, target_interval="3m", is_current=lambda: True)
            if change == "same_close":
                async with stage as (summary, current, _):
                    assert current() and len(versions) == 2 and summary.version == versions[-1]
                    assert summary.version.permission_floor == versions[0].permission_floor
                    assert summary.version.acquisition_revision > versions[0].acquisition_revision
            else:
                with pytest.raises(BlockRevisionChanged):
                    async with stage:
                        pytest.fail("a changed or expired receipt must not be adopted")
            assert len(versions) <= 2
        finally:
            await manager.shutdown()
        assert manager.memory_budget.snapshot()["reserved_bytes"] == 0

    asyncio.run(run())


def test_canonical_changes_outside_selected_source_seam_do_not_expire_content(database):
    record(0)
    record(1)
    record(3)
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    later = kline_sources.latest(DESC, 3 * W)["data"]
    klines_repo.upsert_klines(
        "BTCUSDT", "1m", [later], source="backfill", market_type="futures"
    )
    with klines_repo._connect() as conn:
        assert kline_sources.source_window_current(conn, version)
        conn.execute(
            "UPDATE klines SET high=100 WHERE interval='1m' AND open_time=?", (3 * W,)
        )
        conn.commit()
        assert kline_sources.source_window_current(conn, version)
    inside = kline_sources.latest(DESC, W)["data"]
    klines_repo.upsert_klines(
        "BTCUSDT", "1m", [inside], source="backfill", market_type="futures"
    )
    with klines_repo._connect() as conn:
        assert not kline_sources.source_window_current(conn, version)


def test_rebinding_between_inputs_does_not_reuse_an_old_storage_summary(
    database, monkeypatch
):
    import asyncio

    clock = [2 * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        record(0)
        record(1)
        manager = manager_for("5m")
        try:
            await feed(manager, "5m", incoming(0))
            state = manager.bar_aggregator.get_pipeline("5m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            old = state._source_recovery
            replacement = klines_repo.KlinesRepoAdapter()
            called = []
            original = replacement.fold_source_window

            def traced(*args):
                called.append(1)
                return original(*args)

            monkeypatch.setattr(replacement, "fold_source_window", traced)
            manager.set_storage(replacement)
            ref = record(2, closed=False, sequence=2 * W + 500)["ref"]
            await feed(manager, "5m", incoming(2, closed=False, ref=ref))
            assert called == [1] and state._source_recovery is not old
            assert (
                state._source_recovery.binding
                is manager.bar_aggregator.source_recovery_reader.binding
            )
            assert state._source_recovery.binding is not old.binding
            assert state.tick_count == 3 and state.volume == 3
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("complete", [False, True])
def test_source_fallback_hands_back_to_h127_only_with_complete_matching_coverage(
    database, monkeypatch, complete
):
    import asyncio
    from app.data_engine.data_manager.models import SeriesKey

    clock = [2 * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        record(0)
        record(1)
        manager = manager_for("5m")
        source = SeriesKey("BTCUSDT", "1m", market_type="futures")
        try:
            await feed(manager, "5m", incoming(0))
            state = manager.bar_aggregator.get_pipeline("5m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            old = state._source_recovery
            count = 2 if complete else 1
            native = [kline_sources.latest(DESC, i * W)["data"] for i in range(count)]
            klines_repo.upsert_klines(
                "BTCUSDT", "1m", native, source="backfill", market_type="futures"
            )
            token = manager.bar_aggregator.history_target_token(source, "5m")
            async with manager.history_prefix_runtime.reader.stage(
                source, 0, 2 * W, require_complete=complete
            ) as prefix:
                if complete:
                    manager.bar_aggregator.adopt_history_prefix(prefix, token)
                    assert (
                        state._history_prefix is prefix
                        and state._source_recovery is None
                    )
                    assert not state.source_snapshots and not state.source_refs
                    assert state.volume == 2 and state.tick_count == 2
                    assert state.canonical_recovery_delete_floor == 0
                else:
                    with pytest.raises(ValueError, match="complete matching"):
                        manager.bar_aggregator.adopt_history_prefix(prefix, token)
                    assert (
                        state._source_recovery is old and state._history_prefix is None
                    )
                    assert len(state.source_snapshots) == 1 and state.volume == 2
            assert manager.memory_budget.snapshot()["reserved_bytes"] == 0
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("permission", [None, 0, 1])
def test_rest_original_scope_controls_same_value_recovery_permission(
    database, permission
):
    from contextlib import nullcontext
    from app.data_engine.storage.revisions import Acquisition, acquisition_scope

    record(0)
    record(1)
    watermark = kline_sources.rest_watermark()
    klines_repo.delete_klines("BTCUSDT", "2m", market_type="futures")
    scope = (
        nullcontext()
        if permission is None
        else acquisition_scope(Acquisition(1, delete_revision=permission))
    )
    with scope:
        for i in range(2):
            record(
                i, source=DataSource.HTTP_BACKFILL, watermark=watermark, sequence=9 * W
            )
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    assert version.closed_count == version.revision_sum == 2
    assert version.permission_floor == (permission or 0)
    with klines_repo._connect() as conn:
        assert kline_sources.source_window_allows_target(conn, version, "2m") == (
            permission == 1
        )
        floors = [
            r[0]
            for r in conn.execute(
                "SELECT permission_floor FROM kline_source_observations ORDER BY id DESC LIMIT 2"
            )
        ]
        assert floors == [permission or 0] * 2


def test_concurrent_fresh_rest_same_value_grants_permission_without_reselecting_old_data(
    database,
):
    import asyncio
    from app.data_engine.storage.revisions import Acquisition, acquisition_scope

    record(0)
    record(1)
    watermark = kline_sources.rest_watermark()
    klines_repo.delete_klines("BTCUSDT", "2m", market_type="futures")
    # Both original requests saw the same source watermark, on opposite sides
    # of deletion. The old request's response wins selection first.
    with acquisition_scope(Acquisition(0)):
        for i in range(2):
            record(
                i, source=DataSource.HTTP_BACKFILL, watermark=watermark, sequence=9 * W
            )
    old_ids = [kline_sources.latest(DESC, i * W)["observation_id"] for i in range(2)]
    with acquisition_scope(Acquisition(1)):
        receipts = [
            record(
                i, source=DataSource.HTTP_BACKFILL, watermark=watermark, sequence=9 * W
            )
            for i in range(2)
        ]
    assert all(r["status"] == "stale" and r["ref"] is None for r in receipts)
    assert [
        kline_sources.latest(DESC, i * W)["observation_id"] for i in range(2)
    ] == old_ids
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    assert (
        version.closed_count == version.revision_sum == 2
        and version.permission_floor == 1
    )
    with klines_repo._connect() as conn:
        assert kline_sources.source_window_allows_target(conn, version, "2m")
        assert [
            r[0]
            for r in conn.execute(
                "SELECT permission_floor FROM kline_source_observations ORDER BY id DESC LIMIT 2"
            )
        ] == [1, 1]

    async def run():
        manager = manager_for("2m")
        try:
            await feed(manager, "2m", incoming(0))
            rows = klines_repo.query_klines("BTCUSDT", "2m", market_type="futures")
            assert len(rows) == 1 and rows[0]["quote_volume"] == 4
            assert rows[0]["source"] == "source_snapshot_verified"
            assert not klines_repo.query_klines("BTCUSDT", "1m", market_type="futures")
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("history", [0, 1, 2048])
def test_first_forming_receipt_recovers_confirmed_history_without_native_canonical(
    database, monkeypatch, history
):
    import asyncio

    clock = [history * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        with klines_repo._connect() as conn:
            kline_sources._schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            for i in range(history):
                record(i, conn=conn)
            conn.commit()
        ref = record(history, closed=False, sequence=clock[0])["ref"]
        manager = manager_for("10007m")
        try:
            await feed(manager, "10007m", incoming(history, closed=False, ref=ref))
            state = manager.bar_aggregator.get_pipeline("10007m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            assert (
                state.volume == state.tick_count == history + 1
                and state.status.value == "forming"
            )
            assert len(state.source_snapshots) == 1
            assert (state._source_recovery is not None) == bool(history)
            assert (
                state.preview_input_version
                == state.preview_computed_version
                == history + 1
            )
            assert not klines_repo.query_klines("BTCUSDT", "1m", market_type="futures")
        finally:
            await manager.shutdown()

    asyncio.run(run())


def test_duplicate_tail_receipt_still_publishes_a_changed_recovered_prefix(
    database, monkeypatch
):
    import asyncio

    clock = [2 * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        record(0)
        record(1)
        ref = record(2, closed=False, sequence=clock[0])["ref"]
        manager = manager_for("5m")
        events = []

        async def collect(event):
            events.append(event.bar.high)

        manager.bar_aggregator.publisher.on_bar_event(collect)
        try:
            value = incoming(2, closed=False, ref=ref)
            await feed(manager, "5m", value)
            state = manager.bar_aggregator.get_pipeline("5m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            before = state.preview_input_version
            record(1, high=100.0, sequence=2 * W + 1500)
            clock[0] += 2000
            await feed(manager, "5m", value)
            assert state.high == 100.0 and state.volume == 3 and events == [20.0, 100.0]
            assert (
                state.preview_input_version
                == state.preview_computed_version
                == before + 1
            )
            clock[0] += 1000
            await feed(manager, "5m", value)
            assert events == [20.0, 100.0] and state.preview_input_version == before + 1
        finally:
            await manager.shutdown()

    asyncio.run(run())


def test_missing_confirmations_hit_bounded_overlay_then_recover_without_losing_sources(
    database, monkeypatch
):
    import asyncio
    from app.data_engine.memory_budget import MemoryBudgetExceeded

    clock = [2 * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        record(0)
        record(1)
        manager = manager_for("10007m")
        try:
            await feed(manager, "10007m", incoming(0))
            state = manager.bar_aggregator.get_pipeline("10007m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            for i in range(2, 130):
                clock[0] = (i + 1) * W + 1000
                ref = record(i, closed=False, sequence=clock[0])["ref"]
                await feed(manager, "10007m", incoming(i, closed=False, ref=ref))
            assert len(state.source_snapshots) == 128
            old = (
                state._source_recovery,
                state.source_snapshots,
                state.source_refs,
                state.preview_input_version,
                state.volume,
            )
            clock[0] += W
            ref = record(130, closed=False, sequence=clock[0])["ref"]
            with pytest.raises(MemoryBudgetExceeded):
                await feed(manager, "10007m", incoming(130, closed=False, ref=ref))
            assert (
                state._source_recovery,
                state.source_snapshots,
                state.source_refs,
                state.preview_input_version,
                state.volume,
            ) == old
            assert (
                state.source_snapshots is old[1]
                and manager.memory_budget.snapshot()["reserved_bytes"] == 0
            )
            assert len(kline_sources.pending(DESC)) == 131
            clock[0] = 200 * W + 1000
            with klines_repo._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for i in range(2, 131):
                    record(i, closed=True, sequence=200 * W + i, conn=conn)
                conn.commit()
            latest = kline_sources.latest(DESC, 2 * W)
            await feed(
                manager,
                "10007m",
                incoming(
                    2,
                    ref=dict(series=KEY, open_time=2 * W, revision=latest["revision"]),
                ),
            )
            assert (
                len(state.source_snapshots) == 1
                and state.tick_count == state.volume == 131
            )
            assert state.quote_volume == 262 and state.status.value == "forming"
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["unreceipted", "snapshot", "source-grid"])
def test_selected_source_builder_does_not_silently_mix_input_owners(
    database, monkeypatch, change
):
    import asyncio
    from app.data_engine.bar_aggregator.models import MergeMode

    clock = [2 * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        record(0)
        record(1)
        manager = manager_for("6m")
        try:
            await feed(manager, "6m", incoming(0))
            state = manager.bar_aggregator.get_pipeline("6m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            old = (state._source_recovery, state.preview_input_version, state.volume)
            value = incoming(2)
            if change == "unreceipted":
                value = replace(value, extra={})
            elif change == "snapshot":
                value = replace(value, merge_mode=MergeMode.SNAPSHOT)
            else:
                value = replace(
                    value,
                    source_interval="3m",
                    open_time_ms=3 * W,
                    close_time_ms=6 * W - 1,
                )
            with pytest.raises(BlockUnavailable):
                await feed(manager, "6m", value)
            assert (
                state._source_recovery,
                state.preview_input_version,
                state.volume,
            ) == old
            assert manager.memory_budget.snapshot()["reserved_bytes"] == 0
        finally:
            await manager.shutdown()

    asyncio.run(run())


def test_standalone_source_journal_keeps_unknown_permission_without_canonical_schema(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", tmp_path / "standalone.sqlite")
    receipt = record(0)
    assert receipt["permission_floor"] == 0
    assert kline_sources.latest(DESC, 0)["permission_floor"] == 0
    with klines_repo._connect() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='kline_revision_clock'"
            ).fetchone()
            is None
        )


@pytest.mark.parametrize("history", [2, 2048])
def test_canonical_warm_start_cannot_discard_source_only_history_or_block_next_input(
    database, monkeypatch, history
):
    import asyncio

    clock = [history * W + 1000]
    monkeypatch.setattr("time.time", lambda: clock[0] / 1000)

    async def run():
        with klines_repo._connect() as conn:
            kline_sources._schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            for i in range(history):
                record(i, conn=conn)
            conn.commit()
        manager = manager_for("10007m")
        repairs = []
        monkeypatch.setattr(
            manager.warm_start,
            "_call_backfill_trigger",
            lambda **kwargs: repairs.append(kwargs),
        )
        try:
            await feed(manager, "10007m", incoming(0))
            state = manager.bar_aggregator.get_pipeline("10007m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0
            )
            old = state._source_recovery
            await manager.warm_start._seed_custom_interval(
                "BTCUSDT", "10007m", market_type="futures"
            )
            assert (
                state._source_recovery is old
                and state.tick_count == history
                and not repairs
            )
            ref = record(history, closed=False, sequence=clock[0])["ref"]
            await feed(manager, "10007m", incoming(history, closed=False, ref=ref))
            assert (
                state.tick_count == state.volume == history + 1
                and state.status.value == "forming"
            )
            assert not klines_repo.query_klines("BTCUSDT", "1m", market_type="futures")
        finally:
            await manager.shutdown()

    asyncio.run(run())


def test_live_receipt_adopted_during_warm_read_prevents_redundant_seed_repair(database, monkeypatch):
    import asyncio
    from app.data_engine.data_manager import warm_start

    monkeypatch.setattr("time.time", lambda: (2 * W + 1000) / 1000)

    async def run():
        record(0)
        record(1)
        manager = manager_for("10007m")
        repairs = []
        monkeypatch.setattr(manager.warm_start, "_call_backfill_trigger", lambda **kw: repairs.append(kw))
        run_storage = warm_start.run_storage
        adopted = []

        async def complete_after_live_input(reader, *args, **kwargs):
            rows = await run_storage(reader, *args, **kwargs)
            if reader == manager.query_engine.storage.query_bars:
                assert not rows
                await feed(manager, "10007m", incoming(0))
                adopted.append(manager.bar_aggregator.get_pipeline("10007m").bar_state.get_state(
                    "binance", "futures", "BTCUSDT", 0)._source_recovery)
            return rows

        monkeypatch.setattr(warm_start, "run_storage", complete_after_live_input)
        try:
            await manager.warm_start._seed_custom_interval("BTCUSDT", "10007m", market_type="futures")
            state = manager.bar_aggregator.get_pipeline("10007m").bar_state.get_state(
                "binance", "futures", "BTCUSDT", 0)
            assert len(adopted) == 1 and adopted[0] is not None
            assert state._source_recovery is adopted[0] and state.tick_count == 2
            assert not repairs
        finally:
            await manager.shutdown()
    asyncio.run(run())


def test_concurrent_legacy_permission_migration_rechecks_under_writer_lock(database):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from contextlib import closing

    record(0)
    with closing(klines_repo._connect()) as conn, conn:
        for table in ('kline_source_heads', 'kline_source_observations'):
            conn.execute(f'ALTER TABLE {table} DROP COLUMN permission_floor')
        before = dict(conn.execute('SELECT * FROM kline_source_heads').fetchone())
    barrier = Barrier(2)

    def upgrade():
        with closing(klines_repo._connect()) as conn:
            class SimultaneousRead:
                waited = False

                def __getattr__(self, name):
                    return getattr(conn, name)

                def execute(self, sql, *args):
                    result = conn.execute(sql, *args)
                    if sql == 'PRAGMA table_info(kline_source_heads)' and not self.waited:
                        self.waited = True
                        rows = result.fetchall()
                        barrier.wait(timeout=5)
                        return rows
                    return result

            kline_sources._schema(SimultaneousRead())

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(upgrade) for _ in range(2)]
        for future in futures:
            future.result(timeout=10)
    with closing(klines_repo._connect()) as conn:
        after = dict(conn.execute('SELECT * FROM kline_source_heads').fetchone())
        assert after.pop('permission_floor') == 0 and after == before
        assert conn.execute('SELECT permission_floor FROM kline_source_observations').fetchone()[0] == 0


def test_permission_migration_does_not_commit_callers_transaction(database):
    from contextlib import closing

    record(0)
    with closing(klines_repo._connect()) as conn:
        conn.execute('ALTER TABLE kline_source_heads DROP COLUMN permission_floor')
        conn.commit()
        conn.execute('BEGIN IMMEDIATE')
        kline_sources._schema(conn)
        assert 'permission_floor' in {r[1] for r in conn.execute('PRAGMA table_info(kline_source_heads)')}
        conn.rollback()
        assert 'permission_floor' not in {r[1] for r in conn.execute('PRAGMA table_info(kline_source_heads)')}


def test_forming_read_hint_advances_without_reaggregating_unchanged_source_heads(database, monkeypatch):
    import asyncio
    from app.data_engine.bar_aggregator.models import BarInputSource

    async def run():
        with klines_repo._connect() as conn:
            kline_sources._schema(conn)
            conn.execute('BEGIN IMMEDIATE')
            for index in range(256):
                record(index, conn=conn)
            conn.commit()
        manager = manager_for('2048m')
        try:
            ref = record(0, quote=1.0, sequence=1000 * W)['ref']
            await feed(manager, '2048m', incoming(0, quote=1.0, ref=ref))
            state = manager.bar_aggregator.get_pipeline('2048m').bar_state.get_state('binance', 'futures', 'BTCUSDT', 0)
            version = state._source_recovery.version
            calls = []
            planes, validations = [], []
            provider = manager.bar_aggregator.acquisition_revision_provider
            validator = manager.query_engine.storage.validate_source_preview

            def plane():
                planes.append(True)
                return provider()

            def validated(*args, **kwargs):
                validations.append(True)
                return validator(*args, **kwargs)

            monkeypatch.setattr(manager.bar_aggregator, 'acquisition_revision_provider', plane)
            monkeypatch.setattr(manager.query_engine.storage, 'validate_source_preview', validated)
            counts = kline_sources._source_window_counts

            def counted(*args):
                calls.append(args[1:])
                return counts(*args)

            monkeypatch.setattr(kline_sources, '_source_window_counts', counted)
            for index in range(300):
                quote = 2.0 + (index + 1) / 1000
                ref = record(256, quote=quote, closed=False, sequence=1001 * W + index)['ref']
                value = replace(incoming(256, quote=quote, closed=False, ref=ref), source=BarInputSource.REALTIME)
                await feed(manager, '2048m', value)
                assert state.quote_volume == 511 + quote
            assert calls == [] and planes == [] and len(validations) == 300
            assert state._source_recovery.version == version
            assert state._source_recovery.observation_watermark == kline_sources.rest_watermark()
            assert len(state.source_snapshots) == len(state.source_refs) == 2
            assert manager.memory_budget.snapshot()['reserved_bytes'] == 0
        finally:
            await manager.shutdown()

    # Keep the synthetic current bucket forming; no wall-clock expiry/finalizer.
    monkeypatch.setattr('time.time', lambda: (256 * W + 1000) / 1000)
    asyncio.run(run())


def test_source_read_hint_falls_back_after_large_unrelated_journal_progress(database, monkeypatch):
    record(0)
    record(1)
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    watermark = kline_sources.rest_watermark()
    for index in range(200):
        record(50, quote=3.0 + index, sequence=1000 * W + index)
    calls = []
    original = kline_sources._source_window_counts

    def counted(*args):
        calls.append(True)
        return original(*args)

    monkeypatch.setattr(kline_sources, '_source_window_counts', counted)
    storage = klines_repo.KlinesRepoAdapter()
    valid, latest = storage.validate_source_preview(version, watermark, target_interval='2m')
    assert valid and len(calls) == 1 and latest > watermark + 128
    calls.clear()
    valid, same = storage.validate_source_preview(version, latest, target_interval='2m')
    assert valid and same == latest and not calls


@pytest.mark.parametrize('invalid', [None, True, -1, 100000])
def test_invalid_or_future_source_read_hint_uses_full_proof(database, invalid, monkeypatch):
    record(0)
    record(1)
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    calls = []
    original = kline_sources._source_window_counts

    def counted(*args):
        calls.append(True)
        return original(*args)

    monkeypatch.setattr(kline_sources, '_source_window_counts', counted)
    valid, latest = klines_repo.KlinesRepoAdapter().validate_source_preview(version, invalid, target_interval='2m')
    assert valid and latest == 2 and calls == [True]


@pytest.mark.parametrize('deleted', ['1m', '2m'])
def test_fast_source_read_hint_cannot_renew_target_or_source_deletion_permission(database, deleted):
    record(0)
    record(1)
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    watermark = kline_sources.rest_watermark()
    klines_repo.delete_klines('BTCUSDT', deleted, market_type='futures')
    valid, latest = klines_repo.KlinesRepoAdapter().validate_source_preview(version, watermark, target_interval='2m')
    assert not valid and latest == watermark and version.permission_floor == 0


def test_source_read_hint_detects_opposite_corrections_and_ignores_identical_metadata(database):
    record(0)
    record(1)
    storage = klines_repo.KlinesRepoAdapter()
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    watermark = kline_sources.rest_watermark()
    record(0, sequence=8 * W)
    valid, latest = storage.validate_source_preview(version, watermark, target_interval='2m')
    assert valid and latest > watermark
    record(0, quote=1.0, sequence=9 * W)
    record(1, quote=3.0, sequence=9 * W)
    assert not storage.validate_source_preview(version, latest, target_interval='2m')[0]


def test_source_read_hint_recounts_after_retention_removes_newer_stale_audit(database):
    record(0)
    record(1)
    version = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
    record(0, quote=999, sequence=1)  # audited stale value, never selected
    watermark = kline_sources.rest_watermark()
    with klines_repo._connect() as conn:
        # Same preservation boundary as retention: current heads stay hot.
        conn.execute('DELETE FROM kline_source_observations WHERE id NOT IN (SELECT observation_id FROM kline_source_heads)')
        conn.commit()
    valid, latest = klines_repo.KlinesRepoAdapter().validate_source_preview(version, watermark, target_interval='2m')
    assert valid and latest < watermark


@pytest.mark.parametrize('action', ['cancel', 'rebind'])
def test_source_read_hint_waits_for_physical_read_and_rejects_old_owner(database, monkeypatch, action):
    import asyncio, threading
    from app.data_engine.bar_aggregator.models import BarInputSource

    async def run():
        record(0)
        record(1)
        manager = manager_for('5m')
        task = None
        entered, released = threading.Event(), threading.Event()
        try:
            await feed(manager, '5m', incoming(0))
            state = manager.bar_aggregator.get_pipeline('5m').bar_state.get_state('binance', 'futures', 'BTCUSDT', 0)
            previous = state._source_recovery
            storage = manager.query_engine.storage
            validate = storage.validate_source_preview

            def blocked(*args, **kwargs):
                entered.set()
                assert released.wait(10)
                return validate(*args, **kwargs)

            monkeypatch.setattr(storage, 'validate_source_preview', blocked)
            ref = record(2, closed=False, sequence=8 * W)['ref']
            value = replace(incoming(2, closed=False, ref=ref), source=BarInputSource.REALTIME)
            task = asyncio.create_task(manager.bar_aggregator.ingest_bar_input('binance', 'futures', 'BTCUSDT', '5m', value))
            async with asyncio.timeout(5):
                while not entered.is_set() and not task.done():
                    await asyncio.sleep(.01)
            assert entered.is_set() and not task.done()
            if action == 'cancel':
                task.cancel()
            else:
                manager.set_storage(klines_repo.KlinesRepoAdapter())
            await asyncio.sleep(.03)
            assert not task.done() and manager.memory_budget.snapshot()['reserved_bytes'] > 0
            released.set()
            result = (await asyncio.gather(task, return_exceptions=True))[0]
            assert isinstance(result, (asyncio.CancelledError, BlockRevisionChanged))
            assert state._source_recovery is previous
            assert state.tick_count == 2 and len(state.source_snapshots) == 1
            assert manager.memory_budget.snapshot()['reserved_bytes'] == 0
        finally:
            released.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            await manager.shutdown()

    monkeypatch.setattr('time.time', lambda: (2 * W + 1000) / 1000)
    asyncio.run(run())


def test_source_summary_refuses_updates_after_its_validation_owner_disappears(database, monkeypatch):
    import asyncio

    async def run():
        record(0)
        record(1)
        manager = manager_for('5m')
        try:
            await feed(manager, '5m', incoming(0))
            state = manager.bar_aggregator.get_pipeline('5m').bar_state.get_state('binance', 'futures', 'BTCUSDT', 0)
            before = state._source_recovery, state.preview_input_version, state.quote_volume
            manager.bar_aggregator.source_recovery_reader = None
            ref = record(2, closed=False, sequence=9 * W)['ref']
            with pytest.raises(BlockUnavailable, match='validation owner'):
                await feed(manager, '5m', incoming(2, closed=False, ref=ref))
            assert (state._source_recovery, state.preview_input_version, state.quote_volume) == before
        finally:
            await manager.shutdown()

    monkeypatch.setattr('time.time', lambda: (2 * W + 1000) / 1000)
    asyncio.run(run())


@pytest.mark.parametrize('mutable_proof', [False, True])
def test_source_recovery_cached_work_weight_covers_actual_held_graph(database, monkeypatch, mutable_proof):
    import asyncio
    from copy import deepcopy
    from app.data_engine.bar_aggregator.component_memory import source_recovery_work_bytes
    from app.data_engine.bar_aggregator.bar_state import ComponentSnapshotOHLCVMerge
    from app.data_engine.memory_budget import retained_size

    async def run():
        record(0)
        record(1)
        manager = manager_for('5m')
        try:
            await feed(manager, '5m', incoming(0))
            state = deepcopy(manager.bar_aggregator.get_pipeline('5m').bar_state.get_state('binance','futures','BTCUSDT',0))
            if mutable_proof:
                next(iter(state.source_refs.values()))['custom'] = {'nested': ['x' * 1000000]}
            accepted = ComponentSnapshotOHLCVMerge._snapshot_from_input(incoming(2, closed=False))
            cached = source_recovery_work_bytes(state, accepted)
            actual = retained_size((state, accepted))[0]
            assert cached >= actual
            if mutable_proof:
                assert cached > 1000000
        finally:
            await manager.shutdown()

    monkeypatch.setattr('time.time', lambda: (2 * W + 1000) / 1000)
    asyncio.run(run())


def test_forming_metadata_admission_uses_existing_work_reservation_without_fold_staging(database, monkeypatch):
    import asyncio
    from app.data_engine.memory_budget import MemoryBudgetExceeded

    async def run():
        record(0)
        record(1)
        manager = manager_for('5m')
        limit = manager.memory_budget.total_bytes
        try:
            await feed(manager, '5m', incoming(0))
            state = manager.bar_aggregator.get_pipeline('5m').bar_state.get_state('binance','futures','BTCUSDT',0)
            used = manager.memory_budget.snapshot()['estimated_bytes']
            manager.memory_budget.total_bytes = used + 64 * 1024
            ref = record(2, closed=False, sequence=9 * W)['ref']
            await feed(manager, '5m', incoming(2, closed=False, ref=ref))
            assert state.volume == 3 and state.tick_count == 3
            before = state._source_recovery, state.preview_input_version, state.quote_volume
            ref = record(0, quote=1.0, sequence=10 * W)['ref']
            with pytest.raises(MemoryBudgetExceeded):
                await feed(manager, '5m', incoming(0, quote=1.0, ref=ref))
            assert (state._source_recovery, state.preview_input_version, state.quote_volume) == before
            assert manager.memory_budget.snapshot()['reserved_bytes'] == 0
        finally:
            manager.memory_budget.total_bytes = limit
            await manager.shutdown()

    monkeypatch.setattr('time.time', lambda: (2 * W + 1000) / 1000)
    asyncio.run(run())


@pytest.mark.parametrize('history', [6, 129])
@pytest.mark.parametrize('close_source', ['realtime', 'correction'])
def test_first_forming_recovery_keeps_closed_siblings_final_and_later_closes(
    database, monkeypatch, history, close_source,
):
    import asyncio
    from app.data_engine.bar_aggregator.models import BarInputSource

    clock = [history * W + 1000]
    monkeypatch.setattr('time.time', lambda: clock[0] / 1000)

    async def run():
        with klines_repo._connect() as conn:
            kline_sources._schema(conn)
            conn.execute('BEGIN IMMEDIATE')
            for index in range(history):
                record(index, conn=conn)
            conn.commit()
        interval = f'{history + 1}m'
        manager = manager_for(interval)
        events = []
        async def observe(event):
            events.append((event.event_type.value, event.bar.quote_volume))
        manager.event_bus.subscribe(observe)
        try:
            ref = record(history, closed=False, sequence=clock[0])['ref']
            await feed(manager, interval, replace(incoming(history, closed=False, ref=ref),
                                                  source=BarInputSource.REALTIME))
            state = manager.bar_aggregator.get_pipeline(interval).bar_state.get_active(
                'binance', 'futures', 'BTCUSDT', 0)
            summary = state._source_recovery
            assert summary is not None and summary.version.closed_count == history
            assert all(part.all_closed and part.last_closed for part in summary.parts)
            assert state.status.value == 'forming'
            assert not klines_repo.query_klines('BTCUSDT', '1m', market_type='futures')
            clock[0] = (history + 1) * W + 1000
            ref = record(history, quote=3.0, sequence=clock[0])['ref']
            await feed(manager, interval, replace(incoming(history, quote=3.0, ref=ref),
                source=BarInputSource.REALTIME if close_source == 'realtime' else BarInputSource.CORRECTION))
            assert state.status.value == 'closed' and state.finality.value == 'authoritative'
            assert state.quote_volume == history * 2 + 3
            stored = klines_repo.query_klines('BTCUSDT', interval, market_type='futures')
            assert len(stored) == 1 and stored[0]['quote_volume'] == history * 2 + 3
            assert [kind for kind, _ in events].count('bar.closed') == 1
            assert events[-1] == ('bar.closed', history * 2 + 3)
            assert not any(kind == 'bar.amended' for kind, _ in events)
        finally:
            await manager.shutdown()
        assert manager.memory_budget.snapshot()['reserved_bytes'] == 0

    asyncio.run(run())


@pytest.mark.parametrize('deleted', [False, True])
def test_same_content_permission_upgrade_keeps_old_content_proof_conservative(database, deleted):
    import asyncio
    from app.data_engine.storage.revisions import Acquisition, acquisition_scope, current_revision

    async def run():
        record(0)
        record(1)
        manager = manager_for('2m')
        try:
            await feed(manager, '2m', incoming(0))
            state = manager.bar_aggregator.get_pipeline('2m').bar_state.get_state('binance','futures','BTCUSDT',0)
            version = state._source_recovery.version
            assert version.permission_floor == 0
            before = klines_repo.query_klines('BTCUSDT', '2m', market_type='futures')
            assert len(before) == 1
            watermark = kline_sources.rest_watermark()
            if deleted:
                klines_repo.delete_klines('BTCUSDT', '2m', market_type='futures')
            with klines_repo._connect() as conn:
                head = current_revision(conn)
            with acquisition_scope(Acquisition(head, delete_revision=head)):
                for index in range(2):
                    record(index, source=DataSource.HTTP_BACKFILL, watermark=watermark, sequence=9 * W)
            after = kline_sources.capture_source_window(KEY, 0, 2 * W, W)
            assert after.permission_floor == head and after.revision_sum == version.revision_sum
            with klines_repo._connect() as conn:
                assert kline_sources.source_window_current(conn, version)
                assert kline_sources.source_window_allows_target(conn, version, '2m') == (not deleted)
            rows = klines_repo.query_klines('BTCUSDT', '2m', market_type='futures')
            assert bool(rows) == (not deleted)
            if not deleted:
                assert rows == before
            assert version.permission_floor == 0
            # A newer proof cannot borrow a permission later reduced to unknown.
            with klines_repo._connect() as conn:
                conn.execute('UPDATE kline_source_heads SET permission_floor=0')
                conn.commit()
                assert not kline_sources.source_window_current(conn, after)
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize('count', [129, 2048])
def test_source_window_pages_preserve_fractional_fields_against_fsum_reference(database, count):
    import math
    from app.data_engine.bar_aggregator.models import BarInput, BarInputSource, MergeMode
    from app.data_engine.bar_aggregator.bar_state import ComponentSnapshotOHLCVMerge

    names = ('open','high','low','close','volume','quote_volume','trades','taker_buy_base','taker_buy_quote')
    rows, receipts = [], []
    with klines_repo._connect() as conn:
        kline_sources._schema(conn)
        conn.execute('BEGIN IMMEDIATE')
        for index in range(count):
            volume = (1e-6, .1, 1., 1e6)[index % 4] * (1 + (index % 11) / 100)
            quote = volume * (10 + index % 3)
            values = dict(open=10 + index % 7 * .02, high=20 + index % 6 * .01,
                low=5 - index % 3 * .01, close=11 + index % 5 * .03,
                volume=volume, quote_volume=quote, trades=index % 23,
                taker_buy_base=volume * .25, taker_buy_quote=quote * .5)
            opened = index * W
            envelope = {key:str(values[key]) for key in ('open','high','low','close','volume')}
            envelope.update(quoteVolume=str(quote), trades=values['trades'],
                takerBuyBaseVolume=str(values['taker_buy_base']), takerBuyQuoteVolume=str(values['taker_buy_quote']),
                closeTime=opened + W - 1, eventTime=opened + W + 1)
            event = MarketEvent(event_type=StreamType.KLINE, symbol='BTCUSDT', exchange='binance', market_type='futures',
                source=DataSource.WEBSOCKET, event_time_ms=opened + W + 1, received_at_ms=opened + W + 2,
                data=dict(interval='1m',open_time=opened,close_time=opened+W-1,is_closed=True,source_candle=envelope,**values))
            receipts.append(kline_sources.record(event, DESC, _connection=conn))
            rows.append(values)
        conn.commit()
    index = count // 2
    value = BarInput(symbol='BTCUSDT',exchange='binance',market_type='futures',source_interval='1m',
        source=BarInputSource.CORRECTION,merge_mode=MergeMode.COMPONENT,open_time_ms=index*W,
        close_time_ms=(index+1)*W-1,is_closed=True,extra={'source_ref':receipts[index]['ref']},
        enhanced_fields=frozenset(names[5:]),**rows[index])
    summary = fold(count, source=value)
    result = summary.merge([ComponentSnapshotOHLCVMerge._snapshot_from_input(value)])
    assert result.count == count and result.coverage(0,count*W).closed
    expected = dict(open=rows[0]['open'],close=rows[-1]['close'],high=max(r['high'] for r in rows),low=min(r['low'] for r in rows))
    expected.update({name:math.fsum(r[name] for r in rows) for name in names[4:]})
    for name in names:
        actual = getattr(result.values,name)
        if name in ('open','high','low','close','trades'):
            assert actual == expected[name]
        else:
            assert math.isclose(actual,expected[name],rel_tol=1e-12,abs_tol=1e-9), (name,actual,expected[name])
    assert not klines_repo.query_klines('BTCUSDT','1m',market_type='futures')
