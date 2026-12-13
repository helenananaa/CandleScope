from __future__ import annotations

import asyncio
import contextvars
import sqlite3
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core import config as core_config
from app.data_engine.data_manager import DataManager
from app.data_engine.interval_policy import parse_interval_spec
from app.data_engine.manual_history.models import CollectionStatus, JobState
from app.data_engine.manual_history.planner import ManualHistoryPlanner
from app.data_engine.manual_history.repository import ManualHistoryRepository
from app.data_engine.manual_history.service import ManualHistoryService
from app.data_engine.storage import klines_repo
from app.data_engine.storage.klines_repo import KlinesRepoAdapter
from app.data_engine.series_identity import KlineSeriesIdentity
from tests.test_manual_history_planner import FakeResolver, own_series_identities


BINANCE_SERIES = KlineSeriesIdentity.for_exchange("binance").to_dict()


START = 1_700_000_040_000
STEP = 60_000
BARS = 5


@pytest.mark.parametrize("blocked", [False, True])
def test_idle_runner_only_probes_storage_when_a_blocked_job_needs_recovery(blocked):
    async def scenario():
        probes = []
        transitions = []
        targets_reset = []
        service = None
        loop = asyncio.get_running_loop()

        def recoverable():
            # Runs on a storage thread. Exercise exactly one scheduler iteration.
            loop.call_soon_threadsafe(service._stop.set)
            return [SimpleNamespace(job_id="blocked", state=JobState.BLOCKED_STORAGE)] if blocked else []

        def pressure():
            probes.append(True)
            return {"level": "normal"}

        repository = SimpleNamespace(
            list_recoverable_jobs=recoverable,
            reset_recoverable_targets=targets_reset.append,
            cas_job_state=lambda job_id, **kwargs: transitions.append((job_id, kwargs)),
        )
        service = ManualHistoryService(
            repository=repository, data_manager=SimpleNamespace(),
            enabled=True, storage_pressure=pressure,
        )
        await service._run_loop()
        assert len(probes) == int(blocked)
        assert targets_reset == (["blocked"] if blocked else [])
        assert len(transitions) == int(blocked)
        if blocked:
            assert transitions[0][1]["to_state"] == JobState.QUEUED
    asyncio.run(scenario())


def _row(open_time: int) -> dict:
    return {
        "open_time": open_time,
        "close_time": open_time + STEP - 1,
        "open": 1.0,
        "high": 2.0,
        "low": 1.0,
        "close": 1.5,
        "volume": 1.0,
        "quote_volume": 1.5,
        "trades": 1,
        "taker_buy_base": 0.5,
        "taker_buy_quote": 0.75,
    }


def _plan(end_open: int = START + (BARS - 1) * STEP) -> dict:
    return {
        "can_start": True,
        "plan_hash": "sha256:phase4-native",
        "selection": {
            "exchange": "binance",
            "market_type": "spot",
            "symbols": ["BTCUSDT"],
            "intervals": ["1m"],
            "requested_start_ms": START,
            "target_count": 1,
        },
        "targets": [{
            "symbol": "BTCUSDT",
            "requested_interval": "1m",
            "canonical_interval": "1m",
            "route_kind": "NATIVE",
            "source_interval": "1m",
            "effective_start_ms": START,
            "initial_end_open_ms": end_open,
            "source_strategy": "REST",
            "estimated_target_rows": BARS,
            "estimated_source_rows": BARS,
            "existing_coverage": "NONE",
            "error": None,
            "boundary_reason": None,
            "series_identity": BINANCE_SERIES,
        }],
        "storage": {"estimated_db_growth_bytes": 1000, "estimated_temp_bytes": 100},
    }


def _setup(monkeypatch, tmp_path):
    db_path = tmp_path / "klines.db"
    monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", db_path)
    monkeypatch.setattr(core_config, "KLINES_DB_PATH", db_path)
    klines_repo.init_klines_storage()
    repo = ManualHistoryRepository(db_path)
    dm = DataManager()
    dm.set_storage(KlinesRepoAdapter())
    return db_path, repo, dm


def _service(repo, dm, **kwargs):
    kwargs.setdefault("clock_ms", lambda: START + BARS * STEP)
    kwargs.setdefault("enabled", True)
    kwargs.setdefault("storage", KlinesRepoAdapter())
    return ManualHistoryService(repository=repo, data_manager=dm, **kwargs)


async def _write_range(*, start_ms: int, end_ms: int, skip: int | None = None, **_kwargs) -> int:
    rows = []
    open_time = start_ms
    while open_time <= end_ms:
        if skip is None or open_time != skip:
            rows.append(_row(open_time))
        open_time += STEP
    return klines_repo.upsert_klines(
        "BTCUSDT",
        "1m",
        rows,
        source="binance",
        exchange="binance",
        market_type="spot",
    )


