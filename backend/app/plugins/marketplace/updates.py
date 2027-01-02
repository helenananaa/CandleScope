"""Opt-in updates for already approved, signed marketplace installations."""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime

from candlescope_plugin_sdk.platform_v2 import canonical_sha256

from app.host_credentials import CredentialVaultError, open_host_vault, vault_supported
from app.plugins.lifecycle.paths import is_link
from app.plugins.security.errors import PlatformSecurityError
from app.plugins.security.storage import atomic_write_json, read_json, security_lock

from .errors import MarketplaceError

logger = logging.getLogger(__name__)
INTERVAL = 6 * 3600
_RECEIPT_ERRORS = (OSError, ValueError, MarketplaceError, PlatformSecurityError, CredentialVaultError)
_STABLE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_TOKEN = re.compile("[a-f0-9]{32}")


def refuse(code="UPDATE_REVIEW_REQUIRED"):
    raise MarketplaceError("PLUGIN_MARKETPLACE_" + code, "marketplace update needs a current explicit approval")


def _stamp():
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _approved_scope(manifest):
    # Version is the only field a silent upgrade may change.
    spec = manifest.to_wire()
    del spec["version"]
    return canonical_sha256(spec)


def _permission(pid, record, root):
    return canonical_sha256({
        "schema": "candlescope.automatic-market-update/1",
        "pluginId": pid, "source": root.to_public_wire(), "owner": record["marketplace"],
        "version": record["version"], "package": record["packageSha256"],
        "generation": record["generation"],
    })


