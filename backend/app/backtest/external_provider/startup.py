"""A saved "on" must never keep the app from starting: Settings is where it is turned off."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from app.core.config import BacktestSettings
from app.core.external_model_setting import ExternalModelSetting

from .control import ExternalStartError
from .endpoint import publish

if TYPE_CHECKING:
    from app.backtest.runtime import BacktestRuntime

logger = logging.getLogger("candlescope.backtest.external_provider")


def publish_endpoint(settings: BacktestSettings, setting: ExternalModelSetting, *, host: str, port: int) -> None:
    """Tell model programs where this start listens, when connections are on for it."""
    if not settings.enabled or not settings.external_provider_enabled:
        return
    try:
        publish(settings.db_path.parent / "external-providers" / "host-endpoint.json", host=host, port=port)
    except OSError:
        if setting.environment_set:
            raise
        logger.exception("External model connections stay off for this start: their endpoint file can't be written")
        setting.startup_failed = True
    else:
        setting.endpoint_published = True


def usable_settings(settings: BacktestSettings, setting: ExternalModelSetting) -> BacktestSettings:
    """The settings for this start, with connections off when the saved choice can't be used.

    The saved choice counts only where the endpoint was published: without it no
    model program can find this host. An explicit environment variable decides alone.
    """
    if not settings.external_provider_enabled or setting.environment_set or setting.endpoint_published:
        return settings
    return replace(settings, external_provider_enabled=False)


def start_runtime(settings: BacktestSettings, setting: ExternalModelSetting, **options: Any) -> BacktestRuntime:
    """Start the runtime, without connections when only their store stops it."""
    from app.backtest.runtime import BacktestRuntime

    usable = usable_settings(settings, setting)
    try:
        return BacktestRuntime.start(usable, **options)
    except ExternalStartError:
        if setting.environment_set:
            raise
        logger.exception("External model connections stay off for this start: their data can't be opened")
    runtime = BacktestRuntime.start(replace(usable, external_provider_enabled=False), **options)
    setting.startup_failed = True
    return runtime
