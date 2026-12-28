from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.plugins.lifecycle.predecessor import PredecessorReader
from app.plugins.marketplace import (
    MarketplaceError,
    PinnedMarketplaceFetcher,
    PluginMarketplaceService,
)
from app.plugins.marketplace.models import _SEMVER, verify_marketplace_index
from app.plugins.marketplace.service import _version_key
from tests.plugin_marketplace_testkit import (
    MARKETPLACE_ID,
    PUBLISHER_ID,
    SignedMarketplaceBuilder,
    build_marketplace_bundle,
)


NOW = datetime(2026, 7, 23, 2, 0, tzinfo=UTC)


def test_marketplace_versions_follow_semver_precedence() -> None:
    assert _SEMVER.fullmatch("1.0.0-1alpha+build.01") is not None
    assert _SEMVER.fullmatch("1.0.0-01") is None
    assert _SEMVER.fullmatch("01.0.0") is None
    assert _version_key("1.0.0-beta.2") < _version_key("1.0.0-beta.10")
    assert _version_key("1.0.0-beta.10") < _version_key("1.0.0-rc.1")
    assert _version_key("1.0.0-rc.1") < _version_key("1.0.0")
    assert _version_key("1.0.0+build.1") == _version_key("1.0.0+build.2")


def _service(tmp_path, builder: SignedMarketplaceBuilder):
    root = tmp_path / "managed"
    return PluginMarketplaceService(
        root=root,
        predecessor=PredecessorReader(root, host_version="0.4.0"),
        host_version="0.4.0",
        roots=(builder.root,),
        enabled=True,
        now_provider=lambda: NOW,
    )


def test_index_verifies_root_publisher_release_and_transparency(tmp_path) -> None:
    fixture = build_marketplace_bundle(tmp_path / "bundle")
    builder = SignedMarketplaceBuilder.create()
    builder.add_release(fixture.bundle)
    verified = verify_marketplace_index(
        builder.index_bytes(),
        root=builder.root,
        now=NOW,
    )
    assert verified.marketplace_id == MARKETPLACE_ID
    assert verified.releases[0].artifact.sha256 == fixture.bundle.sha256
    assert verified.publisher_by_id()[PUBLISHER_ID].key_id.startswith("hybrid1:")
    assert not verified.is_revoked(verified.releases[0], now=NOW)


def test_marketplace_fetcher_revalidates_injected_dns_results() -> None:
    fetcher = PinnedMarketplaceFetcher(
        resolver=lambda _host, _port: ("127.0.0.1",),
    )
    with pytest.raises(MarketplaceError) as failure:
        fetcher.get(
            "https://plugins.example.test/index.json",
            maximum=1024,
        )
    assert failure.value.code == "PLUGIN_MARKETPLACE_PRIVATE_ADDRESS_DENIED"


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        (
            lambda document: document["releases"][0]["artifact"].__setitem__(
                "size", document["releases"][0]["artifact"]["size"] + 1
            ),
            "PLUGIN_MARKETPLACE_SIGNATURE_INVALID",
        ),
        (
            lambda document: document["releases"][0]["transparency"].__setitem__(
                "leafSha256", "sha256:" + ("a" * 64)
            ),
            "PLUGIN_MARKETPLACE_TRANSPARENCY_INVALID",
        ),
        (
            lambda document: document["marketplace"].__setitem__(
                "transparencyHeadSha256", "sha256:" + ("b" * 64)
            ),
            "PLUGIN_MARKETPLACE_TRANSPARENCY_INVALID",
        ),
    ],
)
def test_index_rejects_release_and_transparency_mismatch(
    tmp_path,
    mutation,
    code,
) -> None:
    fixture = build_marketplace_bundle(tmp_path / "bundle")
    builder = SignedMarketplaceBuilder.create()
    builder.add_release(fixture.bundle)
    document = builder.index_document()
    mutation(document)
    data = builder.resign_index(document)
    with pytest.raises(MarketplaceError) as failure:
        verify_marketplace_index(data, root=builder.root, now=NOW)
    assert failure.value.code == code


def test_index_chain_is_append_only_and_rejects_in_place_replacement(tmp_path) -> None:
    first = build_marketplace_bundle(tmp_path / "first", version="0.1.0")
    second = build_marketplace_bundle(tmp_path / "second", version="0.2.0")
    builder = SignedMarketplaceBuilder.create()
    builder.add_release(first.bundle)
    service = _service(tmp_path, builder)
    first_result = service.import_index(
        builder.index_bytes(),
        marketplace_id=MARKETPLACE_ID,
    )
    assert first_result["changed"] is True
    first_digest = first_result["indexSha256"]

    replacement = builder.index_document()
    replacement["marketplace"]["expiresAt"] = "2026-08-20T01:00:00Z"
    replacement_bytes = builder.resign_index(replacement)
    with pytest.raises(MarketplaceError) as failure:
        service.import_index(replacement_bytes, marketplace_id=MARKETPLACE_ID)
    assert failure.value.code == "PLUGIN_MARKETPLACE_IMMUTABILITY_VIOLATION"

    builder.add_release(second.bundle)
    second_result = service.import_index(
        builder.index_bytes(
            sequence=2,
            previous_index_sha256=first_digest,
        ),
        marketplace_id=MARKETPLACE_ID,
    )
    assert second_result["sequence"] == 2
    assert second_result["releaseCount"] == 2


def test_index_loss_cannot_rewind_a_trusted_sequence(tmp_path):
    builder = SignedMarketplaceBuilder.create()
    builder.add_release(build_marketplace_bundle(tmp_path / "one", version="0.1.0").bundle)
    service = _service(tmp_path, builder)
    first = builder.index_bytes()
    first_hash = service.import_index(first, marketplace_id=MARKETPLACE_ID)["indexSha256"]
    builder.add_release(build_marketplace_bundle(tmp_path / "two", version="0.2.0").bundle)
    second = builder.index_bytes(sequence=2, previous_index_sha256=first_hash)
    second_hash = service.import_index(second, marketplace_id=MARKETPLACE_ID)["indexSha256"]
    cached = service.index_directory / MARKETPLACE_ID / (second_hash[7:] + ".json")
    cached.unlink()
    service.reload_cache()
    with pytest.raises(MarketplaceError) as error:
        service.import_index(first, marketplace_id=MARKETPLACE_ID)
    assert error.value.code == "PLUGIN_MARKETPLACE_INDEX_CHAIN_INVALID"
    assert service.import_index(second, marketplace_id=MARKETPLACE_ID)["sequence"] == 2
    assert cached.read_bytes() == second
