"""Bounded catch-up using immutable indexes on the configured HTTPS origin."""
from __future__ import annotations

import hashlib
from urllib.parse import urljoin

from .errors import MarketplaceError
from .models import MAX_INDEX_BYTES, verify_marketplace_index

MAX_HISTORY_FILES = 128
MAX_HISTORY_BYTES = 64 * 1024 * 1024


def filename(digest):
    return "history/" + digest.removeprefix("sha256:") + ".json"


def first_new(market, root, head, start, access):
    # Only the signed successor supplies an expected digest. It can never
    # supply a new host or URL. Retain just one historical pair at a time.
    if head.sequence - start > MAX_HISTORY_FILES:
        raise MarketplaceError("PLUGIN_MARKETPLACE_HISTORY_LIMIT", "too many intermediate indexes")
    left = MAX_HISTORY_BYTES
    child = head
    while child.sequence > start:
        if not market.enabled or access != market._access_id or market.auto._stopping:
            raise MarketplaceError("PLUGIN_MARKETPLACE_ACCESS_CHANGED", "marketplace access changed")
        digest = child.previous_index_sha256
        if not digest or left <= 0:
            raise MarketplaceError("PLUGIN_MARKETPLACE_INDEX_CHAIN_INVALID", "missing historical index")
        maximum = min(left, MAX_INDEX_BYTES)
        data = market.fetcher.get(urljoin(root.index_url, filename(digest)), maximum=maximum)
        if len(data) > maximum or "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            raise MarketplaceError("PLUGIN_MARKETPLACE_INDEX_CHAIN_INVALID", "historical index digest mismatch")
        left -= len(data)
        prior = verify_marketplace_index(data, root=root, now=market._now(), allow_expired=True)
        market._assert_index_update(prior, child)
        if prior.sequence >= child.sequence:
            raise MarketplaceError("PLUGIN_MARKETPLACE_INDEX_CHAIN_INVALID", "history did not progress")
        child = prior
    return child
