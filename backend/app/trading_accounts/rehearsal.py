"""Host-owned local projections and the isolated, single-account spot exercise.

No live market, replay session or exchange account is bound to this store.
All writes use the existing practice order path inside the caller's transaction.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
from pathlib import Path

from .models import TradingAccountError, dec_str
from .service import TradingAccountService
from .store import TradingStore


TERMS = {
    "initialBalance": "10000", "takerFeeRate": "0.001", "makerFeeRate": "0.001",
    "slippageBps": "0", "leverage": "1", "positionMode": "ONE_WAY",
}
MAX_POSITIONS = 32
MAX_FILLS = 20
# Eight places each for quantity and price, plus three for the fee rate.
CASH_UNIT = Decimal("1e-19")


def _reject(code: str):
    raise TradingAccountError(code, code, status=409)


def accounts(service: TradingAccountService) -> list[dict]:
    return service.store.all(
        "SELECT id,name,quote_currency AS quote FROM accounts "
        "WHERE kind='practice' AND archived=0 ORDER BY created_at_ms,id"
    )


def projection(service: TradingAccountService, account_id: str, sections: list[str]) -> dict:
    """Copy the requested public columns from one committed read. No trade journal."""
    store = service.store
    with store.read_snapshot():
        account = store.account(account_id)
        if not account or account["archived"] or account["kind"] != "practice":
            _reject("PRACTICE_ACCOUNT_CHANGED")
        result = {"cursor": store.state_cursor(), "quote": account["quote_currency"]}
        if "funds" in sections or "positions" in sections:
            # Pin mark observations like the account stream without asking for
            # any journal records, trade legs or optional linked entries.
            with service._pinned_account_view():
                view = service.account_summary(account_id)
            result["valuation"] = view["valuationStatus"]
            if "funds" in sections:
                result["funds"] = {key: view[key] for key in
                                   ("balance", "equity", "available", "usedMargin", "unrealizedPnl")}
            if "positions" in sections:
                result["positionCount"] = len(view["positions"])
                result["positions"] = [
                    {k: row[k] for k in ("exchange", "marketType", "symbol", "direction", "openQty",
                                         "avgEntryPrice", "markPrice", "markAtMs", "markSource", "unrealizedPnl")}
                    for row in view["positions"][:MAX_POSITIONS]
                ]
        if "fills" in sections:
            rows = store.all(
                "SELECT exchange,market_type,symbol,side,price,qty,fee,fee_currency,ts_ms FROM fills "
                "WHERE account_id=? ORDER BY ts_ms DESC,seq DESC LIMIT ?", (account_id, MAX_FILLS)
            )
            result["fills"] = [
                {"exchange": r["exchange"], "marketType": r["market_type"], "symbol": r["symbol"],
                 "side": r["side"], "price": dec_str(r["price"]), "quantity": dec_str(r["qty"]),
                 "fee": dec_str(r["fee"]), "feeCurrency": r["fee_currency"], "timeMs": r["ts_ms"]}
                for r in rows
            ]
        return result


class Rehearsal:
    """This instance owns only the private exercise database, never a regular service."""

    def __init__(self, path: Path, *, create: bool):
        self.store = TradingStore(path)
        try:
            entries = self.store.accounts()
            if create and not entries:
                self.account_id = self._service().create_account({
                    "kind": "practice", "name": "Rehearsal", "quoteCurrency": "USDT", "settings": TERMS,
                })["id"]
            elif not create and len(entries) == 1:
                self.account_id = entries[0]["id"]
            else:
                _reject("PRACTICE_ACCOUNT_CHANGED")
            self._validate()
        except BaseException:
            self.close()
            raise

    def _service(self, now_ms: int | None = None) -> TradingAccountService:
        # A short-lived service keeps tentative marks and the position cache inside the savepoint.
        kwargs = {} if now_ms is None else {"clock": lambda: now_ms}
        return TradingAccountService(self.store, snapshot_dir=self.store.path.parent / "unused", **kwargs)

    def _validate(self) -> None:
        account = self.store.account(self.account_id)
        if (not account or account["kind"] != "practice" or account["archived"]
                or account["quote_currency"] != "USDT" or account["settings"] != TERMS
                or self.store.orders(self.account_id, status="working", limit=1)):
            _reject("PRACTICE_ACCOUNT_CHANGED")

    def _settled_cash(self) -> Decimal:
        """Sum cash, never a rounded average cost, for this fully paid spot book."""
        deposits = self.store.cash_flows(self.account_id)
        if (len(deposits) != 1 or deposits[0]["kind"] != "initial"
                or deposits[0]["amount"] != Decimal(TERMS["initialBalance"])):
            _reject("PRACTICE_ACCOUNT_CHANGED")
        cash = deposits[0]["amount"]
        fills = self.store.all(
            "SELECT side,price,qty,fee,fee_currency FROM fills WHERE account_id=? ORDER BY seq",
            (self.account_id,),
        )
        rate = Decimal(TERMS["takerFeeRate"])
        for row in fills:
            gross = row["price"] * row["qty"]
            if (row["side"] not in ("buy", "sell") or row["fee_currency"] != "USDT"
                    or row["fee"] != gross * rate or row["fee"] != row["fee"].quantize(CASH_UNIT)):
                _reject("PRACTICE_MATCH_CHANGED")
            cash += (gross if row["side"] == "sell" else -gross) - row["fee"]
        return cash

    @staticmethod
    def _reconcile(funds, cash: Decimal) -> None:
        # The general engine splits realized cost pro rata on partial sells.
        # Check its derived estimate at the *finest* representable cash unit.
        # Never round actual quantities, fees or the settlement used for risk.
        equity = cash + Decimal(funds["usedMargin"])
        if (Decimal(funds["available"]).quantize(CASH_UNIT) != cash
                or Decimal(funds["equity"]).quantize(CASH_UNIT) != equity):
            _reject("PRACTICE_MATCH_CHANGED")
        funds.update(available=dec_str(cash), equity=dec_str(equity))

    def snapshot(self, sections: list[str], now_ms: int) -> dict:
        with self.store.read_snapshot(), localcontext() as ctx:
            ctx.prec = 48
            self._validate()
            view = projection(self._service(now_ms), self.account_id, sections)
            if "funds" in view:
                self._reconcile(view["funds"], self._settled_cash())
            return view

    def match(self, conn, *, client_id: str, base: str, side: str,
              quantity: Decimal, price: Decimal, now_ms: int) -> dict:
        """Execute one immediate hypothetical cash trade. The caller may roll this back."""
        if not conn.in_transaction:
            raise RuntimeError("the rehearsal needs a ledger transaction")
        self._validate()
        if self.store.order(client_id) is not None:
            _reject("PRACTICE_DUPLICATE")
        with localcontext() as ctx:
            ctx.prec = 48
            service = self._service(now_ms)
            instrument = ("rehearsal", "spot", base + "USDT")
            # Each user-selected hypothetical price is a fresh local observation.
            # Reuse the cursor and matching path. No external feed runs for this store.
            service._seed_cursor(conn, instrument, None, price, now_ms)
            before = service.account_summary(self.account_id)
            cash = self._settled_cash()
            self._reconcile(before, cash)
            gross = price * quantity
            fee = gross * Decimal(TERMS["takerFeeRate"])
            if side == "buy" and gross + fee > cash:
                _reject("TRADING_INSUFFICIENT_BALANCE")
            result = service._place_order(conn, self.account_id, {
                "clientOrderId": client_id, "exchange": instrument[0], "marketType": instrument[1],
                "symbol": instrument[2], "side": side, "type": "market", "qty": dec_str(quantity),
            })
            order = result["order"]
            fills = self.store.all("SELECT * FROM fills WHERE order_id=?", (client_id,))
            if (order["status"] != "filled" or len(fills) != 1 or result["waitsForOpen"]
                    or fills[0]["account_id"] != self.account_id or fills[0]["price"] != price
                    or fills[0]["qty"] != quantity or fills[0]["fee"] != fee or fills[0]["side"] != side
                    or fills[0]["fee_currency"] != "USDT" or fills[0]["symbol"] != instrument[2]):
                _reject("PRACTICE_MATCH_CHANGED")
            after = service.account_summary(self.account_id)
            net = gross + fee if side == "buy" else gross - fee
            settled = cash + (-net if side == "buy" else net)
            self._reconcile(after, settled)
            if settled < 0 or len(after["positions"]) > MAX_POSITIONS:
                _reject("PRACTICE_EXPOSURE")
            # A cash spot fill cannot mint credit or leave a short position.
            # Check the native result independently before it becomes a quote.
            def holding(view):
                return next((Decimal(p["openQty"]) for p in view["positions"] if p["symbol"] == instrument[2]),
                            Decimal(0))

            if (holding(after) != holding(before) + (quantity if side == "buy" else -quantity)
                    or any(p["direction"] != "long" for p in after["positions"])):
                _reject("PRACTICE_MATCH_CHANGED")
            return {
                "base": base, "side": side, "quantity": dec_str(quantity), "price": dec_str(price),
                "notional": dec_str(gross), "fee": dec_str(fee),
                "net": dec_str(net),
                "availableBefore": before["available"], "availableAfter": after["available"],
                "holdingAfter": dec_str(holding(after)),
            }

    def close(self) -> None:
        self.store.close()
