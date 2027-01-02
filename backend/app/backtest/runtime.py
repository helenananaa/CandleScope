"""Standalone local-data runtime and durable worker for backtest runs."""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from app.core.config import BacktestSettings, getenv
from app.data_engine.storage.raw_trade_archive import (
    ParquetRawAggTradeArchive,
    RawAggTradeCursor,
    RawAggTradeDatasetRef,
)
from app.data_engine.history.exchange_date_calendar import CN_A_SHARE_DAILY_CALENDAR_ID
from app.simulation.a_share_rules import listing_board
from app.data_engine.history.expected_bars import FIXED_UTC_CALENDAR_ID, calendar_by_id, follows
from app.data_engine.interval_policy import parse_interval_spec
from app.local_data.service import LocalDatasetError, LocalDatasetService
from app.market_dataset.adapters.local_bar import LocalBarSnapshotProvider
from app.market_dataset.adapters.contract_aux import (
    AUX_ROLES,
    ContractAuxSnapshotProvider,
)
from app.market_dataset.models import DatasetRef
from app.local_data.user_market_trades import USER_TRADE_SOURCE
from app.market_dataset.snapshot import (
    MarketDatasetError,
    MarketDatasetSnapshot,
    MarketEvent,
    sha256_hex,
)
from app.simulation.trade_bar_builder import derive_complete_trade_bars
from app.simulation.contract_accounting import merge_contract_timeline


from .errors import BacktestError
from .quick_presets import a_share_dataset
from .chart_book import BOOK_MODES, DUAL_MODES
from .chart_context import ChartBacktestContextResolver
from .result_encoding import chart_digest
from .service import BacktestService
from .snapshot_validation import bind_external_snapshot_symbol, require_contract_snapshot, require_declared_snapshot
from .strategy.isolated import IsolatedStrategyProvider
from .strategy.pine_engine import REVISION as PINE_ENGINE_REVISION, PineEngineProvider
from .strategy.registry import build_default_strategy_registry
from .external_provider.provider import ExternalHostInterrupted

logger = logging.getLogger("candlescope.backtest")
# An idle worker slot looks for runs queued by other processes this often; runs
# queued in this process wake it at once.
_IDLE_POLL_SECONDS = 0.2
HISTORICAL_CONTRACT_MODE = "HISTORICAL_CONTRACT_V1"


def _contract_data_moved() -> BacktestError:
    return BacktestError(
        "DATA_SNAPSHOT_MISMATCH",
        "this run's historical contract data is not the dataset's current contract data, and a rerun "
        "that switches between bars and trades can only read the current one; make the run's dataset "
        "revision current again, or start a new run on the current data",
    )


def _canonical_interval(value: object) -> str | None:
    """The interval name admission stores for a signal clock; an invalid one is left for it to refuse."""
    if value is None:
        return None
    spec = parse_interval_spec(str(value))
    return str(value) if spec is None else spec.canonical


def _require_whole_bars(preview: Mapping[str, Any], values: Mapping[str, Any]) -> None:
    if (preview["coverage_start_ms"] != int(values["start_time_ms"])
            or preview["coverage_end_ms"] != int(values["end_time_ms"])):
        raise BacktestError(
            "DATA_QUALITY_FAILED",
            "this run's window does not line up with whole bars of the data (it starts or ends inside "
            "a bar, or the bars start later or end earlier), so a rerun between bars and trades would "
            "read other prices",
        )


def _required_contract_roles(account_model: str, funding_mode: str) -> tuple[str, ...]:
    if account_model != "LINEAR_PERP_ONE_WAY_V2":
        return AUX_ROLES
    roles = ["MARK_INDEX", "INSTRUMENT_RULES"]
    if funding_mode == "HISTORICAL_REQUIRED":
        roles.append("FUNDING")
    return tuple(roles)


def _renumber_timeline(events: tuple[MarketEvent, ...]) -> tuple[MarketEvent, ...]:
    return tuple(
        MarketEvent(
            sequence=index,
            event_time_ms=event.event_time_ms,
            role=event.role,
            payload=dict(event.payload),
        )
        for index, event in enumerate(events, start=1)
    )


