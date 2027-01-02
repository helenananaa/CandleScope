"""Storage owner for immutable packages and recoverable desired activation.

Validation and desired state updates never execute package code.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

from candlescope_plugin_sdk.platform_v2 import JsonLimits, canonical_dumps, loads_strict
from candlescope_plugin_sdk.unified import (
    ActivationIdentity,
    Manifest,
    PlanError,
    activation_order,
)
from candlescope_plugin_sdk.unified.manifest import (
    MAX_MANIFEST_BYTES,
    PRACTICE_KINDS,
    identifier,
    version,
)
from candlescope_plugin_sdk.unified.planning import activation_edges

from app.plugins.security.errors import PlatformSecurityError
from app.plugins.transitions import suspended
from app.plugins.security.storage import (
    _fsync_directory,
    atomic_write_json,
    security_lock,
)

from ..signatures import SignatureError
from ..trust import PluginTrust
from . import grants, market_access
from .appearance import APPEARANCE_KINDS, appearance_kind
from .bundle import CHUNK, MAX_PACKAGE_BYTES, VerifiedPackage, verify_package
from .paths import is_link
from .local_publishers import LocalPublishers, check_owner, validate_record as validate_local_record

CHART_PERMISSION = market_access.CHART
# ADR-PLUGIN-001 P3: hostApiVersion 2 packages run their provider contributions
# and host capabilities. A later API version is staged for review only, so no
# registry or recovery journal names one that this build would have to parse.
ACTIVATED_API_VERSIONS = frozenset({1, 2})
MARKETPLACE_OWNER_FIELDS = ("marketplaceId", "publisherId", "publisherKeyId")

REGISTRY_SCHEMA = "candlescope.unified-registry/1"
TRANSACTION_SCHEMA = "candlescope.unified-transaction/1"
MAX_STATE_BYTES = 1024 * 1024
MAX_SAFE_INTEGER = 9_007_199_254_740_991
MAX_RETAINED_PACKAGE_BYTES = 2 * 1024 * 1024 * 1024
MAX_RETAINED_PACKAGES = 1024
MAX_PLAN_ENTRIES = 256
logger = logging.getLogger(__name__)
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
# An execution tree is named after its package digest.
_RUN = re.compile(r"([0-9a-f]{16})-[0-9a-f]{16}")


class LifecycleError(ValueError):
    """Desired activation cannot be changed or safely recovered."""


class RevisionConflict(LifecycleError):
    """The review's registry revision is no longer current."""


