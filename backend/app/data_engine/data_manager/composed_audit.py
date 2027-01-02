"""Keep periodic inventory scans from expanding retained sparse chart inputs."""
from app.core.executors import run_storage
from app.data_engine.interval_policy import parse_interval_ms
from app.data_engine.interval_resolution import IntervalResolver, IntervalResolutionError


class ComposedAuditWindows:
    """One audit pass, at most one cached family. Each scan still reports every gap."""

    def __init__(self, storage):
        self._read = getattr(storage, "retained_compositions", None)
        self._resolver = IntervalResolver()
        self._family = None
        self._windows = {}

    def _load(self, exchange, market_type, symbol):
        runs = self._read(exchange, market_type, symbol)
        inputs = {}
        windows = {}
        for target, contract, start, stop in runs:
            if (target, contract) not in inputs:
                try:
                    _, routes, _ = self._resolver.require_history_composition(
                        exchange=exchange, market_type=market_type,
                        interval=target, contract_id=contract)
                except IntervalResolutionError:
                    routes = ()
                inputs[target, contract] = tuple(route.canonical_interval for route in routes)
            for interval in inputs[target, contract]:
                windows.setdefault(interval, []).append((start, stop))
        return windows

    async def covers(self, request):
        if not callable(self._read) or len(request.series_key) != 4:
            return False
        family = request.series_key[:3]
        if self._family != family:
            # Keep both the database read and cold adapter discovery off
            # the event loop. Publish only a fully qualified family.
            self._windows = await run_storage(self._load, *family)
            self._family = family

        # The ledger and scan use inclusive opens. A partly overlapping gap
        # cannot be skipped, even when its last open is inside the projection.
        width = parse_interval_ms(request.interval)
        return bool(width and any(
            first <= request.start_ms and request.end_ms + width <= stop
            for first, stop in self._windows.get(request.interval, ())))
