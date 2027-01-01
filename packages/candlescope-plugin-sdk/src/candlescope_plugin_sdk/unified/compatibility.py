"""Opt-in stable version intervals for optional public service contracts."""
import re

from .manifest import ManifestError, version

_STABLE = re.compile(r"[0-9]+[.][0-9]+[.][0-9]+")


def _parts(value):
    if not _STABLE.fullmatch(value):
        raise ManifestError("service ranges require stable releases")
    return tuple(int(n) for n in value.split("."))


def service_pin(config):
    lower = version(config["version"], "provider version")
    if "beforeVersion" not in config:
        return lower, None
    upper = version(config["beforeVersion"], "exclusive provider version")
    start, end = _parts(lower), _parts(upper)
    if end <= start or end > (start[0] + 1, 0, 0):
        raise ManifestError("invalid service version interval")
    return lower, upper


def accepts_version(config, installed):
    lower, upper = service_pin(config)
    if upper is None:
        return installed == lower
    return bool(_STABLE.fullmatch(installed) and _parts(lower) <= _parts(installed) < _parts(upper))
