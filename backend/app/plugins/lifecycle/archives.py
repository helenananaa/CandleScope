"""Inventory for explicit user cleanup. All methods run under the store lock."""
import re
import secrets
import time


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

    def pinned(self, state):
        self._expire()
        used = set(state.get("marketplacePackages", []))
        used.update(digest for _, digest in self._leases.values())
        records = list(state["plugins"].values())
        for key in ("localTrial", "marketplaceTrial"):
            if prior := (state.get(key) or {}).get("previous"):
                records.append(prior)
        for record in records:
            used.add(record["packageSha256"])
            used.update(record["history"])
        return used

    def preview(self, store, state):
        used = self.pinned(state)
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

    def remove(self, store, state, token, digest):
        used = self.pinned(state)
        preview = self._previews.get(token)
        if (not preview or preview[1][0] != state["revision"] or digest not in preview[1][1]
                or digest in used):
            raise ValueError("LOCAL_REVIEW_CHANGED")
        path = store._archive(digest)
        if path.stat().st_nlink != 1:
            raise ValueError("LOCAL_REVIEW_CHANGED")
        verified = store._package(digest)
        path.unlink()
        self._previews.clear()
        return {"releasedBytes": verified.size}