class AutomaticUpdates:
    def __init__(self, market):
        self.market = market
        self._vault = None
        self.directory = market.root / "marketplace-v1" / "updates"
        self._reviews = {}
        self._last = {}
        self._impact = {}
        self._running = asyncio.Lock()
        self._worker = None
        self._wake = asyncio.Event()
        self._stopping = False

    @property
    def vault(self):
        if self._vault is None:
            self._vault = open_host_vault(self.market.root, "plugin-market-updates")
        return self._vault

    def _path(self, pid):
        return self.directory / (canonical_sha256(pid).split(":")[1] + ".json")

    def _receipt(self, pid):
        path = self._path(pid)
        if is_link(self.directory) or is_link(self.directory.parent) or is_link(path):
            refuse("UPDATE_RECEIPT_INVALID")
        if not path.exists():
            return None
        pointer = read_json(path, "marketplace update receipt")
        if (not isinstance(pointer, dict) or set(pointer) != {"id", "permission"}
                or not isinstance(pointer["id"], str) or not _TOKEN.fullmatch(pointer["id"])):
            refuse("UPDATE_RECEIPT_INVALID")
        permission = pointer["permission"]
        if not isinstance(permission, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", permission):
            refuse("UPDATE_RECEIPT_INVALID")
        try:
            if self.vault.read(pointer["id"]) == canonical_sha256([pid, permission]):
                return pointer
        except CredentialVaultError as exc:
            if exc.code != "CREDENTIAL_NOT_FOUND":
                raise
        return None

    def _granted(self, pid, permission):
        receipt = self._receipt(pid)
        return receipt["id"] if receipt and receipt["permission"] == permission else None

    def retire_stale(self, plugin_id=None):
        """Discard superseded grants after cutover, never during a pending observation.

        Receipts are authenticated before deletion. A delayed cleanup must
        not erase a newer decision. Unavailable vaults can retry on startup.
        """
        if not self.market.unified:
            return
        try:
            if not self.directory.exists():
                return
            with security_lock(self.market.lock_path):
                state = self.market.unified.store.snapshot()
                trial = (state.get("marketplaceTrial") or {}).get("pluginId")
                for pid in [plugin_id] if plugin_id is not None else state["plugins"]:
                    if pid == trial:
                        continue
                    try:
                        existing = self._receipt(pid)
                        if not existing:
                            continue
                        record = state["plugins"].get(pid)
                        owner = record and record.get("marketplace")
                        if owner and record["enabled"]:
                            root = self.market.roots.get(owner["marketplaceId"])
                            if not root or existing["permission"] == _permission(pid, record, root):
                                continue
                        self.vault.delete(existing["id"])
                        self._path(pid).unlink(missing_ok=True)
                        self._reviews.pop(pid, None)
                    except _RECEIPT_ERRORS as exc:
                        # Cleanup is advisory. Never invalidate a completed rollback
                        # or make a second plugin depend on the first one's vault.
                        logger.warning("Could not retire stale plugin update receipt (%s)", type(exc).__name__)
        except _RECEIPT_ERRORS as exc:
            logger.warning("Update receipt cleanup unavailable (%s)", type(exc).__name__)

    def _write(self, pid, permission):
        previous = self._receipt(pid)
        receipt = uuid.uuid4().hex
        self.vault.store(receipt, canonical_sha256([pid, permission]))
        try:
            atomic_write_json(self._path(pid), {"id": receipt, "permission": permission})
        except BaseException:
            self.vault.delete(receipt)
            raise
        if previous:
            self.vault.delete(previous["id"])
        return receipt

    def _row(self, pid, record, state):
        owner = record.get("marketplace")
        root = owner and self.market.roots.get(owner["marketplaceId"])
        if not root or root.offline_only or not root.enabled:
            return None
        permission = _permission(pid, record, root)
        accessible = vault_supported() or self._vault is not None
        receipt = None
        problem = None if accessible else "vault"
        try:
            receipt = self._granted(pid, permission)
        except Exception:
            # A corrupt pointer or an unavailable vault cannot confer a grant.
            # Other plugins and manual review remain usable.
            problem = "vault"
            accessible = False
        nonce = self._reviews.setdefault(pid, uuid.uuid4().hex)
        review = canonical_sha256([nonce, permission, receipt, self.market._access_id])
        eligible = bool(accessible and record["enabled"] and self.market.enabled
                        and _STABLE.fullmatch(record["version"])
                        and not self.market.unified.safe_mode and self.market.unified.ready
                        and pid not in state.get("marketplaceMigrations", {})
                        and not state.get("marketplaceTrial") and self.market.unified_release_current(pid, record))
        outcome, checked = self._last.get(pid, ("idle", None))
        return {
            "pluginId": pid, "installedVersion": record["version"], "marketplaceId": root.marketplace_id,
            "publisherId": owner["publisherId"], "publisherKeyId": owner["publisherKeyId"],
            "reviewId": review, "available": eligible, "enabled": bool(receipt),
            "outcome": problem or outcome, "checkedAt": checked,
            **({"impact": self._impact[pid]} if pid in self._impact else {}),
        }

    def rows(self, state):
        if self.market.unified is None or not state:
            return []
        return [row for pid, record in sorted(state["plugins"].items())
                if (row := self._row(pid, record, state)) is not None]

    def change(self, pid, decision):
        with security_lock(self.market.lock_path):
            state = self.market.unified.store.snapshot()
            record = state["plugins"].get(pid)
            row = record and self._row(pid, record, state)
            enabled = decision.get("enabled")
            if (not row or decision.get("reviewId") != row["reviewId"] or type(enabled) is not bool
                    or row["enabled"] == enabled or (enabled and not row["available"])):
                refuse("UPDATE_CHANGED")
            permission = _permission(pid, record, self.market.roots[row["marketplaceId"]])
            try:
                if enabled:
                    self._write(pid, permission)
                else:
                    receipt = self._granted(pid, permission)
                    if not receipt:
                        refuse("UPDATE_CHANGED")
                    self.vault.delete(receipt)
                    self._path(pid).unlink(missing_ok=True)
            except CredentialVaultError as exc:
                raise MarketplaceError("PLUGIN_MARKETPLACE_UPDATE_VAULT", "update approval unavailable") from exc
            self._reviews.pop(pid, None)
            self._last.pop(pid, None)
            self._impact.pop(pid, None)
            return self._row(pid, record, state)

    def check_grant(self, pid, review):
        if self._stopping or not self.market.enabled:
            refuse("UPDATE_CHANGED")
        state = self.market.unified.store.snapshot()
        current = state["plugins"].get(pid)
        live = current and self._row(pid, current, state)
        if not live or not live["enabled"] or not live["available"] or live["reviewId"] != review:
            refuse("UPDATE_CHANGED")
        return current

    def validate(self, pid, review, release, manifest, existing):
        if existing and self.market._candidate_status(existing)["phase"] in (
            "verified-staged", "activation-staged", "observing",
        ):
            refuse("MANUAL_PENDING")
        current = self.check_grant(pid, review)
        active = self.market.unified.store._package(current["packageSha256"]).manifest
        index = self.market._current_indexes()[current["marketplace"]["marketplaceId"]]
        old = index.release_by_identity()[pid, current["version"]]
        if (_approved_scope(active) != _approved_scope(manifest)
                or old.license_expression != release.license_expression or old.dependencies != release.dependencies
                or getattr(release, "rollout_stage", "stable") != "stable"
                or getattr(old, "rollout_stage", "stable") != "stable"
                or old.__class__ is not release.__class__
                or not _STABLE.fullmatch(release.version)):
            refuse()
        # Runner/host availability, package signature and market owner have
        # already been checked by prepare, and are checked again before commit.

    def stage(self, pid, review, approval):
        current = self.check_grant(pid, review)
        if approval["previousGeneration"] != current["generation"] or approval.get("legacy"):
            refuse("UPDATE_CHANGED")
        self.market.apply(pid, expected_sha256=approval["packageSha256"])

    def advance(self, pid, review, generation):
        # Called under cutover_lock after successful observation only.
        # A crash before issuing this new receipt simply turns automatic updates off.
        with security_lock(self.market.lock_path):
            state = self.market.unified.store.snapshot()
            current = state["plugins"].get(pid)
            if not current or current["generation"] != generation or not current["enabled"]:
                refuse("UPDATE_CHANGED")
            root = self.market.roots[current["marketplace"]["marketplaceId"]]
            old = self._receipt(pid)
            if old is None:
                refuse("UPDATE_CHANGED")
            rid = old["id"]
            expected = canonical_sha256([self._reviews.get(pid), old["permission"], rid, self.market._access_id])
            if not rid or expected != review:
                refuse("UPDATE_CHANGED")
            self._write(pid, _permission(pid, current, root))
            self._reviews.pop(pid, None)

    async def check_impact(self, pid, version=None):
        from app.plugins.lifecycle.impact import change_impact

        runtime = self.market.unified
        if pid not in runtime.packages or pid in runtime.errors or not runtime.packages[pid]["coreReady"]:
            refuse()
        impact = await change_impact(runtime, pid, automatic_version=version)
        self._impact.pop(pid, None)
        if impact:
            self._impact[pid] = impact
            refuse()

    def _candidate(self, pid, review, *, inspect_only=False, expected_version=None):
        from .service import _version_key

        current = self.check_grant(pid, review)
        previous = self.market._candidate(self.market._state(), pid)
        if previous and self.market._candidate_status(previous)["phase"] in (
            "activation-staged", "verified-staged", "observing",
        ):
            refuse("MANUAL_PENDING")
        index, release, publisher = self.market._release(pid)
        grant = current["marketplace"]
        if (index.marketplace_id != grant["marketplaceId"] or publisher.key_id != grant["publisherKeyId"]
                or release.publisher_id != grant["publisherId"]):
            refuse()
        if _version_key(release.version) <= _version_key(current["version"]):
            return None
        if (not _STABLE.fullmatch(release.version) or release.version.split(".")[0] != current["version"].split(".")[0]
                or getattr(release, "rollout_stage", "stable") != "stable"):
            refuse()
        if inspect_only:
            return release.version
        if expected_version is not None and expected_version != release.version:
            refuse("UPDATE_CHANGED")
        return self.market.prepare(pid, version=release.version, automatic=review)["unifiedApproval"]

    def _enrolled(self):
        if not self.market.enabled or self.market.unified is None or not self.directory.exists():
            return []
        state = self.market.unified.store.snapshot()
        if not self.market.unified.ready or self.market.unified.safe_mode or state.get("marketplaceTrial"):
            return []
        return [row for row in self.rows(state) if row["enabled"] and state["plugins"][row["pluginId"]]["enabled"]]

    async def check(self, center):
        """One bounded check. Never race a user or another scheduled check."""
        from app.plugins.center.marketplace_activation import observe_unified_release

        if self._running.locked() or self._stopping:
            refuse("CHECK_BUSY")
        async with self._running:
            rows = await asyncio.to_thread(self._enrolled)
            roots = {}
            results = []
            for row in rows:
                pid, market_id, review = row["pluginId"], row["marketplaceId"], row["reviewId"]
                if self._stopping or not self.market.enabled:
                    break
                outcome = "failed"
                try:
                    if market_id not in roots:
                        roots[market_id] = False
                        refreshed = await asyncio.to_thread(self.market.refresh, market_id)
                        if refreshed.get("historyRemaining"):
                            roots[market_id] = "verifying"
                        else:
                            await asyncio.to_thread(self.market.enforce_trust_policy)
                            await self.market.unified.reconcile()
                            roots[market_id] = True
                    if roots[market_id] == "verifying":
                        outcome = "verifying"
                    elif not roots[market_id]:
                        outcome = "offline"
                    else:
                        version = await asyncio.to_thread(self._candidate, pid, review, inspect_only=True)
                        if version is None:
                            self._impact.pop(pid, None)
                            outcome = "current"
                        else:
                            await self.check_impact(pid, version)
                            approval = await asyncio.to_thread(self._candidate, pid, review, expected_version=version)
                            if approval is None:
                                refuse("UPDATE_CHANGED")
                            # Once a registry transition starts, let observation
                            # finish or compensate even on a UI disconnect.
                            task = asyncio.create_task(observe_unified_release(
                                center, pid, approval, automatic=review, automatic_version=version,
                            ))
                            try:
                                await asyncio.shield(task)
                            except asyncio.CancelledError:
                                await asyncio.gather(task, return_exceptions=True)
                                raise
                            outcome = "updated"
                except MarketplaceError as exc:
                    if exc.code == "PLUGIN_MARKETPLACE_HEALTH_ROLLBACK":
                        outcome = "rolled-back"
                    elif exc.code == "PLUGIN_MARKETPLACE_MANUAL_PENDING":
                        outcome = "pending"
                    elif exc.code in ("PLUGIN_MARKETPLACE_UPDATE_CHANGED", "PLUGIN_MARKETPLACE_UPDATE_REVIEW_REQUIRED",
                                      "PLUGIN_MARKETPLACE_MIGRATION_REQUIRED", "PLUGIN_MARKETPLACE_ACTIVATION_OWNED"):
                        outcome = "review"
                    elif not roots.get(market_id):
                        outcome = "offline"
                except Exception as exc:
                    # Do not expose vendor text, response bodies, or filesystem paths.
                    logger.warning("Marketplace update failed (%s)", type(exc).__name__)
                    if not roots.get(market_id):
                        outcome = "offline"
                self._last[pid] = outcome, _stamp()
                results.append({"pluginId": pid, "outcome": outcome})
            return {"results": results}

    def notify(self):
        self._wake.set()

    def start(self, center):
        if self._worker or not any(root.enabled and not root.offline_only for root in self.market.roots.values()):
            return
        self._stopping = False

        async def monitor():
            while not self._stopping:
                self._wake.clear()
                ready = self.market.unified is not None and self.market.unified.ready
                if ready and self.market.enabled:
                    try:
                        await self.check(center)
                    except Exception as exc:
                        logger.warning("Marketplace update check failed (%s)", type(exc).__name__)
                try:
                    await asyncio.wait_for(self._wake.wait(), INTERVAL if ready else 5)
                except TimeoutError:
                    pass

        self._worker = asyncio.create_task(monitor(), name="marketplace-approved-updates")

    async def stop(self):
        self._stopping = True
        self._wake.set()
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        # Any activation already inside the cutover is guaranteed to settle.
        async with self.market.cutover_lock:
            pass