class DependencyFailure(PlanError):
    """A package cannot run because of these broken dependency pins."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = tuple(reasons)


def _empty() -> dict:
    return {"schema": REGISTRY_SCHEMA, "revision": 0, "generation": 0, "plugins": {}}


def _safe_integer(value, *, minimum=0) -> bool:
    return type(value) is int and minimum <= value <= MAX_SAFE_INTEGER


def _sha256(value) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


class PackageStore:
    """Explicit-root, serialized storage for the unified lifecycle owner.

    Callers must authenticate management actions before invoking mutations. The
    acknowledgement binds reviewed bytes/trust; it is not an authentication token.
    Development exceptions are restricted and require a fresh explicit approval.
    """

    def __init__(self, root: Path | str, *, trust: PluginTrust | None = None,
                 local_publishers: LocalPublishers | None = None):
        configured = Path(root).absolute()
        self.root = configured.parent.resolve() / configured.name
        self.packages = self.root / "packages"
        self.registry = self.root / "registry.json"
        self.journal = self.root / "transaction.json"
        self.lock = self.root / "owner.lock"
        self.development = os.environ.get("CANDLESCOPE_PLUGIN_DEVELOPMENT") == "1"
        from .archives import ArchiveReviews

        from .remembered import ReadDecisions

        self.archives = ArchiveReviews()
        self.read_decisions = ReadDecisions(self) if local_publishers is not None else None
        self._trust = trust
        self.local_publishers = local_publishers
        self._cleanup = self.root / "retired-publisher-receipts.json"
        self._retry_after = 0.0
        if local_publishers is not None and local_publishers.root.absolute() != self.root:
            raise LifecycleError("publisher receipts belong to a different profile")

    @property
    def trust(self) -> PluginTrust:
        if self._trust is None:
            self._trust = PluginTrust.load()
        return self._trust

    def _admit(self, package: VerifiedPackage, *, record=None, marketplace=None) -> None:
        if error := package.manifest.missing_capabilities():
            raise LifecycleError(error)
        if record is not None:
            marketplace = record.get("marketplace")
        try:
            if record is not None and "localPublisher" in record:
                if self.local_publishers is None:
                    raise SignatureError("LOCAL_PREVIEW_DISABLED")
                self.trust.check_local_candidate(package)
                self.local_publishers.verify(package, record)
                return
            # Practice cards must pass the independent publisher review. No
            # bundled signer, development install or marketplace grant substitutes.
            if any(item.kind in PRACTICE_KINDS for item in package.manifest.contributions):
                raise LifecycleError("PRACTICE_DISABLED")
            self.trust.admit(
                package,
                marketplace=marketplace,
                development=self.development and (record is None or record.get("development") is True),
            )
        except SignatureError as exc:
            raise LifecycleError(str(exc)) from exc

    def _local_candidate(self, package: VerifiedPackage) -> bool:
        """Only the preview management UI may stage an independent candidate."""
        if (self.local_publishers is None or not package.signer_id
                or package.signer_id in self.trust.publishers):
            return False
        try:
            self.trust.check_local_candidate(package)
        except SignatureError as exc:
            raise LifecycleError(str(exc)) from exc
        return True

    def local_statuses(self, snapshot: dict) -> dict[str, str]:
        return {
            pid: self.local_publishers.status(pid, record) if self.local_publishers else "disabled"
            for pid, record in snapshot["plugins"].items() if "localPublisher" in record
        }

    def _check_path(self, path: Path) -> None:
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise LifecycleError("store path escapes configured root") from exc
        current = self.root
        for part in (None, *relative.parts):
            if part is not None:
                current = current / part
            if is_link(current):
                raise LifecycleError(
                    "store paths must not contain symlinks or reparse points"
                )
            if current != path and current.exists() and not current.is_dir():
                raise LifecycleError("store path parent is not a directory")

    @contextmanager
    def _locked(self):
        for path in (self.packages, self.registry, self.journal, self.lock):
            self._check_path(path)
        self.root.mkdir(parents=True, exist_ok=True)
        with security_lock(self.lock):
            for path in (self.packages, self.registry, self.journal):
                self._check_path(path)
            self._drain_receipts()
            self._recover()
            yield self._state()

    def _read(self, path: Path) -> dict:
        self._check_path(path)
        with path.open("rb") as stream:
            data = stream.read(MAX_STATE_BYTES + 1)
        value = loads_strict(
            data,
            limits=JsonLimits(
                max_message_bytes=MAX_STATE_BYTES,
                max_depth=12,
                max_container_items=4096,
                max_string_bytes=4096,
            ),
        )
        if not isinstance(value, dict):
            raise LifecycleError("store state must be an object")
        return value

    def _validate(self, state: dict) -> dict:
        if (
            not isinstance(state, dict)
            or not {"schema", "revision", "generation", "plugins"} <= state.keys()
            or state.keys()
            - {
                "schema",
                "revision",
                "generation",
                "plugins",
                "appearance",
                "marketplaceTrial",
                "localTrial",
                "setTrial",
                "marketplacePackages",
                "marketplaceMigrations",
            }
            or state["schema"] != REGISTRY_SCHEMA
            or not _safe_integer(state["revision"])
            or not _safe_integer(state["generation"])
            or not isinstance(state["plugins"], dict)
            or len(state["plugins"]) > 256
        ):
            raise LifecycleError("invalid unified registry")
        marketplace_packages = state.get("marketplacePackages", [])
        if (
            not isinstance(marketplace_packages, list)
            or len(marketplace_packages) > MAX_RETAINED_PACKAGES
            or any(not _sha256(digest) for digest in marketplace_packages)
            or marketplace_packages != sorted(set(marketplace_packages))
        ):
            raise LifecycleError("invalid marketplace package reservations")
        migrations = state.get("marketplaceMigrations", {})
        if not isinstance(migrations, dict) or len(migrations) > MAX_RETAINED_PACKAGES:
            raise LifecycleError("invalid marketplace migration registry")
        for plugin_id, migration in migrations.items():
            identifier(plugin_id, "marketplace migration.pluginId")
            if (
                not isinstance(migration, dict)
                or set(migration)
                != {
                    "legacyActivationId",
                    "legacyBundleSha256",
                    "legacyGrantSha256",
                    "generation",
                    "complete",
                    *MARKETPLACE_OWNER_FIELDS,
                }
                or any(
                    not isinstance(migration[key], str)
                    or not 0 < len(migration[key]) <= 128
                    for key in MARKETPLACE_OWNER_FIELDS
                )
                or not isinstance(migration["legacyActivationId"], str)
                or re.fullmatch(
                    r"activation-[a-f0-9]{32}", migration["legacyActivationId"]
                )
                is None
                or not _sha256(migration["legacyBundleSha256"])
                or not _sha256(migration["legacyGrantSha256"])
                or not _safe_integer(migration["generation"], minimum=1)
                or migration["generation"] > state["generation"]
                or type(migration["complete"]) is not bool
                or (
                    plugin_id in state["plugins"]
                    and any(
                        not isinstance(state["plugins"][plugin_id], dict)
                        or not isinstance(
                            state["plugins"][plugin_id].get("marketplace"), dict
                        )
                        or state["plugins"][plugin_id]["marketplace"].get(key)
                        != migration[key]
                        for key in MARKETPLACE_OWNER_FIELDS
                    )
                )
            ):
                raise LifecycleError("invalid marketplace migration record")
        appearance = state.get("appearance", {})
        if (
            not isinstance(appearance, dict)
            or set(appearance) - set(APPEARANCE_KINDS)
            or any(
                value is not None
                and (not isinstance(value, str) or value not in state["plugins"])
                for value in appearance.values()
            )
        ):
            raise LifecycleError("invalid unified appearance selection")
        generations = set()
        for plugin_id, record in state["plugins"].items():
            identifier(plugin_id, "registry.pluginId")
            self._validate_record(record, state["generation"])
            if record["generation"] in generations:
                raise LifecycleError("reused activation generation")
            generations.add(record["generation"])
        trial = state.get("marketplaceTrial")
        if trial is not None:
            if not isinstance(trial, dict) or set(trial) != {"pluginId", "previous"}:
                raise LifecycleError("invalid marketplace observation record")
            plugin_id = identifier(trial["pluginId"], "marketplaceTrial.pluginId")
            record = state["plugins"].get(plugin_id, {})
            if not record.get("enabled") or "marketplace" not in record:
                raise LifecycleError("marketplace observation has no active target")
            if trial["previous"] is not None:
                self._validate_record(trial["previous"], record["generation"] - 1)
                if "marketplace" not in trial["previous"]:
                    raise LifecycleError("marketplace rollback has no approval")
        local = state.get("localTrial")
        if local is not None:
            if (trial is not None or not isinstance(local, dict)
                    or set(local) != {"pluginId", "previous", "appearance"}):
                raise LifecycleError("invalid local observation")
            pid = identifier(local["pluginId"], "localTrial.pluginId")
            current = state["plugins"].get(pid, {})
            prior = local["previous"]
            if (not current.get("enabled") or "localPublisher" not in current
                    or not isinstance(prior, dict) or not prior.get("enabled")
                    or "localPublisher" not in prior
                    or not isinstance(local["appearance"], list)
                    or not all(kind in APPEARANCE_KINDS for kind in local["appearance"])):
                raise LifecycleError("invalid local observation owner")
            self._validate_record(prior, current["generation"] - 1)
            if prior["localPublisher"]["publisherId"] != current["localPublisher"]["publisherId"]:
                raise LifecycleError("local observation owner changed")
        if "setTrial" in state:
            from .package_sets import validate_trial

            validate_trial(self, state)
        if state["revision"] != state["generation"]:
            raise LifecycleError("registry revision and generation allocator diverged")
        return state

    @staticmethod
    def _validate_record(record: dict, generation: int) -> None:
        fields = {
            "packageSha256",
            "version",
            "trust",
            "enabled",
            "generation",
            "history",
        }
        if (
            not isinstance(record, dict)
            or not fields <= record.keys()
            or record.keys() - fields - {"marketplace", "development", "localPublisher"}
            or ("development" in record and (
                record["development"] is not True or record["trust"] != "restricted" or "marketplace" in record
            ))
            or not _sha256(record["packageSha256"])
            or type(record["enabled"]) is not bool
            or record["trust"] not in ("restricted", "full-trust")
            or not _safe_integer(record["generation"], minimum=1)
            or record["generation"] > generation
            or not isinstance(record["history"], list)
            or len(record["history"]) > 8
            or any(not _sha256(digest) for digest in record["history"])
            or len(set(record["history"])) != len(record["history"])
            or record["packageSha256"] in record["history"]
        ):
            raise LifecycleError("invalid unified activation record")
        version(record["version"], "registry.version")
        if "localPublisher" in record:
            try:
                validate_local_record(record)
            except SignatureError as exc:
                raise LifecycleError(str(exc)) from exc
        if "marketplace" in record:
            grant = record["marketplace"]
            if (
                record["trust"] != "restricted"
                or not isinstance(grant, dict)
                or not {"marketplaceId", "publisherId", "publisherKeyId", "permissions"} <= set(grant)
                or any(
                    not isinstance(grant[key], str) or not 0 < len(grant[key]) <= 128
                    for key in ("marketplaceId", "publisherId", "publisherKeyId")
                )
                or not market_access.valid_owner(grant)
            ):
                raise LifecycleError("invalid marketplace approval")

    def _state(self) -> dict:
        return (
            self._validate(self._read(self.registry))
            if self.registry.exists()
            else _empty()
        )

    def _archive(self, digest: str) -> Path:
        if not _sha256(digest):
            raise LifecycleError("invalid package sha256")
        path = self.packages / (digest.removeprefix("sha256:") + ".cspkg")
        self._check_path(path)
        return path

    def _package(self, digest: str) -> VerifiedPackage:
        package = verify_package(self._archive(digest))
        if package.sha256 != digest:
            raise LifecycleError(
                "immutable package bytes no longer match their approved digest"
            )
        return package

    def _verified(self, digest: str, cache: dict) -> VerifiedPackage | Exception:
        """Verify one stored archive; a failure belongs to that package alone."""
        if digest not in cache:
            try:
                cache[digest] = self._package(digest)
            except (OSError, ValueError) as exc:
                cache[digest] = exc
        return cache[digest]

    def _resolve(
        self, state: dict, cache: dict | None = None
    ) -> tuple[dict[str, Manifest], tuple[Manifest, ...], dict[str, Exception]]:
        """Verify every enabled package on its own and order the ones that can run.

        A missing, damaged or changed archive is never trusted: its package fails
        with the verification error, and every package that needs it fails with a
        dependency error. The rest of the enabled set still forms a plan.
        """
        cache = {} if cache is None else cache
        verified: dict[str, Manifest] = {}
        failed: dict[str, Exception] = {}
        for plugin_id, record in state["plugins"].items():
            if not record["enabled"]:
                continue
            package = self._verified(record["packageSha256"], cache)
            if isinstance(package, Exception):
                failed[plugin_id] = package
                continue
            try:
                self._admit(package, record=record)
            except LifecycleError as exc:
                failed[plugin_id] = exc
                continue
            manifest = package.manifest
            # A local activation must not silently satisfy an existing
            # dependency of another publisher or channel. Cross-package
            # series use optional, explicitly reviewed service pins instead.
            if any("localPublisher" in state["plugins"].get(dep, {})
                   for dep, _ in manifest.dependencies):
                failed[plugin_id] = LifecycleError("LOCAL_DEPENDENCY_NOT_ALLOWED")
                continue
            if (
                manifest.id != plugin_id
                or manifest.version != record["version"]
                or manifest.trust != record["trust"]
                or (
                    "marketplace" in record
                    and not market_access.bound(manifest, record["marketplace"])
                )
            ):
                failed[plugin_id] = LifecycleError(
                    "activation record does not match approved package metadata"
                )
                continue
            verified[plugin_id] = manifest
            if manifest.host_api_version not in ACTIVATED_API_VERSIONS:
                # Enabled by a later build: readable, but it takes no startup
                # target or entry budget from a package this build can run.
                failed[plugin_id] = LifecycleError(
                    f"this version cannot run hostApiVersion "
                    f"{manifest.host_api_version} plugin packages yet"
                )
        while True:
            live = {key: value for key, value in verified.items() if key not in failed}
            more = _plan_failures(live, failed)
            if not more:
                break
            failed.update(more)
        # Name the pins as they end up, so a dependant's reasons do not depend on
        # which round removed it.
        for plugin_id, error in failed.items():
            if isinstance(error, DependencyFailure):
                failed[plugin_id] = DependencyFailure(
                    _pin_reasons(plugin_id, verified[plugin_id], live, failed)
                )
        return verified, activation_order(live.values()), failed

    def _problems(self, state: dict, cache: dict) -> dict[tuple, Exception]:
        verified, _, failed = self._resolve(state, cache)
        # A failure is known only for the same package bytes, so a new version
        # that fails the same way is still refused. Broken pins count one by one:
        # mending one is no new failure, breaking another one is.
        problems = {
            (
                "plugin",
                plugin_id,
                state["plugins"][plugin_id]["packageSha256"],
                type(error).__name__,
                reason,
            ): error
            for plugin_id, error in failed.items()
            for reason in getattr(error, "reasons", (str(error),))
        }
        for kind, plugin_id in state.get("appearance", {}).items():
            if plugin_id is not None and (
                plugin_id not in verified
                or plugin_id in failed
                or not any(
                    appearance_kind(entry) == kind
                    for entry in verified[plugin_id].entries
                )
            ):
                problems[("appearance", kind, plugin_id)] = LifecycleError(
                    "appearance selection must reference an enabled contribution"
                )
        return problems

    def _preflight(self, after: dict, before: dict, target: str | None = None) -> None:
        """Refuse a desired state that adds a failure the current one does not have.

        Damage already on disk stays with its own package, so management can still
        disable, remove or replace it, and change other packages meanwhile. The
        package being approved must be able to run itself.
        """
        cache: dict = {}
        if target is not None:
            _, _, failed = self._resolve(after, cache)
            if target in failed:
                raise failed[target]
        # Each plan is compared with its own counterpart: the live plan with the
        # live one, a pending rollback with the current rollback.
        live = self._problems(before, cache)
        rollback = live
        if before.get("marketplaceTrial") is not None:
            rollback = self._problems(_rolled_back(before), cache)
            if after.get("marketplaceTrial") is None:
                # Ending the trial commits either side of it.
                live = live | rollback
        if before.get("setTrial") is not None:
            from .package_sets import restore_records

            previous = copy.deepcopy(before)
            restore_records(previous)
            live = live | self._problems(previous, cache)
        checks = [(after, live)]
        if after.get("marketplaceTrial") is not None:
            checks.append((_rolled_back(after), rollback))
        for state, known in checks:
            for problem, error in self._problems(state, cache).items():
                if problem not in known:
                    raise error

    def _drain_receipts(self) -> None:
        authority = self.local_publishers
        if authority is None or time.monotonic() < self._retry_after:
            return
        try:
            self._check_path(self._cleanup)
            if not self._cleanup.exists():
                return
            authority.load_pending(self._read(self._cleanup))
            before = len(authority.pending)
            for receipt_id in list(authority.pending)[:32]:
                authority.forget(receipt_id)
            if not authority.pending:
                self._cleanup.unlink()
            elif len(authority.pending) != before:
                atomic_write_json(self._cleanup, authority.pending)
            else:
                self._retry_after = time.monotonic() + 30
        except (OSError, ValueError, PlatformSecurityError):
            # A damaged preview cannot stop official packages from starting.
            authority.cleanup_unavailable = True
            self._retry_after = time.monotonic() + 30
            logger.warning("Local publisher receipt cleanup is unavailable")

    def _retire_superseded(self, old: dict, current: dict) -> None:
        if self.local_publishers is None:
            return
        authority = self.local_publishers
        self.read_decisions.prune(current)

        def records(state):
            yield from state["plugins"].items()
            yield from suspended(state)

        retained = {(pid, record["localPublisher"]["receiptId"])
                    for pid, record in records(current)
                    if "localPublisher" in record and not record["localPublisher"]["revoked"]}
        for pid, record in records(old):
            grant = record.get("localPublisher")
            if grant and not grant["revoked"] and (pid, grant["receiptId"]) not in retained:
                authority.retire(pid, record)
                authority.forget(grant["receiptId"])
                if grant["receiptId"] in authority.pending:
                    # Persist before the transaction journal is removed. A
                    # locked vault cannot delay revocation or resurrect a grant.
                    self._check_path(self._cleanup)
                    if authority.cleanup_unavailable:
                        raise LifecycleError("LOCAL_APPROVAL_UNAVAILABLE")
                    atomic_write_json(self._cleanup, authority.pending)
                    self._retry_after = time.monotonic() + 30

    def _recovery_plan(self, state: dict) -> dict:
        # Time and vault availability can change between the registry commit
        # and a restart. Check the recoverable plan with unavailable local
        # activations excluded. Never edit the recorded state or grant access.
        unavailable = {pid for pid, status in self.local_statuses(state).items() if status != "active"}
        if not unavailable:
            return state
        plan = copy.deepcopy(state)
        for pid in unavailable:
            plan["plugins"][pid]["enabled"] = False
        for kind, selected in plan.get("appearance", {}).items():
            if selected in unavailable:
                plan["appearance"][kind] = None
        return plan

    def _recover(self) -> None:
        if not self.journal.exists():
            return
        intent = self._read(self.journal)
        if (
            not isinstance(intent, dict)
            or set(intent) != {"schema", "before", "after"}
            or intent["schema"] != TRANSACTION_SCHEMA
        ):
            raise LifecycleError(
                "invalid lifecycle recovery journal; preserve it for recovery"
            )
        before, after = (
            self._validate(intent["before"]),
            self._validate(intent["after"]),
        )
        step = 1
        if after.get("setTrial"):
            from .package_sets import verify_transition

            step = verify_transition(before, after)
        if after["revision"] != before["revision"] + step:
            raise LifecycleError("invalid lifecycle transaction revision")
        current = self._state()
        if current == after:
            # A set interrupted during observation is always rolled back by
            # recover_local before startup. Missing target bytes must not
            # prevent us restoring a verified, still usable previous selection.
            if "setTrial" not in after:
                self._preflight(self._recovery_plan(after), self._recovery_plan(before))
            self._retire_superseded(before, after)
        elif current != before:
            raise LifecycleError(
                "recovery journal does not match current registry; manual recovery required"
            )
        else:
            self._retire_superseded(after, before)
        # Atomic registry replacement is the commit point. Before it, abort;
        # after it, preserve the committed desired state. Never replay imports.
        self.journal.unlink()
        _fsync_directory(self.root)

    def _commit(self, before: dict, after: dict, *, target: str | None = None) -> None:
        self._validate(after)
        self._preflight(after, before, target)
        if (
            len(canonical_dumps({"before": before, "after": after}).encode())
            > MAX_STATE_BYTES - 1024
        ):
            raise LifecycleError("lifecycle transaction exceeds its byte budget")
        atomic_write_json(
            self.journal,
            {"schema": TRANSACTION_SCHEMA, "before": before, "after": after},
        )
        atomic_write_json(self.registry, after)
        self._retire_superseded(before, after)
        self.journal.unlink()
        _fsync_directory(self.root)

    @staticmethod
    def _next(state: dict, expected_revision: int, *, settling=False) -> dict:
        if (state.get("localTrial") or state.get("setTrial")) and not settling:
            raise RevisionConflict("a local activation is under observation")
        if (
            not _safe_integer(expected_revision)
            or expected_revision != state["revision"]
        ):
            raise RevisionConflict(
                "registry changed since review; refresh before retrying"
            )
        if state["generation"] == MAX_SAFE_INTEGER:
            raise LifecycleError("activation generation budget exhausted")
        result = copy.deepcopy(state)
        result["revision"] += 1
        result["generation"] += 1
        return result

    def stage(
        self, source: Path | str, *, marketplace_digest: str | None = None,
        marketplace_publisher: dict[str, str] | None = None,
    ) -> VerifiedPackage:
        return self.stage_restoring(
            source, marketplace_digest=marketplace_digest,
            marketplace_publisher=marketplace_publisher,
        )[0]

    def stage_restoring(
        self, source: Path | str, *, marketplace_digest: str | None = None,
        marketplace_publisher: dict[str, str] | None = None,
        for_review: bool = False,
    ) -> tuple[VerifiedPackage, bool]:
        """stage(), and whether it wrote back the copy of an installed package.

        A package this build cannot activate is verified, for review_package(),
        but not kept: no record could ever free its retained space.
        """
        verified = verify_package(source)
        if marketplace_digest is not None and marketplace_digest != verified.sha256:
            raise LifecycleError("archive does not match its signed marketplace digest")
        # Compare the *independent* publisher from the authenticated index
        # with the signer in the bundle before recording any reservation.
        if (marketplace_publisher is None) != (marketplace_digest is None):
            raise LifecycleError("a marketplace reservation needs its signed release and publisher")
        local = for_review and marketplace_publisher is None and self._local_candidate(verified)
        if not local:
            self._admit(verified, marketplace=marketplace_publisher)
        if verified.manifest.host_api_version not in ACTIVATED_API_VERSIONS:
            return verified, False
        with self._locked() as before:
            if local:
                check_owner(verified, before)
            self.packages.mkdir(exist_ok=True)
            destination = self._archive(verified.sha256)
            staged = None
            if destination.exists():
                try:
                    staged = self._package(verified.sha256)
                except (OSError, ValueError) as exc:
                    # Reinstalling repairs a damaged copy (_archive refused links):
                    # the bytes that replace it were verified against this digest.
                    if not destination.is_file():
                        raise
                    logger.warning(
                        "Replacing damaged plugin package %s: %s",
                        destination.name,
                        exc,
                    )
            restored = False
            if staged is None:
                staged = self._stage_archive(source, verified, destination, before)
                restored = any(
                    record["packageSha256"] == staged.sha256
                    for record in before["plugins"].values()
                )
            if marketplace_digest is not None and marketplace_digest not in before.get(
                "marketplacePackages", []
            ):
                after = self._next(before, before["revision"])
                reserved = after.setdefault("marketplacePackages", [])
                reserved.append(marketplace_digest)
                reserved.sort()
                self._commit(before, after)
            return staged, restored

    def _admit_restore(self, state: dict, package: VerifiedPackage) -> None:
        """A reinstalled copy may bring its own package back, never stop a running one.

        A pending marketplace rollback is checked too: it commits without approval.
        """
        candidates = [state]
        if state.get("marketplaceTrial") is not None:
            candidates.append(_rolled_back(state))
        for candidate in candidates:
            if not any(
                record["enabled"] and record["packageSha256"] == package.sha256
                for record in candidate["plugins"].values()
            ):
                continue
            cache: dict = {}
            _, _, current = self._resolve(candidate, cache)
            cache[package.sha256] = package
            _, _, restored = self._resolve(candidate, cache)
            stopped = sorted(restored.keys() - current.keys())
            if stopped:
                raise LifecycleError(
                    f"restoring this package would stop {', '.join(stopped)} "
                    f"({restored[stopped[0]]}); disable {package.manifest.id} first"
                )

    def _stage_archive(self, source, verified, destination, state):
        retained_bytes = retained_count = 0
        for existing in self.packages.iterdir():
            self._check_path(existing)
            if not existing.is_file():
                raise LifecycleError("package store contains a non-file artifact")
            if existing == destination:
                continue  # a damaged copy that these bytes replace
            retained_count += 1
            retained_bytes += existing.stat().st_size
            if (
                retained_count >= MAX_RETAINED_PACKAGES
                or retained_bytes + verified.size > MAX_RETAINED_PACKAGE_BYTES
            ):
                raise LifecycleError(
                    "retained package budget exhausted; no archives were removed"
                )
        if verified.size > MAX_RETAINED_PACKAGE_BYTES:
            raise LifecycleError("package exceeds the retained byte budget")
        descriptor, temporary = tempfile.mkstemp(
            prefix=".stage-", suffix=".cspkg", dir=self.packages
        )
        temporary = Path(temporary)
        try:
            with (
                os.fdopen(descriptor, "wb") as output,
                Path(source).open("rb") as incoming,
            ):
                size = 0
                while block := incoming.read(CHUNK):
                    size += len(block)
                    if size > MAX_PACKAGE_BYTES:
                        raise LifecycleError("staged input grew beyond its byte budget")
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
            # Source replacement/modification between inspect and copy cannot
            # change the bytes recorded under the reviewed digest.
            staged = verify_package(temporary)
            if staged.sha256 != verified.sha256:
                raise LifecycleError("package changed while staging; inspect it again")
            # Restoring an enabled package's missing or damaged copy needs no new
            # approval, so it must not change what else can run.
            self._admit_restore(state, staged)
            os.replace(temporary, destination)
            _fsync_directory(self.packages)
        finally:
            temporary.unlink(missing_ok=True)
        return staged

    def installed_metadata(self, record: dict) -> tuple[dict, str | None]:
        """Catalog disabled and blocked installations without treating them as activatable."""
        with self._locked():
            package = self._package(record["packageSha256"])
            try:
                self._admit(package, record=record)
            except LifecycleError as exc:
                return package.manifest.to_wire(), str(exc)
            return package.manifest.to_wire(), None

    def review(self, digest: str) -> dict:
        with self._locked() as state:
            return self._review(self._package(digest), state)

    def archive_action(self, body, *, pending=None):
        with self._locked() as state:
            if not body:
                return self.archives.preview(self, state, pending)
            if (set(body) == {"history", "revision"} and isinstance(body["history"], str)
                    and _safe_integer(body["revision"])):
                return self.archives.history(self, state, body["history"], body["revision"])
            if set(body) == {"release"} and isinstance(body["release"], str):
                self.archives.release(body["release"])
                return {}
            if (set(body) == {"token", "digest"} and isinstance(body["token"], str)
                    and _sha256(body["digest"])):
                return self.archives.remove(self, state, body["token"], body["digest"], pending)
            if (set(body) == {"token", "digests"} and isinstance(body["token"], str)
                    and isinstance(body["digests"], list) and 1 <= len(body["digests"]) <= 256
                    and all(_sha256(value) for value in body["digests"])):
                return self.archives.remove_selection(self, state, body["token"], body["digests"], pending)
            raise LifecycleError("Invalid archive request")

    def review_package(self, package: VerifiedPackage, *, reserve=False) -> dict:
        """The review of verified package bytes, kept in the store or not."""
        with self._locked() as state:
            review = self._review(package, state)
            if reserve and package.manifest.host_api_version in ACTIVATED_API_VERSIONS:
                review["lease"] = self.archives.reserve(package.sha256)
            return review

    def _review(self, package: VerifiedPackage, state: dict) -> dict:
        capabilities = grants.review(package.manifest)
        review = package.review()
        if package.manifest.requires or package.manifest.optional:
            review["compatibility"] = package.manifest.compatibility()
        try:
            if error := package.manifest.missing_capabilities():
                raise LifecycleError(error)
            if package.sha256 in state.get("marketplacePackages", []):
                raise LifecycleError("marketplace-owned plugins require marketplace approval")
            if self._local_candidate(package):
                local = self.local_publishers.review(package, state)
                review["localReview"] = local
                if local["requiresFingerprint"]:
                    # Never offer a copy button or prefill with a value learned
                    # from the archive. The installer supplies the independent ID.
                    review.pop("publisherKeyId", None)
                if local["scopeChanged"]:
                    prior = state["plugins"][package.manifest.id]
                    previous = self._verified(prior["packageSha256"], {})
                    if not isinstance(previous, Exception):
                        local["previousManifest"] = previous.manifest.to_wire()
            else:
                self._admit(package)
                if "localPublisher" in state["plugins"].get(package.manifest.id, {}):
                    raise LifecycleError("LOCAL_OWNER_CONFLICT")
                review["publisherVerified"] = package.signer_id is not None
                if package.signer_id is None:
                    review["development"] = True
            if package.manifest.host_api_version in ACTIVATED_API_VERSIONS:
                from .preflight import validate_data

                validate_data(self._archive(package.sha256), package)
        except (ValueError, zipfile.BadZipFile, OSError) as exc:
            review["activationBlocked"] = str(exc)
        return {
            **review,
            **({"capabilities": capabilities} if capabilities is not None else {}),
            "registryRevision": state["revision"],
        }

    def snapshot(self) -> dict:
        with self._locked() as state:
            return {**copy.deepcopy(state), "executorsAttached": False}

    @contextmanager
    def locked_snapshot(self):
        """Fence a local exercise transaction against concurrent disable or revocation.

        The lifecycle owner holds its runtime lock first. Callers may only take
        the isolated exercise ledger lock next, never reenter this store.
        """
        with self._locked() as state:
            yield copy.deepcopy(state)

    def execution_plan(
        self,
    ) -> tuple[
        int, tuple[tuple[Manifest, ActivationIdentity], ...], dict[str, str]
    ]:
        """One verified snapshot for every executor, ordered by dependency.

        Enabled packages that cannot run are left out, each with its reason.
        """
        with self._locked() as state:
            _, order, failed = self._resolve(state)
            return (
                state["revision"],
                tuple(
                    (
                        manifest,
                        ActivationIdentity(
                            manifest.id,
                            manifest.version,
                            state["plugins"][manifest.id]["packageSha256"],
                            state["plugins"][manifest.id]["generation"],
                        ),
                    )
                    for manifest in order
                ),
                {plugin_id: str(error) for plugin_id, error in failed.items()},
            )

    def materialize(self, digest: str, *, expected_local=None) -> tuple[Path, dict[str, str]]:
        """Create a private, complete execution tree from verified bytes, never extractall."""
        with self._locked() as state:
            verified = self._package(digest)
            record = state["plugins"].get(verified.manifest.id)
            if record is None or record["packageSha256"] != digest:
                record = {}
            if expected_local is not None and record.get("localPublisher") != expected_local:
                raise RevisionConflict("LOCAL_REVIEW_CHANGED")
            if "localPublisher" in record and not record["enabled"]:
                raise LifecycleError("LOCAL_APPROVAL_INACTIVE")
            self._admit(verified, record=record)
            runs = self.root / "runs"
            self._check_path(runs)
            runs.mkdir(exist_ok=True)
            # What remove_interrupted_runs had to keep stays inert and counts here.
            retained = 0
            for count, path in enumerate(runs.rglob("*"), 1):
                self._check_path(path)
                if count > 16384:
                    raise LifecycleError("execution tree path budget exhausted")
                if path.is_file():
                    retained += path.stat().st_size
            if retained + verified.size > MAX_RETAINED_PACKAGE_BYTES:
                raise LifecycleError("execution tree budget exhausted")
            root = runs / f"{verified.sha256[7:23]}-{uuid.uuid4().hex[:16]}"
            root.mkdir()
            try:
                with zipfile.ZipFile(self._archive(digest)) as archive:
                    # Use the signed file table from verification, never a
                    # fresh descriptor read after reopening the archive.
                    files = {}
                    for name, expected in verified.files.items():
                        target = root / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        actual, size = hashlib.sha256(), 0
                        with archive.open(name) as source, target.open("xb") as output:
                            while block := source.read(CHUNK):
                                size += len(block)
                                if size > expected["size"]:
                                    raise LifecycleError(
                                        "execution asset grew while materializing"
                                    )
                                actual.update(block)
                                output.write(block)
                        if (
                            size != expected["size"]
                            or "sha256:" + actual.hexdigest() != expected["sha256"]
                        ):
                            raise LifecycleError("execution asset digest mismatch")
                        files[name] = actual.hexdigest()
                return root, files
            except BaseException:
                shutil.rmtree(root)
                raise

    def private_directory(
        self, plugin_id: str, *, migration_generation: int | None = None, isolation_id: str | None = None
    ) -> Path:
        identifier(plugin_id, "pluginId")
        path = self.root / "private" / plugin_id
        if isolation_id is not None:
            if migration_generation is not None or not re.fullmatch("[0-9a-f]{32}", isolation_id):
                raise LifecycleError("invalid local storage identity")
            path = self.root / "local-private" / isolation_id
        if migration_generation is not None:
            if not _safe_integer(migration_generation, minimum=1):
                raise LifecycleError("invalid private storage generation")
            path = (
                self.root
                / "marketplace-private"
                / plugin_id
                / str(migration_generation)
            )
        self._check_path(path)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _unchanged(self, target: Path, expected: str) -> bool:
        self._check_path(target)
        if not target.is_file():
            return False
        digest = hashlib.sha256()
        with target.open("rb") as content:
            while block := content.read(CHUNK):
                digest.update(block)
        return digest.hexdigest() == expected

    def release_materialization(self, root: Path, files: dict[str, str]) -> None:
        """Remove unchanged pinned code, preserving user-created or modified files."""
        if root.parent != self.root / "runs" or is_link(root):
            raise LifecycleError("not an owned execution tree")
        for name, expected in files.items():
            target = root / name
            if self._unchanged(target, expected):
                target.unlink()
        for path in sorted(
            {(root / name).parent for name in files},
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            while path.is_relative_to(root):
                try:
                    path.rmdir()
                except OSError:
                    break
                path = path.parent

    def run_trees(self) -> list[Path]:
        runs = self.root / "runs"
        self._check_path(runs)
        return list(runs.iterdir()) if runs.is_dir() else []

    def remove_interrupted_runs(self, trees: list[Path]) -> None:
        """Remove the package code in trees that killed backends left behind.

        List the trees under the execution lock, before the first materialize.
        Files that differ from the tree's package are kept, as on a normal stop.
        A tree whose package is unknown is kept whole.
        """
        if not trees:
            return
        contents: dict[Path, dict[str, str] | None] = {}

        def files(archive: Path) -> dict[str, str] | None:
            if archive not in contents:
                try:
                    digest = self._package("sha256:" + archive.stem).sha256
                    with zipfile.ZipFile(self._archive(digest)) as package:
                        entries = loads_strict(package.read("bundle.json"))["files"]
                    contents[archive] = {
                        name: entry["sha256"].removeprefix("sha256:")
                        for name, entry in entries.items()
                    }
                except (OSError, ValueError) as exc:
                    logger.warning("Skipped plugin package %s: %s", archive.name, exc)
                    contents[archive] = None
            return contents[archive]

        with self._locked():
            for root in trees:
                try:
                    if named := _RUN.fullmatch(root.name):
                        archives = self.packages.glob(named[1] + "*.cspkg")
                        found = [item for path in archives if (item := files(path))]
                    else:
                        found = self._packages_by_manifest(root, files)
                    if len(found) == 1:
                        self.release_materialization(root, found[0])
                except (OSError, LifecycleError) as exc:
                    logger.warning("Kept interrupted plugin run %s: %s", root.name, exc)

    def _packages_by_manifest(self, root: Path, files) -> list[dict[str, str]]:
        """Identify a tree from a version that did not name trees after packages."""
        manifest = root / "manifest.json"
        self._check_path(manifest)
        if not manifest.is_file():
            return []
        with manifest.open("rb") as stream:
            digest = hashlib.sha256(stream.read(MAX_MANIFEST_BYTES + 1)).hexdigest()
        found = []
        for path in self.packages.glob("*.cspkg"):
            item = files(path)
            # Repacked archives can hold the same files.
            if item and item["manifest.json"] == digest and item not in found:
                found.append(item)
        if len(found) < 2:
            return found
        # Builds can share a manifest. The tree's own build is complete in it.
        return [
            item
            for item in found
            if all(self._unchanged(root / name, item[name]) for name in item)
        ]

    def activate(
        self, digest: str, *, expected_revision: int, acknowledgement: str,
        local_decision: str | None = None, fingerprint: str | None = None,
        observe_local: bool = False, preflight_data: bool = False,
    ) -> dict:
        with self._locked() as before:
            after = self._next(before, expected_revision)
            manifest = self._activate_into(
                before, after, digest, acknowledgement=acknowledgement,
                local_decision=local_decision, fingerprint=fingerprint,
                preflight_data=preflight_data, observe_local=observe_local,
            )
            try:
                self._commit(before, after, target=manifest.id)
            except BaseException:
                # The journal chooses which side survives if a write was interrupted.
                if local_decision is not None and not self.journal.exists() and self._state() == before:
                    self._retire_superseded(after, before)
                raise
            return copy.deepcopy(after)

    def _activate_into(self, before, after, digest, *, acknowledgement, local_decision,
                       fingerprint, preflight_data=True, observe_local=False):
        """Mutate a private candidate state only. The caller owns commit and receipt cleanup."""
        package = self._package(digest)
        manifest = package.manifest
        if acknowledgement != grants.acknowledgement(manifest, digest):
            raise LifecycleError(
                "explicit approval must match reviewed package bytes, trust and capabilities"
            )
        if (
            digest in before.get("marketplacePackages", [])
            or "marketplace" in before["plugins"].get(manifest.id, {})
            or manifest.id in before.get("marketplaceMigrations", {})
        ):
            raise LifecycleError(
                "marketplace-owned plugins require marketplace approval"
            )
        prior = before["plugins"].get(manifest.id)
        if local_decision is not None:
            if not self._local_candidate(package):
                raise LifecycleError("LOCAL_PREVIEW_DISABLED")
        else:
            self._admit(package)
            if fingerprint is not None or (prior and "localPublisher" in prior):
                raise LifecycleError("LOCAL_OWNER_CONFLICT")
        if package.signer_id is None and prior and not prior.get("development"):
            raise LifecycleError("development packages cannot replace installed plugins")
        if preflight_data or local_decision is not None:
            from .preflight import validate_data

            validate_data(self._archive(digest), package)
        if (observe_local and local_decision is not None and prior and prior["enabled"]
                and prior["packageSha256"] != digest
                and self.local_publishers.status(manifest.id, prior) == "active"):
            after["localTrial"] = {
                "pluginId": manifest.id, "previous": prior,
                "appearance": [k for k, pid in before.get("appearance", {}).items() if pid == manifest.id],
            }
        self._set_active(after, manifest, digest)
        if package.signer_id is None:
            after["plugins"][manifest.id]["development"] = True
        if local_decision is not None:
            try:
                self.local_publishers.issue(
                    package, before, after["plugins"][manifest.id],
                    decision=local_decision, fingerprint=fingerprint,
                )
            except SignatureError as exc:
                raise LifecycleError(str(exc)) from exc
        return manifest

    @staticmethod
    def _set_active(
        after: dict, manifest: Manifest, digest: str, *, marketplace=None
    ) -> None:
        if error := manifest.missing_capabilities():
            raise LifecycleError(error)
        if manifest.host_api_version not in ACTIVATED_API_VERSIONS:
            raise LifecycleError(
                f"this version cannot run hostApiVersion {manifest.host_api_version} "
                "plugin packages yet"
            )
        previous = after["plugins"].get(manifest.id)
        history = (
            []
            if previous is None
            else list(dict.fromkeys([previous["packageSha256"], *previous["history"]]))
        )
        record = {
            "packageSha256": digest,
            "version": manifest.version,
            "trust": manifest.trust,
            "enabled": True,
            "generation": after["generation"],
            "history": [item for item in history if item != digest][:8],
        }
        if marketplace is not None:
            record["marketplace"] = copy.deepcopy(marketplace)
        after["plugins"][manifest.id] = record
        for kind, selected in after.get("appearance", {}).items():
            if selected == manifest.id and not any(
                appearance_kind(entry) == kind for entry in manifest.entries
            ):
                if marketplace is not None:
                    raise LifecycleError(
                        "marketplace trial must preserve selected appearance"
                    )
                after["appearance"][kind] = None

    def finish_local(self, pid, generation, *, healthy):
        with self._locked() as before:
            trial = before.get("localTrial")
            if (not trial or trial["pluginId"] != pid
                    or before["plugins"][pid]["generation"] != generation):
                raise RevisionConflict("local observation changed")
            after = self._next(before, before["revision"], settling=True)
            previous = after.pop("localTrial")["previous"]
            if not healthy:
                # Resume the exact suspended approval, never extend or regrant it.
                # All execution instances are fresh after reconcile.
                after["plugins"][pid] = previous
                try:
                    self._admit(self._package(previous["packageSha256"]), record=previous)
                except (OSError, ValueError):
                    previous["enabled"] = False
                for kind in trial["appearance"]:
                    after["appearance"][kind] = pid if previous["enabled"] else None
            self._commit(before, after)
            return after

    def recover_local(self):
        state = self.snapshot()
        if state.get("setTrial"):
            from .package_sets import finish

            finish(self, state["revision"], healthy=False)
        if trial := state.get("localTrial"):
            pid = trial["pluginId"]
            self.finish_local(pid, state["plugins"][pid]["generation"], healthy=False)

    def begin_marketplace(
        self,
        digest: str,
        grant: dict,
        *,
        previous_generation: int | None,
        migration: dict | None = None,
    ) -> int:
        """Commit a reviewed release and its rollback target in the same transaction."""
        with self._locked() as before:
            if before.get("marketplaceTrial") is not None:
                raise RevisionConflict(
                    "a marketplace activation is already under observation"
                )
            if digest not in before.get("marketplacePackages", []):
                raise LifecycleError("marketplace package has not been staged")
            package = self._package(digest)
            self._admit(package, marketplace=grant)
            manifest = package.manifest
            previous = before["plugins"].get(manifest.id)
            if previous_generation != (previous and previous["generation"]):
                raise RevisionConflict("marketplace activation changed since review")
            if not market_access.valid_owner(grant) or not market_access.bound(manifest, grant):
                raise LifecycleError("marketplace scopes changed since review")
            if previous is not None and any(
                previous.get("marketplace", {}).get(key) != grant[key]
                for key in MARKETPLACE_OWNER_FIELDS
            ):
                raise LifecycleError(
                    "marketplace cannot take over a different activation owner"
                )
            after = self._next(before, before["revision"])
            migrations = after.get("marketplaceMigrations", {})
            existing = migrations.get(manifest.id)
            if existing is not None and any(
                existing[key] != grant[key] for key in MARKETPLACE_OWNER_FIELDS
            ):
                raise LifecycleError(
                    "migration storage belongs to a different publisher"
                )
            if existing is not None and not existing["complete"] and migration is None:
                raise RevisionConflict("previous marketplace migration has not settled")
            if migration is not None:
                if previous is not None or (
                    existing is not None
                    and (
                        existing["complete"]
                        or any(
                            existing.get(key) != value
                            for key, value in migration.items()
                        )
                    )
                ):
                    raise RevisionConflict("marketplace migration has already begun")
                after.setdefault("marketplaceMigrations", {})[manifest.id] = {
                    **migration,
                    **{key: grant[key] for key in MARKETPLACE_OWNER_FIELDS},
                    "generation": after["generation"],
                    "complete": False,
                }
            self._set_active(after, manifest, digest, marketplace=grant)
            after["marketplaceTrial"] = {"pluginId": manifest.id, "previous": previous}
            self._commit(before, after, target=manifest.id)
            return after["generation"]

    @staticmethod
    def _restore_marketplace(state: dict) -> None:
        trial = state.pop("marketplaceTrial")
        plugin_id, previous = trial["pluginId"], trial["previous"]
        if previous is None:
            del state["plugins"][plugin_id]
        else:
            state["plugins"][plugin_id] = {
                **previous,
                "generation": state["generation"],
            }
        if previous is None or not previous["enabled"]:
            for kind, selected in state.get("appearance", {}).items():
                if selected == plugin_id:
                    state["appearance"][kind] = None

    def finish_marketplace(
        self, plugin_id: str, generation: int, *, healthy: bool
    ) -> bool:
        with self._locked() as before:
            if (before.get("marketplaceTrial") or {}).get(
                "pluginId"
            ) != plugin_id or before["plugins"][plugin_id]["generation"] != generation:
                return False
            after = self._next(before, before["revision"])
            if healthy:
                del after["marketplaceTrial"]
                migration = after.get("marketplaceMigrations", {}).get(plugin_id)
                if migration is not None:
                    migration["complete"] = True
            else:
                self._restore_marketplace(after)
            self._commit(before, after)
            return True

    def recover_marketplace(self) -> None:
        state = self.snapshot()
        if trial := state.get("marketplaceTrial"):
            plugin_id = trial["pluginId"]
            self.finish_marketplace(
                plugin_id, state["plugins"][plugin_id]["generation"], healthy=False
            )

    def release_marketplace_migration(
        self, plugin_id: str, *, expected_revision: int, migration_generation: int
    ) -> None:
        """Release the old owner only after the unified activation has stopped."""
        with self._locked() as before:
            after = self._next(before, expected_revision)
            migration = after.get("marketplaceMigrations", {}).get(plugin_id)
            if (
                migration is None
                or migration["generation"] != migration_generation
                or after["plugins"].get(plugin_id, {}).get("enabled")
            ):
                raise RevisionConflict("marketplace migration rollback target changed")
            after["plugins"].pop(plugin_id, None)
            del after["marketplaceMigrations"][plugin_id]
            self._commit(before, after)

    def select_appearance(
        self, kind: str, plugin_id: str | None, *, expected_revision: int
    ) -> dict:
        if kind not in APPEARANCE_KINDS:
            raise LifecycleError("unsupported appearance kind")
        if plugin_id is not None:
            identifier(plugin_id, "pluginId")
        with self._locked() as before:
            after = self._next(before, expected_revision)
            if plugin_id is not None and not after["plugins"].get(plugin_id, {}).get(
                "enabled"
            ):
                raise LifecycleError("appearance provider must be enabled")
            trial = after.get("marketplaceTrial")
            if trial and plugin_id == trial["pluginId"]:
                raise LifecycleError(
                    "marketplace appearance must pass health observation first"
                )
            after.setdefault("appearance", {})[kind] = plugin_id
            self._commit(before, after)
            return copy.deepcopy(after)

    def disable(self, plugin_id: str, *, expected_revision: int) -> dict:
        return self._remove(plugin_id, expected_revision, uninstall=False)

    def recover_disable(self, plugin_id: str) -> tuple[str, ...]:
        """Disable an explicit recovery target and its enabled dependents atomically."""
        identifier(plugin_id, "pluginId")
        with self._locked() as before:
            record = before["plugins"].get(plugin_id)
            if record is None:
                raise LifecycleError("plugin is not installed")
            if not record["enabled"]:
                return ()
            cache: dict = {}
            dependencies = {}
            for key, other in before["plugins"].items():
                if other["enabled"] and key != plugin_id:
                    package = self._verified(other["packageSha256"], cache)
                    # An unreadable package cannot run either way; it stays as is.
                    if not isinstance(package, Exception):
                        dependencies[key] = package.manifest.dependencies
            disabled = {plugin_id}
            while True:
                more = {
                    key
                    for key, deps in dependencies.items()
                    if key not in disabled and any(dep in disabled for dep, _ in deps)
                }
                if not more:
                    break
                disabled.update(more)
            after = self._next(before, before["revision"])
            if (after.get("marketplaceTrial") or {}).get("pluginId") in disabled:
                del after["marketplaceTrial"]
            for key in disabled:
                after["plugins"][key]["enabled"] = False
            # The disabled flag revokes every dependent. Each later activation
            # allocates a fresh generation through the normal approval flow.
            after["plugins"][plugin_id]["generation"] = after["generation"]
            for kind, selected in after.get("appearance", {}).items():
                if selected in disabled:
                    after["appearance"][kind] = None
            self._commit(before, after)
            return tuple(sorted(disabled))

    def uninstall(self, plugin_id: str, *, expected_revision: int) -> dict:
        return self._remove(plugin_id, expected_revision, uninstall=True)

    def revoke_local(self, plugin_id: str, *, expected_revision: int) -> dict:
        return self._remove(plugin_id, expected_revision, uninstall=False, revoke=True)

    def _remove(
        self, plugin_id: str, expected_revision: int, *, uninstall: bool, revoke: bool = False
    ) -> dict:
        identifier(plugin_id, "pluginId")
        with self._locked() as before:
            local = (before.get("localTrial") or {}).get("pluginId") == plugin_id
            member = plugin_id in before.get("setTrial", {}).get("previous", {})
            after = self._next(before, expected_revision, settling=local or member)
            if local:
                del after["localTrial"]
            if member:
                from .package_sets import restore_records

                restore_records(after)
                if plugin_id not in after["plugins"]:
                    self._commit(before, after)
                    return copy.deepcopy(after)
            if plugin_id not in after["plugins"]:
                raise LifecycleError("plugin is not installed")
            if uninstall and "localPublisher" in after["plugins"][plugin_id] and self.local_publishers is None:
                # The matching profile owns the off-disk approval and must retire it.
                raise LifecycleError("LOCAL_PREVIEW_DISABLED")
            if revoke:
                grant = after["plugins"][plugin_id].get("localPublisher")
                if grant is None or self.local_publishers is None:
                    raise LifecycleError("LOCAL_APPROVAL_INVALID")
                grant["revoked"] = True
            if (after.get("marketplaceTrial") or {}).get("pluginId") == plugin_id:
                if plugin_id in after.get("marketplaceMigrations", {}):
                    raise RevisionConflict("marketplace migration is under observation")
                del after["marketplaceTrial"]
            if uninstall:
                del after["plugins"][plugin_id]
            else:
                after["plugins"][plugin_id]["enabled"] = False
                after["plugins"][plugin_id]["generation"] = after["generation"]
            for kind, selected in after.get("appearance", {}).items():
                if selected == plugin_id:
                    after["appearance"][kind] = None
            self._commit(before, after)
            return copy.deepcopy(after)

    def identity(self, plugin_id: str) -> ActivationIdentity | None:
        with self._locked() as state:
            record = state["plugins"].get(plugin_id)
            if record is None or not record["enabled"]:
                return None
            _, _, failed = self._resolve(state)
            if plugin_id in failed:
                raise failed[plugin_id]
            return ActivationIdentity(
                plugin_id,
                record["version"],
                record["packageSha256"],
                record["generation"],
            )


def _rolled_back(state: dict) -> dict:
    rollback = copy.deepcopy(state)
    PackageStore._restore_marketplace(rollback)
    return rollback


def _plan_failures(
    live: dict[str, Manifest], failed: dict[str, Exception]
) -> dict[str, ValueError]:
    """One round of what in the live set cannot run: activation_order's rules,
    then the entry budget every executor shares."""
    more: dict[str, ValueError] = {}
    for plugin_id, manifest in live.items():
        if reasons := _pin_reasons(plugin_id, manifest, live, failed):
            more[plugin_id] = DependencyFailure(reasons)
    if more:
        return more
    # Only a package repaired outside the store can bring these into a stored set.
    stack: list[str] = []
    done: set[str] = set()

    def visit(plugin_id: str) -> None:
        stack.append(plugin_id)
        for dep_id in activation_edges(live[plugin_id], live):
            if dep_id in stack:
                for member in stack[stack.index(dep_id) :]:
                    more.setdefault(
                        member, PlanError(f"dependency cycle includes {dep_id}")
                    )
            elif dep_id not in done:
                visit(dep_id)
        stack.pop()
        done.add(plugin_id)

    for plugin_id in sorted(live):
        if plugin_id not in done:
            visit(plugin_id)
    if more:
        return more
    # One pass in dependency order: providers come before their dependants, and
    # a package is admitted only if both its startup targets and its entries
    # fit, so one that cannot run never takes what another one needs.
    claims: dict[str, str] = {}
    rejected: set[str] = set()
    total = 0
    for manifest in _dependency_order(live):
        plugin_id = manifest.id
        if any(dep_id in rejected for dep_id, _ in manifest.dependencies):
            # Fails next round as a dependant; it takes nothing meanwhile.
            rejected.add(plugin_id)
            continue
        owned: dict[str, str] = {}
        for entry in manifest.entries:
            for target in entry.startup:
                owner = claims.get(target) or owned.get(target)
                if owner is not None and plugin_id not in more:
                    more[plugin_id] = PlanError(
                        f"startup target {target} claimed by {owner} "
                        f"and {plugin_id}/{entry.id}"
                    )
                owned[target] = f"{plugin_id}/{entry.id}"
        if plugin_id not in more and total + len(manifest.entries) > MAX_PLAN_ENTRIES:
            more[plugin_id] = LifecycleError(
                f"active execution plan exceeds {MAX_PLAN_ENTRIES} entries"
            )
        if plugin_id in more:
            rejected.add(plugin_id)
        else:
            claims.update(owned)
            total += len(manifest.entries)
    return more


def _dependency_order(live: dict[str, Manifest]) -> list[Manifest]:
    """activation_order's order for a set already free of missing pins and cycles."""
    order: list[Manifest] = []
    seen: set[str] = set()

    def visit(plugin_id: str) -> None:
        if plugin_id not in seen:
            seen.add(plugin_id)
            for dep_id in activation_edges(live[plugin_id], live):
                visit(dep_id)
            order.append(live[plugin_id])

    for plugin_id in sorted(live):
        visit(plugin_id)
    return order


def _pin_reasons(
    plugin_id: str,
    manifest: Manifest,
    live: dict[str, Manifest],
    failed: dict[str, Exception],
) -> list[str]:
    reasons = []
    for dep_id, required in manifest.dependencies:
        provider = live.get(dep_id)
        if dep_id in failed:
            reasons.append(
                f"{plugin_id} requires {dep_id}@{required}, which cannot run"
            )
        elif provider is None:
            reasons.append(
                f"{plugin_id} requires missing dependency {dep_id}@{required}"
            )
        elif provider.version != required:
            reasons.append(
                f"{plugin_id} requires {dep_id}@{required}, not {provider.version}"
            )
    return reasons
