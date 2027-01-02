"""Bounded catch-up using immutable indexes on the configured HTTPS origin."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from urllib.parse import urljoin

from app.plugins.security.storage import security_lock

from .errors import MarketplaceError
from .models import MAX_INDEX_BYTES, MarketplaceRoot, verify_marketplace_index

MAX_HISTORY_FILES = 128
MAX_HISTORY_BYTES = 64 * 1024 * 1024


def filename(digest):
    return "history/" + digest.removeprefix("sha256:") + ".json"


@dataclass(frozen=True)
class Progress:
    """A verified suffix of one chain, never an accepted marketplace index."""

    root: MarketplaceRoot
    access: str | None
    start: int
    tip: str
    tail: bytes
    remaining: int


def _check(market, root, access):
    if (not market.enabled or access != market._access_id or market.auto._stopping
            or market.roots.get(root.marketplace_id) != root):
        raise MarketplaceError("PLUGIN_MARKETPLACE_ACCESS_CHANGED", "marketplace access changed")


def _pause(market, previous, progress):
    # Retain only one canonical lower boundary per source. Bound even the
    # aggregate persistent-in-memory cost across all configured sources.
    with security_lock(market.lock_path):
        _check(market, progress.root, progress.access)
        key = progress.root.marketplace_id
        saved = market._history_progress
        if saved.get(key) is not previous:
            raise MarketplaceError("PLUGIN_MARKETPLACE_INDEX_CHANGED", "another refresh changed marketplace history")
        saved.pop(key, None)
        while saved and sum(len(p.tail) for p in saved.values()) + len(progress.tail) > MAX_HISTORY_BYTES:
            saved.pop(next(iter(saved)))
        saved[key] = progress
    return None, progress.remaining


def first_new(market, root, head, start, access):
    # The tip is freshly verified on every call. A newer tip must descend
    # to the exact same digest before we can skip a previously verified span.
    with security_lock(market.lock_path):
        _check(market, root, access)
        previous = market._history_progress.get(root.marketplace_id)
    resume = previous and (previous.root, previous.access, previous.start) == (root, access, start)
    left = MAX_HISTORY_BYTES
    count = 0
    child = head
    while child.sequence > start:
        _check(market, root, access)
        if resume and previous.tip == child.index_sha256:
            child = verify_marketplace_index(previous.tail, root=root, now=market._now(), allow_expired=True)
            resume = False
            continue
        # A file has no trusted length before download. Reserve room for
        # the maximum file instead of asking a fetcher to truncate one.
        if count >= MAX_HISTORY_FILES or (count and left < MAX_INDEX_BYTES):
            return _pause(market, previous, Progress(
                root, access, start, head.index_sha256, child.canonical_bytes, child.sequence - start,
            ))
        digest = child.previous_index_sha256
        if not digest or left <= 0:
            raise MarketplaceError("PLUGIN_MARKETPLACE_INDEX_CHAIN_INVALID", "missing historical index")
        maximum = min(left, MAX_INDEX_BYTES)
        data = market.fetcher.get(urljoin(root.index_url, filename(digest)), maximum=maximum)
        if len(data) > maximum or "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            raise MarketplaceError("PLUGIN_MARKETPLACE_INDEX_CHAIN_INVALID", "historical index digest mismatch")
        left -= len(data)
        count += 1
        prior = verify_marketplace_index(data, root=root, now=market._now(), allow_expired=True)
        market._assert_index_update(prior, child)
        if prior.sequence >= child.sequence:
            raise MarketplaceError("PLUGIN_MARKETPLACE_INDEX_CHAIN_INVALID", "history did not progress")
        child = prior
    return child, 0
