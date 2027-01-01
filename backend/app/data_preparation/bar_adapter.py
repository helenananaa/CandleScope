"""BAR acquisition through the existing host scheduler, then immutable publication."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from app.data_engine.data_manager.backfill_contracts import RepairRequest
from app.data_engine.history.expected_bars import bucket_end_ms, session_calendar
from app.data_engine.kline_quality import source_is_trusted_final
from app.data_engine.series_identity import SERIES_IDENTITY_METADATA_KEY
from app.data_engine.storage.klines_repo import query_klines

from .models import (
    PreparationError,
    PreparationRequest,
    Requirement,
    canonical,
    check_strategy_bar_count,
    fingerprint,
)
from .storage import storage_call


class BarPreparationAdapter:
    def __init__(self, root: Path, *, coordinator, replay_service=None, local_data=None,
                 query=query_klines, now_ms=lambda: int(time.time() * 1000), backtest_runtime=None,
                 host_history_path=None, replay_library=None, calendar_for=None):
        self.root = Path(root)
        # (symbol, interval, *, exchange, market_type, series_identity) -> the
        # series' trading calendar (ADR-DATA-002 D2); None keeps the minute grid.
        self.calendar_for = calendar_for
        self.root.mkdir(parents=True, exist_ok=True)
        self.coordinator = coordinator
        self.replay_library = replay_library
        self.replay_service = replay_service
        self.local_data = local_data
        self.query = query
        self.now_ms = now_ms
        self.backtest_runtime = backtest_runtime
        self.publication_repository = None
        from .market_inputs import MarketObjectCache
        self.market_inputs = MarketObjectCache()
        self._repair_requests = {}
        self.host_history_path = None if host_history_path is None else Path(host_history_path)
        from .trade_adapter import TradePreparationAdapter
        archive = getattr(replay_service, "raw_trade_archive", None)
        if not getattr(archive, "enabled", False):
            archive = getattr(backtest_runtime, "trade_archive", None)
        self.trades = TradePreparationAdapter(archive)

    def publication_scopes(self):
        scopes = []
        if self.replay_service is not None:
            root = getattr(getattr(self.replay_service, "settings", None), "replay_history_archive_dir", None)
            if root is not None:
                scopes.append((root, "replay_archive"))
            objects = getattr(getattr(self.replay_service, "store", None), "_dataset_objects", None)
            if objects is not None:
                scopes.append((objects.root, "replay_session_inputs"))
        if self.local_data is not None:
            scopes.append((self.local_data.root, "strategy_storage"))
        trade_root = getattr(self.trades.archive, "root", None)
        if trade_root is not None:
            scopes.append((trade_root, "trade_archive"))
        scopes.extend((path, "shared_host_history") for path in self._host_history_files())
        return scopes

    def _host_history_files(self):
        if self.host_history_path is None:
            return []
        return [Path(str(self.host_history_path) + suffix) for suffix in ("", "-wal", "-shm", "-journal")]

    def _record_host_history(self):
        if self.publication_repository is not None and self.host_history_path is not None:
            self.publication_repository.register_publications(
                [(path, "shared_host_history") for path in self._host_history_files()])
            self.publication_repository.refresh_publications(paths=self._host_history_files())
            self.publication_repository.check_physical_budget()

    def validate(self, request: PreparationRequest):
        if request.progressive:
            from .progressive import plan
            plan(request)
        library_run = self.replay_library is not None and "replay_setup" in request.intent
        if library_run:
            self.replay_library.validate(request, self)
        elif request.consumer == "REPLAY" and any(r.role == "BARS" for r in request.requirements):
            from app.replay.manual_history_import import import_unavailable_reason
            reason = import_unavailable_reason(self.replay_service)
            if reason:
                raise PreparationError("REPLAY_PREPARATION_UNAVAILABLE", reason)
        if request.consumer == "STRATEGY" and self.local_data is None:
            raise PreparationError("STRATEGY_PREPARATION_UNAVAILABLE", "Local dataset service is unavailable")
        if "replay_setup" in request.intent:
            from app.data_engine.interval_policy import parse_interval_spec
            from app.replay.request_contracts import TrainingRunSetupPayload
            from app.replay.training.models import TrainingRunSetupRequest
            try:
                payload = TrainingRunSetupPayload.model_validate(request.intent["replay_setup"])
                setup = TrainingRunSetupRequest.from_dict(payload.model_dump(mode="json")).to_dict()
            except (TypeError, ValueError) as exc:
                raise PreparationError("INVALID_REPLAY_SETUP", str(exc)) from exc
            if (setup["account_data_mode"] not in {"APPROX_PROXY", "HISTORICAL_EXACT"}
                    or setup["book_mode"] != "OFF"
                    or (setup["funding_mode"] == "HISTORICAL_EXACT" and setup["account_data_mode"] != "HISTORICAL_EXACT")):
                raise PreparationError("INPUT_UNSUPPORTED", "This replay needs precise auxiliary inputs; automatic acquisition is not yet available for this mode")
            display = parse_interval_spec(str(request.intent.get("display_interval", "1m")))
            if display is None or display.nominal_ms < 60_000 or display.nominal_ms % 60_000:
                raise PreparationError("INVALID_INTERVAL", "Display interval must be constructible from minute bars")
        estimate = 0
        for requirement in request.requirements:
            if requirement.role == "TRADES":
                if not library_run:
                    self.trades.validate(requirement, self.now_ms())
                if request.consumer == "STRATEGY":
                    consumer_archive = getattr(self.backtest_runtime, "trade_archive", None)
                    if (consumer_archive is None or not hasattr(consumer_archive, "root")
                            or consumer_archive.root.resolve() != self.trades.archive.root.resolve()):
                        raise PreparationError("TRADE_ARCHIVE_MISMATCH", "Strategy and preparation must use the same verified trade archive")
                continue
            native = request.consumer == "STRATEGY" and "native_strategy" in request.intent
            if requirement.role != "BARS" or (requirement.interval != "1m" and not native):
                raise PreparationError("INPUT_UNSUPPORTED", "Unsupported BAR acquisition profile")
            spec = requirement.bar_spec()
            if any(spec.floor_ms(t) != t for t in (requirement.start_ms, requirement.end_ms)):
                raise PreparationError("INVALID_TIME_GRID", "BAR boundaries must align to the source interval")
            if requirement.end_ms > self.now_ms() // 60_000 * 60_000:
                raise PreparationError("FUTURE_INPUT", "Only closed historical bars may be prepared")
            estimate += requirement.bar_count() * 1024
        if request.consumer == "STRATEGY":
            check_strategy_bar_count(estimate // 1024)
        if estimate > request.max_bytes:
            raise PreparationError("STORAGE_BUDGET", "Requested range exceeds the estimated input budget")

    def _rows(self, requirement):
        identity = requirement.series_identity()
        return self.query(requirement.symbol, requirement.interval,
                          start_ms=requirement.start_ms, end_ms=requirement.end_ms - 1,
                          limit=requirement.bar_count() + 1,
                          order="ASC", exchange=requirement.exchange, market_type=requirement.market_type,
                          **({"series_identity": identity} if identity is not None else {}))

    def requirement_calendar(self, requirement):
        """The requirement's session calendar (ADR-DATA-002 D2), or None for the minute grid."""
        return self._calendar(requirement)

    def _calendar(self, requirement):
        """The requirement's session calendar, or None for the continuous grid."""
        if self.calendar_for is None:
            return None
        try:
            return session_calendar(self.calendar_for(
                requirement.symbol, requirement.interval, exchange=requirement.exchange,
                market_type=requirement.market_type, series_identity=requirement.series_identity()))
        except Exception:
            return None

    @staticmethod
    def _complete(rows, requirement, *, calendar=None, require_trusted_source=True):
        """Every expected bar of ``[start_ms, end_ms)``; a closed market expects none."""
        if calendar is None:
            spec = requirement.bar_spec()
            expected_open = requirement.start_ms
            for row in rows:
                next_open = spec.next_ms(expected_open)
                if (int(row["open_time"]) != expected_open or int(row["close_time"]) != next_open - 1
                        or (require_trusted_source and not source_is_trusted_final(row.get("source")))):
                    return False
                expected_open = next_open
            return expected_open == requirement.end_ms
        expected = list(calendar.expected_opens(requirement.start_ms, requirement.end_ms - 1, requirement.interval))
        return len(rows) == len(expected) and all(
            int(row["open_time"]) == open_ms
            and int(row["close_time"]) == bucket_end_ms(calendar, open_ms, requirement.interval) - 1
            and (not require_trusted_source or source_is_trusted_final(row.get("source")))
            for open_ms, row in zip(expected, rows))

    async def acquire(self, requirement: Requirement, key: str):
        if requirement.role == "TRADES":
            return await self.trades.acquire(requirement, storage_call, repository=self.publication_repository)
        # Reserve enough free disk for a bounded day and its publication copies.
        if shutil.disk_usage(self.root).free < 64 * 1024**2:
            raise PreparationError("STORAGE_BUDGET", "Insufficient free space to prepare history")
        archived = await storage_call(self._archive_rows, requirement) if requirement.interval == "1m" else None
        if archived is not None:
            return await storage_call(self._write, archived, requirement, "replay_archive")
        rows = await self.complete_host_bars(requirement, key)
        return await storage_call(self._write, rows, requirement)

    async def complete_host_bars(self, requirement, key):
        """Read the requested closed bars through the shared repair coordinator."""
        rows = await storage_call(self._rows, requirement)
        calendar = self._calendar(requirement)
        if not self._complete(rows, requirement, calendar=calendar):
            if self.coordinator is None:
                raise PreparationError("DOWNLOAD_UNAVAILABLE", "Historical download service is unavailable")
            repair = RepairRequest(
                symbol=requirement.symbol, interval=requirement.interval,
                start_ms=requirement.start_ms, end_ms=requirement.bar_spec().previous_ms(requirement.end_ms),
                exchange=requirement.exchange, market_type=requirement.market_type,
                reason="data_preparation", priority=40, requester=f"preparation:{key}",
                wait_policy="wait", metadata={"requires_trusted_finality": True,
                    **({SERIES_IDENTITY_METADATA_KEY: requirement.identity} if requirement.identity is not None else {})},
            )
            if hasattr(self.coordinator, "acquire_demand"):
                request_id = self.coordinator.request(repair)
                owner = f"prepared-input:{key}"
                await self.coordinator.acquire_demand(request_id, owner_id=owner)
                self._repair_requests[key] = request_id
                try:
                    await self.coordinator.wait_for_request(request_id)
                finally:
                    self._repair_requests.pop(key, None)
                    await self.coordinator.release_demand(request_id, owner_id=owner,
                                                          cancel_if_unobserved=True)
            else:
                await self.coordinator.request_and_wait(repair)
            rows = await storage_call(self._rows, requirement)
        if not self._complete(rows, requirement, calendar=calendar):
            raise PreparationError("COVERAGE_INCOMPLETE", "Historical source did not supply the complete requested range", retryable=True)
        await storage_call(self._record_host_history)
        return rows

    def acquisition_waiting(self, key):
        request_id = self._repair_requests.get(key)
        progress = getattr(self.coordinator, "progress_for_request", None)
        if request_id is None or progress is None:
            return None
        snapshot = progress(request_id) or {}
        retry_at = snapshot.get("retry_at_ms")
        if snapshot.get("status") == "rate_limit_deferred" and type(retry_at) is int and retry_at > self.now_ms():
            return {"reason": "RATE_LIMIT", "retry_at_ms": retry_at}
        return None

    def _archive_rows(self, requirement):
        repository = getattr(self.replay_service, "_repository", None)
        if repository is None:
            return None
        from app.replay.history_archive import ReplayHistoryArchiveError
        # A replay market records the one kline series it holds (ADR-DATA-002 D1):
        # its rows serve only a requirement for that same series.
        describe = getattr(repository, "describe_catalog", None)
        if callable(describe):
            try:
                recorded = describe(requirement.symbol, requirement.interval,
                    exchange=requirement.exchange, market_type=requirement.market_type)["identity"]
            except ReplayHistoryArchiveError as exc:
                if "series is unavailable" in str(exc):
                    return None
                raise
            if recorded.get("series_identity") != requirement.identity:
                return None
        elif requirement.identity is not None:
            return None
        try:
            rows = repository.query_bars(requirement.symbol, requirement.interval,
                start_ms=requirement.start_ms, end_ms=requirement.end_ms - 1,
                limit=requirement.bar_count() + 1,
                exchange=requirement.exchange, market_type=requirement.market_type)
        except ReplayHistoryArchiveError as exc:
            if "series is unavailable" in str(exc):
                return None
            raise
        return rows if self._complete(rows, requirement, calendar=self._calendar(requirement),
                                      require_trusted_source=False) else None

    def _write(self, rows, requirement, origin="host_history"):
        # Verify OHLC values with the existing importer at publication as well.
        # The shared copy is a recoverable acquisition cache, never an engine feed.
        raw = canonical({"requirement": requirement.model_dump(), "origin": origin, "rows": rows}).encode()
        digest = hashlib.sha256(raw).hexdigest()
        payload = gzip.compress(raw, mtime=0)
        path = self.root / f"{digest}.json.gz"
        receipt = {"sha256": digest, "rows": len(rows), "origin": origin}
        if self.publication_repository is not None:
            if path.exists():
                self.publication_repository.map_legacy_cache_receipt(receipt, path)
            self.publication_repository.reserve_cache_write(receipt, len(payload), reuse_existing=path.exists())
        if not path.exists():
            staging = self.root / f".{uuid.uuid4().hex}.tmp"
            try:
                with staging.open("xb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(staging, path)
            finally:
                staging.unlink(missing_ok=True)
                if not path.exists() and self.publication_repository is not None:
                    self.publication_repository.release_cache_write(receipt)
        if self.publication_repository is not None:
            self.publication_repository.map_legacy_cache_receipt(receipt, path)
        return receipt, len(payload)

    def read(self, chunk):
        # Other consumers retain detached, mutable row dictionaries.
        from .market_inputs import detached_value
        return [detached_value(row) for row in self.read_shared(chunk)]

    def read_shared(self, chunk):
        from .market_inputs import MarketRows, frozen_object

        digest = chunk["receipt"]["sha256"]
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise PreparationError("INPUT_CORRUPT", "Invalid cached input identity")
        try:
            path = self.root / f"{digest}.json.gz"
            stat = path.stat()
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            key = ('market-input.v1', digest, signature)

            def load():
                with gzip.open(path, "rb") as stream:
                    raw = stream.read(16 * 1024**2 + 1)
                if len(raw) > 16 * 1024**2 or hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError("cached input checksum mismatch")
                data = json.loads(raw)
                requirement = Requirement.model_validate(data["requirement"])
                if not self._complete(data["rows"], requirement, calendar=self._calendar(requirement),
                                      require_trusted_source=data["origin"] != "replay_archive"):
                    raise ValueError("cached input coverage mismatch")
                after = path.stat()
                if signature != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise ValueError("cached input changed during read")
                return frozen_object(data)

            data = self.market_inputs.get(key, load)
            if data["requirement"] != chunk.get("source_requirement", chunk["requirement"]):
                raise ValueError("cached input requirement mismatch")
            if data["origin"] != chunk["receipt"].get("origin"):
                raise ValueError("cached input provenance mismatch")
            selected = chunk["requirement"]
            rows = tuple(row for row in data["rows"] if selected["start_ms"] <= row["open_time"] < selected["end_ms"])
            source = data['requirement']
            return MarketRows(rows, ((key, source['start_ms'], source['end_ms']),), self.market_inputs)
        except PreparationError:
            raise
        except (OSError, ValueError, KeyError) as exc:
            raise PreparationError("INPUT_CORRUPT", "Prepared input is missing or corrupt") from exc

    def remove_cached_object(self, receipt):
        if receipt.get("kind") == "verified_trades":
            return False  # Engine-owned archive is never acquisition-cache garbage.
        digest = receipt.get("sha256", "")
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise PreparationError("INPUT_CORRUPT", "Invalid cache object identity")
        path = self.root / f"{digest}.json.gz"
        existed = path.exists()
        path.unlink(missing_ok=True)
        self.market_inputs.clear()
        return existed

    def reconcile_cache(self, repository):
        """Run only under the preparation lease, before starting workers."""
        from .lease import PreparationLease
        lease = PreparationLease(self.root / ".preparation-owner.lock")
        lease.acquire()
        try:
            removed = self._reconcile_cache_locked(repository)
            # An interrupted write remains charged until its orphan is removed
            # or a retry publishes a chunk. Never forget a surviving byte object.
            for receipt in repository.pending_cache_writes():
                digest = receipt.get("sha256", "")
                if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
                    if not (self.root / f"{digest}.json.gz").exists():
                        repository.release_cache_write(receipt)
            return removed
        finally:
            lease.release()

    def _write_owner(self, marker, binding):
        staging = self.root / ("." + uuid.uuid4().hex + ".tmp")
        try:
            with staging.open("x", encoding="utf-8") as stream:
                json.dump(binding, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staging, marker)
        finally:
            staging.unlink(missing_ok=True)

    def _reconcile_cache_locked(self, repository):
        from app.core.profile_relocation import check_owner, relocation_prefixes
        database = repository.path.resolve()
        owner = str(database)
        marker = self.root / ".preparation-owner"
        if not marker.exists():
            identity = repository.database_identity(create=True)
            existing_names = [path.name for path in self.root.iterdir()]
            self._write_owner(marker, {"database": owner, "database_id": identity, "legacy_files": existing_names})
            # An older/unclassified directory may have another database's
            # files. Establish ownership without deleting anything on adoption.
            self._register_legacy_cache(repository, existing_names)
            return 0
        else:
            try:
                binding = json.loads(marker.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                raise PreparationError("CACHE_OWNER_UNKNOWN", "Cache directory ownership could not be verified") from exc
            if not isinstance(binding, dict):
                raise PreparationError("CACHE_OWNER_UNKNOWN", "Cache directory ownership could not be verified")
            legacy_files = binding.get("legacy_files")
            if not isinstance(legacy_files, list) or not all(isinstance(name, str) for name in legacy_files):
                raise PreparationError("CACHE_OWNER_UNKNOWN", "Cache directory ownership could not be verified")
            legacy_files = set(legacy_files)
            # The marker names the database by its own id. A data folder that
            # was moved, copied or restored elsewhere keeps owning its cache.
            recorded_id = binding.get("database_id")
            check = check_owner(binding.get("database"), recorded_id, database=database,
                                database_id=repository.database_identity(), directory=self.root.resolve())
            if not check.owned:
                raise PreparationError(
                    "CACHE_OWNER_MISMATCH",
                    f"Prepared inputs in {self.root} belong to another preparation database "
                    f"({binding.get('database')}), not {owner}. Nothing in it was changed.")
            identity = repository.database_identity(create=recorded_id or True)
            if check.relocated:
                prefixes = relocation_prefixes(check.previous, database)
                if prefixes is not None:
                    repository.relocate_paths(*prefixes)
            if check.relocated or recorded_id != identity:
                self._write_owner(marker, {"database": owner, "database_id": identity,
                                           "legacy_files": sorted(legacy_files)})
        self._register_legacy_cache(repository, legacy_files)
        retained = {receipt.get("sha256") for receipt in repository.retained_cache_receipts()}
        removed = 0
        for path in self.root.iterdir():
            name = path.name
            if name in legacy_files:
                continue
            temporary = (name.startswith(".") and name.endswith(".tmp")
                and len(name) == 37 and all(c in "0123456789abcdef" for c in name[1:-4]))
            digest = name[:-8] if name.endswith(".json.gz") else ""
            orphan = (len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
                and digest not in retained)
            if (temporary or orphan) and path.is_file() and not path.is_symlink():
                path.unlink()
                removed += 1
        return removed

    def _register_legacy_cache(self, repository, names):
        known = {f"{receipt.get('sha256')}.json.gz" for receipt in repository.retained_cache_receipts()}
        scopes = []
        for name in names:
            if name in {".preparation-owner", ".preparation-owner.lock"} or name in known:
                continue
            if Path(name).name != name or name in {".", ".."}:
                raise PreparationError("CACHE_OWNER_UNKNOWN", "Cache ownership contains an invalid legacy filename")
            path = self.root / name
            if path.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(path):
                continue
            scopes.append((path, "acquisition_legacy"))
        repository.register_publication_scopes(scopes)

    async def prepare_dependencies(self, request: PreparationRequest):
        from .replay_dependencies import prepare_replay_dependencies
        references = await prepare_replay_dependencies(getattr(self.replay_service, "training", None), request)
        return {"replay_dependencies": references} if references else {}

    async def publish(self, request: PreparationRequest, chunks: list[dict], job_id: str):
        return await storage_call(self._publish, request, chunks, job_id)

    @contextmanager
    def _publication_space(self, rows, *, metadata_bytes=0):
        """Hold working-space allowance across one bounded publication unit.

        Serialized source size covers variable-width values; per-row headroom
        covers SQLite pages/range indexes, with fixed metadata/temp headroom.
        This is a conservative estimate, not an OS filesystem quota.
        """
        repository = self.publication_repository
        token = None
        if repository is not None:
            estimate = 1024**2 + len(canonical(rows).encode()) * 8 + len(rows) * 4096 + metadata_bytes * 3
            token = repository.reserve_publication(estimate)
        try:
            yield token
        except BaseException:
            if token is not None:
                repository.abandon_publication(token)
            raise

    def _record_dataset(self, dataset_id, *, reservation=None):
        if self.publication_repository is not None and self.local_data is not None:
            directory = self.local_data.root / dataset_id
            self.publication_repository.register_publications(
                ((path, "strategy_input") for path in directory.rglob("*") if path.is_file()),
                reservation=reservation)
            self.publication_repository.check_physical_budget()

    async def begin_progressive(self, request, job_id):
        from app.replay.catalog import ReplaySeriesIdentity

        from .progressive import plan
        planned, fragments = plan(request)
        requirement = request.requirements[0]
        feed = await storage_call(self.replay_service.progressive_history.create,
            f"preparation-{job_id}", ReplaySeriesIdentity(requirement.exchange,
                requirement.market_type, requirement.symbol, series=requirement.series_identity()),
            planned["start_ms"], planned["end_ms"])
        return {**planned, "feed_id": feed["id"]}, fragments

    async def publish_progressive(self, request, chunks, job_id, plan, fragment):
        history = self.replay_service.progressive_history
        start = max(plan["start_ms"], fragment.start_ms)
        if fragment.end_ms > start:
            feed = await storage_call(history.status, plan["feed_id"])
            if feed["ready_end_ms"] >= fragment.end_ms:
                # This immutable segment was committed before interruption.
                return {"job_id": job_id, "consumer": "REPLAY", "progressive": plan}
        published = await self.publish(request, chunks, job_id)
        if fragment.end_ms > start:
            await storage_call(history.publish, plan["feed_id"],
                published["inputs"][0]["source_revision"], start, fragment.end_ms)
        return {**published, "progressive": plan}

    async def reuse(self, request, job_id):
        resolution = request.intent.get("ready_resolution")
        if request.consumer != "STRATEGY" or resolution is None:
            return None
        from functools import partial
        context = request.intent["chart_context"]
        preview = await storage_call(partial(self.backtest_runtime.preview_snapshot,
            dataset_id=resolution["dataset_id"], data_epoch=resolution["data_epoch"],
            start_time_ms=context["start_time_ms"], end_time_ms=context["end_time_ms"],
            interval=context["interval"], fidelity_mode=resolution["fidelity"]["mode"],
            exchange=context["exchange"], market_type=context["market_type"]))
        if preview["snapshot_hash"] != resolution["snapshot_hash"]:
            raise PreparationError("INPUT_CHANGED", "Prepared strategy input changed before launch")
        resolution = {**resolution}
        if "preparation" in request.intent:
            resolution["preparation"] = request.intent["preparation"]
        return {"job_id": job_id, "consumer": "STRATEGY", "resolution": resolution,
                "inputs": [{"dataset_id": resolution["dataset_id"], "data_epoch": resolution["data_epoch"]}]}

    async def launch(self, request, result, job_id):
        from app.replay.storage.sqlite_store import dataset_object_write_budget
        from app.replay.training.errors import TrainingRunError
        with dataset_object_write_budget(self.publication_repository):
            try:
                return await self._launch(request, result, job_id)
            except Exception as exc:
                # Blind replay intentionally hides unexpected storage details.
                # Preserve the preparation policy's actionable, data-free code
                # without changing the replay engine's public error contract.
                cause, seen = exc, set()
                while cause is not None and id(cause) not in seen:
                    seen.add(id(cause))
                    if isinstance(cause, PreparationError) and cause.code == "STORAGE_BUDGET":
                        raise PreparationError("STORAGE_BUDGET", "Insufficient storage space to attach prepared inputs") from exc
                    cause = cause.__cause__
                if isinstance(exc, TrainingRunError):
                    raise PreparationError(exc.code, exc.message,
                        retryable=exc.status_code == 429 or exc.status_code >= 500) from exc
                raise

    async def _launch(self, request, result, job_id):
        if "native_strategy" in request.intent:
            from app.backtest.errors import BacktestError

            from .native_plan import launch
            try:
                run = await storage_call(launch, self.backtest_runtime, request.intent["native_strategy"], result["native_inputs"], job_id)
            except BacktestError as exc:
                raise PreparationError(exc.code, exc.message,
                    retryable=exc.code == "RUN_CAPACITY_EXCEEDED") from exc
            return {**result, "native_run": run}
        if request.consumer == "STRATEGY" and "chart_context" in request.intent:
            if self.backtest_runtime is None:
                raise PreparationError("STRATEGY_PREPARATION_UNAVAILABLE", "Strategy runtime is unavailable")
            resolution = result.get("resolution")
            if resolution is None:
                resolution = await storage_call(self.backtest_runtime.chart_context.resolve, request.intent["chart_context"])
            if resolution["status"] != "READY":
                raise PreparationError("CONTEXT_NOT_READY", "Prepared history does not meet the strategy input requirements")
            result = {**result, "resolution": resolution}
            if "strategy" in request.intent:
                from .strategy_launcher import launch
                result["strategy_run"] = await storage_call(launch, self.backtest_runtime,
                    request.intent["strategy"], resolution, job_id)
            return result
        if request.consumer != "REPLAY" or "replay_setup" not in request.intent:
            return result
        from app.replay.request_contracts import TrainingRunSetupPayload
        from app.replay.training.models import (
            TrainingRunMarketSelectionRequest,
            TrainingRunSetupRequest,
        )
        payload = TrainingRunSetupPayload.model_validate(request.intent["replay_setup"])
        setup = TrainingRunSetupRequest.from_dict(payload.model_dump(mode="json"))
        progressive = result.get("progressive")
        prefix = progressive["initial_horizon_ms"] if progressive else None
        scope = request.requirements[0]
        if "library_market" in result:
            pinned = result["inputs"][0]
            current = self.local_data.get_manifest(pinned["dataset_id"])
            if current["data_epoch"] != pinned["data_epoch"]:
                raise PreparationError("INPUT_CHANGED", "Prepared replay dataset changed before launch")
            scope = scope.model_copy(update=result["library_market"])
        market_options = ({"_market_identity": (scope.exchange, scope.market_type, scope.symbol)}
                          if request.intent.get("submission", {}).get("random_by_market") else {})
        created = await self.replay_service.training.create_empty_run(setup, preparation_id=job_id,
            _preparation_market_identity=(scope.exchange, scope.market_type, scope.symbol),
            _progressive_initial_horizon_ms=prefix, **market_options)
        if not created["run"].get("adapter_session_id"):
            requirement = scope
            if progressive:
                catalog = await self.replay_service.catalog(
                    warmup_bars=setup.to_dict()["indicator_warmup_bars"], horizon_ms=prefix,
                    quality_mode="exact", blind_mode=False, source_kind="BAR")
            else:
                catalog = await self.replay_service.training.market_catalog(created["run"]["run_id"])
            selected = await self.replay_service.training.select_initial_market(
                created["run"]["run_id"], TrainingRunMarketSelectionRequest.from_dict({
                    "catalog_epoch": catalog["catalog_epoch"], "exchange": requirement.exchange,
                    "market_type": requirement.market_type, "symbol": requirement.symbol,
                    "base_interval": "1m", "display_interval": request.intent.get("display_interval", "1m"),
                    "account_history_ref": None, "hedge_public_history_ref": None, "simulation_manifest_ref": None,
                    **result.get("replay_dependencies", {}),
                }), _progressive_feed_id=progressive["feed_id"] if progressive else None,
                _progressive_initial_horizon_ms=prefix,
                _prepared_bar_window=setup.to_dict()["source_kind"] == "BAR")
            created = selected
        return {**result, "run": created["run"]}

    @staticmethod
    def _unarchived_rows(reader, current, identity, rows):
        if current is None:
            return rows
        first, last = rows[0]["open_time"], rows[-1]["open_time"]
        start, end = first, last
        # Partial overlaps can only clip the edges of the new object. Verify
        # the retained rows before committing the slice that relies on them.
        for item in current.objects:
            if item.last_open_ms < first:
                continue
            if item.first_open_ms > last:
                break
            if first <= item.first_open_ms and item.last_open_ms <= last:
                continue
            overlap_start = max(first, item.first_open_ms)
            overlap_end = min(last, item.last_open_ms)
            archived = reader.query_bars_at_revision(current.catalog_epoch, identity.symbol, current.interval,
                start_ms=overlap_start, end_ms=overlap_end, exchange=identity.exchange, market_type=identity.market_type)
            expected = [(row["open_time"], row["close_time"]) for row in rows
                        if overlap_start <= row["open_time"] <= overlap_end]
            if (current.identity.series != identity.series
                    or [(row["open_time"], row["close_time"]) for row in archived] != expected):
                raise PreparationError("COVERAGE_INCOMPLETE", "Archived preparation coverage is incomplete", retryable=True)
            if item.first_open_ms < first:
                start = item.last_open_ms + 1
            else:
                end = item.first_open_ms - 1
        return [row for row in rows if start <= row["open_time"] <= end]

    def _publish_replay_fragment(self, writer, reader, identity, interval, fragment, rows, calendar):
        from app.replay.history_archive import ReplayHistoryImportBatch, _archive_mutation_lock, _catalog_directory
        from app.replay.shared_market_index import index_path

        selection = fragment["requirement"]
        origin = fragment["receipt"]["origin"]
        if origin == "replay_archive":
            current = writer.current_manifest(identity, interval)
            # Acquisition already read these immutable archive rows.
            archived = self._archive_rows(Requirement.model_validate(selection))
            if current is None or archived != rows:
                raise PreparationError("COVERAGE_INCOMPLETE",
                    "Archived preparation input changed before publication", retryable=True)
            return current

        # Another job must not change the archive between the cut and the import.
        with _archive_mutation_lock(writer.root / ".mutation.lock"):
            current = writer.current_manifest(identity, interval)
            selected = self._unarchived_rows(reader, current, identity, rows)
            if not selected:
                return current
            key = fragment["key"]
            source_period = f"{selection['start_ms']}:{selection['end_ms']}"
            if len(selected) != len(rows) or fragment.get("source_requirement", selection) != selection:
                # The writer replaces an object that has the same key, so each slice
                # of one cached chunk needs its own.
                source_period = f"{selected[0]['open_time']}:{selected[-1]['close_time'] + 1}"
                key = f"{key}:{source_period}"
            metadata_bytes = len(canonical(current.to_dict()).encode()) if current is not None else 0
            with self._publication_space(selected, metadata_bytes=metadata_bytes) as reservation:
                manifest = writer._import_batches_locked(identity, interval, [ReplayHistoryImportBatch(
                    rows=selected, source_provider=f"automatic_{origin}_snapshot",
                    source_object_key=key, source_period=source_period,
                )], merge_current=True, listing_boundary_source="automatic_host_history_snapshot",
                    source_bucket_anchor_ms=None, alignment_policy=None,
                    calendar_id=None if calendar is None else calendar.calendar_id)
                if self.publication_repository is not None:
                    paths = []
                    for item in manifest.objects:
                        if item.source_object_key == key:
                            path = writer.root / item.relative_path
                            paths.extend([(path, "replay_bar"), (index_path(path), "replay_index")])
                    catalog_dir = _catalog_directory(writer.root, identity, interval)
                    paths.extend([(catalog_dir / "current.json", "replay_catalog"),
                        (catalog_dir / (manifest.catalog_epoch.split(":")[-1] + ".json"), "replay_catalog")])
                    self.publication_repository.register_publications(paths, reservation=reservation)
                    self.publication_repository.check_physical_budget()
                return manifest

    def _publish(self, request, chunks, job_id):
        result = {"job_id": job_id, "inputs": [], "consumer": request.consumer}
        trade_chunks = [chunk for chunk in chunks if chunk["requirement"]["role"] == "TRADES"]
        for chunk in trade_chunks:
            reference = self.trades.validate_receipt(chunk)
            result["inputs"].append({"role": "TRADES", "exchange": reference.exchange,
                "market_type": reference.market_type, "symbol": reference.symbol,
                "data_epoch": reference.data_epoch, "selection": chunk["requirement"],
                "dataset": reference.to_dict()})
        chunks = [chunk for chunk in chunks if chunk["requirement"]["role"] != "TRADES"]
        if request.consumer == "PREFETCH":
            # A READY prefetch has readable, verified objects too.
            for chunk in chunks:
                self.read(chunk)
            result["inputs"].extend({"key": c["key"], "requirement": c["requirement"]} for c in chunks)
            return result
        groups = {}
        for chunk in chunks:
            req = chunk["requirement"]
            series = req.get("identity")
            group = (req["exchange"], req["market_type"], req["symbol"], req["interval"],
                     tuple(sorted(series.items())) if series else None)
            groups.setdefault(group, []).append(chunk)
        for (exchange, market, symbol, interval, _series), fragments in groups.items():
            series_identity = Requirement.model_validate(fragments[0]["requirement"]).series_identity()
            if request.consumer == "REPLAY":
                from app.replay.catalog import ReplaySeriesIdentity
                from app.replay.history_archive import ReplayHistoryArchiveWriter, ReplayHistoryRepository
                writer = ReplayHistoryArchiveWriter(self.replay_service.settings.replay_history_archive_dir)
                reader = ReplayHistoryRepository(writer.root, discover_current=False)
                identity = ReplaySeriesIdentity(exchange, market, symbol, series=series_identity)
                # ADR-DATA-002 D2: the archive records the series' session calendar.
                calendar = self._calendar(Requirement.model_validate(fragments[0]["requirement"]))
                # Publish bounded fragments; already completed immutable objects
                # survive interruption and are deduplicated by the writer.
                manifest = None
                for fragment in fragments:
                    rows = self.read(fragment)
                    if not rows:
                        continue
                    manifest = self._publish_replay_fragment(writer, reader, identity, interval, fragment, rows, calendar)
                if manifest is None:
                    raise PreparationError("NO_TRADING_IN_RANGE", "Requested range has no trading")
                result["inputs"].append({"exchange": exchange, "market_type": market, "symbol": symbol,
                                         "interval": interval, "source_revision": manifest.catalog_epoch})
            else:
                count = sum(c["receipt"]["rows"] for c in fragments)
                check_strategy_bar_count(count)
                rows_by_time = {row["open_time"]: row for c in fragments for row in self.read(c)}
                if not rows_by_time:
                    raise PreparationError("NO_TRADING_IN_RANGE", "Requested range has no trading")
                rows = [{**rows_by_time[key], "open_time_ms": key,
                         "close_time_ms": rows_by_time[key]["close_time"], "is_closed": True}
                        for key in sorted(rows_by_time)]
                context = fingerprint([{"key": c["key"], "selection": c["requirement"]} for c in fragments])
                with self._publication_space(rows) as reservation:
                    manifest = self.local_data.freeze_host_bars(
                        rows, dataset_id=f"local-{context[:32]}", name=f"{exchange} {symbol} {interval}",
                        exchange=exchange, market_type=market, symbol=symbol, interval=interval,
                        chart_context_hash=f"sha256:{context}", series_identity=series_identity,
                        calendar=self._calendar(Requirement.model_validate(fragments[0]["requirement"])))
                    self._record_dataset(manifest["dataset_id"], reservation=reservation)
                result["inputs"].append({"exchange": exchange, "market_type": market, "symbol": symbol,
                                         "interval": interval, "dataset_id": manifest["dataset_id"],
                                         "data_epoch": manifest["data_epoch"]})
        if request.consumer == "STRATEGY" and "chart_context" in request.intent:
            resolution = self.backtest_runtime.chart_context.resolve(request.intent["chart_context"])
            if resolution["status"] != "READY":
                raise PreparationError("CONTEXT_NOT_READY", "Prepared history does not meet strategy input requirements")
            result["resolution"] = resolution
            self._record_dataset(resolution["dataset_id"])
            if "preparation" in request.intent:
                resolution["preparation"] = request.intent["preparation"]
        if "native_strategy" in request.intent:
            from .native_plan import freeze_bindings
            intent = request.intent["native_strategy"]
            if "frozen_payload" in intent:
                from app.backtest.native_contracts import FrozenNativeData
                payload = intent["frozen_payload"]
                result["native_inputs"] = [{key: item[key] for key in FrozenNativeData.model_fields}
                    for item in [payload, *payload["contexts"]]]
            else:
                # A previous minute dataset may also cover this range. Bind the native
                # chart to the exact candles just published, regardless of catalog order.
                direct = len(result["inputs"]) == 1 and result["inputs"][0].get("interval") != "1m"
                result["native_inputs"] = freeze_bindings(self.backtest_runtime, intent["bindings"],
                    prepared_dataset_id=result["inputs"][0]["dataset_id"] if direct else None)
            for item in result["native_inputs"]:
                self._record_dataset(item["dataset_id"])
        if self.publication_repository is not None:
            self.publication_repository.check_physical_budget()
        return result
