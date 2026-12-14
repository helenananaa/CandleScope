"""Resumable REST backfill plus raw WS observations and periodic reconciliation."""
from __future__ import annotations

import asyncio
import calendar
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import ccxt

from . import normalization as normal
from .normalization import AccountDataError, Contract
from .okx import OKX_AUTH_ERRORS, account_identity
from .repository import AccountRepository

HISTORY = {
    "fills":("privateGetTradeFillsHistory","billId",normal.fill),
    "bills":("privateGetAccountBillsArchive","billId",normal.bill),
    "orders":("privateGetTradeOrdersHistoryArchive","ordId",normal.order),
}
FUNDING_PAGES = 10  # Per list: at most 1,000 deposits, withdrawals or transfers in three months.
TERMINAL_ERRORS = frozenset({"READONLY_KEY_REQUIRED", "HEDGE_ACCOUNT_REQUIRED",
                            "ACCOUNT_AUTHENTICATION_FAILED", "ACCOUNT_IDENTITY_CHANGED"}) | OKX_AUTH_ERRORS


class RouteFailover(Exception):
    """The proxy route kept failing; the owner reconnects through another route."""


def three_months_before(now_ms: int) -> int:
    now = datetime.fromtimestamp(now_ms/1000,UTC)
    month_index = now.year*12 + now.month-1 - 3
    year, month_zero = divmod(month_index,12)
    month = month_zero+1
    earlier = now.replace(year=year,month=month,day=min(now.day,calendar.monthrange(year,month)[1]))
    return int(earlier.timestamp()*1000)


def error_code(exc: BaseException) -> str:
    if isinstance(exc,AccountDataError):
        return exc.code
    if isinstance(exc,ccxt.AuthenticationError):
        return "ACCOUNT_AUTHENTICATION_FAILED"
    if isinstance(exc,ccxt.RateLimitExceeded):
        return "ACCOUNT_RATE_LIMITED"
    if isinstance(exc,ccxt.NetworkError):
        return "ACCOUNT_NETWORK_UNAVAILABLE"
    return "ACCOUNT_SYNC_FAILED"


def response_rows(response: Any, limit: int = 100) -> list[dict]:
    if (not isinstance(response,dict) or response.get("code") != "0"
            or not isinstance(response.get("data"),list) or len(response["data"]) > limit
            or not all(isinstance(row,dict) for row in response["data"])):
        raise AccountDataError("EXCHANGE_RESPONSE_INVALID")
    return response["data"]


def uncovered_ranges(start: int, end: int, coverage: list[dict]) -> list[tuple[int,int]]:
    gaps = []
    cursor = start
    for row in sorted(coverage,key=lambda row:row["start_ms"]):
        if row["end_ms"] < cursor:
            continue
        if row["start_ms"] > end:
            break
        if row["start_ms"] > cursor:
            gaps.append((cursor,min(end,row["start_ms"]-1)))
        cursor = max(cursor,row["end_ms"]+1)
        if cursor > end:
            return gaps
    if cursor <= end:
        gaps.append((cursor,end))
    return gaps


@dataclass
class _ScanRound:
    remaining: list[str]
    full: bool
    overflows: int


