"""Per-installation approval for independently signed, restricted packages.

The isolated preview never adds keys to PluginTrust. A registry row alone
cannot grant anything. A separate host-vault receipt pins the user's decision.
"""
from __future__ import annotations

import re
import time
import uuid
from pathlib import Path

from candlescope_plugin_sdk.platform_v2 import canonical_sha256
from candlescope_plugin_sdk.unified.manifest import identifier

from app.host_credentials import CredentialVaultError, open_host_vault

from ..signatures import KEY_ID, SignatureError
from ..trust import version_key

PERIOD_DAYS = 30
PERIOD_MS = PERIOD_DAYS * 86_400_000
_TOKEN = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _matches(pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def validate_record(record: dict) -> None:
    grant = record["localPublisher"]
    if (not isinstance(grant, dict)
            or set(grant) != {"publisherId", "publisherKeyId", "scopeSha256", "issuedAtMs",
                              "expiresAtMs", "receiptId", "isolationId", "revoked", "generation"}
            or record["trust"] != "restricted" or "marketplace" in record or "development" in record
            or type(grant["revoked"]) is not bool
            or (grant["revoked"] and record["enabled"])
            or not _matches(KEY_ID, grant["publisherKeyId"])
            or not _matches(_DIGEST, grant["scopeSha256"])
            or any(not _matches(_TOKEN, grant[key]) for key in ("receiptId", "isolationId"))
            or any(type(grant[key]) is not int or not 0 < grant[key] <= 2**53 - 1
                   for key in ("issuedAtMs", "expiresAtMs", "generation"))
            or grant["generation"] > record["generation"]
            or (record["enabled"] and grant["generation"] != record["generation"])
            or grant["expiresAtMs"] - grant["issuedAtMs"] != PERIOD_MS):
        raise SignatureError("LOCAL_APPROVAL_INVALID")
    identifier(grant["publisherId"], "local publisher")


def _scope(manifest) -> str:
    # Include credential injection destinations, contributions, entry runtimes
    # and input limits. Comparing just the set of permission names is unsafe.
    wire = manifest.to_wire()
    return canonical_sha256({key: value for key, value in wire.items() if key not in ("version", "name")})


def _receipt(plugin_id: str, record: dict) -> str:
    return canonical_sha256({
        "schema": "candlescope.local-approval/1", "pluginId": plugin_id,
        "digest": record["packageSha256"], "version": record["version"],
        "approval": record["localPublisher"],
    })


def check_owner(package, state: dict) -> dict | None:
    pid = package.manifest.id
    prior = state["plugins"].get(pid)
    if (package.sha256 in state.get("marketplacePackages", [])
            or pid in state.get("marketplaceMigrations", {})
            or (prior and prior.get("localPublisher", {}).get("publisherId") != package.publisher_id)):
        raise SignatureError("LOCAL_OWNER_CONFLICT")
    return prior


class LocalPublishers:
    """One preview profile. Only the authenticated store operation issues a receipt."""

    def __init__(self, root: Path, *, vault=None, clock_ms=None, monotonic=time.monotonic):
        self.root = root
        self._vault = vault
        self._clock = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._monotonic = monotonic
        self._deadlines: dict[str, float] = {}
        self.pending: dict[str, str] = {}
        self.cleanup_unavailable = False

    @property
    def vault(self):
        if self._vault is None:
            self._vault = open_host_vault(self.root, "plugin-local-publishers")
        return self._vault

    def in_time(self, grant: dict) -> bool:
        """A wall-clock adjustment cannot extend a running authorization."""
        if grant["revoked"]:
            return False
        now = self._clock()
        remaining = grant["expiresAtMs"] - now
        if now < grant["issuedAtMs"] or remaining <= 0:
            self._deadlines[grant["receiptId"]] = 0
            return False
        mono = self._monotonic()
        deadline = self._deadlines.setdefault(grant["receiptId"], mono + remaining / 1000)
        return mono < deadline

    def status(self, pid: str, record: dict) -> str:
        grant = record["localPublisher"]
        if self.cleanup_unavailable:
            return "unavailable"
        if grant["revoked"] or grant["receiptId"] in self.pending:
            return "revoked"
        if not self.in_time(grant):
            return "expired"
        try:
            proof = self.vault.read(grant["receiptId"])
        except CredentialVaultError as exc:
            return "missing" if exc.code == "CREDENTIAL_NOT_FOUND" else "unavailable"
        return "active" if proof == _receipt(pid, record) else "missing"

    def verify(self, package, record: dict) -> None:
        grant = record["localPublisher"]
        if (package.sha256 != record["packageSha256"]
                or grant["publisherId"] != package.publisher_id
                or grant["publisherKeyId"] != package.signer_id
                or grant["scopeSha256"] != _scope(package.manifest)):
            raise SignatureError("LOCAL_APPROVAL_INVALID")
        state = self.status(package.manifest.id, record)
        if state != "active":
            raise SignatureError(f"LOCAL_APPROVAL_{state.upper()}")

    def review(self, package, state: dict) -> dict:
        """Changes in authority require an independent fingerprint check again."""
        prior = check_owner(package, state)
        manifest = package.manifest
        previous = prior["localPublisher"] if prior else None
        status = self.status(manifest.id, prior) if prior else "new"
        rotation = bool(previous and previous["publisherKeyId"] != package.signer_id)
        changed = bool(previous and previous["scopeSha256"] != _scope(manifest))
        verify = status != "active" or rotation or changed
        review = {
            "status": status,
            "requiresFingerprint": verify,
            "keyChanged": rotation,
            "scopeChanged": changed,
            "rollback": bool(prior and (
                version_key(manifest.version) < version_key(prior["version"])
                or package.sha256 in prior["history"]
            )),
            "previousVersion": prior["version"] if prior else None,
            "previousKeyId": previous["publisherKeyId"] if rotation else None,
            "expiresAtMs": None if verify else previous["expiresAtMs"],
            "periodDays": PERIOD_DAYS,
        }
        review["decision"] = canonical_sha256({
            "schema": "candlescope.local-decision/1", "digest": package.sha256,
            "revision": state["revision"], "previous": prior, "review": review,
        })
        return review

    def issue(self, package, before: dict, record: dict, *, decision, fingerprint) -> None:
        review = self.review(package, before)
        if self.cleanup_unavailable or review["status"] == "unavailable":
            raise SignatureError("LOCAL_APPROVAL_UNAVAILABLE")
        if review["decision"] != decision:
            raise SignatureError("LOCAL_REVIEW_CHANGED")
        if review["requiresFingerprint"]:
            if not _matches(KEY_ID, fingerprint) or fingerprint != package.signer_id:
                raise SignatureError("LOCAL_FINGERPRINT_MISMATCH")
            start = self._clock()
            namespace = uuid.uuid4().hex
        else:
            if fingerprint is not None:
                raise SignatureError("LOCAL_REVIEW_CHANGED")
            prior = before["plugins"][package.manifest.id]["localPublisher"]
            start = prior["issuedAtMs"]
            namespace = prior["isolationId"]
        grant = record["localPublisher"] = {
            "publisherId": package.publisher_id, "publisherKeyId": package.signer_id,
            "scopeSha256": _scope(package.manifest), "revoked": False,
            "issuedAtMs": start, "expiresAtMs": start + PERIOD_MS,
            "generation": record["generation"], "isolationId": namespace,
            "receiptId": uuid.uuid4().hex,
        }
        validate_record(record)
        if not review["requiresFingerprint"]:
            self._deadlines[grant["receiptId"]] = self._deadlines[prior["receiptId"]]
        try:
            self.vault.store(grant["receiptId"], _receipt(package.manifest.id, record))
        except CredentialVaultError as exc:
            self._deadlines.pop(grant["receiptId"], None)
            raise SignatureError("LOCAL_APPROVAL_UNAVAILABLE") from exc

    def retire(self, pid: str, record: dict) -> None:
        receipt_id = record["localPublisher"]["receiptId"]
        self._deadlines.pop(receipt_id, None)
        self.pending[receipt_id] = _receipt(pid, record)

    def load_pending(self, pending: dict) -> None:
        # A cleanup journal can only deny, never authorize a package.
        if len(pending) > 4096 or any(
            not _matches(_TOKEN, rid) or not _matches(_DIGEST, digest)
            for rid, digest in pending.items()
        ):
            raise SignatureError("LOCAL_APPROVAL_INVALID")
        self.pending = pending
        self.cleanup_unavailable = False

    def forget(self, receipt_id: str) -> None:
        try:
            # An edited registry must not turn a retirement into deletion
            # of a different plugin's approval.
            if self.vault.read(receipt_id) == self.pending[receipt_id]:
                self.vault.delete(receipt_id)
        except CredentialVaultError as exc:
            if exc.code != "CREDENTIAL_NOT_FOUND":
                return
        del self.pending[receipt_id]
