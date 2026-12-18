"""History download capacity shared with the physical public CCXT boundary.

A bounded producer may prepare a page while the current request is in flight.
The vendor throttler runs before these limits. Every attempt, including a
provider retry or a shared metadata dependency, must still acquire admission.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class DownloadWindow:
    slots: asyncio.Semaphore
    siblings: asyncio.Semaphore | None
    metrics: Any
    kline_seconds: float | None = None

    def record_http(self, endpoint, elapsed_ns):
        self.metrics.inc("physical_http_us", elapsed_ns // 1000)
        # Provider bootstrap, server time and local source journalling must
        # not turn an otherwise responsive USD-M exit into a slow fallback.
        if endpoint == "/fapi/v1/klines":
            self.kline_seconds = elapsed_ns / 1_000_000_000

    async def acquire(self) -> ExitStack:
        """Each physical attempt owns its own release, even in child tasks."""
        started = time.perf_counter_ns()
        with ExitStack() as lease:
            for gate in (self.siblings, self.slots):
                if gate is not None:
                    await gate.acquire()
                    lease.callback(gate.release)
            entered = time.perf_counter_ns()
            self.metrics.inc("transfer_queue_us", (entered - started) // 1000)
            lease.callback(self._elapsed, entered)
            return lease.pop_all()

    def _elapsed(self, entered):
        self.metrics.inc("transfer_slot_us", (time.perf_counter_ns() - entered) // 1000)


current_download: ContextVar[DownloadWindow | None] = ContextVar(
    "public_download", default=None
)


@contextmanager
def download_window(window: DownloadWindow | None):
    token = current_download.set(window)
    try:
        yield
    finally:
        current_download.reset(token)
