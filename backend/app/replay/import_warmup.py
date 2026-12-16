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
import sys
import threading

logger = logging.getLogger(__name__)

_MODULES = ("numpy", "pyarrow.parquet", "pyarrow.dataset", "pyarrow.compute")
# The browser build serves the same routes from one Pyodide interpreter, which
# cannot start threads.
_THREADS = sys.platform != "emscripten"
_lock = threading.Lock()
_started = False


def warm_replay_imports() -> None:
    """Start the import thread once per process. Later calls return at once.

    The catalog that triggers this is already built, so a thread that cannot
    start is logged and the request still succeeds.
    """
    global _started
    if not _THREADS:
        return
    with _lock:
        if _started:
            return
        _started = True
    try:
        threading.Thread(target=_import_modules, name="replay-import-warmup", daemon=True).start()
    except RuntimeError:
        logger.warning("Replay could not start the import warm-up thread", exc_info=True)


def _import_modules() -> None:
    for name in _MODULES:
        try:
            importlib.import_module(name)
        except Exception:
            logger.warning("Replay could not import %s in the background", name, exc_info=True)
