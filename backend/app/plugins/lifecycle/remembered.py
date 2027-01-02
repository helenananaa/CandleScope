"""Optional read decisions. Only a matching vault record is evidence of consent."""
from __future__ import annotations

import logging
import re
import uuid

from candlescope_plugin_sdk.platform_v2 import canonical_sha256

from app.plugins.transitions import provisional, suspended

from app.host_credentials import CredentialVaultError
from app.plugins.security.errors import PlatformSecurityError
from app.plugins.security.storage import atomic_write_json

logger = logging.getLogger(__name__)
_ID = re.compile(r"[a-f0-9]{32}")
_SCOPE = re.compile(r"sha256:[a-f0-9]{64}")
_LIMIT = 256


def scope(snapshot, parties, purpose):
    """Require an enabled, locally reviewed generation for every participant."""
    owners = []
    for pid in sorted(set(parties)):
        row = snapshot["plugins"].get(pid, {})
        grant = row.get("localPublisher")
        if (not grant or grant["revoked"] or not row["enabled"] or grant["generation"] != row["generation"]
                or pid in provisional(snapshot)):
            return None
        owners.append(grant["receiptId"])
    return canonical_sha256({"schema": "candlescope.read-decision/1", "owners": owners, "purpose": purpose}), owners


def _proof(key, ids):
    # Domain separation from publisher approvals in the same profile vault.
    return "decision:" + canonical_sha256([key, ids])


class ReadDecisions:
    """One bounded index per owner. Never stores instance IDs, data or execution tokens."""

    def __init__(self, store):
        self.store = store
        self.path = store.root / "read-decisions.json"

    def _load(self):
        self.store._check_path(self.path)
        rows = self.store._read(self.path) if self.path.exists() else {}
        if (len(rows) > _LIMIT or any(
            not _SCOPE.fullmatch(key) or not isinstance(ids, list) or len(ids) not in (2, 3)
            or any(not isinstance(v, str) or not _ID.fullmatch(v) for v in ids)
            for key, ids in rows.items()
        )):
            raise ValueError("Invalid saved read decisions")
        return rows

    def _write(self, rows):
        if rows:
            atomic_write_json(self.path, rows)
        else:
            self.path.unlink(missing_ok=True)

    def _matches(self, key, ids):
        try:
            return self.store.local_publishers.vault.read(ids[0]) == _proof(key, ids)
        except CredentialVaultError as exc:
            if exc.code != "CREDENTIAL_NOT_FOUND":
                raise
            return False

    def _erase(self, key, ids):
        if self._matches(key, ids):
            self.store.local_publishers.vault.delete(ids[0])

    def installed(self, state):
        result = {}
        records = list(state["plugins"].items())
        records.extend(suspended(state))
        for pid, row in records:
            grant = row.get("localPublisher")
            if (grant and row["enabled"] and row["generation"] == grant["generation"]
                    and self.store.local_publishers.in_time(grant)):
                result[grant["receiptId"]] = (pid, row)
        return result

    def prune(self, state):
        """Inside the store lock. An obsolete decision cannot authorize a new receipt."""
        try:
            rows = self._load()
            current = self.installed(state)
            changed = False
            for key, ids in list(rows.items()):
                if not all(owner in current for owner in ids[1:]):
                    self._erase(key, ids)
                    del rows[key]
                    changed = True
            if changed:
                self._write(rows)
        except (ValueError, OSError, PlatformSecurityError):
            logger.warning("Could not retire obsolete plugin read decisions")

    def accepted(self):
        if not self.path.exists():
            return set()
        try:
            with self.store._locked() as current:
                rows = self._load()
                owners = self.installed(current)
                if any(rid not in owners for ids in rows.values() for rid in ids[1:]):
                    self.prune(current)
                return {key for key, ids in rows.items() if all(
                    rid in owners and self.store.local_publishers.status(*owners[rid]) == "active"
                    for rid in ids[1:]
                ) and self._matches(key, ids)}
        except (ValueError, OSError, PlatformSecurityError):
            return set()

    def change(self, choices, *, remember, revision):
        """Write all selected scopes together. Reject approvals against a changed registry."""
        with self.store._locked() as state:
            if revision != state["revision"]:
                raise ValueError("Stale read decision")
            self.prune(state)
            rows = self._load()
            authority = self.store.local_publishers
            owners = self.installed(state)
            created = {}
            try:
                for key, owner_ids in choices:
                    old = rows.get(key)
                    if not remember:
                        if old is not None:
                            self._erase(key, old)
                            del rows[key]
                        continue
                    if not all(r in owners and authority.status(*owners[r]) == "active" for r in owner_ids):
                        raise ValueError("Inactive approval")
                    if old is not None and self._matches(key, old):
                        continue
                    if old is None and len(rows) >= _LIMIT:
                        raise ValueError("Approval storage full")
                    ids = [uuid.uuid4().hex, *owner_ids]
                    authority.vault.store(ids[0], _proof(key, ids))
                    created[key] = rows[key] = ids
                self._write(rows)
            except BaseException:
                for key, ids in created.items():
                    try:
                        self._erase(key, ids)
                    except CredentialVaultError:
                        logger.warning("Failed to remove inactive read decision")
                raise