@pytest.mark.anyio
async def test_native_job_seals_when_range_is_contiguous(monkeypatch, tmp_path) -> None:
    db_path, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(
        repo, dm,
        planner=ManualHistoryPlanner(
            resolver=FakeResolver(), resolve_series_identities=own_series_identities
        ),
        fetch_native=_write_range,
    )
    created = service.create_from_plan(_plan(), idempotency_key="k1")
    result = await service.run_job(created.job.job_id)
    assert result.state.value == "SUCCEEDED"
    assert repo.get_collection(created.collection.collection_id).status is CollectionStatus.ACTIVE
    target = repo.list_job_targets(created.job.job_id)[0]
    assert target.state.value == "READY"
    verification = KlinesRepoAdapter().verify_contiguous_range(
        "BTCUSDT",
        "1m",
        START,
        START + (BARS - 1) * STEP,
        exchange="binance",
        market_type="spot",
    )
    assert verification["verified_contiguous"] is True
    floors = repo.active_protection_snapshot()
    assert len(floors) == 1
    assert floors[0].durable_owner_count == 1
    assert floors[0].protected_start_ms == START
    dm.reload_durable_protections()
    assert dm.durable_protections.floor_for(floors[0].key) is not None


@pytest.mark.anyio
async def test_gap_prevents_ready(monkeypatch, tmp_path) -> None:
    db_path, repo, dm = _setup(monkeypatch, tmp_path)

    async def write_with_gap(**kwargs) -> int:
        return await _write_range(skip=START + STEP, **kwargs)

    service = _service(repo, dm, fetch_native=write_with_gap)
    created = service.create_from_plan(_plan(), idempotency_key="gap")
    result = await service.run_job(created.job.job_id)
    assert result.state.value == "FAILED"
    assert repo.get_collection(created.collection.collection_id).status is CollectionStatus.PARTIAL
    assert repo.list_job_targets(created.job.job_id)[0].state.value == "FAILED"
    assert repo.active_protection_snapshot() == ()
    assert dm.durable_protections.clone() == {}