class AccountSynchronizer:
    def __init__(self, repository: AccountRepository, client, *, now_ms=None, state_changed=None,
                 network_result=None):
        self.state_changed = state_changed or (lambda: None)
        # Called with None after a reconcile succeeds and with the error after a network
        # failure; returning True ends run() with RouteFailover.
        self.network_result = network_result or (lambda error: False)
        self.repository = repository
        self.client = client
        self.now_ms = now_ms or (lambda:int(time.time()*1000))
        self.contracts: dict[str,Contract] = {}
        self.last_full_scan = 0
        self.last_position_history_ms = 0
        self.last_fee_rates_ms = 0
        self.last_funding_balances_ms = 0
        self.last_funding_history_ms = 0
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.changed = asyncio.Event()
        self.stream_status = "waiting"
        self.last_ws_received_ms: int | None = None
        self.ws_error: str | None = None
        self.overflow = False
        self.overflows = 0
        self.ignored_contracts = 0
        self.requested_full = False
        self._round: _ScanRound | None = None
        self.channel_errors: dict[str,str] = {}

    async def initialize(self, expected_uid: str) -> None:
        identity = account_identity(await self.client.privateGetAccountConfig())
        if identity["venueUid"] != expected_uid:
            raise AccountDataError("ACCOUNT_IDENTITY_CHANGED")
        markets = await self.client.load_markets()
        metadata = []
        for market in markets.values():
            raw = market.get("info")
            if not isinstance(raw,dict):
                raise AccountDataError("CONTRACT_METADATA_UNAVAILABLE")
            try:
                contract = Contract.from_okx(raw)
            except AccountDataError as exc:
                if exc.code in {"UNSUPPORTED_CONTRACT","UNSUPPORTED_PRODUCT"}:
                    self.ignored_contracts += 1
                    continue
                raise
            self.contracts[contract.instrument] = contract
            metadata.append({"raw":raw,"normalized":contract.wire()})
        if not self.contracts:
            raise AccountDataError("CONTRACT_METADATA_UNAVAILABLE")
        await asyncio.to_thread(self.repository.save_snapshot,"contracts",metadata,self.now_ms())

    def contract(self, raw: dict) -> Contract | None:
        instrument = raw.get("instId")
        if isinstance(instrument,str) and "-USDC-" in instrument:
            return None  # Explicitly outside the two user-selected settlement scopes.
        contract = self.contracts.get(instrument)
        if contract is None:
            raise AccountDataError("CONTRACT_METADATA_UNAVAILABLE")
        return contract

    def observe(self, message: dict) -> None:
        try:
            self.queue.put_nowait((self.now_ms(),message))
        except asyncio.QueueFull:
            self.overflow = True
            self.overflows += 1
            self.ws_error = "ACCOUNT_STREAM_OVERFLOW"
        self.changed.set()
        self.state_changed()

    async def consume(self) -> None:
        while True:
            received, message = await self.queue.get()
            try:
                channel = message["arg"]["channel"]
                await asyncio.to_thread(self.repository.observe,channel,message["data"],received_ms=received)
                self.last_ws_received_ms = received
                self.channel_errors.pop(channel,None)
                self.ws_error = next(iter(self.channel_errors.values()),None)
                self.stream_status = "reconnecting" if self.channel_errors else "observed"
                self.changed.set()
                self.state_changed()
            finally:
                self.queue.task_done()

    async def watch(self, channel: str) -> None:
        delay = 1
        while True:
            try:
                if channel == "orders":
                    await self.client.watch_orders(params={"type":"swap"})
                elif channel == "positions":
                    await self.client.watch_positions(params={"instType":"SWAP"})
                else:
                    await self.client.watch_balance()
                delay = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.stream_status = "reconnecting"
                self.ws_error = self.channel_errors[channel] = error_code(exc)
                self.changed.set()
                self.state_changed()
                await asyncio.sleep(delay)
                delay = min(delay*2,60)

    async def project(self, kind: str, raw_rows: list[dict]) -> list[tuple[str,dict,dict]]:
        _, identity_key, normalize = HISTORY[kind]
        # A malformed exchange record is evidence too. Preserve it before
        # projection fails; the historical cursor must remain retryable.
        await asyncio.to_thread(self.repository.observe_rest,kind,raw_rows,identity_key)
        projected = []
        for raw in raw_rows:
            key = normal.identifier(raw.get(identity_key))
            if kind == "bills":
                value = normalize(raw)
            else:
                contract = self.contract(raw)
                if contract is None:
                    continue
                value = normalize(raw,contract)
            projected.append((key,raw,value))
        return projected

    async def recent(self) -> None:
        # A long initial backfill must not hide incoming activity. These bounded
        # head reads are provisional observations, never proof of full coverage.
        for kind,(method,_,_) in HISTORY.items():
            params = {"begin":str(max(0,self.now_ms()-10*60*1000)),"end":str(self.now_ms()),"limit":"100"}
            if kind != "bills":
                params["instType"] = "SWAP"
            rows = response_rows(await getattr(self.client,method)(params))
            await asyncio.to_thread(self.repository.ingest_recent,kind,await self.project(kind,rows))

    async def history(self, kind: str, *, full: bool, page_budget: int = 20) -> bool:
        now = self.now_ms()
        account = await asyncio.to_thread(self.repository.account)
        if account is None:
            raise AccountDataError("ACCOUNT_NOT_CONNECTED")
        available_from = three_months_before(now)
        scans = await asyncio.to_thread(self.repository.scans)
        coverage = [row for row in await asyncio.to_thread(self.repository.coverage) if row["kind"] == kind]
        unfinished = next((row for row in scans if row["kind"] == kind and not row["complete"]),None)
        if unfinished is not None and unfinished["start_ms"] < available_from:
            for start,end in uncovered_ranges(unfinished["start_ms"],min(available_from-1,unfinished["end_ms"]),coverage):
                await asyncio.to_thread(self.repository.mark_gap,kind,start,end,
                                        abandon_scan=unfinished["end_ms"] < available_from)
            if unfinished["end_ms"] < available_from:
                await asyncio.to_thread(self.repository.discard_expired_scan,kind,unfinished["end_ms"])
                unfinished = None
            else:
                unfinished = await asyncio.to_thread(self.repository.trim_scan, kind, unfinished, available_from)
        through = max((row["end_ms"] for row in coverage),default=account["requested_from_ms"])
        if through < available_from:
            for start,end in uncovered_ranges(through,available_from-1,coverage):
                await asyncio.to_thread(self.repository.mark_gap,kind,start,end)
        start = max(available_from,account["requested_from_ms"] if full else through-10*60*1000)
        scan = unfinished or await asyncio.to_thread(self.repository.start_scan,kind,start,now)
        method, identity_key, _ = HISTORY[kind]
        for _ in range(page_budget):
            params = {"begin":str(scan["start_ms"]),"end":str(scan["end_ms"]),"limit":"100"}
            if kind != "bills":
                params["instType"] = "SWAP"
            if scan["cursor"]:
                params["after"] = scan["cursor"]
            raw_rows = response_rows(await getattr(self.client,method)(params))
            projected = await self.project(kind,raw_rows)
            cursor = normal.identifier(raw_rows[-1].get(identity_key)) if raw_rows else None
            await asyncio.to_thread(self.repository.page,kind,scan["cursor"],projected,
                                    next_cursor=cursor,complete=not raw_rows)
            if not raw_rows:
                return True
            scan = {**scan,"cursor":cursor}
            await asyncio.sleep(0)
        return False

    async def current(self) -> None:
        positions = response_rows(await self.client.privateGetAccountPositions({"instType":"SWAP"}),1000)
        normalized_positions = []
        for raw in positions:
            contract = self.contract(raw)
            if contract is not None:
                normalized_positions.append(normal.position(raw,contract))
        await asyncio.to_thread(self.repository.save_snapshot,"positions",
                                {"raw":positions,"positions":normalized_positions},self.now_ms())
        # Open orders also paginate: one page must never masquerade as the full set.
        orders, seen, after = [], set(), None
        for _ in range(100):
            params = {"instType":"SWAP","limit":"100"}
            if after:
                params["after"] = after
            page = response_rows(await self.client.privateGetTradeOrdersPending(params))
            if not page:
                break
            after = normal.identifier(page[-1].get("ordId"))
            if after in seen:
                raise AccountDataError("SYNC_CURSOR_STALLED")
            seen.add(after)
            for raw in page:
                contract = self.contract(raw)
                if contract is not None:
                    orders.append({"raw":raw,"order":normal.order(raw,contract)})
        else:
            raise AccountDataError("OPEN_ORDER_PAGE_BUDGET")
        await asyncio.to_thread(self.repository.save_snapshot,"open_orders",orders,self.now_ms())
        balance = response_rows(await self.client.privateGetAccountBalance(),10)
        await asyncio.to_thread(self.repository.save_snapshot,"balances",balance,self.now_ms())

    async def reconcile(self, *, force_full: bool = False) -> bool:
        account = await asyncio.to_thread(self.repository.account)
        identity = account_identity(await self.client.privateGetAccountConfig())
        if account is None or identity["venueUid"] != account["venue_uid"]:
            raise AccountDataError("ACCOUNT_IDENTITY_CHANGED")
        await self.current()
        await self.recent()
        now = self.now_ms()
        if force_full:
            self.requested_full = True
        if self._round is None:
            scans = {row["kind"]: row for row in await asyncio.to_thread(self.repository.scans)}
            pending = [kind for kind in HISTORY if kind in scans and not scans[kind]["complete"]]
            # A cursor inherited from another session has no proof that this
            # request preceded it. Finish that round without crediting a rescan.
            if pending:
                remaining = [kind for kind in HISTORY if kind in pending or kind not in scans]
                self._round = _ScanRound(remaining, False, self.overflows)
            else:
                full = self.requested_full or self.overflow or now - self.last_full_scan >= 3_600_000
                self._round = _ScanRound(list(HISTORY), full, self.overflows)
                # Only consume requests present when a fresh round starts.
                # Requests arriving during any of its pages remain pending.
                self.requested_full = False

        scan = self._round
        for kind in scan.remaining.copy():
            if await self.history(kind, full=scan.full):
                scan.remaining.remove(kind)
        if not scan.remaining:
            await self.position_history(force=scan.full)
            await self.fee_rates(force=scan.full)
            await self.funding(force=scan.full)
            if scan.full:
                self.last_full_scan = now
                if self.overflows == scan.overflows:
                    self.overflow = False
            self._round = None
            if not self.requested_full and now - self.last_full_scan < 3_600_000:
                await asyncio.to_thread(self.repository.status, "synced", success=True)
                return True
        await asyncio.to_thread(self.repository.status, "syncing")
        return False

    async def position_history(self, *, force: bool = False) -> None:
        now = self.now_ms()
        if not force and now - self.last_position_history_ms < 60_000:
            return
        self.last_position_history_ms = now
        floor = three_months_before(now)
        cursor = None
        records = {}
        try:
            for page in range(20):
                params = {"instType": "SWAP", "limit": "100"}
                if cursor is not None:
                    params["after"] = str(cursor)
                # OKX returns every row sharing the boundary uTime, so a page
                # may exceed its requested limit. The total is still bounded.
                rows = response_rows(await self.client.privateGetAccountPositionsHistory(params), 1000)
                times = [normal.timestamp(row.get("uTime")) for row in rows]
                if cursor is not None and any(value >= cursor for value in times):
                    raise AccountDataError("POSITION_HISTORY_CURSOR_STALLED")
                for row, updated in zip(rows, times, strict=True):
                    if row.get("instType") != "SWAP" or updated > now or normal.timestamp(row.get("cTime")) > updated:
                        raise AccountDataError("POSITION_HISTORY_INVALID")
                    if floor <= updated <= now:
                        key = (normal.identifier(row.get("posId")), normal.timestamp(row.get("cTime")), updated)
                        if key in records and records[key] != row:
                            raise AccountDataError("POSITION_HISTORY_CONFLICT")
                        records[key] = row
                if len(records) > 5000:
                    raise AccountDataError("POSITION_HISTORY_RECORD_LIMIT")
                if not rows or min(times) < floor:
                    payload = {"rows": list(records.values()), "fromMs": floor, "throughMs": now,
                               "complete": True, "pages": page + 1}
                    await asyncio.to_thread(self.repository.save_snapshot, "position_history", payload, self.now_ms())
                    await asyncio.to_thread(self.repository.save_snapshot, "position_history_state",
                                            {"error": None, "complete": True}, self.now_ms())
                    return
                cursor = min(times)
            raise AccountDataError("POSITION_HISTORY_PAGE_BUDGET")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = error_code(exc)
            if code in TERMINAL_ERRORS:
                raise
            # Optional corroborating evidence cannot erase successfully read
            # fills/bills or make their synchronization appear to have failed.
            await asyncio.to_thread(self.repository.save_snapshot, "position_history_state",
                                    {"error": code, "complete": False}, self.now_ms())

    async def fee_rates(self, *, force: bool = False) -> None:
        """Read the account's fee tier at most hourly; a failure never fails the round."""
        now = self.now_ms()
        if not force and self.last_fee_rates_ms and now - self.last_fee_rates_ms < 60*60*1000:
            return
        self.last_fee_rates_ms = now
        try:
            rows = response_rows(await self.client.privateGetAccountTradeFee({"instType": "SWAP"}), 1)
            if len(rows) != 1:
                raise AccountDataError("FEE_RATES_UNAVAILABLE")
            payload = {"raw": rows[0], "rates": normal.fee_rates(rows[0])}
            await asyncio.to_thread(self.repository.save_snapshot, "fee_rates", payload, self.now_ms())
            await asyncio.to_thread(self.repository.save_snapshot, "fee_rates_state", {"error": None}, self.now_ms())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = error_code(exc)
            if code in TERMINAL_ERRORS:
                raise
            # Estimates are optional: keep the last good rates and say why they are old.
            await asyncio.to_thread(self.repository.save_snapshot, "fee_rates_state", {"error": code}, self.now_ms())

    async def funding(self, *, force: bool = False) -> None:
        """Funding account balances each minute and its history every five (#575 PL-6).

        Both are optional: a failure keeps the last values, says why, and never fails the round.
        """
        now = self.now_ms()
        if force or now - self.last_funding_balances_ms >= 60_000:
            self.last_funding_balances_ms = now
            await self._optional("funding_balances", self._funding_balances)
        if force or now - self.last_funding_history_ms >= 5 * 60_000:
            self.last_funding_history_ms = now
            await self._optional("funding_history", self._funding_history)

    async def _optional(self, kind: str, read) -> None:
        try:
            payload = await read()
            await asyncio.to_thread(self.repository.save_snapshot, kind, payload, self.now_ms())
            state = {"error": None, **({"complete": payload["complete"]} if "complete" in payload else {})}
            await asyncio.to_thread(self.repository.save_snapshot, kind + "_state", state, self.now_ms())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = error_code(exc)
            if code in TERMINAL_ERRORS:
                raise
            await asyncio.to_thread(self.repository.save_snapshot, kind + "_state", {"error": code}, self.now_ms())

    async def _funding_balances(self) -> dict:
        rows = response_rows(await self.client.privateGetAssetBalances({}), 1000)
        return {"balances": [normal.funding_balance(row) for row in rows]}

    async def _funding_history(self) -> dict:
        now = self.now_ms()
        floor = three_months_before(now)
        deposits, deposits_complete = await self._by_time("privateGetAssetDepositHistory", normal.deposit, floor)
        withdrawals, withdrawals_complete = await self._by_time("privateGetAssetWithdrawalHistory", normal.withdrawal, floor)
        transfers, transfers_complete = await self._transfers(floor, now)
        return {"deposits": deposits, "withdrawals": withdrawals, "transfers": transfers, "fromMs": floor,
                "throughMs": now, "complete": deposits_complete and withdrawals_complete and transfers_complete}

    async def _by_time(self, method: str, normalize, floor: int) -> tuple[list[dict], bool]:
        """Newest first back to `floor`, at most FUNDING_PAGES pages.

        `after` is a time here, so each page asks again for the oldest time already seen:
        rows sharing that time are not lost, and the ids remove the repeats.
        """
        records: dict[str, dict] = {}
        cursor = None
        for _ in range(FUNDING_PAGES):
            params = {"limit": "100"} if cursor is None else {"limit": "100", "after": str(cursor + 1)}
            rows = [normalize(row) for row in response_rows(await getattr(self.client, method)(params))]
            fresh = [row for row in rows if row["id"] not in records]
            records.update((row["id"], row) for row in rows if row["eventTimeMs"] >= floor)
            if len(rows) < 100 or min(row["eventTimeMs"] for row in rows) < floor:
                return sorted(records.values(), key=lambda row: -row["eventTimeMs"]), True
            if not fresh:
                break  # A full page of one time: stop instead of asking for it again.
            cursor = min(row["eventTimeMs"] for row in rows)
        return sorted(records.values(), key=lambda row: -row["eventTimeMs"]), False

    async def _transfers(self, floor: int, now: int) -> tuple[list[dict], bool]:
        """Transfers in and out of the trading account, from its bills (type 1)."""
        records, cursor = [], None
        for _ in range(FUNDING_PAGES):
            params = {"type": "1", "begin": str(floor), "end": str(now), "limit": "100"}
            if cursor is not None:
                params["after"] = cursor
            rows = response_rows(await self.client.privateGetAccountBillsArchive(params))
            records.extend(normal.transfer(row) for row in rows)
            if len(rows) < 100:
                return records, True
            cursor = normal.identifier(rows[-1].get("billId"))
        return records, False

    async def run(self) -> None:
        tasks = [asyncio.create_task(self.consume())]
        tasks.extend(asyncio.create_task(self.watch(channel)) for channel in ["orders","positions","account"])
        delay = 1
        try:
            while True:
                self.changed.clear()
                if tasks[0].done():
                    tasks[0].result()
                try:
                    complete = await self.reconcile()
                    delay = 30 if complete else 1
                    self.network_result(None)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    code = error_code(exc)
                    await asyncio.to_thread(self.repository.status,"error",error=code)
                    if code in TERMINAL_ERRORS:
                        raise
                    if code == "ACCOUNT_NETWORK_UNAVAILABLE" and self.network_result(exc):
                        raise RouteFailover() from exc
                    delay = min(max(delay*2,2),60)
                try:
                    await asyncio.wait_for(self.changed.wait(),timeout=delay)
                    await asyncio.sleep(1)  # Coalesce private events and respect REST budgets.
                except TimeoutError:
                    pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
