"""Built-in Binance history discovery; bodies remain lazy and checksum verified."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path

from app.core.async_cleanup import finish_cleanup

from .catalog_transport import CatalogListingTransport, CatalogRefreshStopped
from .canonical import canonical_sha256
from .history_archive import ReplayHistoryArchiveError, _archive_mutation_lock, _atomic_write_json
from .metadata_retention import detach_obsolete_generations, remove_retired_generations
from .remote_trade_archive import (
    RemoteAggTradeIndex,
    RemoteAggTradeMetadataObject,
    RemoteRawAggTradeArchive,
    publish_remote_agg_trade_index,
    sync_official_agg_trade_availability,
)
from .trade_import import OfficialTradeHistoryEmpty, list_official_agg_trade_symbols

logger = logging.getLogger(__name__)


class OfficialAggTradeArchive(RemoteRawAggTradeArchive):
    def __init__(self, cache_root, *, symbols=(), defer_refresh=False, **kwargs):
        self.catalog_root = Path(cache_root) / "_official_origin"
        self.symbols = tuple(symbols)
        self.catalog_timeout = kwargs.get("download_timeout_seconds", 60)
        self._catalog_guard = threading.Lock()
        self._catalog_io_lock = threading.RLock()
        self._catalog_stage = None
        self.catalog_refreshing = False
        self.catalog_discovered = 0
        self.catalog_completed = 0
        self.catalog_failed = 0
        if not defer_refresh and self.needs_catalog_refresh():
            self.refresh_official_catalog()
        with _archive_mutation_lock(self.catalog_root / ".metadata.lock"):
            if not (self.catalog_root / "trade-index.json").exists():
                empty = self._empty_index()
                _atomic_write_json(self.catalog_root / "trade-index.json", empty.to_dict())
        super().__init__(cache_root, self.catalog_root, **kwargs)

    @staticmethod
    def _empty_index():
        empty = RemoteAggTradeIndex(
            index_epoch="sha256:" + "0" * 64,
            generated_at_ms=0,
            compatibility_indexes=(),
            verified_receipts=(),
        )
        return replace(empty, index_epoch=canonical_sha256(empty.hash_payload()))

    def needs_catalog_refresh(self):
        try:
            state = json.loads((self.catalog_root / "discovery.json").read_text(encoding="utf-8"))
            return (state["symbols"] != list(self.symbols)
                    or time.time() - state["completed_at"] > 3600)
        except (OSError, ValueError, KeyError):
            return True

    def _load_origin_metadata(self):
        with self._catalog_io_lock, _archive_mutation_lock(self.catalog_root / ".metadata.lock"):
            payload = self.origin.read_json("trade-index.json", max_bytes=1024 * 1024)
            empty = self._empty_index()
            if payload == empty.to_dict():
                return empty, {}, {}, {}
            return super()._load_origin_metadata()

    def _publish(self, stage):
        index = publish_remote_agg_trade_index(stage)
        generation = stage.relative_to(self.catalog_root).as_posix()
        index = replace(
            index,
            official_availability_indexes=tuple(
                RemoteAggTradeMetadataObject(
                    path=generation + "/" + item.path, sha256=item.sha256
                ) for item in index.official_availability_indexes
            ),
        )
        index = replace(index, index_epoch=canonical_sha256(index.hash_payload()))
        with self._catalog_io_lock, _archive_mutation_lock(self.catalog_root / ".metadata.lock"):
            _atomic_write_json(self.catalog_root / "trade-index.json", index.to_dict())
        if hasattr(self, "_lock"):
            with self._lock:
                self._next_refresh = 0.0

    def prune_metadata_cache(self):
        # The catalog guard protects a writer's read/copy of the prior index;
        # the I/O lock protects readers loading all referenced JSON bodies.
        with self._catalog_owner() as owned:
            if owned:
                self._prune_catalog()
                super().prune_metadata_cache()

    @contextmanager
    def _catalog_owner(self):
        """Keep the discovery stage reachable across runtimes sharing this root."""
        if not self._catalog_guard.acquire(blocking=False):
            yield False
            return
        with ExitStack() as stack:
            stack.callback(self._catalog_guard.release)
            try:
                stack.enter_context(_archive_mutation_lock(self.catalog_root / ".discovery.lock", timeout_seconds=0))
            except ReplayHistoryArchiveError:
                yield False
            else:
                yield True

    def _prune_catalog(self):
        with self._catalog_io_lock, _archive_mutation_lock(self.catalog_root / ".metadata.lock"):
            try:
                current = self.catalog_root / "trade-index.json"
                index = RemoteAggTradeIndex.from_dict(json.loads(current.read_text(encoding="utf-8")))
            except (OSError, ValueError, ReplayHistoryArchiveError):
                return
            paths = [item.path for item in (*index.compatibility_indexes,
                     *index.verified_receipts, *index.official_availability_indexes)]
            detach_obsolete_generations(self.catalog_root, paths,
                active=() if self._catalog_stage is None else (self._catalog_stage.name,))
        remove_retired_generations(self.catalog_root)

    async def refresh_official_catalog_async(self):
        transport = CatalogListingTransport()
        stop = threading.Event()
        worker = asyncio.create_task(asyncio.to_thread(
            self.refresh_official_catalog, opener=transport.open, stop_event=stop,
        ), name="replay-catalog-worker")

        async def cleanup():
            stop.set()
            try:
                await transport.close()
            finally:
                await worker

        try:
            await asyncio.shield(worker)
        finally:
            # Keep ownership through repeated cancellation, including physical
            # parser/publication threads after their HTTP tasks are drained.
            await finish_cleanup(cleanup())

    def refresh_official_catalog(self, *, opener=None, stop_event=None):
        stop = stop_event or threading.Event()
        if stop.is_set():
            return
        with self._catalog_owner() as owned:
            if owned and not stop.is_set():
                self._refresh_owned_catalog(opener, stop)

    def _refresh_owned_catalog(self, opener, stop):
        io_kwargs = {} if opener is None else {"opener": opener}
        self.catalog_refreshing = True
        retrying = self.catalog_failed > 0
        self.catalog_completed = self.catalog_failed = 0
        stage = self.catalog_root / "generations" / uuid.uuid4().hex
        self._catalog_stage = stage
        try:
            symbols = self.symbols or list_official_agg_trade_symbols(
                timeout_seconds=self.catalog_timeout, **io_kwargs,
            )
            if stop.is_set():
                return
            self.catalog_discovered = len(symbols)
            # Publish familiar markets early while the full historical catalog
            # continues in the background. This is ordering, never a whitelist.
            priority = {symbol: i for i, symbol in enumerate(
                ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "DOGEUSDT", "XRPUSDT", "LTCUSDT")
            )}
            symbols = tuple(sorted(symbols, key=lambda symbol: (priority.get(symbol, 100), symbol)))
            # Retain previously validated availability if one instrument's
            # listing is temporarily unavailable. Never erase the whole catalog.
            current = self.catalog_root / "trade-index.json"
            if current.exists():
                payload = json.loads(current.read_text(encoding="utf-8"))
                for item in payload.get("official_availability_indexes", []):
                    if stop.is_set():
                        return
                    source = self.catalog_root / item["path"]
                    relative = item["path"].split("_official_availability/", 1)[-1]
                    if Path(relative).parts[-2].removeprefix("symbol=") not in symbols:
                        continue
                    destination = stage / "_official_availability" / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)

            def sync(symbol):
                if stop.is_set():
                    raise CatalogRefreshStopped("official catalog discovery stopped")
                cached = stage / "_official_availability" / "exchange=binance" / "market_type=futures" / ("symbol=" + symbol) / "availability.json"
                if retrying and cached.exists() and time.time() - cached.stat().st_mtime < 3600:
                    return
                return sync_official_agg_trade_availability(
                    stage, exchange="binance", market_type="futures",
                    symbol=symbol, timeout_seconds=self.catalog_timeout, **io_kwargs,
                )

            # Bounded concurrency keeps full discovery practical without
            # blocking the application's event loop or fetching trade bodies.
            successes = 0
            last_publish = time.monotonic()
            with ThreadPoolExecutor(max_workers=16, thread_name_prefix="replay-catalog") as pool:
                remaining = iter(symbols)
                futures = {}

                def fill():
                    while len(futures) < 16 and not stop.is_set():
                        symbol = next(remaining, None)
                        if symbol is None:
                            break
                        futures[pool.submit(sync, symbol)] = symbol

                fill()
                while futures:
                    if stop.is_set():
                        for future in futures:
                            future.cancel()
                        return  # Executor context drains all physical workers.
                    done, _ = wait(futures, timeout=0.1, return_when=FIRST_COMPLETED)
                    for future in done:
                        symbol = futures.pop(future)
                        if stop.is_set():
                            return
                        self.catalog_completed += 1
                        try:
                            future.result()
                            successes += 1
                        except OfficialTradeHistoryEmpty:
                            pass
                        except Exception:
                            self.catalog_failed += 1
                            logger.warning("Official history listing unavailable for %s", symbol, exc_info=True)
                    fill()
                    if stop.is_set():
                        return
                    if successes and time.monotonic() - last_publish >= 15:
                        # Worker files are replaced atomically. Copy into an
                        # immutable generation before exposing a partial update.
                        snapshot = self.catalog_root / "generations" / uuid.uuid4().hex
                        shutil.copytree(stage, snapshot)
                        self._publish(snapshot)
                        self._prune_catalog()
                        last_publish = time.monotonic()
            if stop.is_set():
                return
            if successes:
                self._publish(stage)
                self._prune_catalog()
            if not self.catalog_failed:
                _atomic_write_json(self.catalog_root / "discovery.json", {
                    "symbols": list(self.symbols), "completed_at": int(time.time()),
                    "discovered_count": len(symbols),
                })
        except Exception:
            if not stop.is_set():
                logger.warning("Could not refresh official replay history catalog; retaining cached availability", exc_info=True)
        finally:
            self._catalog_stage = None
            try:
                self._prune_catalog()
            except OSError:
                logger.warning("Could not retire obsolete catalog metadata", exc_info=True)
            self.catalog_refreshing = False

    def historical_instrument_metadata(self, exchange, market_type, symbol):
        identity = {"exchange": exchange, "market_type": market_type, "symbol": symbol}
        if identity not in self.list_verified_identities():
            return None
        # The verified USD-M archive namespace establishes the instrument;
        # quote suffixes only split its identity, never fabricate trading rules.
        for quote in ("USDT", "USDC", "BUSD", "USD1"):
            if symbol.endswith(quote) and len(symbol) > len(quote):
                return {"exchange": exchange, "marketType": market_type,
                        "symbol": symbol, "baseAsset": symbol[:-len(quote)],
                        "quoteAsset": quote, "metadataSource": "binance-official-history"}
        return None

    def diagnostics(self):
        result = super().diagnostics()
        return {**result, "catalog_refreshing": self.catalog_refreshing,
                "catalog_discovered": self.catalog_discovered,
                "catalog_completed": self.catalog_completed,
                "catalog_failed": self.catalog_failed}
