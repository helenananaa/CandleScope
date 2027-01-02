"""Inventory for explicit user cleanup. All methods run under the store lock."""
import re
import secrets
import time

from app.plugins.transitions import suspended


class ArchiveReviews:
    def __init__(self):
        self._leases = {}
        self._previews = {}

    def _expire(self):
        now = time.monotonic()
        for table in (self._leases, self._previews):
            for token, (until, _) in list(table.items()):
                if now >= until:
                    del table[token]

    def reserve(self, digest):
        self._expire()
        if len(self._leases) >= 256:
            raise ValueError("Too many open plugin reviews")
        token = secrets.token_hex(16)
        self._leases[token] = time.monotonic() + 1800, digest
        return token

    def release(self, token):
        self._leases.pop(token, None)

    def pinned(self, state, pending):
        self._expire()
        # Reservation digests remain in the registry even after their bytes
        # are removed. Without the distribution owner's lock retain them all.
        used = set(state.get("marketplacePackages", []) if pending is None else pending)
        used.update(digest for _, digest in self._leases.values())
        records = list(state["plugins"].values())
        records.extend(row for _, row in suspended(state))
        if prior := (state.get("marketplaceTrial") or {}).get("previous"):
            records.append(prior)
        for record in records:
            used.add(record["packageSha256"])
            used.update(record["history"])
        return used

    @staticmethod
    def history(store, state, plugin_id, revision):
        from candlescope_plugin_sdk.unified.diagnostics import compare_manifests

        from .local_publishers import _scope

        record = state["plugins"].get(plugin_id)
        if not record or "marketplace" in record or state["revision"] != revision:
            raise ValueError("LOCAL_REVIEW_CHANGED")
        current = store._verified(record["packageSha256"], {})
        rows = []
        for digest in record["history"]:
            old = store._verified(digest, {})
            if isinstance(old, Exception) or old.manifest.id != plugin_id:
                rows.append({"digest": digest, "unavailable": True})
                continue
            row = {"digest": digest, "version": old.manifest.version, "publisher": old.publisher_id}
            if not isinstance(current, Exception) and current.manifest.id == plugin_id:
                row["diff"] = {**compare_manifests(current.manifest, old.manifest),
                               "scopeChanged": _scope(current.manifest) != _scope(old.manifest)}
            rows.append(row)
        return {"history": rows}

    def preview(self, store, state, pending):
        used = self.pinned(state, pending)
        items = []
        total = count = 0
        for path in store.packages.iterdir() if store.packages.exists() else ():
            store._check_path(path)
            if not path.is_file():
                continue
            total += path.stat().st_size
            count += 1
            if not re.fullmatch(r"[0-9a-f]{64}[.]cspkg", path.name):
                continue
            digest = "sha256:" + path.stem
            if digest in used or path.stat().st_nlink != 1:
                continue
            try:
                package = store._package(digest)
            except (OSError, ValueError):
                continue  # Preserve unrecognized, legacy and damaged bytes.
            items.append({"digest": digest, "size": package.size, "id": package.manifest.id,
                          "version": package.manifest.version, "publisher": package.publisher_id})
        token = secrets.token_hex(16)
        if len(self._previews) >= 32:
            del self._previews[next(iter(self._previews))]
        self._previews[token] = time.monotonic() + 300, (state["revision"], {i["digest"] for i in items})
        return {"token": token, "items": items, "count": count, "bytes": total}

    def remove(self, store, state, token, digest, pending):
        used = self.pinned(state, pending)
        preview = self._previews.get(token)
        if (not preview or preview[1][0] != state["revision"] or digest not in preview[1][1]
                or digest in used):
            raise ValueError("LOCAL_REVIEW_CHANGED")
        return self._release(store, [digest])

    def remove_selection(self, store, state, token, digests, pending):
        used = self.pinned(state, pending)
        preview = self._previews.get(token)
        if (not preview or preview[0] <= time.monotonic() or preview[1][0] != state["revision"]
                or len(set(digests)) != len(digests)
                or not set(digests) <= preview[1][1] or set(digests) & used):
            raise ValueError("LOCAL_REVIEW_CHANGED")
        return self._release(store, digests)

    def _release(self, store, digests):
        # Revalidate the entire selection before deleting a single byte.
        files = []
        size = 0
        for digest in digests:
            path = store._archive(digest)
            if path.stat().st_nlink != 1:
                raise ValueError("LOCAL_REVIEW_CHANGED")
            size += store._package(digest).size
            files.append(path)
        self._previews.clear()
        for path in files:
            path.unlink()
        return {"releasedBytes": size}
