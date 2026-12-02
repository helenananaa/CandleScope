"""A saved "on" must never keep the app from starting: Settings is where it is turned off."""

from __future__ import annotations

import logging
from dataclasses import replace

from app.core.config import BacktestSettings
from app.core.external_model_setting import ExternalModelSetting

from .endpoint import publish
from .repository import ExternalConnectionRepository

logger = logging.getLogger("candlescope.backtest.external_provider")


def usable_settings(settings: BacktestSettings, setting: ExternalModelSetting) -> BacktestSettings:
    """The settings for this start, with connections off when the saved choice can't be used.

    An explicit environment variable keeps its strict failure.
    """
    if not settings.enabled or not settings.external_provider_enabled or setting.environment_set:
        return settings
    if not setting.startup_failed:
        store = ExternalConnectionRepository(
            settings.db_path.parent / "external-providers" / "connections.sqlite3",
            max_record_bytes=settings.max_report_storage_bytes,
        )
        try:
            store.open()
            store.reset_client_leases()
        except Exception:
            logger.exception("External model connections stay off for this start: their data can't be opened")
            setting.startup_failed = True
        finally:
            store.close()
    return replace(settings, external_provider_enabled=False) if setting.startup_failed else settings


def publish_endpoint(settings: BacktestSettings, setting: ExternalModelSetting, *, host: str, port: int) -> None:
    """Tell model programs where this start listens, when connections are on for it."""
    if not usable_settings(settings, setting).external_provider_enabled:
        return
    try:
        publish(settings.db_path.parent / "external-providers" / "host-endpoint.json", host=host, port=port)
    except OSError:
        if setting.environment_set:
            raise
        logger.exception("External model connections stay off for this start: their endpoint file can't be written")
        setting.startup_failed = True
