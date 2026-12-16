"""Import the archive libraries in the background once the replay area opens.

Trade and history archives import numpy and the pyarrow modules lazily, so the
first training start of a process paid a few hundred milliseconds for them.
Once the replay catalog has been built, one daemon thread imports them while the
user reads it and chooses a market. Starting earlier would compete with building
the catalog. The lazy imports stay where they are and remain the source of truth:
if this thread fails or has not finished, they import the module as before.
"""

from __future__ import annotations

import importlib
import logging
import threading

logger = logging.getLogger(__name__)

_MODULES = ("numpy", "pyarrow.parquet", "pyarrow.dataset", "pyarrow.compute")
_lock = threading.Lock()
_started = False


def warm_replay_imports() -> None:
    """Start the import thread once per process. Later calls return at once."""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_import_modules, name="replay-import-warmup", daemon=True).start()


def _import_modules() -> None:
    for name in _MODULES:
        try:
            importlib.import_module(name)
        except Exception:
            logger.warning("Replay could not import %s in the background", name, exc_info=True)