class BacktestRuntime:
    def __init__(
        self,
        *,
        settings: BacktestSettings,
        service: BacktestService,
        local_data_dir: Path | None = None,
        local_data_service: LocalDatasetService | None = None,
        trade_archive_dir: Path | None = None,
    ) -> None:
        if local_data_service is None:
            if local_data_dir is None:
                raise TypeError("BacktestRuntime requires local_data_service or local_data_dir")
            local_data_service = LocalDatasetService(local_data_dir)
            local_data_service.start()
        self.settings = settings
        self.service = service
        self.local_data = local_data_service
        self.service.pine_local_data_root = str(self.local_data.root)
        self.snapshots = LocalBarSnapshotProvider(
            self.local_data,
            max_rows=settings.max_bar_rows,
        )
        self.pinned_bar_snapshots = LocalBarSnapshotProvider(
            self.local_data, max_rows=settings.max_bar_rows, pinned_revisions=True,
        )
        self.trade_archive = (
            None
            if trade_archive_dir is None or not settings.trade_tape_effective
            else ParquetRawAggTradeArchive(
                trade_archive_dir,
                read_only=True,
                max_scan_rows=settings.max_trade_events,
            )
        )
        self.worker = BacktestWorker(
            settings=settings,
            local_data=local_data_service,
            trade_archive_dir=trade_archive_dir,
        )
        self.chart_context = ChartBacktestContextResolver(self)
        self._shutdown = False
        from .native import NativeBacktests
        self.native = NativeBacktests(self)

    @classmethod
    def start(
        cls,
        settings: BacktestSettings,
        *,
        extension_prepare=None,
        local_data_dir: Path | None = None,
        local_data_service: LocalDatasetService | None = None,
        trade_archive_dir: Path | None = None,
        start_worker: bool = True,
    ) -> BacktestRuntime:
        service = BacktestService.start(
            settings,
            strategy_registry=build_default_strategy_registry(),
            enforce_registered_revisions=True,
        )
        runtime = cls(
            settings=settings,
            local_data_dir=local_data_dir,
            local_data_service=local_data_service,
            service=service,
            trade_archive_dir=trade_archive_dir,
        )
        if extension_prepare is not None:
            from .release_input import ReleaseInputs

            service.inputs.sources["numeric"] = runtime.worker.input_sources["numeric"] = ReleaseInputs(
                runtime.local_data.get_manifest, extension_prepare
            )
        try:
            if settings.external_provider_enabled:
                service.external.start()
            if start_worker:
                runtime.worker.start()
        except BaseException:
            runtime.native.shutdown()
            runtime.worker.shutdown()
            service.shutdown()
            raise
        return runtime

    def shutdown(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        self.native.shutdown()
        self.worker.shutdown()
        self.service.shutdown()

    def list_datasets(self) -> list[dict[str, Any]]:
        datasets: list[dict[str, Any]] = []
        for manifest in self.local_data.list_datasets():
            interval = parse_interval_spec(str(manifest["interval"]))
            last_open_ms = manifest.get("last_open_ms")
            last_close_ms = (
                None
                if interval is None or last_open_ms is None
                else interval.next_ms(int(last_open_ms)) - 1
            )
            datasets.append(
                {
                    "dataset_id": manifest["dataset_id"],
                    "data_epoch": manifest["data_epoch"],
                    "name": manifest["name"],
                    "symbol": manifest["symbol"],
                    "interval": manifest["interval"],
                    **{key: manifest[key] for key in ("exchange", "market_type") if manifest.get(key)},
                    "rows": manifest["rows"],
                    "first_open_ms": manifest.get("first_open_ms"),
                    "last_close_ms": last_close_ms,
                    "strategy_revisions": self.service.strategy_registry.revision_ids(),
                    "contract_history": manifest.get("contract_history"),
                    "source": manifest.get("source") or "local_dataset",
                    "checksum": manifest.get("sqlite_sha256") or manifest.get("data_epoch"),
                    "coverage": {
                        "rows": manifest.get("rows"),
                        "first_open_ms": manifest.get("first_open_ms"),
                        "last_close_ms": last_close_ms,
                    },
                    "gap": {
                        "excluded_range_count": manifest.get("excluded_range_count", 0)
                    },
                    "revision": manifest.get("data_epoch"),
                }
            )
        return datasets

    def preview_snapshot(
        self,
        *,
        dataset_id: str,
        data_epoch: str,
        start_time_ms: int,
        end_time_ms: int,
        interval: str | None,
        fidelity_mode: str = "BAR_APPROX",
        exchange: str = "binance",
        market_type: str = "usdm",
        contract_data_mode: str = "LEGACY_FIXED_V1",
        account_model: str = "LINEAR_PERP_ONE_WAY_V1",
        funding_mode: str = "OFF",
        execution_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if fidelity_mode in BOOK_MODES:
            if self._manifest(dataset_id).get("source") == USER_TRADE_SOURCE:
                raise BacktestError("FIDELITY_UNSUPPORTED", "User market trades do not provide order book data")
            from .chart_book import freeze
            preview,_,_ = freeze(self,dict(dataset_id=dataset_id,data_epoch=data_epoch,
                start_time_ms=start_time_ms,end_time_ms=end_time_ms,interval=interval,
                fidelity_mode=fidelity_mode,exchange=exchange,market_type=market_type,
                contract_data_mode=contract_data_mode,account_model=account_model,
                funding_mode=funding_mode,execution_data=execution_data),allow_incomplete_contract=True)
            return preview
        if execution_data is not None:
            raise BacktestError('FIDELITY_MISLABEL', 'frozen book data requires a chart book mode')
        if fidelity_mode in {"AGG_TRADE_TAPE", "AGG_TRADE_EXECUTION"}:
            manifest = self._manifest(dataset_id)
            if manifest.get("source") == USER_TRADE_SOURCE:
                if not self.settings.trade_tape_effective or fidelity_mode != "AGG_TRADE_EXECUTION":
                    raise BacktestError("FIDELITY_UNSUPPORTED", "User market trades require trade-sequence execution")
                from .user_trade_input import open_user_trade_snapshot

                preview, _ = open_user_trade_snapshot(
                    self.local_data, dataset_id=dataset_id, data_epoch=data_epoch,
                    start_time_ms=start_time_ms, end_time_ms=end_time_ms, interval=interval,
                    max_events=self.settings.max_trade_events, exchange=exchange, market_type=market_type,
                    contract_data_mode=contract_data_mode, account_model=account_model, funding_mode=funding_mode,
                )
                return preview
            dataset = self._freeze_trade_dataset(
                exchange=exchange,
                market_type=market_type,
                symbol=str(manifest["symbol"]),
                start_time_ms=start_time_ms,
                end_time_ms=end_time_ms,
            )
            if data_epoch not in {str(manifest["data_epoch"]), dataset.data_epoch}:
                raise BacktestError(
                    "DATA_SNAPSHOT_MISMATCH",
                    "catalog or aggregate-trade data epoch changed",
                )
            preview = _trade_preview_wire(dataset, dataset_id=dataset_id)
            if contract_data_mode == HISTORICAL_CONTRACT_MODE:
                try:
                    aux = self._open_contract_snapshot(
                        dataset_id=dataset_id,
                        data_epoch=str(manifest["data_epoch"]),
                        exchange=exchange,
                        market_type=market_type,
                        symbol=str(manifest["symbol"]),
                        start_time_ms=start_time_ms,
                        end_time_ms=end_time_ms,
                        allow_incomplete=True,
                        required_roles=_required_contract_roles(
                            account_model, funding_mode
                        ),
                    )
                except MarketDatasetError as exc:
                    preview["quality"]["contract_data"] = {
                        "status": "missing"
                        if exc.code == "DATA_ROLE_MISSING"
                        else "partial",
                        "required_roles": list(
                            _required_contract_roles(account_model, funding_mode)
                        ),
                        "role_status": {
                            role: {"status": "missing"}
                            for role in _required_contract_roles(
                                account_model, funding_mode
                            )
                        },
                        "error_code": exc.code,
                    }
                else:
                    preview["quality"]["contract_data"] = {
                        "status": aux.quality["status"],
                        "required_roles": list(
                            _required_contract_roles(account_model, funding_mode)
                        ),
                        "role_status": aux.quality["roles"],
                        "bundle_hash": aux.snapshot_hash,
                    }
                    preview["role_hashes"].update(aux.role_hashes)
                    preview["snapshot_hash"] = _trade_snapshot_hash(
                        dataset, contract_bundle_hash=aux.snapshot_hash
                    )
                    aux.close()
            return preview
        if fidelity_mode != "BAR_APPROX":
            raise BacktestError(
                "FIDELITY_UNSUPPORTED",
                f"standalone runtime cannot preview {fidelity_mode}",
            )
        ref = self._dataset_ref(
            dataset_id=dataset_id,
            data_epoch=data_epoch,
            snapshot_hash="",
            start_time_ms=start_time_ms,
            end_time_ms=end_time_ms,
            interval=interval,
            exchange=exchange,
            market_type=market_type,
            contract_data_mode=contract_data_mode,
            account_model=account_model,
            funding_mode=funding_mode,
        )
        try:
            snapshot = self.snapshots.open(
                ref,
                allow_incomplete_contract=(
                    contract_data_mode == HISTORICAL_CONTRACT_MODE
                ),
            )
        except MarketDatasetError as exc:
            raise BacktestError(exc.code, exc.message) from exc
        try:
            return _snapshot_wire(snapshot)
        finally:
            snapshot.close()

    def _preview_run(
        self, values: Mapping[str, Any], *, data_epoch: str | None = None, interval: str | None = None,
        pinned: bool = False,
    ) -> dict[str, Any]:
        epoch = str(values["data_epoch"] if data_epoch is None else data_epoch)
        interval = values.get("interval") if interval is None else interval
        contract_mode = values.get("contract_data_mode") or "LEGACY_FIXED_V1"
        if pinned and values["fidelity_mode"] == "BAR_APPROX":
            # A rerun may stay on its parent's dataset revision, which the worker reads pinned.
            ref = self._dataset_ref(
                dataset_id=values["dataset_id"], data_epoch=epoch, snapshot_hash="",
                start_time_ms=values["start_time_ms"], end_time_ms=values["end_time_ms"], interval=interval,
                exchange=values.get("exchange") or "binance", market_type=values.get("market_type") or "usdm",
                contract_data_mode=contract_mode,
                account_model=values.get("account_model") or "LINEAR_PERP_ONE_WAY_V1",
                funding_mode=values.get("funding_mode") or "OFF",
            )
            try:
                snapshot = self.pinned_bar_snapshots.open(
                    ref, allow_incomplete_contract=contract_mode == HISTORICAL_CONTRACT_MODE)
            except MarketDatasetError as exc:
                raise BacktestError(exc.code, exc.message) from exc
            try:
                return _snapshot_wire(snapshot)
            finally:
                snapshot.close()
        return self.preview_snapshot(
            dataset_id=values["dataset_id"],
            data_epoch=epoch,
            start_time_ms=values["start_time_ms"],
            end_time_ms=values["end_time_ms"],
            interval=interval,
            fidelity_mode=str(values["fidelity_mode"] or ""),
            exchange=values.get("exchange") or "binance",
            market_type=values.get("market_type") or "usdm",
            contract_data_mode=contract_mode,
            account_model=values.get("account_model") or "LINEAR_PERP_ONE_WAY_V1",
            funding_mode=values.get("funding_mode") or "OFF",
            **({"execution_data": values["execution_data"]} if values.get("execution_data") is not None else {}),
        )

    def bind_run_snapshot(self, values: dict[str, Any]) -> dict[str, Any]:
        preview = self._preview_run(values)
        require_contract_snapshot(preview, values.get("contract_data_mode") or "LEGACY_FIXED_V1")
        require_declared_snapshot(preview, values)
        return bind_external_snapshot_symbol(values, preview)

    def bind_derived_run(self, values: dict[str, Any], *, parent: Mapping[str, Any]) -> dict[str, Any]:
        """A rerun whose fill clock or data roles changed: the parent's window, decision cadence and
        contract data, on a snapshot for the child's own clock."""
        fidelity, before = str(values["fidelity_mode"] or ""), str(parent["fidelity_mode"] or "")
        manifest = self._manifest(str(values["dataset_id"]))
        values = dict(values)
        # The decision cadence: a trade or book clock decides on signal bars, a BAR run on its bars.
        if (fidelity in DUAL_MODES) != (before in DUAL_MODES):
            if before in DUAL_MODES:
                cadence = parent.get("signal_interval") or parent.get("interval")
            elif before == "BAR_APPROX":
                cadence = parent.get("interval") or manifest.get("interval")
            else:
                cadence = None
            if cadence is not None and fidelity in DUAL_MODES:
                values["signal_interval"] = _canonical_interval(cadence)
                # Imported market trades are read by the input interval, not the dataset default.
                values["interval"] = values.get("interval") or cadence
            elif cadence is not None and fidelity == "BAR_APPROX":
                values["interval"] = cadence
            if fidelity not in DUAL_MODES:
                # A BAR run has no signal clock; the trade run's would mislabel its reports.
                for name in ("signal_clock", "signal_interval", "execution_clock", "bar_builder", "timezone"):
                    values.pop(name, None)
        trade_modes = {"AGG_TRADE_TAPE", "AGG_TRADE_EXECUTION"}
        contract = values.get("contract_data_mode") == HISTORICAL_CONTRACT_MODE
        data_epoch = str(values["data_epoch"])
        parent_bundle = None
        if manifest.get("source") != USER_TRADE_SOURCE:
            if contract and (fidelity in trade_modes or before in trade_modes):
                # One side reads contract data from the dataset's current revision only.
                parent_bundle = self._parent_contract_bundle(parent)
            if (fidelity in trade_modes) != (before in trade_modes):
                # A trade run's epoch names its trade archive; a BAR run's names the dataset revision.
                data_epoch = str(manifest["data_epoch"])
        # A book run freezes its bars at the signal interval (chart_book.freeze), so its preview does too.
        book_interval = (_canonical_interval(values.get("signal_interval") or values.get("interval"))
                         if fidelity in BOOK_MODES else None)
        preview = self._preview_run(values, data_epoch=data_epoch, interval=book_interval, pinned=True)
        require_contract_snapshot(preview, values.get("contract_data_mode") or "LEGACY_FIXED_V1")
        if parent_bundle is not None and preview["quality"]["contract_data"].get("bundle_hash") != parent_bundle:
            raise _contract_data_moved()
        if fidelity == "BAR_APPROX" and preview["market_row_count"] == 0:
            raise BacktestError("DATA_QUALITY_FAILED", "selected snapshot contains no complete bars")
        # BAR and book runs read every bar their window touches, and only the bars there are, so a
        # switch to or from them keeps the inputs only when those bars cover the window exactly.
        bar_readers = {"BAR_APPROX", *BOOK_MODES}
        if fidelity in bar_readers and before not in bar_readers:
            _require_whole_bars(preview, values)
            if (fidelity == "BAR_APPROX" and str(values.get("gap_policy") or "REJECT") == "REJECT"
                    and preview["last_sequence"] - preview["first_sequence"] + 1 != preview["row_count"]):
                # The trade run's REJECT policy carries over, so the worker would fail at the gap.
                raise BacktestError("DATA_GAP_REJECTED", "the bars have a gap inside this run's window")
        elif before in bar_readers and fidelity not in bar_readers:
            _require_whole_bars(self._preview_run(
                {**parent, "fidelity_mode": "BAR_APPROX"}, pinned=True,
                interval=_canonical_interval(parent.get("signal_interval") or parent.get("interval"))
                if before in BOOK_MODES else None,
            ), values)
        values = {**values, "data_epoch": preview["data_epoch"], "snapshot_hash": preview["snapshot_hash"]}
        require_declared_snapshot(preview, values)
        return bind_external_snapshot_symbol(values, preview)

    def _parent_contract_bundle(self, parent: Mapping[str, Any]) -> str:
        """The contract bundle a parent run read. A trade run reads contract history from the dataset's
        current revision only, so a rerun that switches to or from trades keeps the parent's contract
        data only while that revision serves the same bundle, and is refused otherwise."""
        if str(parent["fidelity_mode"] or "") in {"AGG_TRADE_TAPE", "AGG_TRADE_EXECUTION"}:
            # A trade run's snapshot hash binds the bundle it read.
            try:
                current = self._preview_run(parent)
            except BacktestError as exc:
                raise _contract_data_moved() from exc
            if current["snapshot_hash"] != parent["snapshot_hash"]:
                raise _contract_data_moved()
            bundle = current["quality"]["contract_data"].get("bundle_hash")
        else:
            try:
                pinned = self.local_data.revision_details(str(parent["dataset_id"]), str(parent["data_epoch"]))
            except LocalDatasetError as exc:
                raise _contract_data_moved() from exc
            bundle = (pinned["manifest"].get("contract_history") or {}).get("bundle_hash")
        if bundle is None:
            raise _contract_data_moved()
        return str(bundle)

    def freeze_imported_research_context(
        self,
        *,
        dataset_id: str,
        data_epoch: str,
        interval: str,
        start_time_ms: int,
        end_time_ms: int,
        symbol: str,
    ) -> object:
        from app.research_data.capabilities import project_capabilities
        from app.research_data.contracts import (
            QualitySummary,
            assemble_frozen_research_context,
        )
        manifest = self._manifest(dataset_id)
        if str(manifest["data_epoch"]) != data_epoch:
            raise BacktestError(
                "DATA_SNAPSHOT_MISMATCH",
                "declared data version does not match the library",
            )
        preview = self.preview_snapshot(
            dataset_id=dataset_id,
            data_epoch=data_epoch,
            start_time_ms=start_time_ms,
            end_time_ms=end_time_ms,
            interval=interval,
            fidelity_mode="BAR_APPROX",
            exchange="local",
            market_type="spot",
        )
        if str(preview.get("data_epoch") or "") != data_epoch:
            raise BacktestError(
                "DATA_SNAPSHOT_MISMATCH",
                "data version changed during preview",
            )
        quality_payload = preview.get("quality") if isinstance(preview.get("quality"), dict) else {}
        gap_count = int(quality_payload.get("gap_count") or manifest.get("excluded_range_count") or 0)
        # ADR-DATA-002 D2f: on an import calendar the excluded ranges are the
        # stock's suspensions, which runs go through.
        suspended = "suspensions" in quality_payload
        quality = QualitySummary(
            status="gap" if gap_count > 0 and not suspended else "ok",
            rows=int(preview.get("row_count") or 0),
            excluded_range_count=gap_count,
            volume_available=bool(quality_payload.get("volume_available", False)),
        )
        capabilities = project_capabilities("IMPORTED_DATASET", quality=quality).wire()
        return assemble_frozen_research_context(
            {
                "schemaVersion": "candlescope.frozen-research-context/1",
                "sourceKind": "IMPORTED_DATASET",
                "datasetId": dataset_id,
                "dataEpoch": data_epoch,
                "interval": interval,
                "startTimeMs": start_time_ms,
                "endTimeMs": end_time_ms,
                "symbol": symbol,
                "qualitySummary": quality.wire(),
            },
            capability_summary=capabilities,
            snapshot_hash=str(preview["snapshot_hash"]),
        )

    def _chart_interval(self, record: Mapping[str, Any], config: Mapping[str, Any]) -> str:
        """The bar interval a run's chart and results are anchored to."""
        return str(
            config.get("signal_interval")
            if record["fidelity_mode"] in DUAL_MODES
            else config.get("interval")
            or self._manifest(str(record["dataset_id"]))["interval"]
        )

    def run_result(self, run_id: str) -> dict[str, Any]:
        """A completed run projected into ``candlescope.run-result/1`` (ADR-BACKTEST-015 P1)."""
        from .run_result import BarAnchorRequired, from_host_result

        record = self.service.get_run(run_id)
        if record["state"] != "COMPLETED":
            raise BacktestError("IDENTITY_MUTATION", "backtest result is not ready")
        config = json.loads(str(record["config_json"]))
        interval = self._chart_interval(record, config)
        report = self.service.get_report(run_id)
        fidelity = str(record["fidelity_mode"])
        try:
            return from_host_result(report, interval=interval, fidelity=fidelity)
        except BarAnchorRequired:
            # Calendar-aligned intervals (weeks, months, sessions) anchor to the run's own bars.
            opens = [int(bar["time"]) * 1000 for bar in self.chart_data(run_id)["bars"]]
            return from_host_result(report, interval=interval, fidelity=fidelity, bar_open_times_ms=opens)

    def chart_data(self, run_id: str, *, max_bars: int = 50_000) -> dict[str, Any]:
        record = self.service.get_run(run_id)
        if record["state"] != "COMPLETED":
            raise BacktestError("IDENTITY_MUTATION", "backtest chart is not ready")
        config = json.loads(str(record["config_json"]))
        interval = self._chart_interval(record, config)
        if record['fidelity_mode'] in BOOK_MODES:
            from .chart_book import freeze,require_identity
            preview,_,bars=freeze(self,config)
            require_identity(record,preview)
        elif record["fidelity_mode"] == "BAR_APPROX":
            snapshot = self.open_saved_bar_snapshot(record, config, interval)
            try:
                bars = [_bar_wire(event) for event in snapshot.events if event.role == "BARS"]
            finally:
                snapshot.close()
        elif record["fidelity_mode"] in {"AGG_TRADE_TAPE", "AGG_TRADE_EXECUTION"}:
            cached = self.service.repository.get_chart_cache(run_id)
            if cached is not None:
                try:
                    cached_bars = json.loads(str(cached["bars_json"]))
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise BacktestError(
                        "CHART_CACHE_CORRUPT", "derived chart cache is invalid"
                    ) from exc
                if (
                    cached.get("cache_schema") != "BACKTEST_CHART_CACHE_V1"
                    or str(cached.get("interval")) != interval
                    or not isinstance(cached_bars, list)
                    or len(cached_bars) != int(cached.get("bar_count") or -1)
                    or str(cached.get("bars_hash"))
                    != "sha256:" + sha256_hex(str(cached["bars_json"]))
                ):
                    raise BacktestError(
                        "CHART_CACHE_CORRUPT",
                        "derived chart cache identity or hash changed",
                    )
                bars = cached_bars
            else:
                bars = self._legacy_trade_chart_bars(record, config, interval)
        else:
            raise BacktestError("FIDELITY_UNSUPPORTED", "chart source is unsupported")
        truncated = len(bars) > max_bars
        if truncated:
            bars = bars[-max_bars:]
        report = self.service.get_report(run_id)
        payload = {
            "run_id": run_id,
            "symbol": self._manifest(str(record["dataset_id"]))["symbol"],
            "interval": interval,
            "bars": bars,
            "fills": report.get("fills") or [],
            "rejected_orders": report.get("rejected_orders") or [],
            "equity_curve": list(report.get("equity_curve") or [])[-max_bars:],
            "truncated": truncated,
        }
        payload["chart_hash"] = chart_digest(payload)
        return payload

    def open_saved_bar_snapshot(
        self, record: Mapping[str, object], config: Mapping[str, Any], interval: str,
    ) -> MarketDatasetSnapshot:
        ref = self._dataset_ref(
            dataset_id=record["dataset_id"],
            data_epoch=record["data_epoch"],
            snapshot_hash=record["snapshot_hash"],
            start_time_ms=config["start_time_ms"],
            end_time_ms=config["end_time_ms"],
            interval=interval,
            contract_data_mode=config.get("contract_data_mode"),
            account_model=config.get("account_model"),
            funding_mode=config.get("funding_mode"),
            exchange=str(config.get("exchange") or "binance"),
            market_type=str(config.get("market_type") or "usdm"),
        )
        try:
            return self.pinned_bar_snapshots.open(ref)
        except MarketDatasetError as exc:
            raise BacktestError(exc.code, exc.message) from exc

    def _legacy_trade_chart_bars(
        self,
        record: Mapping[str, object],
        config: Mapping[str, object],
        interval: str,
    ) -> list[dict[str, object]]:
        """Compatibility path for completed pre-v5 Runs without a chart cache."""
        manifest = self._manifest(str(record["dataset_id"]))
        if manifest.get("source") == USER_TRADE_SOURCE:
            from .user_trade_input import open_user_trade_run_snapshot

            _, events = open_user_trade_run_snapshot(
                self.local_data, record, config, max_events=self.settings.max_trade_events,
            )
            return [_bar_wire(event) for event in derive_complete_trade_bars(events, interval)]
        dataset = self._freeze_trade_dataset(
            exchange=str(config.get("exchange") or "binance"),
            market_type=str(config.get("market_type") or "usdm"),
            symbol=str(manifest["symbol"]),
            start_time_ms=int(config["start_time_ms"]),
            end_time_ms=int(config["end_time_ms"]),
        )
        contract_snapshot: MarketDatasetSnapshot | None = None
        try:
            contract_bundle_hash: str | None = None
            if config.get("contract_data_mode") == HISTORICAL_CONTRACT_MODE:
                contract_snapshot = self._open_contract_snapshot(
                    dataset_id=str(record["dataset_id"]),
                    data_epoch=str(record["data_epoch"]),
                    exchange=str(config.get("exchange") or "binance"),
                    market_type=str(config.get("market_type") or "usdm"),
                    symbol=str(manifest["symbol"]),
                    start_time_ms=int(config["start_time_ms"]),
                    end_time_ms=int(config["end_time_ms"]),
                    required_roles=_required_contract_roles(
                        str(config.get("account_model") or "LINEAR_PERP_ONE_WAY_V1"),
                        str(config.get("funding_mode") or "OFF"),
                    ),
                )
                contract_bundle_hash = contract_snapshot.snapshot_hash
            _assert_trade_identity(
                dataset,
                record,
                contract_bundle_hash=contract_bundle_hash,
            )
            events = _read_trade_events(
                self._require_trade_archive(),
                dataset,
                max_events=self.settings.max_trade_events,
            )
        except MarketDatasetError as exc:
            raise BacktestError(exc.code, exc.message) from exc
        finally:
            if contract_snapshot is not None:
                contract_snapshot.close()
        if record["fidelity_mode"] == "AGG_TRADE_EXECUTION":
            return [
                _bar_wire(event)
                for event in derive_complete_trade_bars(events, interval)
            ]
        return _aggregate_trade_bars(events, interval)

    def _manifest(self, dataset_id: str) -> dict[str, Any]:
        try:
            return self.local_data.get_manifest(dataset_id)
        except LocalDatasetError as exc:
            raise BacktestError("DATA_QUALITY_FAILED", str(exc)) from exc

    def _require_trade_archive(self) -> ParquetRawAggTradeArchive:
        if self.trade_archive is None:
            raise BacktestError(
                "DATA_QUALITY_FAILED",
                "local verified aggregate-trade archive is not configured",
            )
        return self.trade_archive

    def _freeze_trade_dataset(self, **values: object) -> RawAggTradeDatasetRef:
        try:
            return self._require_trade_archive().freeze_dataset(**values)  # type: ignore[arg-type]
        except BacktestError:
            raise
        except Exception as exc:
            raise BacktestError("DATA_QUALITY_FAILED", str(exc)) from exc

    def _dataset_ref(self, **values: object) -> DatasetRef:
        try:
            manifest = self.local_data.get_manifest(str(values["dataset_id"]))
        except LocalDatasetError as exc:
            raise BacktestError("DATA_QUALITY_FAILED", str(exc)) from exc
        return DatasetRef(
            dataset_id=str(values["dataset_id"]),
            data_epoch=str(values["data_epoch"]),
            snapshot_hash=str(values.get("snapshot_hash") or ""),
            venue=str(values.get("exchange") or "local"),
            market_type=str(values.get("market_type") or "linear_perpetual"),
            symbol=str(manifest["symbol"]),
            start_time_ms=int(values["start_time_ms"]),
            end_time_ms=int(values["end_time_ms"]),
            roles=(
                ("BARS",)
                + _required_contract_roles(
                    str(values.get("account_model") or "LINEAR_PERP_ONE_WAY_V1"),
                    str(values.get("funding_mode") or "OFF"),
                )
                if values.get("contract_data_mode") == HISTORICAL_CONTRACT_MODE
                else ("BARS",)
            ),
            interval=str(values.get("interval") or manifest["interval"]),
            calendar_id=_manifest_calendar_id(manifest),
            source="local_immutable",
            retention_policy="user_local",
        )

    def _open_contract_snapshot(
        self,
        *,
        dataset_id: str,
        data_epoch: str,
        exchange: str,
        market_type: str,
        symbol: str,
        start_time_ms: int,
        end_time_ms: int,
        allow_incomplete: bool = False,
        required_roles: tuple[str, ...] = AUX_ROLES,
    ) -> MarketDatasetSnapshot:
        path = (
            Path(self.local_data.root)
            / dataset_id
            / data_epoch.removeprefix("sha256:")
            / "contract-history.json"
        )
        if not path.exists():
            raise MarketDatasetError(
                "historical contract roles are missing", code="DATA_ROLE_MISSING"
            )
        return ContractAuxSnapshotProvider(path).open(
            DatasetRef(
                dataset_id=dataset_id,
                data_epoch=data_epoch,
                snapshot_hash="",
                venue=exchange,
                market_type=market_type,
                symbol=symbol,
                start_time_ms=start_time_ms,
                end_time_ms=end_time_ms,
                roles=required_roles,
                interval=None,
                calendar_id="UTC_FIXED",
                source="local_immutable",
                retention_policy="user_local",
            ),
            allow_incomplete=allow_incomplete,
        )

    def materialize_study(self, study_id: str) -> dict[str, Any]:
        return self.service.materialize_study_runs(
            study_id,
            preview_snapshot=self.preview_snapshot,
        )


class BacktestWorker:
    def __init__(
        self,
        *,
        settings: BacktestSettings,
        local_data: LocalDatasetService,
        trade_archive_dir: Path | None = None,
    ) -> None:
        self.input_sources = {}
        self.settings = settings
        self.local_data = local_data
        self.snapshots = LocalBarSnapshotProvider(
            self.local_data,
            max_rows=settings.max_bar_rows,
        )
        self.pinned_bar_snapshots = LocalBarSnapshotProvider(
            self.local_data, max_rows=settings.max_bar_rows, pinned_revisions=True,
        )
        self.trade_archive = (
            None
            if trade_archive_dir is None or not settings.trade_tape_effective
            else ParquetRawAggTradeArchive(
                trade_archive_dir,
                read_only=True,
                max_scan_rows=settings.max_trade_events,
            )
        )
        from .trade_snapshot_cache import TradeSnapshotCache
        self._trade_snapshots = TradeSnapshotCache(
            min(64 * 1024 * 1024, settings.worker_memory_mb * 1024 * 1024 // 8)
        )
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._wakes: list[threading.Event] = []
        self._lease_ms = max(30_000, self.settings.provider_step_timeout_ms * 10)
        from .colocated import WorkerStandby
        self._standby = WorkerStandby()

    def start(self) -> None:
        if self._threads:
            return
        for slot in range(max(1, self.settings.max_active_runs)):
            owner = f"worker-{uuid.uuid4().hex}-{slot}"
            wake = threading.Event()
            thread = threading.Thread(
                target=self._run,
                args=(slot, owner, wake),
                name=f"candlescope-backtest-worker-{slot}",
                daemon=True,
            )
            self._wakes.append(wake)
            thread.start()
            self._threads.append(thread)

    def shutdown(self) -> None:
        self._stop.set()
        for wake in self._wakes:
            wake.set()
        for thread in self._threads:
            thread.join(timeout=5)
        self._threads = []
        self._wakes = []
        self._standby.close()
        self._trade_snapshots.close()

    def _load_trade_events(self, dataset):
        def load():
            return _read_trade_events(self.trade_archive, dataset, max_events=self.settings.max_trade_events)
        if getenv("BACKTEST_TRADE_SNAPSHOT_CACHE_ENABLED", "1").strip() != "1":
            return load()
        return self._trade_snapshots.read(self.trade_archive, dataset,
            max_events=self.settings.max_trade_events, loader=load)

    def _run(self, slot: int, owner: str, wake: threading.Event) -> None:
        service = BacktestService.start(
            self.settings,
            strategy_registry=build_default_strategy_registry(),
            enforce_registered_revisions=True,
        )
        # Runs started here use the shared standby process and return only an
        # acknowledgement; the record is already stored.
        service._worker_standby = self._standby
        service.inputs.sources.update(self.input_sources)
        # Runs queued by this process wake an idle slot at once. The timed wait
        # stays for runs queued elsewhere and for lease recovery.
        release_wake = service.repository.run_updates.listen_queue(wake.set)
        try:
            service.recover_expired_leases(now_ms=_now_ms(), recover_orphans=True)
            # Default-off profiles without external jobs keep the original
            # claim path; no repeated external JSON/status query while idle.
            external_queue_guard = self.settings.external_provider_enabled or bool(service.repository.queued_provider_connections())
            next_reconcile = 0.0
            while not self._stop.is_set():
                try:
                    now = time.monotonic()
                    if now >= next_reconcile:
                        service.recover_expired_leases(now_ms=_now_ms())
                        if slot == 0:
                            self._reconcile_studies(service)
                        next_reconcile = now + 1.0
                    # Clear before claiming, so a run queued after this claim
                    # still ends the wait below. Shutdown sets the wake-up
                    # after the stop flag, so a cleared shutdown is seen here.
                    wake.clear()
                    if self._stop.is_set():
                        continue
                    record = service.repository.claim_next_queued(
                        owner=owner,
                        now_ms=_now_ms(),
                        lease_ms=self._lease_ms,
                        excluded_run_ids=service.external_queue_exclusions() if external_queue_guard else (),
                    )
                    if record is None:
                        wake.wait(_IDLE_POLL_SECONDS)
                        continue
                    self._execute(service, record, owner=owner)
                except Exception:
                    logger.exception("Backtest worker slot %s loop failed", slot)
                    self._stop.wait(0.5)
        finally:
            release_wake()
            service.shutdown()

    def _reconcile_studies(self, service: BacktestService) -> None:
        for study in service.repository.list_studies(state="RUNNING"):
            study_id = str(study["study_id"])
            try:
                service.materialize_study_runs(
                    study_id,
                    preview_snapshot=self._preview_snapshot,
                )
            except BacktestError as exc:
                if exc.code == "BUDGET_EXCEEDED":
                    return
                logger.warning(
                    "Backtest Study %s failed to materialize: %s", study_id, exc
                )
                service.repository.fail_study(study_id, code=exc.code, message=exc.message, now_ms=_now_ms())
            except Exception:
                logger.exception(
                    "Backtest Study %s crashed during materialization",
                    study_id,
                )
                service.repository.fail_study(study_id, code="STUDY_CRASHED",
                                              message="the study failed while planning its runs", now_ms=_now_ms())

    def _preview_snapshot(self, **values: object) -> dict[str, Any]:
        try:
            manifest = self.local_data.get_manifest(str(values["dataset_id"]))
            ref = DatasetRef(
                dataset_id=str(values["dataset_id"]),
                data_epoch=str(values["data_epoch"]),
                snapshot_hash="",
                venue=str(values.get("exchange") or "binance"),
                market_type=str(values.get("market_type") or "usdm"),
                symbol=str(manifest["symbol"]),
                start_time_ms=int(values["start_time_ms"]),
                end_time_ms=int(values["end_time_ms"]),
                roles=(
                    ("BARS",)
                    + _required_contract_roles(
                        str(values.get("account_model") or "LINEAR_PERP_ONE_WAY_V1"),
                        str(values.get("funding_mode") or "OFF"),
                    )
                    if values.get("contract_data_mode") == HISTORICAL_CONTRACT_MODE
                    else ("BARS",)
                ),
                interval=str(values.get("interval") or manifest["interval"]),
                calendar_id=_manifest_calendar_id(manifest),
                source="local_immutable",
                retention_policy="user_local",
            )
            snapshot = self.snapshots.open(
                ref,
                allow_incomplete_contract=(
                    values.get("contract_data_mode") == HISTORICAL_CONTRACT_MODE
                ),
            )
        except (LocalDatasetError, MarketDatasetError) as exc:
            code = getattr(exc, "code", "DATA_QUALITY_FAILED")
            raise BacktestError(str(code), str(exc)) from exc
        try:
            return _snapshot_wire(snapshot)
        finally:
            snapshot.close()

    def _execute(
        self,
        service: BacktestService,
        record: Mapping[str, object],
        *,
        owner: str,
    ) -> None:
        run_id = str(record["run_id"])
        snapshot: MarketDatasetSnapshot | None = None
        contract_snapshot: MarketDatasetSnapshot | None = None
        heartbeat_stop = threading.Event()
        heartbeat = threading.Thread(
            target=self._heartbeat,
            args=(service, record, heartbeat_stop, owner),
            name=f"backtest-lease-{run_id}",
            daemon=True,
        )
        heartbeat.start()
        try:
            config = json.loads(str(record["config_json"]))
            manifest = self.local_data.get_manifest(str(record["dataset_id"]))
            observation_market = None
            persisted = service.repository.get_strategy_revision(
                str(record["strategy_revision_id"])
            )
            if persisted is not None and persisted["base_revision_id"] == "external-decision-provider-v1":
                def check_external_control():
                    if self._stop.is_set():
                        raise ExternalHostInterrupted("Host backtest worker is shutting down")
                    service._assert_execution_control(run_id, deadline=float("inf"), expected_generation=int(record["generation"]))

                provider = service.external.build_provider(record, config, check_control=check_external_control)
                # Resolve the actual market from the verified dataset, never a
                # caller's optional symbol or the local storage identifier.
                observation_market = {"venue": str(config["exchange"]),
                                      "market_type": str(config["market_type"]),
                                      "symbol": str(manifest["symbol"])}
            elif persisted is not None and persisted["base_revision_id"] == "python-source-v1":
                provider = service.build_python_host_provider(
                    str(record["strategy_revision_id"]),
                    parameters=dict(config.get("parameters") or {}),
                    mode=str(config.get("python_runtime_mode") or "SANDBOXED_LOCAL"),
                    trusted_confirmed=bool(config.get("python_trusted_confirmed")),
                )
            else:
                execution_revision = str(
                    config.get("strategy_execution_revision") or record["strategy_revision_id"]
                )
                # The Pine adapter pins and supervises its evaluator through the
                # active lifecycle owner in this process.
                if execution_revision == PINE_ENGINE_REVISION:
                    provider = PineEngineProvider()
                else:
                    provider = IsolatedStrategyProvider(
                        execution_revision,
                        step_timeout_s=self.settings.provider_step_timeout_ms / 1000,
                    )
            if config.get("pine_runtime_identity"):
                observation_market = {"venue": str(config["exchange"]), "market_type": str(config["market_type"]),
                                      "symbol": str(manifest["symbol"])}
            if record["fidelity_mode"] == "BAR_APPROX":
                ref = DatasetRef(
                    dataset_id=str(record["dataset_id"]),
                    data_epoch=str(record["data_epoch"]),
                    snapshot_hash=str(record["snapshot_hash"]),
                    venue=str(config.get("exchange") or "binance"),
                    market_type=str(config.get("market_type") or "usdm"),
                    symbol=str(manifest["symbol"]),
                    start_time_ms=int(config["start_time_ms"]),
                    end_time_ms=int(config["end_time_ms"]),
                    roles=(
                        ("BARS",)
                        + _required_contract_roles(
                            str(
                                config.get("account_model") or "LINEAR_PERP_ONE_WAY_V1"
                            ),
                            str(config.get("funding_mode") or "OFF"),
                        )
                        if config.get("contract_data_mode") == HISTORICAL_CONTRACT_MODE
                        else ("BARS",)
                    ),
                    interval=str(config.get("interval") or manifest["interval"]),
                    calendar_id=_manifest_calendar_id(manifest),
                    source="local_immutable",
                    retention_policy="user_local",
                )
                instrument_quote = (manifest.get("instrument") or {}).get("quote_asset")
                quote_asset = instrument_quote if config.get("exchange") == "local" else None
                if instrument_quote is None and ref.calendar_id == CN_A_SHARE_DAILY_CALENDAR_ID:
                    quote_asset = "CNY"  # A-share imports are priced in yuan, with or without the market rules
                if config.get("market_rules") is not None:
                    # ADR-DATA-002 D2h: the rules date fills by the calendar's UTC session labels, in yuan.
                    if not a_share_dataset(ref.calendar_id, instrument_quote, str(manifest["symbol"])):
                        raise BacktestError("FIDELITY_UNSUPPORTED",
                                            "A-share market rules need a CNY A-share stock dataset on the A-share calendar")
                    if listing_board(str(manifest["symbol"])) != config.get("market_board"):
                        raise BacktestError("FIDELITY_UNSUPPORTED",
                                            "The run's symbol and the dataset's symbol are on different A-share boards")
                    quote_asset = "CNY"
                snapshot = self.pinned_bar_snapshots.open(ref)
                market_events = (
                    tuple(snapshot.events)
                    if str(config.get("account_model")) == "LINEAR_PERP_ONE_WAY_V2"
                    else _bar_execution_events(
                        snapshot.events,
                        interval_name=str(
                            config.get("interval") or manifest["interval"]
                        ),
                        calendar_id=ref.calendar_id,
                    )
                )
                if not market_events:
                    raise MarketDatasetError(
                        "selected snapshot contains no complete bars",
                        code="DATA_QUALITY_FAILED",
                    )
                service.execute_bar_run(
                    run_id,
                    events=market_events,
                    provider=provider,
                    observation_market=observation_market,
                    snapshot_evidence={
                        "quality": {
                            **snapshot.quality,
                            **({"quote_asset": quote_asset} if quote_asset else {}),
                        },
                        "contract_coverage": snapshot.quality.get(
                            "contract_data",
                            {
                                "status": "not_required",
                                "model": "LEGACY_FIXED_V1",
                            },
                        ),
                    },
                )
            elif record['fidelity_mode'] in BOOK_MODES:
                from .chart_book import freeze,require_identity
                preview,events,_=freeze(self,config)
                require_identity(record,preview)
                if config.get('chart_book_data_hash')!=preview['execution_data_hash']:
                    raise BacktestError('DATA_SNAPSHOT_MISMATCH','frozen book input digest changed')
                service.execute_dual_clock_run(run_id,events=events,provider=provider,
                    observation_market=observation_market,
                    snapshot_evidence={'quality':preview['quality']})
            elif record["fidelity_mode"] == "AGG_TRADE_EXECUTION" and manifest.get("source") == USER_TRADE_SOURCE:
                from .user_trade_input import open_user_trade_run_snapshot

                preview, events = open_user_trade_run_snapshot(
                    self.local_data, record, config, max_events=self.settings.max_trade_events,
                )
                service.execute_dual_clock_run(
                    run_id, events=events, provider=provider, observation_market=observation_market,
                    snapshot_evidence={"quality": preview["quality"]},
                )
            elif record["fidelity_mode"] in {"AGG_TRADE_TAPE", "AGG_TRADE_EXECUTION"}:
                if manifest.get("source") == USER_TRADE_SOURCE:
                    raise BacktestError("FIDELITY_UNSUPPORTED", "User market trades require trade-sequence execution")
                if self.trade_archive is None:
                    raise MarketDatasetError(
                        "local verified aggregate-trade archive is not configured",
                        code="DATA_QUALITY_FAILED",
                    )
                dataset = self.trade_archive.freeze_dataset(
                    exchange=str(config.get("exchange") or "binance"),
                    market_type=str(config.get("market_type") or "usdm"),
                    symbol=str(manifest["symbol"]),
                    start_time_ms=int(config["start_time_ms"]),
                    end_time_ms=int(config["end_time_ms"]),
                )
                contract_bundle_hash: str | None = None
                if config.get("contract_data_mode") == HISTORICAL_CONTRACT_MODE:
                    contract_snapshot = self._open_contract_snapshot(
                        dataset_id=str(record["dataset_id"]),
                        data_epoch=str(manifest["data_epoch"]),
                        exchange=str(config.get("exchange") or "binance"),
                        market_type=str(config.get("market_type") or "usdm"),
                        symbol=str(manifest["symbol"]),
                        start_time_ms=int(config["start_time_ms"]),
                        end_time_ms=int(config["end_time_ms"]),
                        required_roles=_required_contract_roles(
                            str(
                                config.get("account_model") or "LINEAR_PERP_ONE_WAY_V1"
                            ),
                            str(config.get("funding_mode") or "OFF"),
                        ),
                    )
                    contract_bundle_hash = contract_snapshot.snapshot_hash
                _assert_trade_identity(
                    dataset,
                    record,
                    contract_bundle_hash=contract_bundle_hash,
                )
                events = self._load_trade_events(dataset)
                if (
                    contract_snapshot is not None
                    and str(config.get("account_model")) == "LINEAR_PERP_ONE_WAY_V2"
                ):
                    events = _renumber_timeline(
                        merge_contract_timeline(contract_snapshot.events, events)
                    )
                evidence = {
                    "quality": {
                        "status": "accepted",
                        "source_event_kind": "AGG_TRADE",
                        "completeness": dataset.completeness,
                        "source_quality": dataset.source_quality,
                        "gap_count": 0,
                        "row_count": dataset.row_count,
                    }
                }
                if contract_snapshot is not None:
                    evidence["quality"]["contract_data"] = {
                        "status": "complete",
                        "role_status": contract_snapshot.quality["roles"],
                        "bundle_hash": contract_snapshot.snapshot_hash,
                    }
                    contract_snapshot.close()
                    contract_snapshot = None
                if record["fidelity_mode"] == "AGG_TRADE_EXECUTION":
                    service.execute_dual_clock_run(
                        run_id,
                        events=events,
                        provider=provider,
                        observation_market=observation_market,
                        snapshot_evidence=evidence,
                    )
                else:
                    service.execute_trade_run(
                        run_id,
                        events=events,
                        provider=provider,
                        snapshot_evidence=evidence,
                    )
            else:
                raise MarketDatasetError(
                    f"standalone worker cannot execute {record['fidelity_mode']}",
                    code="FIDELITY_UNSUPPORTED",
                )
        except Exception as exc:
            latest = service.repository.get_run_by_id(run_id)
            if latest is not None and latest["state"] == "QUEUED":
                service.fail_queued_run(
                    run_id,
                    exc,
                    expected_generation=int(record["generation"]),
                )
            logger.warning("Backtest run %s failed: %s", run_id, exc)
        except BaseException as exc:
            recovered = service.requeue_interrupted_run(
                run_id,
                expected_generation=int(record["generation"]),
            )
            logger.error(
                "Backtest worker interruption for %s (requeued=%s): %s",
                run_id,
                recovered,
                exc,
            )
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=2)
            if snapshot is not None:
                snapshot.close()
            if contract_snapshot is not None:
                contract_snapshot.close()
            service.repository.release_lease(run_id, owner=owner, now_ms=_now_ms())
            study_id = record.get("study_id")
            if study_id:
                latest = service.repository.get_run_by_id(run_id)
                if latest is not None:
                    service.repository.update_trial_for_run(
                        run_id,
                        state=str(latest["state"]),
                    )
                    service.repository.update_train_trial_for_run(
                        run_id,
                        state=str(latest["state"]),
                    )
                    service.repository.finish_study_if_terminal(str(study_id))

    def _heartbeat(
        self,
        service: BacktestService,
        record: Mapping[str, object],
        stop: threading.Event,
        owner: str,
    ) -> None:
        interval_s = max(1.0, self._lease_ms / 3000)
        while not stop.wait(interval_s):
            try:
                renewed = service.repository.renew_lease(
                    str(record["run_id"]),
                    owner=owner,
                    generation=int(record["generation"]),
                    expires_at_ms=_now_ms() + self._lease_ms,
                )
                if not renewed:
                    logger.error(
                        "Backtest lease ownership was lost for %s",
                        record["run_id"],
                    )
                    return
            except Exception:
                logger.exception(
                    "Backtest lease heartbeat failed for %s",
                    record["run_id"],
                )
                return


def _snapshot_wire(snapshot: MarketDatasetSnapshot) -> dict[str, Any]:
    market_row_count = sum(
        1 for event in snapshot.events if event.role in {"BARS", "TRADES"}
    )
    return {
        "data_epoch": snapshot.ref_identity.get("data_epoch"),
        "snapshot_hash": snapshot.snapshot_hash,
        "coverage_start_ms": snapshot.coverage_start_ms,
        "coverage_end_ms": snapshot.coverage_end_ms,
        "row_count": snapshot.row_count,
        "market_row_count": market_row_count,
        "first_sequence": snapshot.first_sequence,
        "last_sequence": snapshot.last_sequence,
        "quality": snapshot.quality,
        "role_hashes": snapshot.role_hashes,
        "fidelity_capabilities": list(snapshot.fidelity_capabilities),
        "identity": snapshot.ref_identity,
    }


def _manifest_calendar_id(manifest: Mapping[str, Any]) -> str:
    """The calendar a local dataset's bars follow (ADR-DATA-002 D2)."""
    return str(manifest.get("calendar_id") or FIXED_UTC_CALENDAR_ID)


def _bar_execution_events(
    events: tuple[MarketEvent, ...],
    *,
    interval_name: str,
    calendar_id: str | None = None,
) -> tuple[MarketEvent, ...]:
    """Project combined contract snapshots onto the BAR execution clock.

    The combined snapshot sequence is authoritative for deterministic cross-role
    ordering.  The BAR kernel has its own sequence contract where a skipped
    number represents an actual missing interval, so auxiliary roles must not
    create artificial gaps and real BAR gaps must remain visible.
    """

    interval = parse_interval_spec(interval_name)
    if interval is None:
        raise MarketDatasetError("invalid BAR interval", code="DATA_QUALITY_FAILED")
    # A session-calendar dataset's closures are not missing intervals.
    try:
        calendar = calendar_by_id(calendar_id)
    except LookupError as exc:
        raise MarketDatasetError(str(exc), code="DATA_QUALITY_FAILED") from exc
    result: list[MarketEvent] = []
    previous_open_ms: int | None = None
    sequence = 0
    for event in events:
        if event.role != "BARS":
            continue
        open_time_ms = int(event.payload["open_time_ms"])
        sequence += (
            1
            if previous_open_ms is None
            or (
                interval.is_successor(previous_open_ms, open_time_ms)
                if calendar is None
                else follows(calendar, interval.canonical, previous_open_ms, open_time_ms)
            )
            else 2
        )
        result.append(
            MarketEvent(
                sequence=sequence,
                event_time_ms=event.event_time_ms,
                role=event.role,
                payload=event.payload,
            )
        )
        previous_open_ms = open_time_ms
    return tuple(result)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _trade_snapshot_hash(
    dataset: RawAggTradeDatasetRef,
    *,
    contract_bundle_hash: str | None = None,
) -> str:
    payload: object = dataset.to_dict()
    if contract_bundle_hash is not None:
        payload = {
            "schema_version": "backtest.trade-contract-snapshot.v1",
            "trade_dataset": dataset.to_dict(),
            "contract_bundle_hash": contract_bundle_hash,
        }
    return f"sha256:{sha256_hex(payload)}"


def _trade_preview_wire(
    dataset: RawAggTradeDatasetRef,
    *,
    dataset_id: str,
) -> dict[str, Any]:
    digest = _trade_snapshot_hash(dataset)
    return {
        "data_epoch": dataset.data_epoch,
        "catalog_dataset_id": dataset_id,
        "snapshot_hash": digest,
        "coverage_start_ms": dataset.start_time_ms,
        "coverage_end_ms": dataset.end_time_ms,
        "row_count": dataset.row_count,
        "first_sequence": 1,
        "last_sequence": dataset.row_count,
        "quality": {
            "status": "accepted",
            "source_event_kind": "AGG_TRADE",
            "completeness": dataset.completeness,
            "source_quality": dataset.source_quality,
            "gap_count": 0,
        },
        "role_hashes": {"TRADES": digest},
        "fidelity_capabilities": ["AGG_TRADE_TAPE", "AGG_TRADE_EXECUTION"],
        "identity": dataset.to_dict(),
    }


def _assert_trade_identity(
    dataset: RawAggTradeDatasetRef,
    record: Mapping[str, object],
    *,
    contract_bundle_hash: str | None = None,
) -> None:
    if dataset.data_epoch != str(record["data_epoch"]):
        raise MarketDatasetError(
            "aggregate-trade data epoch changed",
            code="DATA_SNAPSHOT_MISMATCH",
        )
    if _trade_snapshot_hash(dataset, contract_bundle_hash=contract_bundle_hash) != str(
        record["snapshot_hash"]
    ):
        raise MarketDatasetError(
            "aggregate-trade snapshot manifest changed",
            code="DATA_SNAPSHOT_MISMATCH",
        )


def _read_trade_events(
    archive: ParquetRawAggTradeArchive,
    dataset: RawAggTradeDatasetRef,
    *,
    max_events: int,
) -> tuple[MarketEvent, ...]:
    if dataset.row_count > max_events:
        raise MarketDatasetError(
            "aggregate-trade event count exceeds frozen ceiling",
            code="BUDGET_EXCEEDED",
        )
    pin = archive.pin_dataset(dataset)
    events: list[MarketEvent] = []
    cursor: RawAggTradeCursor | None = None
    try:
        while True:
            page = archive.scan_page(
                exchange=dataset.exchange,
                market_type=dataset.market_type,
                symbol=dataset.symbol,
                start_time_ms=dataset.start_time_ms,
                end_time_ms=dataset.end_time_ms,
                start_agg_trade_id=dataset.expected_first_agg_trade_id,
                end_agg_trade_id=dataset.expected_last_agg_trade_id,
                after=cursor,
                limit=min(50_000, max_events),
                dataset_ref=dataset,
            )
            for row in page.rows:
                sequence = len(events) + 1
                agg_trade_id = int(row["agg_trade_id"])
                events.append(
                    MarketEvent(
                        sequence=sequence,
                        event_time_ms=int(row["trade_time_ms"]),
                        role="TRADES",
                        payload={
                            "source_event_kind": "AGG_TRADE",
                            "source_sequence": agg_trade_id,
                            "tie_break": f"AGG_TRADE:{agg_trade_id}",
                            "price": str(row["price"]),
                            "qty": str(row["quantity"]),
                            "is_buyer_maker": bool(row.get("is_buyer_maker", False)),
                            "agg_trade_id": agg_trade_id,
                            "first_trade_id": row.get("first_trade_id"),
                            "last_trade_id": row.get("last_trade_id"),
                        },
                    )
                )
            if page.exhausted:
                break
            if page.next_cursor is None or page.next_cursor == cursor:
                raise MarketDatasetError(
                    "aggregate-trade pagination did not advance",
                    code="DATA_QUALITY_FAILED",
                )
            cursor = page.next_cursor
    finally:
        archive.release_dataset(pin)
    if len(events) != dataset.row_count:
        raise MarketDatasetError(
            "aggregate-trade snapshot row count changed",
            code="DATA_SNAPSHOT_MISMATCH",
        )
    return tuple(events)


def _bar_wire(event: MarketEvent) -> dict[str, object]:
    return {
        "time": int(event.payload["open_time_ms"]) // 1000,
        "open": float(event.payload["open"]),
        "high": float(event.payload["high"]),
        "low": float(event.payload["low"]),
        "close": float(event.payload["close"]),
        "volume": float(event.payload["volume"]),
    }


def _aggregate_trade_bars(
    events: tuple[MarketEvent, ...],
    interval: str,
) -> list[dict[str, object]]:
    spec = parse_interval_spec(interval)
    if spec is None:
        raise BacktestError(
            "SCHEMA_UNKNOWN_FIELD", f"invalid chart interval {interval}"
        )
    bars: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    current_open_ms: int | None = None
    for event in events:
        bucket = spec.floor_ms(event.event_time_ms)
        price = Decimal(str(event.payload["price"]))
        qty = Decimal(str(event.payload["qty"]))
        if current is None or bucket != current_open_ms:
            if current is not None:
                bars.append(current)
            current_open_ms = bucket
            current = {
                "time": bucket // 1000,
                "open": float(price),
                "high": float(price),
                "low": float(price),
                "close": float(price),
                "volume": float(qty),
            }
        else:
            current["high"] = max(float(current["high"]), float(price))
            current["low"] = min(float(current["low"]), float(price))
            current["close"] = float(price)
            current["volume"] = float(current["volume"]) + float(qty)
    if current is not None:
        bars.append(current)
    return bars