@pytest.mark.anyio
async def test_duplicate_create_reuses_job(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(repo, dm, fetch_native=_write_range)
    first = service.create_from_plan(_plan(), idempotency_key="dup")
    second = service.create_from_plan(_plan(), idempotency_key="dup")
    assert second.reused_existing is True
    assert second.job.job_id == first.job.job_id


@pytest.mark.anyio
async def test_replay_does_not_corrupt_existing_contiguous_range(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(repo, dm, fetch_native=_write_range)
    created = service.create_from_plan(_plan(), idempotency_key="replay")
    await service.run_job(created.job.job_id)
    again = service.create_from_plan(_plan(), idempotency_key="replay-2")
    await service.run_job(again.job.job_id)
    verification = KlinesRepoAdapter().verify_contiguous_range(
        "BTCUSDT",
        "1m",
        START,
        START + (BARS - 1) * STEP,
        exchange="binance",
        market_type="spot",
    )
    assert verification["verified_contiguous"] is True
    rows = klines_repo.query_klines(
        "BTCUSDT", "1m", exchange="binance", market_type="spot"
    )
    assert len(rows) == BARS


@pytest.mark.anyio
async def test_native_fetch_marks_explicit_archive_demand(monkeypatch, tmp_path) -> None:
    captured: list[object] = []

    class _Coordinator:
        async def request_and_wait(self, request):
            captured.append(request)
            return SimpleNamespace(status="completed", verified_contiguous=True)

    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(
        repo, dm,
        coordinator=_Coordinator(),
        fetch_native=None,
        verify_range=lambda *args, **kwargs: {
            "verified_contiguous": True,
            "expected_count": BARS,
            "actual_count": BARS,
        },
        enabled=True,
    )
    created = service.create_from_plan(_plan(), idempotency_key="explicit")
    await service.run_job(created.job.job_id)
    assert captured
    request = captured[0]
    assert request.reason == "manual_history_download"
    assert request.metadata["archive_explicit_demand"] is True
    assert request.metadata["requires_trusted_finality"] is True


@pytest.mark.anyio
async def test_shared_source_is_fetched_once_for_native_and_derived(monkeypatch, tmp_path) -> None:
    calls: list[tuple[str, str]] = []
    aligned = 318_353 * 89 * 60_000
    source_end = aligned + 88 * 60_000

    async def write_counted(*, symbol: str, interval: str, start_ms: int, end_ms: int, **kwargs) -> int:
        calls.append((symbol, interval))
        rows = []
        open_time = start_ms
        while open_time <= end_ms:
            rows.append(_row(open_time))
            open_time += STEP
        return klines_repo.upsert_klines(
            symbol,
            interval,
            rows,
            source="binance",
            exchange="binance",
            market_type="spot",
        )

    _, repo, dm = _setup(monkeypatch, tmp_path)
    plan = {
        "can_start": True,
        "plan_hash": "sha256:phase6-shared",
        "selection": {
            "exchange": "binance",
            "market_type": "spot",
            "symbols": ["BTCUSDT"],
            "intervals": ["1m", "89m"],
            "requested_start_ms": aligned,
            "target_count": 2,
        },
        "targets": [
            {
                "symbol": "BTCUSDT",
                "requested_interval": "1m",
                "canonical_interval": "1m",
                "route_kind": "NATIVE",
                "source_interval": "1m",
                "effective_start_ms": aligned,
                "initial_end_open_ms": source_end,
                "source_strategy": "REST",
                "estimated_target_rows": 89,
                "estimated_source_rows": 89,
                "existing_coverage": "NONE",
                "error": None,
                "boundary_reason": None,
                "series_identity": BINANCE_SERIES,
            },
            {
                "symbol": "BTCUSDT",
                "requested_interval": "89m",
                "canonical_interval": "89m",
                "route_kind": "DERIVED",
                "source_interval": "1m",
                "effective_start_ms": aligned,
                "initial_end_open_ms": aligned,
                "source_strategy": "REST",
                "estimated_target_rows": 1,
                "estimated_source_rows": 89,
                "existing_coverage": "NONE",
                "error": None,
                "boundary_reason": None,
                "series_identity": BINANCE_SERIES,
            },
        ],
        "storage": {},
    }
    service = _service(repo, dm, fetch_native=write_counted)
    created = service.create_from_plan(plan, idempotency_key="shared-1m")
    result = await service.run_job(created.job.job_id)
    assert result.state.value in {"SUCCEEDED", "PARTIAL"}
    assert calls == [("BTCUSDT", "1m")]
    states = {item.canonical_interval: item.state.value for item in repo.list_job_targets(created.job.job_id)}
    assert states["1m"] == "READY"


@pytest.mark.anyio
async def test_cancel_queued_job_is_cancelled(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(repo, dm, fetch_native=_write_range)
    created = service.create_from_plan(_plan(), idempotency_key="cancel-q")
    cancelled = await service.cancel_job(created.job.job_id)
    assert cancelled.state.value == "CANCELLED"
    assert repo.list_job_targets(created.job.job_id)[0].state.value == "CANCELLED"
    assert repo.active_protection_snapshot() == ()


@pytest.mark.anyio
async def test_cancel_active_job_waits_for_physical_fetch_to_be_inert(monkeypatch, tmp_path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def held_fetch(**_kwargs) -> int:
        started.set()
        await release.wait()
        return 0

    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(repo, dm, fetch_native=held_fetch)
    created = service.create_from_plan(_plan(), idempotency_key="cancel-active")
    running = asyncio.create_task(service.run_job(created.job.job_id))
    await started.wait()
    cancelling = await service.cancel_job(created.job.job_id)
    assert cancelling.state.value == "CANCELLING"
    assert repo.list_job_targets(created.job.job_id)[0].state.value == "FETCHING"
    release.set()
    cancelled = await running
    assert cancelled.state.value == "CANCELLED"
    assert repo.active_protection_snapshot() == ()


@pytest.mark.anyio
async def test_recover_running_job_requeues(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(repo, dm, fetch_native=_write_range)
    created = service.create_from_plan(_plan(), idempotency_key="recover-1")
    repo.cas_job_state(
        created.job.job_id,
        from_state=created.job.state,
        to_state=JobState.RUNNING,
        stage="fetching",
    )
    recovered = service.recover_jobs()
    assert recovered[0].state.value == "QUEUED"
    assert recovered[0].recovery_count == 1


@pytest.mark.anyio
async def test_blocked_storage_when_disk_is_critical(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(repo, dm, fetch_native=_write_range)
    service._disk_free_bytes = lambda: 0
    created = service.create_from_plan(_plan(), idempotency_key="disk-0")
    result = await service.run_job(created.job.job_id)
    assert result.state.value == "BLOCKED_STORAGE"
    floors = repo.active_protection_snapshot()
    assert floors[0].owner_ids == (f"JOB:{created.job.job_id}",)
    assert dm.durable_protections.clone() == {floor.key: floor for floor in floors}


@pytest.mark.anyio
async def test_blocked_storage_requeues_after_pressure_recovers(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    pressure = {"level": "critical", "disk_free_critical": False}
    service = _service(
        repo,
        dm,
        fetch_native=_write_range,
        storage_pressure=lambda: pressure,
    )
    created = service.create_from_plan(_plan(), idempotency_key="disk-recover")
    blocked = await service.run_job(created.job.job_id)
    assert blocked.state.value == "BLOCKED_STORAGE"
    pressure["level"] = "normal"
    recovered = service.recover_jobs()
    assert recovered[0].state.value == "QUEUED"
    assert repo.list_job_targets(created.job.job_id)[0].state.value == "QUEUED"
    completed = await service.run_job(created.job.job_id)
    assert completed.state.value == "SUCCEEDED"


@pytest.mark.anyio
@pytest.mark.parametrize("source_rows", [4_998, 5_000, 6_000, 10_000])
async def test_derived_materialization_reads_source_in_bounded_pages(monkeypatch, tmp_path, source_rows) -> None:
    aligned = (START // (2 * STEP)) * (2 * STEP)
    final_source_open = aligned + (source_rows - 1) * STEP
    final_target_open = aligned + (source_rows - 2) * STEP

    async def write_source(*, symbol: str, interval: str, start_ms: int, end_ms: int, **_kwargs) -> int:
        return klines_repo.upsert_klines(
            symbol,
            interval,
            [_row(open_time) for open_time in range(start_ms, end_ms + 1, STEP)],
            source="binance",
            exchange="binance",
            market_type="spot",
        )

    _, repo, dm = _setup(monkeypatch, tmp_path)
    original_query = klines_repo.query_klines
    limits: list[int | None] = []

    def recording_query(*args, **kwargs):
        limits.append(kwargs.get("limit"))
        return original_query(*args, **kwargs)

    monkeypatch.setattr(klines_repo, "query_klines", recording_query)
    plan = {
        "can_start": True,
        "plan_hash": "sha256:paged-derived",
        "selection": {
            "exchange": "binance",
            "market_type": "spot",
            "symbols": ["BTCUSDT"],
            "intervals": ["2m"],
            "requested_start_ms": aligned,
            "target_count": 1,
        },
        "targets": [{
            "symbol": "BTCUSDT",
            "requested_interval": "2m",
            "canonical_interval": "2m",
            "route_kind": "DERIVED",
            "source_interval": "1m",
            "effective_start_ms": aligned,
            "initial_end_open_ms": final_target_open,
            "source_strategy": "REST",
            "estimated_target_rows": source_rows // 2,
            "estimated_source_rows": source_rows,
            "existing_coverage": "NONE",
            "error": None,
            "boundary_reason": None,
            "series_identity": BINANCE_SERIES,
        }],
        "storage": {},
    }
    service = _service(
        repo,
        dm,
        fetch_native=write_source,
        clock_ms=lambda: final_source_open + STEP,
    )
    created = service.create_from_plan(plan, idempotency_key="paged-derived")
    completed = await service.run_job(created.job.job_id)
    assert completed.state.value == "SUCCEEDED"
    assert len(limits) >= (source_rows + 4_999) // 5_000
    assert set(limits) == {5_000}
    derived_rows = original_query(
        "BTCUSDT",
        "2m",
        exchange="binance",
        market_type="spot",
    )
    assert len(derived_rows) == source_rows // 2


@pytest.mark.anyio
async def test_feature_flag_off_keeps_durable_floor(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(repo, dm, fetch_native=_write_range)
    created = service.create_from_plan(_plan(), idempotency_key="flag-off-floor")
    await service.run_job(created.job.job_id)
    service.enabled = False
    dm.reload_durable_protections()
    floors = dm.durable_protections.clone()
    assert floors
    collections = repo.list_collections()
    assert collections[0].collection_id == created.collection.collection_id


@pytest.mark.anyio
async def test_seal_recomputes_last_closed_and_fills_tail(monkeypatch, tmp_path) -> None:
    calls: list[tuple[int, int]] = []

    async def write_counted(*, start_ms: int, end_ms: int, **kwargs) -> int:
        calls.append((start_ms, end_ms))
        return await _write_range(start_ms=start_ms, end_ms=end_ms, **kwargs)

    _, repo, dm = _setup(monkeypatch, tmp_path)
    ticks = {"n": 0}

    def clock_ms() -> int:
        ticks["n"] += 1
        if ticks["n"] <= 1:
            return START + BARS * STEP
        return START + (BARS + 1) * STEP

    extra_end = START + BARS * STEP
    service = _service(repo, dm, fetch_native=write_counted, clock_ms=clock_ms)
    created = service.create_from_plan(_plan(), idempotency_key="tail")
    result = await service.run_job(created.job.job_id)
    assert result.state.value == "SUCCEEDED"
    assert calls[0] == (START, START + (BARS - 1) * STEP)
    assert calls[-1] == (extra_end, extra_end)
    target = repo.list_job_targets(created.job.job_id)[0]
    assert target.sealed_end_open_ms == extra_end
    verification = KlinesRepoAdapter().verify_contiguous_range(
        "BTCUSDT",
        "1m",
        START,
        extra_end,
        exchange="binance",
        market_type="spot",
    )
    assert verification["verified_contiguous"] is True


_SETTLED = {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.PARTIAL}


async def _wait_until(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


class _LoopThreadProbe:
    """Repository proxy that records the methods called on the event loop thread."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.loop_thread: int | None = None
        self.loop_calls: list[str] = []

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            if threading.get_ident() == self.loop_thread:
                self.loop_calls.append(name)
            return attr(*args, **kwargs)

        return call


def _derived_plan(aligned: int, final_target_open: int) -> dict:
    plan = _plan()
    plan["plan_hash"] = "sha256:off-loop-derived"
    plan["selection"] = {**plan["selection"], "intervals": ["2m"], "requested_start_ms": aligned}
    plan["targets"] = [{
        **plan["targets"][0],
        "requested_interval": "2m",
        "canonical_interval": "2m",
        "route_kind": "DERIVED",
        "effective_start_ms": aligned,
        "initial_end_open_ms": final_target_open,
    }]
    return plan


@pytest.mark.anyio
async def test_runner_settles_cancelling_then_blocked_then_queued(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(
        repo, dm,
        fetch_native=_write_range,
        storage_pressure=lambda: {"level": "normal"},
        idle_poll_seconds=60,
    )
    await service.start()
    # Nothing awaits until all three exist, so the runner's first scan sees
    # them together. The queued job is the oldest and must still go last.
    queued = service.create_from_plan(_plan(), idempotency_key="order-queued").job.job_id
    blocked = service.create_from_plan(_plan(), idempotency_key="order-blocked").job.job_id
    cancelling = service.create_from_plan(_plan(), idempotency_key="order-cancelling").job.job_id
    repo.cas_job_state(
        blocked, from_state=JobState.QUEUED, to_state=JobState.BLOCKED_STORAGE, stage="blocked_storage"
    )
    repo.cas_job_state(
        cancelling, from_state=JobState.QUEUED, to_state=JobState.CANCELLING, stage="cancelling"
    )
    events: list[tuple[str, str]] = []
    cas, finalize = repo.cas_job_state, repo.finalize_job_cancellation

    def recording_cas(job_id, **kwargs):
        events.append((job_id, kwargs["to_state"].value))
        return cas(job_id, **kwargs)

    def recording_finalize(job_id):
        events.append((job_id, "finalized"))
        return finalize(job_id)

    monkeypatch.setattr(repo, "cas_job_state", recording_cas)
    monkeypatch.setattr(repo, "finalize_job_cancellation", recording_finalize)
    try:
        await _wait_until(
            lambda: all(repo.get_job(job).state in _SETTLED for job in (queued, blocked, cancelling))
        )
    finally:
        await service.stop()
    assert events[:3] == [(cancelling, "finalized"), (blocked, "QUEUED"), (queued, "RUNNING")]
    assert repo.get_job(cancelling).state is JobState.CANCELLED
    assert repo.get_job(queued).state is JobState.SUCCEEDED
    assert repo.get_job(blocked).state is JobState.SUCCEEDED


@pytest.mark.anyio
async def test_stop_drains_an_in_flight_scan_and_runs_nothing_after_it(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    fetches: list[dict] = []

    async def fetch(**kwargs) -> int:
        fetches.append(kwargs)
        return 0

    service = _service(repo, dm, fetch_native=fetch, idle_poll_seconds=60)
    await service.start()
    entered, release = threading.Event(), threading.Event()
    list_jobs = repo.list_recoverable_jobs

    def gated_list():
        entered.set()
        assert release.wait(5)
        return list_jobs()

    monkeypatch.setattr(repo, "list_recoverable_jobs", gated_list)
    created = service.create_from_plan(_plan(), idempotency_key="stop-drain")
    assert await asyncio.to_thread(entered.wait, 5)
    stopping = asyncio.create_task(service.stop())
    await asyncio.sleep(0.1)
    # The storage thread is mid-read: stop waits for it rather than abandoning it.
    assert not stopping.done()
    release.set()
    await asyncio.wait_for(stopping, 5)
    # The scan saw the queued job, but cancellation won: nothing ran.
    assert fetches == []
    assert repo.get_job(created.job.job_id).state is JobState.QUEUED


@pytest.mark.anyio
async def test_enqueue_wakes_an_idle_runner_instead_of_a_fast_poll(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    scans: list[float] = []
    list_jobs = repo.list_recoverable_jobs

    def counting_list():
        scans.append(time.monotonic())
        return list_jobs()

    monkeypatch.setattr(repo, "list_recoverable_jobs", counting_list)
    service = _service(repo, dm, fetch_native=_write_range, idle_poll_seconds=60)
    await service.start()
    await _wait_until(lambda: len(scans) >= 2)  # startup recovery, then the first scan
    await asyncio.sleep(0.3)
    assert len(scans) == 2
    created = service.create_from_plan(_plan(), idempotency_key="wake")
    await _wait_until(lambda: repo.get_job(created.job.job_id).state is JobState.SUCCEEDED, timeout=5)
    started = time.monotonic()
    await service.stop()
    assert time.monotonic() - started < 1.0


@pytest.mark.anyio
async def test_fallback_poll_requeues_a_blocked_job_once_pressure_clears(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    pressure = {"level": "critical"}
    service = _service(
        repo, dm,
        fetch_native=_write_range,
        storage_pressure=lambda: dict(pressure),
        idle_poll_seconds=0.05,
    )
    job_id = service.create_from_plan(_plan(), idempotency_key="fallback").job.job_id
    await service.start()
    try:
        await _wait_until(lambda: repo.get_job(job_id).state is JobState.BLOCKED_STORAGE)
        await asyncio.sleep(0.25)  # several fallback scans while pressure holds
        assert repo.get_job(job_id).state is JobState.BLOCKED_STORAGE
        pressure["level"] = "normal"  # no event announces this; the fallback poll must
        await _wait_until(lambda: repo.get_job(job_id).state is JobState.SUCCEEDED)
    finally:
        await service.stop()


@pytest.mark.anyio
async def test_storage_block_yields_to_a_cancel_that_landed_first(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    job_id = ""

    def pressure():
        # A cancel commits after the job's cancel check, then pressure goes
        # critical: CANCELLING cannot move to BLOCKED_STORAGE, so cancel wins.
        if repo.get_job(job_id).state is JobState.RUNNING:
            repo.cas_job_state(
                job_id, from_state=JobState.RUNNING, to_state=JobState.CANCELLING, stage="cancelling"
            )
            return {"level": "critical"}
        return {"level": "normal"}

    service = _service(repo, dm, fetch_native=_write_range, storage_pressure=pressure)
    job_id = service.create_from_plan(_plan(), idempotency_key="block-vs-cancel").job.job_id
    result = await service.run_job(job_id)
    assert result.state is JobState.CANCELLED
    assert repo.list_job_targets(job_id)[0].state.value == "CANCELLED"


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["native", "derived"])
async def test_job_keeps_sqlite_off_the_event_loop(monkeypatch, tmp_path, route) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    loop_thread = threading.get_ident()
    probe = _LoopThreadProbe(repo)
    storage_calls: list[tuple[str, bool]] = []
    adapter = KlinesRepoAdapter()
    original_query = klines_repo.query_klines

    def verify(*args, **kwargs):
        storage_calls.append(("verify_range", threading.get_ident() == loop_thread))
        return adapter.verify_contiguous_range(*args, **kwargs)

    def query(*args, **kwargs):
        storage_calls.append(("query_klines", threading.get_ident() == loop_thread))
        return original_query(*args, **kwargs)

    monkeypatch.setattr(klines_repo, "query_klines", query)
    if route == "native":
        plan, clock = _plan(), START + BARS * STEP
    else:
        aligned = (START // (2 * STEP)) * (2 * STEP)
        plan, clock = _derived_plan(aligned, aligned + 8 * STEP), aligned + 10 * STEP
    service = _service(
        probe, dm, fetch_native=_write_range, verify_range=verify, clock_ms=lambda: clock
    )
    created = service.create_from_plan(plan, idempotency_key=f"off-loop-{route}")
    probe.loop_thread = loop_thread
    result = await service.run_job(created.job.job_id)
    assert result.state is JobState.SUCCEEDED
    assert probe.loop_calls == []
    assert storage_calls and not any(on_loop for _, on_loop in storage_calls)
    if route == "derived":
        assert ("query_klines", False) in storage_calls


@pytest.mark.anyio
async def test_runner_lifecycle_and_cancel_keep_sqlite_off_the_event_loop(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    probe = _LoopThreadProbe(repo)
    service = _service(probe, dm, fetch_native=_write_range, idle_poll_seconds=60)
    cancelled = service.create_from_plan(_plan(), idempotency_key="lifecycle-cancel").job.job_id
    blocked = service.create_from_plan(_plan(), idempotency_key="lifecycle-blocked").job.job_id
    repo.cas_job_state(
        blocked, from_state=JobState.QUEUED, to_state=JobState.BLOCKED_STORAGE, stage="blocked_storage"
    )
    probe.loop_thread = threading.get_ident()
    assert (await service.cancel_job(cancelled)).state is JobState.CANCELLED
    await service.start()  # recovery requeues the blocked job; the runner then completes it
    try:
        await _wait_until(lambda: repo.get_job(blocked).state is JobState.SUCCEEDED)
    finally:
        await service.stop()
    assert probe.loop_calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", [
    "cold", "source_amended", "target_amended", "live_tail", "contended",
    "source_deleted", "target_deleted", "repair", "wide", "wide_amended",
])
async def test_derived_materialization_fences_source_reads(monkeypatch, tmp_path, scenario) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    wide = scenario.startswith("wide")
    width = 10_007 if wide else 2
    interval = f"{width}m"
    start = START // (width * STEP) * (width * STEP)
    end = start + (width - 1) * STEP

    def write(interval, *rows):
        return klines_repo.upsert_klines(
            "BTCUSDT", interval, rows, source="binance", exchange="binance", market_type="spot"
        )

    async def fetch(**kwargs):
        rows = [_row(open_ms) for open_ms in range(kwargs["start_ms"], kwargs["end_ms"] + 1, STEP)]
        written = await asyncio.create_task(
            asyncio.to_thread(write, "1m", *rows), context=contextvars.Context()
        )
        if scenario == "repair":
            assert not klines_repo.query_klines("BTCUSDT", interval, exchange="binance", market_type="spot")
        return written

    plan = _derived_plan(start, start)
    plan["selection"]["intervals"] = [interval]
    plan["targets"][0].update(requested_interval=interval, canonical_interval=interval)
    service = _service(repo, dm, fetch_native=fetch, clock_ms=lambda: end + STEP)
    if scenario == "repair":
        write("1m", {**_row(start), "high": 6.0})
        klines_repo.upsert_klines(
            "BTCUSDT", interval, [{**_row(start), "close_time": end + STEP - 1}],
            source="manual_history_derived", exchange="binance", market_type="spot",
        )
    created = service.create_from_plan(plan, idempotency_key=scenario)
    if scenario.endswith("_deleted"):
        deleted_interval = "1m" if scenario == "source_deleted" else interval
        klines_repo.delete_klines("BTCUSDT", deleted_interval, exchange="binance", market_type="spot")

    original_query = klines_repo.query_klines
    original_upsert = klines_repo.upsert_klines
    source_reads = []
    published = []

    def query(symbol, query_interval, **kwargs):
        rows = original_query(symbol, query_interval, **kwargs)
        if query_interval == "1m":
            source_reads.append(kwargs["start_ms"])
            if scenario in {"source_amended", "wide_amended"} and len(source_reads) == (2 if wide else 1):
                contextvars.Context().run(write, "1m", {**_row(start), "high": 7.0})
            elif scenario == "contended":
                contextvars.Context().run(write, "1m", {**_row(start), "high": 2.0 + len(source_reads)})
            elif scenario == "target_amended" and len(source_reads) == 1:
                contextvars.Context().run(write, interval, {**_row(start), "close_time": end + STEP - 1})
            elif scenario == "live_tail" and len(source_reads) == 1:
                contextvars.Context().run(write, "1m", _row(end + STEP))
        return rows

    def upsert(symbol, write_interval, rows, **kwargs):
        count = original_upsert(symbol, write_interval, rows, **kwargs)
        if kwargs["source"] == "manual_history_derived":
            published.extend(rows)
        return count

    monkeypatch.setattr(klines_repo, "query_klines", query)
    monkeypatch.setattr(klines_repo, "upsert_klines", upsert)
    result = await service.run_job(created.job.job_id)
    target = repo.list_job_targets(created.job.job_id)[0]
    if scenario.endswith("_deleted") or scenario == "contended":
        assert result.state is JobState.FAILED
        assert published == []
        if scenario == "contended":
            assert source_reads == [start] * 3
            assert "changed during materialization" in target.last_error
        else:
            assert "deleted after" in target.last_error
    else:
        assert result.state is JobState.SUCCEEDED, target.last_error
        assert target.state.value == "READY"
        assert len(published) == 1
        high = 7.0 if scenario in {"source_amended", "wide_amended"} else 2.0
        assert published[0]["high"] == high
        if scenario != "target_amended":
            rows = original_query("BTCUSDT", interval, exchange="binance", market_type="spot")
            assert [row["high"] for row in rows] == [high]
        if scenario in {"source_amended", "target_amended", "wide_amended"}:
            assert source_reads.count(start) == 2
        else:
            assert source_reads.count(start) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("partial", [False, True], ids=["derived_success", "partial"])
async def test_terminal_job_releases_only_its_transient_floors(monkeypatch, tmp_path, partial) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    aligned = START // (2 * STEP) * (2 * STEP)
    plan = _derived_plan(aligned, aligned)
    if partial:
        plan["targets"].append({**_plan()["targets"][0], "symbol": "ETHUSDT"})

    async def fetch(*, symbol, **kwargs):
        if symbol == "ETHUSDT":
            raise RuntimeError("provider unavailable")
        return await _write_range(**kwargs)

    service = _service(repo, dm, fetch_native=fetch, clock_ms=lambda: aligned + 2 * STEP)
    primary = service.create_from_plan(plan, idempotency_key="terminal-floors")
    overlap = service.create_from_plan(_plan(), idempotency_key="overlap")
    result = await service.run_job(primary.job.job_id)
    assert result.state is (JobState.PARTIAL if partial else JobState.SUCCEEDED)

    floors = repo.active_protection_snapshot()
    assert {(floor.key.symbol, floor.key.interval): floor.owner_ids for floor in floors} == {
        ("BTCUSDT", "1m"): (f"JOB:{overlap.job.job_id}",),
        ("BTCUSDT", "2m"): (f"COLLECTION:{primary.collection.collection_id}",),
    }
    assert dm.durable_protections.clone() == {floor.key: floor for floor in floors}


def test_startup_releases_leftover_terminal_floors_once(monkeypatch, tmp_path) -> None:
    db_path, repo, dm = _setup(monkeypatch, tmp_path)
    service = _service(repo, dm)
    legacy = service.create_from_plan(_plan(), idempotency_key="legacy").job.job_id
    blocked = service.create_from_plan(_plan(), idempotency_key="blocked").job.job_id
    repo.cas_job_state(
        blocked, from_state=JobState.QUEUED, to_state=JobState.BLOCKED_STORAGE
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE manual_history_jobs SET state='FAILED' WHERE job_id=?", (legacy,))
        conn.execute(
            "UPDATE manual_history_protections SET state='ACTIVE', released_at_ms=NULL WHERE owner_id=?",
            (legacy,),
        )

    klines_repo.init_klines_storage()
    dm.reload_durable_protections(repository=repo)
    floors = repo.active_protection_snapshot()
    assert floors[0].owner_ids == (f"JOB:{blocked}",)
    assert dm.durable_protections.clone() == {floor.key: floor for floor in floors}
    released = next(row for row in repo.list_protections() if row.owner_id == legacy)
    assert released.state.value == "RELEASED"
    assert released.released_at_ms is not None

    klines_repo.init_klines_storage()
    assert released in repo.list_protections()


@pytest.mark.anyio
async def test_job_seals_from_listing_without_prelisting_bars(monkeypatch, tmp_path) -> None:
    from app.data_engine.data_manager.backfill_history import BackfillHistoryPlanner
    from app.data_engine.history import ExchangeHistoryPolicyResolver, HistoryAvailabilityService

    _, repo, dm = _setup(monkeypatch, tmp_path)
    listed_at = START + STEP + 1
    clock = lambda: START + BARS * STEP
    availability = HistoryAvailabilityService()
    history_policy = ExchangeHistoryPolicyResolver(
        availability, symbol_lookup=lambda *_: {"listedAtMs": listed_at},
    )
    coordinator_planner = BackfillHistoryPlanner(
        availability, lambda repair: history_policy.resolve(history_policy.series_key(
            exchange=repair.exchange, market_type=repair.market_type,
            symbol=repair.symbol, variant=repair.interval,
        )),
    )

    async def request_and_wait(request):
        admitted = coordinator_planner.prepare(request).request
        await _write_range(start_ms=admitted.start_ms, end_ms=admitted.end_ms)
        return SimpleNamespace(status="completed", verified_contiguous=True)

    planner = ManualHistoryPlanner(
        resolver=FakeResolver(), history_policy=history_policy, clock_ms=clock,
        resolve_series_identities=own_series_identities,
    )
    plan = planner.plan(
        exchange="binance", market_type="spot", symbols=["BTCUSDT"], intervals=["1m"], start_ms=START,
    )
    service = _service(repo, dm, coordinator=SimpleNamespace(request_and_wait=request_and_wait), clock_ms=clock)
    created = service.create_from_plan(plan, idempotency_key="listing")
    result = await service.run_job(created.job.job_id)
    target = repo.list_job_targets(created.job.job_id)[0]
    assert result.state is JobState.SUCCEEDED, target.last_error
    assert target.state.value == "READY"
    rows = klines_repo.query_klines("BTCUSDT", "1m", exchange="binance", market_type="spot")
    assert [row["open_time"] for row in rows] == list(range(START + 2 * STEP, clock(), STEP))


def _ms(month: int, day: int = 1) -> int:
    return int(datetime(2026, month, day, tzinfo=UTC).timestamp() * 1000)


@pytest.mark.anyio
@pytest.mark.parametrize("interval,source_interval,start,now,target_close,source_opens", [
    ("2M", "1M", _ms(1), _ms(3, 5), _ms(3) - 1, (_ms(1), _ms(2))),
    ("2m", "1m", _ms(1), _ms(1) + 2 * STEP, _ms(1) + 2 * STEP - 1, (_ms(1), _ms(1) + STEP)),
    ("2m~a1~60000", "1m", _ms(1) + STEP, _ms(1) + 3 * STEP, _ms(1) + 3 * STEP - 1,
     (_ms(1) + STEP, _ms(1) + 2 * STEP)),
])
async def test_derived_job_uses_exact_interval_boundaries(
    monkeypatch, tmp_path, interval, source_interval, start, now, target_close, source_opens
) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    source_spec = parse_interval_spec(source_interval)

    async def fetch(*, start_ms, end_ms, **_kwargs):
        rows = [
            {**_row(open_ms), "close_time": source_spec.next_ms(open_ms) - 1}
            for open_ms in source_opens if start_ms <= open_ms <= end_ms
        ]
        return klines_repo.upsert_klines(
            "BTCUSDT", source_interval, rows, source="binance", exchange="binance", market_type="spot"
        )

    plan = ManualHistoryPlanner(resolve_series_identities=own_series_identities).plan(
        exchange="binance", market_type="spot", symbols=["BTCUSDT"], intervals=[interval],
        start_ms=start, now_ms=now,
    )
    assert plan["targets"][0]["source_interval"] == source_interval
    service = _service(repo, dm, fetch_native=fetch, clock_ms=lambda: now)
    created = service.create_from_plan(plan, idempotency_key="exact-intervals")
    result = await service.run_job(created.job.job_id)
    target = repo.list_job_targets(created.job.job_id)[0]
    assert result.state is JobState.SUCCEEDED, target.last_error
    assert target.state.value == "READY"
    rows = klines_repo.query_klines("BTCUSDT", interval, exchange="binance", market_type="spot")
    assert [(row["open_time"], row["close_time"]) for row in rows] == [(start, target_close)]
    assert plan["targets"][0]["estimated_source_rows"] == len(source_opens)
    assert plan["source_demands"][0]["end_open_ms"] == source_opens[-1]


@pytest.mark.anyio
async def test_monthly_native_tail_starts_at_next_calendar_open(monkeypatch, tmp_path) -> None:
    _, repo, dm = _setup(monkeypatch, tmp_path)
    plan = ManualHistoryPlanner(resolve_series_identities=own_series_identities).plan(
        exchange="binance", market_type="spot", symbols=["BTCUSDT"],
        intervals=["1M"], start_ms=_ms(1), now_ms=_ms(2),
    )
    clocks = iter((_ms(2), _ms(4)))
    calls = []
    month = parse_interval_spec("1M")

    async def fetch(*, start_ms, end_ms, **_kwargs):
        calls.append((start_ms, end_ms))
        rows = [
            {**_row(open_ms), "close_time": month.next_ms(open_ms) - 1}
            for open_ms in (_ms(1), _ms(2), _ms(3)) if start_ms <= open_ms <= end_ms
        ]
        return klines_repo.upsert_klines(
            "BTCUSDT", "1M", rows, source="binance", exchange="binance", market_type="spot"
        )

    service = _service(repo, dm, fetch_native=fetch, clock_ms=lambda: next(clocks))
    created = service.create_from_plan(plan, idempotency_key="monthly-tail")
    assert (await service.run_job(created.job.job_id)).state is JobState.SUCCEEDED
    assert calls == [(_ms(1), _ms(1)), (_ms(2), _ms(3))]


@pytest.mark.anyio
@pytest.mark.parametrize("status,verified", [("suppressed", False), ("completed", None), ("partial", False)])
async def test_unverified_repair_cannot_seal_old_rows(monkeypatch, tmp_path, status, verified):
    _, repo, dm = _setup(monkeypatch, tmp_path)
    await _write_range(start_ms=START, end_ms=START + (BARS - 1) * STEP)

    async def wait_for_request(request_id):
        return SimpleNamespace(status=status, verified_contiguous=verified,
                               terminal_reason="gap_ledger_failed" if status == "suppressed" else None)

    service = _service(repo, dm, coordinator=SimpleNamespace(
        request=lambda request: "cooldown", wait_for_request=wait_for_request,
    ))
    created = service.create_from_plan(_plan(), idempotency_key="cooldown")
    result = await service.run_job(created.job.job_id)
    assert result.state is JobState.FAILED
    target = repo.list_job_targets(result.job_id)[0]
    assert target.sealed_end_open_ms is None
    assert status in target.last_error
    assert not repo.active_protection_snapshot()
