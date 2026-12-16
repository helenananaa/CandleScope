"""Backtest namespace for shared committed-state wakeups."""
from collections.abc import Callable
import logging
import threading
import weakref
from pathlib import Path
from app.core.committed_updates import CommittedUpdates, CommittedSubscription

RunUpdateSubscription = CommittedSubscription


class RunUpdates(CommittedUpdates):
    def __init__(self) -> None:
        super().__init__()
        self._queue_listeners: set[Callable[[], None]] = set()

    def listen_queue(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after a commit that may have queued a claimable run."""
        with self._lock:
            self._queue_listeners.add(listener)

        def release() -> None:
            with self._lock:
                self._queue_listeners.discard(listener)
        return release

    def notify_queue(self) -> None:
        with self._lock:
            listeners = tuple(self._queue_listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                logging.getLogger(__name__).exception("Backtest queue wakeup failed")

    def diagnostics(self) -> dict[str, int]:
        values = super().diagnostics()
        return {"runs": values["resources"], "subscriptions": values["subscriptions"]}


_registry_lock = threading.Lock()
_registry: weakref.WeakValueDictionary[str, RunUpdates] = weakref.WeakValueDictionary()


def run_updates_for(path: Path) -> RunUpdates:
    # Separate SQLite in-memory connections never share committed state.
    if str(path) == ":memory:":
        return RunUpdates()
    key = str(path.resolve())
    with _registry_lock:
        updates = _registry.get(key)
        if updates is None:
            updates = RunUpdates()
            _registry[key] = updates
        return updates
