"""Build-pinned plugin trust. Local approvals cannot change these authorities."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from candlescope_plugin_sdk.platform_v2 import PlatformContractError, loads_strict
from candlescope_plugin_sdk.unified.manifest import identifier, version

from . import signatures
from .signatures import SignatureError

if TYPE_CHECKING:
    from .lifecycle.bundle import VerifiedPackage

HOST_POLICY = Path(__file__).resolve().parents[1] / "official-plugin-trust.json"
TRUST_SCHEMA = "candlescope.plugin-trust/1"
OFFICIAL_PUBLISHER = "candlescope.official"
BUILTINS = frozenset({"candlescope.pine-compat", "candlescope.python-indicator"})
UPDATE_REQUIRED = "PLUGIN_SIGNATURE_UPDATE_REQUIRED"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def version_key(value: str) -> tuple:
    """SemVer precedence for already validated exact versions, ignoring build metadata."""
    core, separator, pre = value.partition("+")[0].partition("-")
    return (
        tuple(int(item) for item in core.split(".")),
        not separator,
        tuple((0, int(x)) if x.isdigit() else (1, x) for x in pre.split(".") if x),
    )


def _require(ok) -> None:
    if not ok:
        raise SignatureError("invalid plugin trust policy")


def _unique(values, pattern) -> frozenset[str]:
    _require(isinstance(values, list))
    _require(all(isinstance(v, str) and pattern.fullmatch(v) for v in values))
    _require(len(values) == len(set(values)))
    return frozenset(values)


class PluginTrust:
    """Effective for the lifetime of this host. Rotations ship with a host update."""

    @classmethod
    def load(cls, path: Path | None = None) -> PluginTrust:
        path = path or HOST_POLICY
        try:
            with path.open("rb") as stream:
                return cls(loads_strict(stream.read(1024 * 1024 + 1)))
        except (OSError, PlatformContractError, ValueError) as exc:
            raise SignatureError("cannot load the host plugin trust policy") from exc

    def __init__(self, doc: dict):
        _require(
            isinstance(doc, dict)
            and set(doc)
            == {
                "schema",
                "revision",
                "marketKeys",
                "publishers",
                "revokedKeyIds",
                "revokedPackages",
                "minimumVersions",
            }
        )
        _require(doc["schema"] == TRUST_SCHEMA)
        _require(type(doc["revision"]) is int and 0 < doc["revision"] <= 2**53 - 1)
        self.revision = doc["revision"]
        self.revoked_keys = _unique(doc["revokedKeyIds"], signatures.KEY_ID)
        self.revoked_packages = _unique(doc["revokedPackages"], _DIGEST)
        _require(isinstance(doc["minimumVersions"], dict))
        self.minimum_versions = {
            identifier(pid, "pluginId"): version_key(version(floor, "minimumVersion"))
            for pid, floor in doc["minimumVersions"].items()
        }
        self.market_keys: set[str] = set()
        self.publishers: dict[str, tuple[str, frozenset[str], bool]] = {}
        self.owners: dict[str, str] = {}
        ed_keys, ml_keys = set(), set()
        for field in ("marketKeys", "publishers"):
            items = doc[field]
            _require(isinstance(items, list))
            for record in items:
                fields = {"keyId", "publicKey"}
                if field == "publishers":
                    fields.update({"publisherId", "pluginIds", "fullTrust"})
                _require(isinstance(record, dict) and set(record) == fields)
                raw = signatures.decode(record["publicKey"], signatures.PUBLIC_BYTES)
                kid = signatures.key_id(raw)
                _require(kid == record["keyId"])
                # Neither half of an authority may be shared with another.
                _require(raw[:32] not in ed_keys and raw[32:] not in ml_keys)
                ed_keys.add(raw[:32])
                ml_keys.add(raw[32:])
                if field == "marketKeys":
                    self.market_keys.add(kid)
                    continue
                publisher = identifier(record["publisherId"], "publisherId")
                ids = record["pluginIds"]
                _require(
                    isinstance(ids, list) and ids and type(record["fullTrust"]) is bool
                )
                allowed = frozenset(identifier(pid, "pluginId") for pid in ids)
                _require(len(allowed) == len(ids))
                for pid in allowed:
                    _require(pid not in BUILTINS or publisher == OFFICIAL_PUBLISHER)
                    _require(self.owners.setdefault(pid, publisher) == publisher)
                self.publishers[kid] = (publisher, allowed, record["fullTrust"])
        self._ed_keys = frozenset(ed_keys)
        self._ml_keys = frozenset(ml_keys)

    def check_version(self, plugin_id: str, release: str) -> None:
        floor = self.minimum_versions.get(plugin_id)
        if floor is not None and version_key(release) < floor:
            raise SignatureError(
                f"{UPDATE_REQUIRED}: plugin version is below the host minimum"
            )

    def _check_limits(self, package: VerifiedPackage) -> None:
        m, kid = package.manifest, package.signer_id
        if (
            kid in self.revoked_keys
            or package.sha256 in self.revoked_packages
            or (
                self.revoked_packages
                and package.content_sha256 in self.revoked_packages
            )
        ):
            raise SignatureError(f"{UPDATE_REQUIRED}: revoked package or publisher key")
        self.check_version(m.id, m.version)

    def check_local_candidate(self, package: VerifiedPackage) -> None:
        """Upper bound for the independent preview. This grants no permission."""
        self._check_limits(package)
        m, raw, publisher = package.manifest, package.signer_key, package.publisher_id
        if (not raw or not publisher or not package.signer_id
                or signatures.key_id(raw) != package.signer_id):
            raise SignatureError(f"{UPDATE_REQUIRED}: a dual-signed plugin package is required")
        if (m.trust != "restricted" or m.id in BUILTINS or m.id in self.owners
                or publisher in self.owners.values()
                or any(value == "candlescope" or value.startswith("candlescope.")
                       for value in (publisher, m.id))
                or raw[:32] in self._ed_keys or raw[32:] in self._ml_keys):
            raise SignatureError("LOCAL_PUBLISHER_RESERVED")

    def admit(
        self,
        package: VerifiedPackage,
        *,
        marketplace: dict | None = None,
        development: bool = False,
    ) -> None:
        self._check_limits(package)
        m, kid = package.manifest, package.signer_id
        if kid is None:
            if (
                development
                and marketplace is None
                and m.trust == "restricted"
                and m.id not in BUILTINS
                and m.id not in self.owners
                and not m.permissions
                and not m.commands
                and not m.dependencies
                and not m.contributions
                and all(e.kind in {"data", "sandbox-view"} for e in m.entries)
            ):
                return
            raise SignatureError(
                f"{UPDATE_REQUIRED}: a dual-signed plugin package is required"
            )
        if kid in self.market_keys:
            raise SignatureError("a market index key cannot publish a plugin")
        if marketplace is not None:
            if (
                m.trust != "restricted"
                or m.id in BUILTINS
                or marketplace.get("publisherId") != package.publisher_id
                or marketplace.get("publisherKeyId") != kid
            ):
                raise SignatureError(
                    f"{UPDATE_REQUIRED}: package is signed by a different publisher"
                )
            # External publishers require a fresh signed index via the runtime's
            # marketplace policy. Locally pinned names also require their host key.
            if (
                m.id not in self.owners
                and kid not in self.publishers
                and package.publisher_id != OFFICIAL_PUBLISHER
                and package.publisher_id not in self.owners.values()
            ):
                return
        pin = self.publishers.get(kid)
        if (
            pin is None
            or pin[0] != package.publisher_id
            or m.id not in pin[1]
            or (m.trust == "full-trust" and not pin[2])
        ):
            raise SignatureError(
                f"{UPDATE_REQUIRED}: publisher is not trusted for this plugin and trust level"
            )
