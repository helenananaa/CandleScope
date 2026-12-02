"""The saved on/off choice for external model connections (Settings → AI MCP).

The choice is read once per backend start, so a change applies after a restart.
An explicit BACKTEST_EXTERNAL_PROVIDER_ENABLED always decides instead of it.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

ENVIRONMENT_VARIABLE = "BACKTEST_EXTERNAL_PROVIDER_ENABLED"
FILE_NAME = "external_model_settings.json"
_MAX_FILE = 256

logger = logging.getLogger("candlescope.config")


class ExternalModelSetting:
    def __init__(self, path: Path, environment: Mapping[str, str]) -> None:
        self.path = path
        self.environment_set = ENVIRONMENT_VARIABLE in environment
        # The saved choice was on, but this start couldn't open or write the connection files.
        self.startup_failed = False
        # This start told model programs where it listens (the desktop sidecar does).
        self.endpoint_published = False

    def saved(self) -> bool:
        """The saved choice. A missing or unreadable file means off."""
        try:
            with self.path.open("rb") as file:
                raw = file.read(_MAX_FILE + 1)
        except FileNotFoundError:
            return False
        except OSError:
            logger.warning("External model setting %s is unreadable; connections stay off", self.path)
            return False
        try:
            # As pairs: a repeated name or an extra one makes the file invalid.
            value = json.loads(raw, object_pairs_hook=list) if len(raw) <= _MAX_FILE else None
        except (ValueError, RecursionError):
            value = None
        if value in ([("enabled", True)], [("enabled", False)]) and type(value[0][1]) is bool:
            return value[0][1]
        logger.warning("External model setting %s is invalid; connections stay off", self.path)
        return False

    def save(self, enabled: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as out:
                json.dump({"enabled": enabled}, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)
        logger.info("External model connections saved as %s for the next start", "on" if enabled else "off")

    def apply(self, environment: Mapping[str, str]) -> Mapping[str, str]:
        """The environment to start with: an explicit variable, or else the saved choice."""
        if self.environment_set:
            return environment
        return {**environment, ENVIRONMENT_VARIABLE: "1" if self.saved() else "0"}
