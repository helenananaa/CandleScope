"""P8 goes through independent signatures, the native practice service and guarded HTTP."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.plugins.capabilities.practice.contract import Refused
from app.plugins.lifecycle import LifecycleError, build_package
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.security.management import LocalManagementGuard
from candlescope_plugin_sdk.unified import Manifest
from scripts.plugin_signing import SigningKey
from tests.test_local_publishers import independent, request, stage
from tests.test_plugin_provider_credentials import _Vault

pytestmark = pytest.mark.anyio

API = "/api/v2/plugins/manage/unified/extensions/practice"
ROOT = Path(__file__).resolve().parents[2] / "examples/unified-plugins"
EXERCISE_KEY = "b" * 64
PID = "example.practice-ticket"
VIEW = "example.practice-balance"


def install(runtime, tmp_path, pid, key, *, version="0.1.0"):
    source = tmp_path / f"{pid}-{version}"
    source.mkdir()
    raw = json.loads((ROOT / pid[8:] / "manifest.json").read_bytes())
    raw["version"] = version
    (source / "manifest.json").write_text(json.dumps(raw), encoding="utf8")
    (source / "view.json").write_bytes(b"{}")
    package = tmp_path / (source.name + ".cspkg")
    build_package(source, package, signer=key.bundle_signer("author." + pid))
    review = stage(runtime.store, package)
    runtime.validate_activation(Manifest.from_wire(review["manifest"]))
    args = request(review, key if review["localReview"]["requiresFingerprint"] else None)
    runtime.store.activate(review["packageSha256"], **args)
    return review


@asynccontextmanager
async def session(tmp_path, *, keys=None, store=None):
    app = FastAPI()
    app.state.unified_management_guard = LocalManagementGuard(["http://127.0.0.1:5173"])
    first = store is None
    if first:
        store = independent(tmp_path / "profile" / "platform" / "unified", _Vault())
    runtime = app.state.unified_plugin_runtime = UnifiedRuntime(app, store, practice_key=EXERCISE_KEY)
    app.include_router(create_unified_router())
    try:
        await runtime.start()
        if first:
            for pid, key in (keys or {PID: SigningKey.generate()}).items():
                install(runtime, tmp_path, pid, key)
            await runtime.reconcile()
        assert not runtime.errors
        assert runtime.catalog()["practicePreview"]
        yield runtime, runtime.practice
    finally:
        await runtime.stop()


async def grant(call, pid=PID, account="rehearsal", sections=None):
    index = await call({"action": "open"})
    card = next(c for c in index["cards"] if c["actor"]["pluginId"] == pid)
    target = {k: card["actor"][k] for k in ("pluginId", "id", "instanceId")}
    result = await call({"action": "grant", **target, "account": account, "sections": sections or card["sections"],
                         "previous": card["grant"]["grantId"] if card["grant"] else None})
    assert result["armId"] is None
    return {**target, "grantId": result["grantId"]}


async def arm(call, approved):
    control = await call({"action": "open"})
    access = await call({"action": "arm", **approved, "ticketId": "spot", "controlRevision": control["controlRevision"]})
    return {**approved, "armId": access["armId"]}


async def preview(call, access, **change):
    data = await call({"action": "read", **{k: v for k, v in access.items() if k != "armId"}})
    return await call({"action": "prepare", **access, "ticketId": "spot", "sequence": data["cursor"]["sequence"],
                       "base": "BTC", "side": "buy", "quantity": "0.005", "price": "60000", **change})


def ref(proposal, action="confirm"):
    return {"action": action, "reviewId": proposal["reviewId"], "digest": proposal["digest"]}


async def test_review_and_native_confirmation_over_guarded_http(tmp_path):
    async with session(tmp_path, keys={PID: SigningKey.generate(), VIEW: SigningKey.generate()}) as (runtime, desk):
        app = runtime.app
        headers = app.state.unified_management_guard.trusted_headers(user_action="practice")
        native = {**headers, "X-CandleScope-Exercise-Approval": EXERCISE_KEY}
        assert not runtime.running
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1") as client:
            async def send(body, status=200, path="", auth=headers):
                reply = await client.post(API + path, headers=auth, json=body)
                assert reply.status_code == status, reply.text
                assert EXERCISE_KEY not in reply.text
                if status == 200:
                    assert reply.headers["cache-control"] == "no-store"
                return reply.json()
            await send({"action": "open"}, 403, auth={})
            await send({"action": "open"}, 403, auth=app.state.unified_management_guard.trusted_headers())
            index = await send({"action": "open"})
            assert len(index["cards"]) == 2 and all(c["grant"] is None for c in index["cards"])
            assert "balance" not in index and "funds" not in index
            viewer = await grant(send, VIEW, sections=["funds"])
            summary = await send({"action": "read", **viewer})
            assert summary["funds"]["available"] == "10000" and "positions" not in summary
            await send({"action": "arm", **viewer, "ticketId": "spot", "controlRevision": 1}, 409)
            selection = await grant(send)
            access = await arm(send, selection)
            proposal = await preview(send, access)
            assert proposal["terms"] == {
                "base": "BTC", "side": "buy", "quantity": "0.005", "price": "60000",
                "notional": "300", "fee": "0.3", "net": "300.3", "feeRate": "0.001",
                "availableBefore": "10000", "availableAfter": "9699.7", "holdingAfter": "0.005",
                "remainingAfter": "4700",
            }
            before = await send({"action": "read", **selection})
            assert before["cursor"] == proposal["cursor"] and not before["fills"] and not before["positions"]
            await send(ref(proposal), 403)
            await send(ref(proposal), 403, "/decision")
            await send(ref(proposal), 403, "/decision", {**headers, "X-CandleScope-Exercise-Approval": "x"*64})
            await send({**ref(proposal), "price": "100"}, 409, "/decision", native)
            await send({**ref(proposal), "digest": "sha256:" + "f" * 64}, 409, "/decision", native)
            assert await send(ref(proposal, "inspect"), 200, "/decision", native) == proposal
            results = await asyncio.gather(*(send(ref(proposal), 200, "/decision", native) for _ in range(5)))
            assert all(r == results[0] for r in results)
            assert results[0]["status"] == "filled"
            after = await send({"action": "read", **selection})
            assert len(after["fills"]) == 1 and after["positions"][0]["openQty"] == "0.005"
            assert after["funds"]["available"] == "9699.7" and after["fills"][0]["fee"] == "0.3"
            assert after["cursor"]["sequence"] > proposal["cursor"]["sequence"]
            status = await send({}, path="/status", auth=app.state.unified_management_guard.trusted_headers())
            assert set(status) == {"change", "controlRevision", "stopped"}
            await send({"action": "revoke", **selection})
            await send({"action": "read", **selection}, 409)
            assert (await send({"action": "read", **viewer}))["funds"]["available"] == "9699.7"


async def native(desk, proposal, action="confirm"):
    return await desk.dispatch(ref(proposal, action), native_key=EXERCISE_KEY)


async def portfolio(desk, selected):
    return await desk.dispatch({"action": "read", **selected})


async def test_limited_declared_fields_and_native_profile_are_strictly_read_only(tmp_path):
    from app.data_engine.data_manager.core import DataManagerCore
    from app.trading_accounts.service import TradingAccountService
    from app.trading_accounts.store import TradingStore

    async with session(tmp_path) as (runtime, desk):
        data = tmp_path / "profile" / "data"
        local = TradingAccountService(TradingStore(data / "trading-accounts.sqlite3"), snapshot_dir=data / "notes")
        try:
            core = runtime.app.state.data_manager_core = DataManagerCore()
            core.bind_trading(local)
            real = local.create_account({"kind": "practice", "name": "Preview"})["id"]
            manual = local.create_account({"kind": "manual", "name": "Private"})["id"]
            local.place_order(real, {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT",
                                     "qty": "0.1", "side": "buy", "type": "market", "referencePrice": "100"})
            cursor = local.store.state_cursor()
            call = desk.dispatch
            index = await call({"action": "open"})
            assert {a["id"] for a in index["accounts"]} == {real, "rehearsal"}
            for invalid in ("okx", manual, "../", "live"):
                with pytest.raises(Refused, match="PRACTICE_ACCOUNT_CHANGED"):
                    await grant(call, account=invalid)
            own = await grant(call, account=real)
            result = await portfolio(desk, own)
            assert result["cursor"] == cursor and result["positions"][0]["symbol"] == "BTCUSDT"
            for private in ("journal", "note", "secret", "orderId", "settings", "legs", "Private"):
                assert private not in json.dumps(result)
            with pytest.raises(Refused, match="READ_ONLY"):
                await arm(call, own)
            current = await grant(call, sections=["positions"])
            assert "funds" not in await portfolio(desk, current)
            with pytest.raises(Refused, match="GRANT"):
                await portfolio(desk, own)
            with pytest.raises(Refused, match="READ_ONLY"):
                await arm(call, current)
            refreshed = await grant(call, account=real, sections=["fills"])
            assert set(await portfolio(desk, refreshed)) == {"asOfMs", "grantId", "account", "fills", "cursor", "quote"}
            assert local.store.state_cursor() == cursor
            old = await call({"action": "status"}, background=True)
            local.update_account(real, {"name": "Renamed"})
            changed = await call({"action": "status"}, background=True)
            assert changed["change"] != old["change"] and "Renamed" not in json.dumps(changed)
            local.update_account(real, {"archived": True})
            with pytest.raises(Refused, match="ACCOUNT_CHANGED"):
                await portfolio(desk, refreshed)
            assert (await call({"action": "status"}, background=True))["change"] != changed["change"]
            assert not (await call({"action": "open"}))["cards"][0]["grant"]
            local.update_account(real, {"archived": False})
            with pytest.raises(Refused, match="GRANT"):
                await portfolio(desk, refreshed)
        finally:
            local.store.close()


async def test_no_account_or_order_activation_without_qualified_preview(tmp_path):
    raw = json.loads((ROOT / "practice-ticket" / "manifest.json").read_bytes())
    manifest = Manifest.from_wire(raw)
    for preview, safe, key in ((True, False, None), (True, True, EXERCISE_KEY), (False, False, EXERCISE_KEY)):
        store = independent(tmp_path / f"session-{preview}-{safe}", _Vault())
        if not preview:
            store.local_publishers = None
        host = UnifiedRuntime(FastAPI(), store, safe_mode=safe, practice_key=key)
        assert host.practice is None
        with pytest.raises(LifecycleError, match="PRACTICE_DISABLED"):
            host.validate_activation(manifest)
    with pytest.raises(LifecycleError, match="marketplace"):
        UnifiedRuntime.validate_marketplace_scope(manifest)
    store = independent(tmp_path / "testing", _Vault())
    store.development = True
    package = tmp_path / "development.cspkg"
    build_package(ROOT / "practice-ticket", package)
    with pytest.raises(LifecycleError, match="PRACTICE_DISABLED"):
        stage(store, package)


async def test_amount_scope_liquidity_and_exact_net_at_flat(tmp_path):
    async with session(tmp_path) as (_, desk):
        call = desk.dispatch
        selected = await grant(call)
        trading = await arm(call, selected)
        current = await portfolio(desk, selected)
        for bad, code in (
            ({"price": 1.0}, "AMOUNT"), ({"price": "-1"}, "AMOUNT"), ({"price": "0"}, "AMOUNT"),
            ({"quantity": "0.000000001"}, "AMOUNT"), ({"quantity": "NaN"}, "AMOUNT"),
            ({"price": "0.1"}, "LIMIT"), ({"quantity": "0.009"}, "LIMIT"),
            ({"side": "sell"}, "INSUFFICIENT_POSITION"), ({"base": "DOGE"}, "SCOPE"),
            ({"side": "short"}, "SCOPE"), ({"sequence": True}, "STALE"),
            ({"account": "okx"}, "INVALID"), ({"orderType": "limit"}, "INVALID"),
            ({"clientOrderId": "x"}, "INVALID"), ({"ticketId": "bogus"}, "STALE"),
        ):
            with pytest.raises(Refused, match=code):
                await preview(call, trading, **bad)
            assert (await portfolio(desk, selected))["cursor"] == current["cursor"]
        ticket = await preview(call, trading)
        await native(desk, ticket)
        for q, p in (("0.002", "61000"), ("0.003", "60200")):
            sale = await preview(call, trading, quantity=q, price=p, side="sell")
            assert sale["terms"]["holdingAfter"] == ("0.003" if q == "0.002" else "0")
            await native(desk, sale)
        flat = await portfolio(desk, selected)
        assert not flat["positions"] and flat["funds"]["available"] == "10001.9974"
        assert [r["fee"] for r in flat["fills"]] == ["0.1806", "0.122", "0.3"]


async def test_authority_changes_expiry_and_switching_discard_pending_tickets(tmp_path):
    async with session(tmp_path) as (runtime, desk):
        call = desk.dispatch
        selected = await grant(call)
        trading = await arm(call, selected)
        first = await preview(call, trading)
        second = await preview(call, trading)
        with pytest.raises(Refused, match="STALE"):
            await native(desk, first)
        assert (await native(desk, second, "decline"))["status"] == "cancelled"
        with pytest.raises(Refused, match="STALE"):
            await native(desk, second)
        third = await preview(call, trading)
        await call({"action": "disarm", **trading})
        with pytest.raises(Refused):
            await native(desk, third)
        trading = await arm(call, selected)
        fourth = await preview(call, trading)
        await call({"action": "revoke", **selected})
        selected = await grant(call)
        with pytest.raises(Refused):
            await native(desk, fourth)
        trading = await arm(call, selected)
        fifth = await preview(call, trading)
        runtime.store.revoke_local(PID, expected_revision=runtime.store.snapshot()["revision"])
        with pytest.raises(Refused):
            await native(desk, fifth)
        assert not (await call({"action": "open"}))["cards"]
        assert not desk.journal.store.fills(desk.journal.book.account_id)


async def test_wall_clock_and_monotonic_expiry_and_daily_budget(tmp_path):
    async with session(tmp_path) as (_, desk):
        now = 1_767_225_600_000
        elapsed = 100
        desk.clock, desk.monotonic = lambda: now, lambda: elapsed
        call = desk.dispatch
        selected = await grant(call)
        trading = await arm(call, selected)
        proposal = await preview(call, trading)
        now = proposal["expiresMs"]
        with pytest.raises(Refused, match="EXPIRED"):
            await native(desk, proposal)
        proposal = await preview(call, trading)
        elapsed += 60
        with pytest.raises(Refused):
            await native(desk, proposal)
        elapsed += 240
        with pytest.raises(Refused, match="DISARMED"):
            await preview(call, trading)
        trading = await arm(call, selected)
        for i in range(10):
            order = await preview(call, trading, price="500", quantity="1", side="buy" if i % 2 == 0 else "sell")
            await native(desk, order)
        assert (await call({"action": "open"}))["limits"]["remaining"] == "0"
        with pytest.raises(Refused, match="DAILY_LIMIT"):
            await preview(call, trading)
        elapsed += 600
        with pytest.raises(Refused, match="GRANT"):
            await portfolio(desk, selected)
        now -= 10
        trading = await arm(call, await grant(call))
        with pytest.raises(Refused, match="CLOCK"):
            await preview(call, trading)
        now += 86_400_000
        assert (await call({"action": "open"}))["limits"]["remaining"] == "5000"
        trading = await arm(call, await grant(call))
        assert (await preview(call, trading))["terms"]["remainingAfter"] == "4700"


async def test_crash_recovery_halt_and_audit_survive_reinstall_without_replaying(tmp_path):
    key = SigningKey.generate()
    async with session(tmp_path, keys={PID: key}) as (runtime, desk):
        call = desk.dispatch
        selected = await grant(call)
        trading = await arm(call, selected)
        first = await preview(call, trading)
        receipt = await native(desk, first)
        stranded = await preview(call, trading)
        store = runtime.store
    async with session(tmp_path, store=store) as (runtime, desk):
        call = desk.dispatch
        history = (await call({"action": "history", "before": 0}))["records"]
        assert history[0]["event"] == "interrupted" and history[1]["event"] == "filled"
        assert history[1]["orderId"] == receipt["orderId"]
        with pytest.raises(Refused, match="GRANT|ACTIVATION_CHANGED"):
            await portfolio(desk, selected)
        with pytest.raises(Refused, match="STALE"):
            await native(desk, stranded)
        selected = await grant(call)
        assert len((await portfolio(desk, selected))["fills"]) == 1
        pending = await preview(call, await arm(call, selected))
        stopped = await call({"action": "stop", "controlRevision": 1})
        assert stopped["stopped"]
        with pytest.raises(Refused):
            await native(desk, pending)
        with pytest.raises(Refused, match="STOPPED"):
            await arm(call, selected)
    async with session(tmp_path, store=store) as (runtime, desk):
        call = desk.dispatch
        index = await call({"action": "open"})
        assert index["stopped"] and not index["cards"][0]["grant"]
        with pytest.raises(Refused, match="STALE"):
            await call({"action": "resume", "controlRevision": stopped["controlRevision"]})
        assert not (await call({"action": "resume", "controlRevision": index["controlRevision"]}))["stopped"]
        before = await grant(call)
        active = await arm(call, before)
        pending = await preview(call, active)
        install(runtime, tmp_path, PID, key, version="0.1.1")
        await runtime.reconcile()
        with pytest.raises(Refused, match="STALE"):
            await native(desk, pending)
        after = await grant(call)
        assert len((await portfolio(desk, after))["fills"]) == 1
        assert after["instanceId"] != before["instanceId"]
        runtime.store.uninstall(PID, expected_revision=store.snapshot()["revision"])
        await runtime.reconcile()
        assert not (await call({"action": "open"}))["cards"]
        history = (await call({"action": "history", "before": 0}))["records"]
        assert [row["orderId"] for row in history if row["event"] == "filled"] == [receipt["orderId"]]
        assert not any(k in json.dumps(history) for k in ("grantId", "armId", "receiptId", "credential"))
        assert active["armId"] not in json.dumps(history) and active["grantId"] not in json.dumps(history)


async def test_failure_after_native_fill_rolls_everything_back(tmp_path):
    async with session(tmp_path) as (runtime, desk):
        call = desk.dispatch
        selection = await grant(call)
        trade = await arm(call, selection)
        quote = await preview(call, trade)
        store = desk.journal.store
        with store.transaction() as db:
            db.execute("""CREATE TEMP TRIGGER reject_audit BEFORE UPDATE OF event ON exercise_records
                         WHEN NEW.event='filled' BEGIN SELECT RAISE(ABORT, 'fault'); END""")
        with pytest.raises(Refused, match="STORAGE"):
            await native(desk, quote)
        assert (await call({"action": "open"}))["restartRequired"]
        assert store.state_cursor() == quote["cursor"]
        assert not store.fills(desk.journal.book.account_id)
        assert not store.orders(desk.journal.book.account_id)
        assert not store.all("SELECT * FROM practice_cursors")
        with pytest.raises(Refused):
            await native(desk, quote)
        assert (await call({"action": "open"}))["stopped"]
        original = runtime.store
    async with session(tmp_path, store=original) as (_, desk):
        selected = await grant(desk.dispatch)
        summary = await portfolio(desk, selected)
        assert summary["funds"]["available"] == "10000" and not summary["positions"]
        assert not summary["fills"]


async def test_revoke_or_expire_during_matching_prevents_commit(tmp_path, monkeypatch):
    async with session(tmp_path) as (_, desk):
        selected = await grant(desk.dispatch)
        trading = await arm(desk.dispatch, selected)
        previewed = await preview(desk.dispatch, trading)
        match = desk.journal.book.match

        def advance_clock(*args, **kwargs):
            result = match(*args, **kwargs)
            desk.clock = lambda: previewed["expiresMs"]
            return result

        monkeypatch.setattr(desk.journal.book, "match", advance_clock)
        with pytest.raises(Refused, match="EXPIRED"):
            await native(desk, previewed)
        assert not (await portfolio(desk, selected))["fills"]
        assert desk.journal.store.state_cursor() == previewed["cursor"]


async def test_stop_during_tentative_fill_wins_and_cancels_the_armed_session(tmp_path, monkeypatch):
    import threading

    async with session(tmp_path) as (_, desk):
        call = desk.dispatch
        selected = await grant(call)
        trading = await arm(call, selected)
        proposal = await preview(call, trading)
        entered, resume = threading.Event(), threading.Event()
        original = desk.journal.book.match

        def wait_after_match(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            assert resume.wait(5)
            return result

        monkeypatch.setattr(desk.journal.book, "match", wait_after_match)
        async with asyncio.timeout(10):
            processing = asyncio.create_task(native(desk, proposal))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                stop = asyncio.create_task(call({"action": "stop", "controlRevision": 1}))
                while not desk.stop_requests:
                    await asyncio.sleep(0.001)
            finally:
                resume.set()
            with pytest.raises(Refused, match="STOPPED"):
                await processing
            assert (await stop)["stopped"]
        assert not desk.waiters and not desk.stop_requests
        assert not (await portfolio(desk, selected))["fills"]
        assert (await call({"action": "open"}))["cards"][0]["grant"]["armId"] is None


async def test_last_view_change_and_mutual_exclusion_across_independent_authors(tmp_path):
    async with session(tmp_path) as (runtime, desk):
        other = "example.practice-second"
        original = ROOT / "practice-ticket"
        source = tmp_path / "second"
        source.mkdir()
        raw = json.loads((original / "manifest.json").read_bytes())
        raw["id"] = other
        (source / "manifest.json").write_text(json.dumps(raw), encoding="utf8")
        (source / "view.json").write_bytes(b"{}")
        key = SigningKey.generate()
        path = tmp_path / "second.cspkg"
        build_package(source, path, signer=key.bundle_signer("another.author"))
        approved = stage(runtime.store, path)
        runtime.store.activate(approved["packageSha256"], **request(approved, key))
        await runtime.reconcile()
        call = desk.dispatch
        a, b = await grant(call), await grant(call, other)
        first, second = await arm(call, a), await arm(call, b)
        with pytest.raises(Refused, match="GRANT"):
            await portfolio(desk, {**a, "grantId": b["grantId"]})
        with pytest.raises(Refused, match="DISARMED"):
            await preview(call, {**first, "armId": second["armId"]})
        left, right = await preview(call, first), await preview(call, second)
        await native(desk, left)
        with pytest.raises(Refused, match="STALE"):
            await native(desk, right)
        assert (await call({"action": "open"}))["limits"]["remaining"] == "4700"
        with pytest.raises(Refused, match="STALE"):
            await preview(call, second, sequence=right["cursor"]["sequence"])
        # Independent read approvals can both see the one committed order.
        for selected in (a, b):
            assert len((await portfolio(desk, selected))["fills"]) == 1


async def test_partial_sales_and_eight_place_inputs_have_exact_cash_flows(tmp_path):
    from decimal import Decimal

    async with session(tmp_path) as (_, desk):
        selected = await grant(desk.dispatch)
        trading = await arm(desk.dispatch, selected)
        cash = Decimal(10000)
        holding = Decimal(0)
        for quantity, price, side in (
            ("1", "99", "buy"), ("2", "103", "buy"), ("1", "100", "sell"),
            ("0.55", "111.58", "buy"), ("0.17234567", "111.98765439", "sell"),
            ("0.43123456", "90.51627384", "sell"), ("0.55", "111.58", "buy"),
            ("0.17234567", "111.98765439", "sell"),
        ):
            order = await preview(desk.dispatch, trading, quantity=quantity, price=price, side=side)
            terms = order["terms"]
            qty, gross = Decimal(quantity), Decimal(quantity) * Decimal(price)
            fee = gross / 1000
            assert Decimal(terms["availableBefore"]) == cash
            holding += qty if side == "buy" else -qty
            cash += -gross - fee if side == "buy" else gross - fee
            assert Decimal(terms["fee"]) == fee and Decimal(terms["holdingAfter"]) == holding
            assert Decimal(terms["availableAfter"]) == cash
            await native(desk, order)
            assert Decimal((await portfolio(desk, selected))["funds"]["available"]) == cash


async def test_budget_rollover_cannot_spend_the_cash_reserved_for_fees(tmp_path):
    async with session(tmp_path) as (_, desk):
        now = 1_767_225_600_000
        desk.clock = lambda: now
        for orders in (10, 9):
            now += 86_400_000
            selected = await grant(desk.dispatch)
            trading = await arm(desk.dispatch, selected)
            for _ in range(orders):
                await native(desk, await preview(desk.dispatch, trading, quantity="1", price="500"))
        before = await portfolio(desk, selected)
        assert before["funds"]["available"] == "490.5"
        with pytest.raises(Refused, match="TRADING_INSUFFICIENT_BALANCE"):
            await preview(desk.dispatch, trading, quantity="1", price="490.5")
        assert await portfolio(desk, selected) == before
        page = await desk.dispatch({"action": "history", "before": 0})
        assert len(page["records"]) == 20 and page["next"] == page["records"][-1]["number"]
        last = await desk.dispatch({"action": "history", "before": page["next"]})
        assert last["records"][0]["number"] < page["next"] and not last["next"]
        assert sum(r["event"] == "filled" for r in page["records"] + last["records"]) == 19


@pytest.mark.parametrize("fault", ["missing", "empty", "lost-control", "lost-journal", "lost-account"])
async def test_damaged_ledger_is_not_reseeded_or_unpaused(tmp_path, fault):
    import sqlite3
    from contextlib import closing

    async with session(tmp_path) as (runtime, desk):
        await desk.dispatch({"action": "stop", "controlRevision": 1})
        path = desk.journal.store.path
        store = runtime.store
    if fault == "missing":
        path.rename(path.with_name("preserved.sqlite3"))
    elif fault == "empty":
        path.write_bytes(b"")
    else:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute({"lost-control": "DELETE FROM exercise_control",
                        "lost-journal": "DROP TABLE exercise_records",
                        "lost-account": "DELETE FROM accounts"}[fault])
    before = path.read_bytes() if path.exists() else None
    async with session(tmp_path, store=store) as (_, desk):
        with pytest.raises(Refused, match="PRACTICE_STORAGE"):
            await desk.dispatch({"action": "open"})
        assert not desk.grants and not desk.journal and desk.failure
    assert (path.read_bytes() if path.exists() else None) == before


async def test_stop_does_not_depend_on_publisher_metadata_or_a_free_normal_slot(tmp_path, monkeypatch):
    from app.plugins.capabilities.practice import desk as module

    async with session(tmp_path) as (runtime, desk):
        quota = module.MAX_WAITERS
        selected = await grant(desk.dispatch)
        trading = await arm(desk.dispatch, selected)
        pending = await preview(desk.dispatch, trading)
        with monkeypatch.context() as m:
            def inaccessible():
                raise RuntimeError("publisher metadata unavailable")

            m.setattr(runtime.store, "locked_snapshot", inaccessible)
            m.setattr(module, "MAX_WAITERS", 0)
            with pytest.raises(Refused, match="BUSY"):
                await desk.dispatch({"action": "open"})
            stopped = await desk.dispatch({"action": "stop", "controlRevision": 999})
        assert stopped["stopped"] and not desk.stop_requests and not desk.waiters and module.MAX_WAITERS == quota
        assert (await desk.dispatch({"action": "open"}))["stopped"]
        with pytest.raises(Refused):
            await native(desk, pending)
        assert not (await portfolio(desk, selected))["fills"]


async def test_cancelled_waiter_keeps_ownership_until_the_transaction_releases(tmp_path, monkeypatch):
    import threading

    async with session(tmp_path) as (runtime, desk):
        selected = await grant(desk.dispatch)
        match = desk.journal.book.snapshot
        running, release = threading.Event(), threading.Event()

        def slow(*args):
            running.set()
            assert release.wait(5)
            return match(*args)

        monkeypatch.setattr(desk.journal.book, "snapshot", slow)
        async with asyncio.timeout(10):
            task = asyncio.create_task(portfolio(desk, selected))
            try:
                assert await asyncio.to_thread(running.wait, 5)
                task.cancel()
                await asyncio.sleep(0)
                assert desk.waiters == 1 and runtime.lock.locked()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not desk.waiters and not runtime.lock.locked()
        assert not (await portfolio(desk, selected))["fills"]


async def test_repricing_after_partial_sale_preserves_exact_cash_despite_repeating_average_cost(tmp_path):
    # A 301 USDT cost split across three units has a repeating average.
    # After the first sale, a 61 USDT mark carries equity below 10000
    # while realized balance stays above it. Their Decimal exponents differ.
    async with session(tmp_path) as (_, desk):
        selected = await grant(desk.dispatch)
        trading = await arm(desk.dispatch, selected)
        for qty, px, side in [("1", "97", "buy"), ("2", "102", "buy"), ("1", "102", "sell")]:
            await native(desk, await preview(desk.dispatch, trading, quantity=qty, price=px, side=side))
        quote = await preview(desk.dispatch, trading, quantity="1", price="61", side="sell")
        assert quote["terms"]["availableBefore"] == "9800.597"
        assert quote["terms"]["availableAfter"] == "9861.536"
        assert (await portfolio(desk, selected))["funds"]["available"] == "9800.597"
        await native(desk, quote)
        funds = (await portfolio(desk, selected))["funds"]
        assert funds["available"] == "9861.536" and funds["equity"] == "9922.536"


async def test_even_one_cash_unit_of_actual_disagreement_rolls_back(tmp_path, monkeypatch):
    from app.trading_accounts.service import TradingAccountService

    async with session(tmp_path) as (_, desk):
        selected = await grant(desk.dispatch)
        quote = await preview(desk.dispatch, await arm(desk.dispatch, selected))
        original = TradingAccountService.account_summary

        def wrong_summary(*args, **kwargs):
            summary = original(*args, **kwargs)
            if summary["positions"]:
                summary["available"] = "9699.7000000000000000001"
            return summary

        with monkeypatch.context() as context:
            context.setattr(TradingAccountService, "account_summary", wrong_summary)
            with pytest.raises(Refused, match="PRACTICE_MATCH_CHANGED"):
                await native(desk, quote)
        actual = await portfolio(desk, selected)
        assert not actual["fills"] and actual["cursor"] == quote["cursor"]
        assert actual["funds"]["available"] == "10000"


async def test_multi_day_mixed_asset_cash_and_receipts_match_an_independent_reference(tmp_path):
    import random
    from decimal import Decimal, localcontext

    rng = random.Random(1053)
    now = 1_767_225_600_000
    scale = 10**8
    # Reference quantities are integers in 1e-8 units and cash is in 1e-19
    # units. This model does not use the matcher's cost allocation or rounding.
    unit = 10**19
    cash = 10_000 * unit
    amounts = {name: 0 for name in ("BTC", "ETH", "SOL")}
    orders = set()

    def wire(n):
        return str(n // scale) + "." + str(n % scale).zfill(8)

    def scaled(value, factor=unit):
        with localcontext() as ctx:
            ctx.prec = 80
            return Decimal(value) * factor

    async with session(tmp_path) as (runtime, desk):
        desk.clock = lambda: now
        for _ in range(18):
            now += 86_400_000
            quota = 5000 * unit
            selected = await grant(desk.dispatch)
            trading = await arm(desk.dispatch, selected)
            for index in range(14):
                now += 250
                base = rng.choice(list(amounts))
                price = rng.randint(50 * scale, 190 * scale)
                sell = amounts[base] > scale // 10 and (rng.randrange(2) == 1 or cash < 1000 * unit)
                qty = rng.randint(scale // 10, min(amounts[base], scale) if sell else scale)
                fee = price * qty
                gross = fee * 1000
                order = await preview(desk.dispatch, trading, base=base, price=wire(price), quantity=wire(qty),
                                      side="sell" if sell else "buy")
                terms = order["terms"]
                assert scaled(terms["availableBefore"]) == cash
                assert scaled(terms["fee"]) == fee and scaled(terms["notional"]) == gross
                assert scaled(terms["remainingAfter"]) == quota - gross
                if index == 0:
                    assert (await native(desk, order, "decline"))["status"] == "cancelled"
                    with pytest.raises(Refused):
                        await native(desk, order)
                else:
                    reply = await native(desk, order)
                    assert reply["orderId"] not in orders
                    orders.add(reply["orderId"])
                    assert (await native(desk, order)) == reply
                    amounts[base] += -qty if sell else qty
                    cash += (gross if sell else -gross) - fee
                    quota -= gross
                    assert scaled(terms["availableAfter"]) == cash
                    assert scaled(terms["holdingAfter"], scale) == amounts[base]
                state = await portfolio(desk, selected)
                assert scaled(state["funds"]["available"]) == cash
                observed = {p["symbol"][:-4]: scaled(p["openQty"], scale) for p in state["positions"]}
                assert observed == {k: v for k, v in amounts.items() if v}
                assert len(state["fills"]) == min(20, len(orders))
            assert scaled((await desk.dispatch({"action": "open"}))["limits"]["remaining"]) == quota
        assert len(desk.journal.store.fills(desk.journal.book.account_id)) == len(orders) == 234
        assert cash == 93_891_395_771_092_815_402_568
        store = runtime.store
    async with session(tmp_path, store=store) as (_, desk):
        desk.clock = lambda: now
        access = await grant(desk.dispatch)
        assert scaled((await portfolio(desk, access))["funds"]["available"]) == cash
        before = cancelled = pages = 0
        seen = set()
        while True:
            page = await desk.dispatch({"action": "history", "before": before})
            pages += 1
            for row in page["records"]:
                if row["event"] == "filled":
                    assert row["orderId"] not in seen
                    seen.add(row["orderId"])
                cancelled += int(row["event"] == "cancelled")
            if not page["next"]:
                break
            before = page["next"]
        assert seen == orders and cancelled == 18 and pages == 15


async def test_rollback_same_package_and_rotated_signer_cannot_inherit_trade_authority(tmp_path):
    key = SigningKey.generate()
    async with session(tmp_path, keys={PID: key}) as (runtime, desk):
        call = desk.dispatch
        store = runtime.store
        first = (await call({"action": "open"}))["cards"][0]["actor"]
        selected = await grant(call)
        original = await preview(call, await arm(call, selected))
        install(runtime, tmp_path, PID, key, version="0.1.1")
        await runtime.reconcile()
        newer = await preview(call, await arm(call, await grant(call)))
        rollback = store.review(first["packageSha256"])
        assert rollback["localReview"]["rollback"]
        store.activate(first["packageSha256"], **request(rollback))
        await runtime.reconcile()
        card = (await call({"action": "open"}))["cards"][0]
        assert card["actor"]["packageSha256"] == first["packageSha256"]
        assert card["actor"]["instanceId"] != first["instanceId"]
        assert card["actor"]["generation"] > first["generation"] and card["grant"] is None
        for order in original, newer:
            with pytest.raises(Refused):
                await native(desk, order)
        rotated = await preview(call, await arm(call, await grant(call)))
        update = install(runtime, tmp_path, PID, SigningKey.generate(), version="0.2.0")
        assert update["localReview"]["keyChanged"]
        await runtime.reconcile()
        final = (await call({"action": "open"}))["cards"][0]
        assert final["actor"]["publisherKeyId"] != first["publisherKeyId"] and final["grant"] is None
        with pytest.raises(Refused):
            await native(desk, rotated)
        assert not (await portfolio(desk, await grant(call)))["fills"]


async def test_only_one_runtime_may_own_the_profile_and_the_successor_cannot_confirm(tmp_path):
    from app.plugins.security.errors import PlatformSecurityError

    async with session(tmp_path) as (runtime, original):
        call = original.dispatch
        pending = await preview(call, await arm(call, await grant(call)))
        store = runtime.store
        with pytest.raises(PlatformSecurityError) as conflict:
            async with session(tmp_path, store=store):
                pytest.fail("Concurrent profile owner")
        assert conflict.value.code == "PLUGIN_SECURITY_LOCK_TIMEOUT"
        assert await native(original, pending, "inspect") == pending
    async with session(tmp_path, store=store) as (_, successor):
        history = await successor.dispatch({"action": "history", "before": 0})
        assert history["records"][0]["event"] == "interrupted"
        with pytest.raises(Refused):
            await native(successor, pending)
        assert not (await portfolio(successor, await grant(successor.dispatch)))["fills"]


async def test_unexpected_journal_owner_change_invalidates_an_inflight_ticket(tmp_path):
    async with session(tmp_path) as (_, desk):
        call = desk.dispatch
        pending = await preview(call, await arm(call, await grant(call)))
        with desk.journal.store.transaction() as db:
            db.execute("UPDATE exercise_control SET owner='different' WHERE id=1")
        with pytest.raises(Refused, match="PRACTICE_OWNER_CHANGED"):
            await native(desk, pending)
        assert not desk.grants and desk.failure
        assert not desk.journal.store.fills(desk.journal.book.account_id)


async def test_a_second_file_link_invalidates_the_grant_until_restart(tmp_path):
    async with session(tmp_path) as (_, desk):
        call = desk.dispatch
        pending = await preview(call, await arm(call, await grant(call)))
        link = tmp_path / "duplicate.sqlite3"
        link.hardlink_to(desk.journal.store.path)
        try:
            with pytest.raises(Refused, match="PRACTICE_STORAGE"):
                await native(desk, pending)
        finally:
            link.unlink()
        assert not desk.grants
        overview = await call({"action": "open"})
        assert overview["stopped"] and overview["restartRequired"]
        selected = await grant(call)
        with pytest.raises(Refused, match="PRACTICE_STOPPED"):
            await arm(call, selected)
        assert not (await portfolio(desk, selected))["fills"]
