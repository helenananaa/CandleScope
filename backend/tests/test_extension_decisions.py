"""P15 consent survives only on explicitly selected exact local installations."""
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.remembered import scope
from app.plugins.lifecycle.runtime import UnifiedRuntime
from scripts.plugin_signing import SigningKey
from tests.test_extension_history import review
from tests.test_extension_services import decision
from tests.test_local_publishers import _Vault, independent, request, stage
from tests.test_unified_extensions import windows
from tests.test_unified_providers import EXAMPLES, SDK
from tests.test_workspace_methods import catalog, install


def install_sample(store, path, name, *, data=False):
    key = SigningKey.generate()
    output = path / (name + ".cspkg")
    build_package(EXAMPLES / name, output, signer=key.bundle_signer("author." + name),
                  python_sdk=None if data else SDK)
    info = stage(store, output)
    store.activate(info["packageSha256"], **request(info, key))
    return info


@asynccontextmanager
async def running(store):
    runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), store)
    try:
        await runtime.start()
        assert not runtime.errors, runtime.errors
        yield runtime.providers.extensions
    finally:
        await runtime.stop()


def test_index_is_not_authority_and_cleanup_is_bound_to_owner(tmp_path):
    vault = _Vault()
    store = independent(tmp_path / "store", vault)
    install_sample(store, tmp_path, "economic-calendar", data=True)
    state = store.snapshot()
    pid, = state["plugins"]
    book = store.read_decisions
    original = scope(state, [pid], {"archive": "specific"})
    book.change([original], remember=True, revision=state["revision"])
    assert book.accepted() == {original[0]}
    before = book.path.read_bytes()
    rows = json.loads(before)
    rid = rows[original[0]][0]
    owner = state["plugins"][pid]["localPublisher"]["receiptId"]
    rows[original[0]][0] = owner
    book.path.write_text(json.dumps(rows))
    assert not book.accepted()
    book.change([original], remember=False, revision=state["revision"])
    assert owner in vault.records
    book.path.write_bytes(before)
    store.disable(pid, expected_revision=state["revision"])
    assert rid not in vault.records
    book.path.write_bytes(before)
    assert not book.accepted()
    with pytest.raises(ValueError):
        book.change([original], remember=True, revision=state["revision"])


@pytest.mark.anyio
async def test_local_calendar_can_remember_explicit_evidence_but_never_old_tickets(tmp_path):
    vault = _Vault()
    path = tmp_path / "store"
    store = independent(path, vault)
    install_sample(store, tmp_path, "economic-calendar", data=True)
    async with running(store) as host:
        source = next(e for e in await host.catalog() if e.get("archive"))
        assert source["archive"]["remembered"] is False
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            await host.review_history({**review(source), "remember": True, "sha256": "0" * 64})
        await host.review_history({**review(source), "remember": True})
        first = next(e for e in await host.catalog() if e.get("archive"))
        assert first["archive"]["remembered"] and len(vault.records) == 2
    async with running(independent(path, vault)) as host:
        current = next(e for e in await host.catalog() if e.get("archive"))
        assert current["archive"]["approved"] and current["approvalId"] != first["approvalId"]
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await host.review_history({**review(source), "approved": False})
        await host.review_history({**review(current), "approved": False})
        assert len(vault.records) == 1 and not host._approved
        await host.review_history(review(current))
    async with running(independent(path, vault)) as host:
        assert not next(e for e in await host.catalog() if e.get("archive"))["archive"]["approved"]


@windows
@pytest.mark.anyio
async def test_batch_read_grants_are_atomic_and_cannot_start_subscriptions_or_commands(tmp_path):
    vault = _Vault()
    path = tmp_path / "store"
    store = independent(path, vault)
    for name in ("metrics-service", "metrics-desk"):
        install(store, tmp_path, name)
    async with running(store) as host:
        _, rows = await catalog(host)
        items = [{k: row[k] for k in ("pluginId", "id", "reviewId")} for row in rows.values()
                 if row["request"]["mode"] == "query"]
        assert len(items) == 2
        batch = {"items": items, "approved": True, "remember": True}
        for bad in ([items[0]] * 2, [items[0], {**items[1], "reviewId": "expired"}]):
            with pytest.raises(ExtensionError):
                await host.services.review({**batch, "items": bad})
        for row in rows.values():
            if row["request"]["mode"] != "query":
                with pytest.raises(ExtensionError):
                    await host.services.review({**decision(row), "remember": True})
        assert not any(l.token for l in host.services.links.values())
        await host.services.review(batch)
        _, accepted = await catalog(host)
        assert len(vault.records) == 4
        assert not host._running and not host.services.waiters
    async with running(independent(path, vault)) as host:
        _, rows = await catalog(host)
        for key, row in rows.items():
            assert row["approved"] == (row["request"]["mode"] == "query")
            assert row["reviewId"] != accepted[key]["reviewId"]
            if row["approved"]:
                assert row["remembered"]
                await host.services.review(decision(row, False))
        assert len(vault.records) == 2
        assert not host._running and not host.services.waiters


def test_expiry_retires_read_proof_even_if_the_wall_clock_later_moves_back(tmp_path):
    from app.plugins.lifecycle.local_publishers import PERIOD_MS

    vault = _Vault()
    now = 1_900_000_000_000
    store = independent(tmp_path / "s", vault, now=lambda: now)
    install_sample(store, tmp_path, "economic-calendar", data=True)
    state = store.snapshot()
    pid, = state["plugins"]
    book = store.read_decisions
    choice = scope(state, [pid], {"archive": "approved"})
    book.change([choice], remember=True, revision=state["revision"])
    assert book.accepted() and len(vault.records) == 2
    now += PERIOD_MS
    assert not book.accepted() and not book.path.exists() and len(vault.records) == 1
    now -= 100
    assert not independent(store.root, vault, now=lambda: now).read_decisions.accepted()
