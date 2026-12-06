"""Host-owned order IDs and entry quantity allocation over one net account.

Lots allocate quantities only. Cash, PnL, fees and the average-cost position are
always the kernel ledger; this module never maintains a second account.
"""
from decimal import Decimal
from .errors import BacktestError
from app.simulation.ohlc_path import PATH_CLOCKS
from app.simulation.spot_cash_account import SpotCashAccount

ZERO = Decimal(0)
LIVE = {"OPEN", "PARTIAL"}


class ExternalOrders:
    def __init__(self, kernel, *, price_tick=None, fidelity="BAR_APPROX"):
        self.kernel = kernel
        self.bindings, self.details = {}, {}
        self.staged_bindings = {}
        self.lots, self.allocations = [], []
        self.pyramiding = None
        self.metadata_contract = None
        from .pine_entry_risk import PineEntryRisk
        self.entry_risk = PineEntryRisk()
        self.risk_stops = None
        self._price_tick = None if price_tick is None else Decimal(str(price_tick))
        self.fidelity = fidelity
        self.execution_reporter = kernel.execution_reporter
        kernel.execution_reporter = self.on_execution
        kernel.order_policy = self.prepare_order
        if getattr(kernel, "bar_clock", None) in PATH_CLOCKS:
            kernel.path_level_provider = self.path_levels
        if hasattr(kernel, "_resting_filter_enabled"):
            kernel._resting_filter_enabled = False

    @property
    def price_tick(self):
        if self.kernel.account_model == "LINEAR_PERP_ONE_WAY_V2":
            return self.kernel.account.tick
        return self._price_tick

    def configure(self, limit):
        if type(limit) is not int or not 1 <= limit <= 64:
            raise BacktestError("EXTERNAL_UNSUPPORTED", "pyramiding must be an integer from 1 to 64")
        if self.pyramiding is not None and self.pyramiding != limit:
            raise BacktestError("EXTERNAL_NONCAUSAL_PREFIX", "pyramiding changed during the run")
        self.pyramiding = limit

    def negotiate_metadata(self, contract):
        from .pine_order_metadata import CONTRACT
        if contract not in (None, CONTRACT) or (self.metadata_contract is not None and contract != self.metadata_contract):
            raise BacktestError("EXTERNAL_PROTOCOL_ERROR", "Pine order metadata contract changed")
        self.metadata_contract = contract

    def path_levels(self):
        """Visit a dormant trailing activation before ratcheting its watermark."""
        levels = []
        for order in tuple(self.kernel._live_orders()):
            detail = self.details.get(order.order_id, {})
            if not detail.get("trailing") or detail.get("watermark") is not None:
                continue
            position = self.owned(detail["owner"])
            if not position:
                continue
            selected = [lot for lot in self.lots if not detail["owner"] or lot["entry_id"] == detail["owner"]]
            basis = sum((abs(lot["qty"]) * lot["price"] for lot in selected), ZERO) / abs(position)
            levels.append(detail.get("trail_price") if detail.get("trail_price") is not None
                          else basis + (1 if position > 0 else -1) * detail["trail_points"] * self.price_tick)
        return levels

    def owned(self, entry_id=None):
        return sum((lot["qty"] for lot in self.lots if not entry_id or lot["entry_id"] == entry_id), ZERO)

    def pending(self, entry_id=None):
        return [order for order in self.kernel.orders if order.status in LIVE
                and self.bindings.get(order.order_id, (None, None))[1] in {"entry", "order"}
                and (not entry_id or self.bindings[order.order_id][0] == entry_id)]

    def cancel_order(self, order, reason):
        order.status = "CANCELLED"
        self.kernel._lifecycle(order, "CANCELLED", reason=reason)
        self.kernel._active_orders.pop(order.order_id, None)
        release = getattr(self.kernel.account, "release_order_margin", None)
        if release is not None:
            release(order.order_id, event_time_ms=self.kernel._last_event.event_time_ms if self.kernel._last_event else 0)

    def _cancel_unowned_spot_exits(self, owner, *, staged=None):
        if not isinstance(self.kernel.account, SpotCashAccount) or self.owned(owner) or self.pending(owner):
            return
        if staged is not None:
            staged[:] = [row for row in staged if row[2].get("owner") != owner]
        for order in self.kernel.orders:
            if order.status in LIVE and self.details[order.order_id].get("owner") == owner:
                self.cancel_order(order, "EXTERNAL_ENTRY_CLOSED")

    def prepare_order(self, order, event):
        if order.status not in LIVE:
            return False
        if getattr(self.kernel.account, "liquidation_event", None) is not None:
            self.cancel_order(order, "ACCOUNT_LIQUIDATION")
            return False
        detail = self.details.get(order.order_id)
        if detail is None:
            raise BacktestError("EXTERNAL_PROTOCOL_ERROR", "unbound host order")
        if self.risk_stops is not None and self.risk_stops.blocked and detail["kind"] != "risk_close":
            self.cancel_order(order, "PINE_RISK_STOP")
            return False
        if (detail["kind"] == "risk_close" and event.sequence == detail["submitted_sequence"]
                and event.event_time_ms <= detail["submitted_time"]):
            return False
        if detail["kind"] == "entry":
            position, direction = self.kernel.account.position_qty, detail["direction"]
            own_lot = any(lot["order_id"] == order.order_id for lot in self.lots)
            if position * direction > 0 and not own_lot and len(self.lots) >= (self.pyramiding or 1):
                self.cancel_order(order, "EXTERNAL_PYRAMID_LIMIT")
                return False
            detail["remaining"] = self.entry_risk.opening_quantity(detail["remaining"], position, direction)
            # Pending reversals use the live position, never the submission-time size.
            order.qty = detail["remaining"] + (abs(position) if position * direction < 0 else ZERO)
            if detail.get("oca_cap") is not None:
                order.qty = min(order.qty, detail["oca_cap"])
        elif detail["kind"] == "order":
            # A generic order transacts its remaining quantity, independently
            # of entry pyramiding and automatic reversal sizing.
            order.qty = detail["remaining"]
        else:
            position = self.owned(detail["owner"])
            if not position:
                if self.pending(detail["owner"]):
                    return False  # A bracket may precede its entry fill.
                self.cancel_order(order, "EXTERNAL_ENTRY_CLOSED")
                return False
            order.side = "SELL" if position > 0 else "BUY"
            order.qty = min(detail["remaining"], abs(position))
            if detail.get("distance") is not None or detail.get("trailing"):
                selected = [lot for lot in self.lots if not detail["owner"] or lot["entry_id"] == detail["owner"]]
                basis = sum((abs(lot["qty"])*lot["price"] for lot in selected), ZERO)/abs(position)
                if self.fidelity == "BAR_APPROX":
                    # One price basis per bar keeps the worst-case OCO scan and
                    # later matching consistent if another entry fills inside it.
                    if detail.get("basis_sequence") != event.sequence:
                        detail.update(basis_sequence=event.sequence, basis=basis)
                    basis = detail["basis"]
                direction = Decimal(1) if position > 0 else Decimal(-1)
                if detail.get("trailing"):
                    if detail.get("triggered"):
                        order.type = "MARKET"
                        return order.qty > 0
                    price = Decimal(str(event.payload["price"]))
                    activation = detail.get("trail_price")
                    if activation is None:
                        activation = basis + direction * detail["trail_points"] * self.price_tick
                    watermark = detail.get("watermark")
                    if watermark is None:
                        if (price-activation)*direction < 0:
                            return False
                        watermark = price
                    watermark = max(watermark, price) if direction > 0 else min(watermark, price)
                    detail["watermark"] = watermark
                    target = watermark - direction*detail["trail_offset"]*self.price_tick
                    order.stop_price = target
                else:
                    target = basis + direction * detail["distance"] * self.price_tick * (1 if order.type == "LIMIT" else -1)
                    if order.type == "LIMIT":
                        order.limit_price = target
                    else:
                        order.stop_price = target
                if target <= 0:
                    raise BacktestError("EXTERNAL_UNSUPPORTED", "distance exit produced a nonpositive price")
        if order.qty <= 0 and detail["kind"] == "entry":
            self.cancel_order(order, "PINE_ENTRY_RISK_LIMIT")
        return order.qty > 0

    def on_execution(self, event):
        receipt = event.get("account_liquidation")
        if receipt is not None:
            order_id = event["order_id"]
            self.bindings[order_id] = ("$host:account-liquidation", "liquidation")
            self.details[order_id] = {"kind": "liquidation", "owner": None,
                "remaining": Decimal(str(event["fill"]["qty"])), "receipt": receipt}
        token = event.get("client_tag") or (event.get("intent") or {}).get("client_tag")
        binding = self.staged_bindings.pop(token, None)
        if binding is not None and event.get("accepted"):
            order_id = event["order"]["order_id"]
            script_id, detail = binding
            self.bindings[order_id] = (script_id, detail["kind"])
            self.details[order_id] = detail
        if not event.get("accepted") and event.get("order_id") in self.bindings:
            owner, kind = self.bindings[event["order_id"]]
            if kind in {"entry", "order"}:
                self._cancel_unowned_spot_exits(owner)
        self._allocate_execution(event)
        if self.risk_stops is not None:
            self.risk_stops.after_fill(event)
        if self.execution_reporter is not None:
            self.execution_reporter(event)

    def _allocate_execution(self, event):
        fill = event.get("fill")
        if not fill:
            return
        order_id = event["order_id"]
        detail = self.details[order_id]
        if detail.get("trailing"):
            detail["triggered"] = True
        script_id, kind = self.bindings[order_id]
        qty = Decimal(str(fill["qty"]))
        before, after = Decimal(str(fill["position_before"])), Decimal(str(fill["position_after"]))
        direction = Decimal(1) if fill["side"] == "BUY" else Decimal(-1)
        closing = min(abs(before), qty) if before * direction < 0 else ZERO
        remaining_close, closed = closing, []
        for lot in self.lots:
            if remaining_close <= 0:
                break
            if kind not in {"entry", "order"} and detail["owner"] and lot["entry_id"] != detail["owner"]:
                continue
            take = min(abs(lot["qty"]), remaining_close)
            lot["qty"] -= (Decimal(1) if lot["qty"] > 0 else Decimal(-1)) * take
            remaining_close -= take
            closed.append({"entry_id":lot["entry_id"], "entry_order_id":lot["order_id"], "qty":str(take)})
        if remaining_close:
            raise BacktestError("EXTERNAL_ACCOUNT_MISMATCH", "fill exceeded the owned entry quantity")
        self.lots = [lot for lot in self.lots if lot["qty"]]
        opening = qty - closing
        if opening:
            if kind not in {"entry", "order"}:
                raise BacktestError("EXTERNAL_ACCOUNT_MISMATCH", "exit opened a position")
            lot = next((lot for lot in self.lots if lot["order_id"] == order_id), None)
            price = Decimal(str(fill["price"]))
            if lot is None:
                self.lots.append({"entry_id":script_id,"order_id":order_id,"qty":opening*direction,"price":price})
            else:
                lot["price"] = (abs(lot["qty"])*lot["price"] + opening*price)/(abs(lot["qty"])+opening)
                lot["qty"] += opening*direction
        detail["remaining"] = max(ZERO, detail["remaining"] - (opening if kind == "entry" else qty))
        if detail.get("oca_cap") is not None:
            detail["oca_cap"] = max(ZERO, detail["oca_cap"] - qty)
        filled = next(order for order in self.kernel.orders if order.order_id == order_id)
        self._apply_oca(filled, detail, qty)
        for order in self.kernel.orders:
            if order.order_id == order_id or order.status not in LIVE:
                continue
            sibling = self.details[order.order_id]
            if filled.oco_group and filled.oco_group.startswith("external-exit-") and order.oco_group == filled.oco_group:
                sibling["remaining"] = max(ZERO, sibling["remaining"] - qty)
                order.qty = sibling["remaining"]
                if not order.qty:
                    order.status = "CANCELLED_OCO"
                    self.kernel._lifecycle(order, order.status, reason="EXTERNAL_OCO_REDUCED")
            if sibling["kind"] not in {"entry", "order"} and not self.owned(sibling["owner"]) and not self.pending(sibling["owner"]):
                if order.status in LIVE:
                    self.cancel_order(order, "EXTERNAL_ENTRY_CLOSED")
        if self.owned() != after or after != self.kernel.account.position_qty:
            raise BacktestError("EXTERNAL_ACCOUNT_MISMATCH", "entry allocations differ from host position")
        from .pine_order_metadata import fill_annotation
        annotation = fill_annotation(detail.get("metadata"), detail.get("metadata_role", "close"))
        self.allocations.append({"order_id":order_id,"sequence":fill["sequence"],"closed":closed,
            "opened": {"entry_id":script_id,"qty":str(opening)} if opening else None,
            "position_qty":str(after), **({"annotation": annotation} if annotation else {})})

    def _apply_oca(self, filled, detail, qty):
        group = detail.get("oca_name"), detail.get("oca_type", "none")
        if not group[0] or group[1] == "none":
            return
        for peer in tuple(self.kernel.orders):
            if peer.order_id == filled.order_id or peer.status not in LIVE:
                continue
            meta = self.details[peer.order_id]
            if (meta.get("oca_name"), meta.get("oca_type", "none")) != group:
                continue
            if group[1] == "cancel":
                self.cancel_order(peer, "SCRIPT_OCA_CANCEL")
                continue
            before = peer.qty
            peer.qty = max(ZERO, before - qty)
            if meta["kind"] == "entry":
                meta["oca_cap"] = peer.qty
            else:
                meta["remaining"] = peer.qty
            if not peer.qty:
                self.cancel_order(peer, "SCRIPT_OCA_REDUCED_TO_ZERO")
            else:
                release = getattr(self.kernel.account, "release_order_margin", None)
                if release is not None:
                    release(peer.order_id, fraction=(before-peer.qty)/before,
                        event_time_ms=self.kernel._last_event.event_time_ms if self.kernel._last_event else 0)
                self.kernel._lifecycle(peer, "OCA_REDUCED", reason=f"SCRIPT_OCA_REDUCE:{before-peer.qty}")

    def feedback(self):
        if self.owned() != self.kernel.account.position_qty:
            raise BacktestError("EXTERNAL_ACCOUNT_MISMATCH", "entry allocations differ from host position")

    def exit_reference(self, owner):
        lots = [lot for lot in self.lots if not owner or lot["entry_id"] == owner]
        if lots:
            return sum((abs(lot["qty"]) * lot["price"] for lot in lots), ZERO) / sum((abs(lot["qty"]) for lot in lots), ZERO)
        # Before an entry fills, admission can only use the observed quote.
        # prepare_order binds the exit again to actual allocated fills.
        quote = self.kernel.account.mark
        if quote is None or not quote.is_finite() or quote <= 0:
            raise BacktestError("EXTERNAL_UNSUPPORTED", "relative exit admission needs an observed host price")
        return quote

    def translate(self, intents, sequence):
        if getattr(self.kernel.account, "liquidation_event", None) is not None:
            return []
        if self.risk_stops is not None and self.risk_stops.blocked:
            return []
        kernel, staged = self.kernel, []
        def cancel(script_id=None):
            staged[:] = [row for row in staged if script_id is not None and row[1] != script_id]
            for order in kernel.orders:
                if order.status in LIVE and (script_id is None or self.bindings.get(order.order_id, (None,))[0] == script_id):
                    self.cancel_order(order, "SCRIPT_CANCEL_OR_REPLACE")
        def quantity(intent, available):
            if intent.get("qty") is not None:
                return min(available, Decimal(str(intent["qty"])))
            return available * Decimal(str(intent.get("qty_percent") or 100)) / 100
        for intent in intents:
            action, script_id = intent["action"], intent["id"]
            from .pine_order_metadata import declaration
            metadata = declaration(intent, self.metadata_contract)
            annotations = {"metadata": metadata} if metadata is not None else {}
            if action in {"cancel", "cancel_all"}:
                cancel(script_id if action == "cancel" else None)
                if action == "cancel":
                    self._cancel_unowned_spot_exits(script_id, staged=staged)
                continue
            if action not in {"entry", "order", "close", "close_all", "exit"}:
                raise BacktestError("EXTERNAL_UNSUPPORTED", "unknown order intent")
            position = kernel.account.position_qty
            if action in {"entry", "order"}:
                cancel(script_id)
                direction = Decimal(1) if intent["direction"] == "long" else Decimal(-1)
                if action == "entry" and position * direction > 0 and len(self.lots) >= (self.pyramiding or 1):
                    continue
                opening = Decimal(str(intent["qty"]))
                if action == "entry":
                    opening = self.entry_risk.opening_quantity(opening, position, direction)
                qty = opening + (abs(position) if action == "entry" and position * direction < 0 else ZERO)
                if qty <= 0:
                    continue
                limit, stop = intent.get("limit"), intent.get("stop")
                if action == "entry" and direction not in self.entry_risk.directions:
                    # A prohibited reversal becomes a market close even when
                    # the original entry specified a limit/stop price.
                    limit, stop = None, None
                # Explicit independent groups prevent the kernel's legacy
                # limit+stop heuristic from pairing unrelated script entries.
                order = {"side":"BUY" if direction > 0 else "SELL","qty":str(qty),
                    "oco_group":f"external-entry-{sequence}-{script_id}",
                    "type":"STOP_LIMIT" if limit is not None and stop is not None else "LIMIT" if limit is not None else "STOP" if stop is not None else "MARKET"}
                if limit is not None:
                    order["limit_price"] = str(limit)
                if stop is not None:
                    order["stop_price"] = str(stop)
                oca_name, oca_type = intent.get("oca_name"), intent.get("oca_type") or "none"
                if (oca_name is not None and not isinstance(oca_name,str)) or oca_type not in {"none","cancel","reduce"}:
                    raise BacktestError("EXTERNAL_PROTOCOL_ERROR", "invalid script OCA group")
                staged.append((order,script_id,{"kind":action,"remaining":opening,"direction":direction,
                    **annotations, **({"metadata_role": action} if annotations else {}),
                    **({"oca_name":oca_name,"oca_type":oca_type} if oca_name and oca_type != "none" else {})}))
                continue
            trail_watermark = None
            trail_triggered = False
            owner = script_id if action == "close" else intent.get("from_entry") if action == "exit" else None
            position = self.owned(owner)
            if action == "exit":
                relative = any(intent.get(key) is not None for key in ("profit","loss","trail_points","trail_offset"))
                if relative and (self.price_tick is None or not self.price_tick.is_finite() or self.price_tick <= 0):
                    raise BacktestError("EXTERNAL_UNSUPPORTED", "tick-distance orders require an explicit positive host price_tick")
                if intent.get("trail_offset") is not None and self.fidelity == "BAR_APPROX":
                    raise BacktestError("EXTERNAL_UNSUPPORTED", "trailing stops require ordered trade events")
                if ((intent.get("profit") is not None and intent.get("limit") is not None)
                        or (intent.get("loss") is not None and intent.get("stop") is not None)):
                    raise BacktestError("EXTERNAL_UNSUPPORTED", "choose absolute price or tick distance for each exit leg")
                for old in kernel.orders:
                    if old.status not in LIVE or self.bindings[old.order_id][0] != script_id:
                        continue
                    meta = self.details[old.order_id]
                    if (meta.get("trailing") and meta.get("owner") == owner
                            and all(meta.get(key) == (None if intent.get(key) is None else Decimal(str(intent[key])))
                                    for key in ("trail_price","trail_points","trail_offset"))):
                        trail_watermark = meta.get("watermark")
                        trail_triggered = meta.get("triggered", False)
                cancel(script_id)
                if not position:
                    pending = [(row,meta) for row,sid,meta in staged if meta["kind"] in {"entry","order"} and (not owner or owner == sid)]
                    pending += [({"side":order.side}, self.details[order.order_id]) for order in self.pending(owner)]
                    if pending:
                        direction = Decimal(1) if pending[0][0]["side"] == "BUY" else Decimal(-1)
                        position = sum((meta["remaining"] for _,meta in pending if meta["direction"] == direction), ZERO)*direction
            if not position:
                continue
            qty = quantity(intent, abs(position))
            base = {"side":"SELL" if position > 0 else "BUY","qty":str(qty),"reduce_only":True}
            detail = {"kind":"exit" if action == "exit" else "close","owner":owner,"remaining":qty,
                **annotations, **({"metadata_role": "close"} if annotations else {})}
            if action != "exit":
                staged.append(({**base,"type":"MARKET"},script_id,detail))
            else:
                group = f"external-exit-{sequence}-{script_id}"
                for name,kind,distance in (("limit","LIMIT","profit"),("stop","STOP","loss")):
                    if intent.get(name) is not None or intent.get(distance) is not None:
                        meta = dict(detail)
                        if annotations:
                            meta["metadata_role"] = distance
                        if intent.get(distance) is not None:
                            meta["distance"] = Decimal(str(intent[distance]))
                        price = intent.get(name)
                        if price is None:
                            direction = Decimal(1) if position > 0 else Decimal(-1)
                            price = self.exit_reference(owner) + direction * meta["distance"] * self.price_tick * (1 if kind == "LIMIT" else -1)
                        staged.append(({**base,"type":kind,name+"_price":str(price),"oco_group":group},script_id,meta))
                if intent.get("trail_offset") is not None:
                    meta = {**detail,"trailing":True,"watermark":trail_watermark,"triggered":trail_triggered,
                            **{key:Decimal(str(intent[key])) for key in ("trail_price","trail_points","trail_offset") if intent.get(key) is not None}}
                    if annotations:
                        meta["metadata_role"] = "trailing"
                    direction = Decimal(1) if position > 0 else Decimal(-1)
                    activation = meta.get("trail_price")
                    if activation is None:
                        activation = self.exit_reference(owner) + direction * meta["trail_points"] * self.price_tick
                    reference = trail_watermark if trail_watermark is not None else activation
                    price = reference - direction * meta["trail_offset"] * self.price_tick
                    staged.append(({**base,"type":"STOP","stop_price":str(price),"oco_group":group},script_id,meta))
        for index,(order,script_id,detail) in enumerate(staged):
            token = f"external-{sequence}-{index}"
            order["client_tag"] = token
            self.staged_bindings[token] = (script_id, detail)
        return [row[0] for row in staged]

    def snapshot(self):
        def encode(value):
            if isinstance(value, Decimal):
                return {"$decimal": str(value)}
            if isinstance(value, dict):
                return {key: encode(item) for key, item in value.items()}
            if isinstance(value, (list, tuple)):
                return [encode(item) for item in value]
            return value
        return encode({"schema": "candlescope.external-orders/1", "bindings": self.bindings,
            "details": self.details, "lots": self.lots, "allocations": self.allocations,
            "pyramiding": self.pyramiding, "staged_bindings": self.staged_bindings,
            **({"metadata_contract": self.metadata_contract} if self.metadata_contract else {}),
            **({"pine_entry_risk": self.entry_risk.configuration} if self.entry_risk.configuration is not None else {})})

    def restore(self, payload):
        def decode(value):
            if isinstance(value, dict):
                if set(value) == {"$decimal"}:
                    result = Decimal(value["$decimal"])
                    if not result.is_finite():
                        raise BacktestError("CHECKPOINT_CORRUPT", "nonfinite order allocation")
                    return result
                return {key: decode(item) for key, item in value.items()}
            if isinstance(value, list):
                return [decode(item) for item in value]
            return value
        if payload.get("schema") != "candlescope.external-orders/1":
            raise BacktestError("CHECKPOINT_CORRUPT", "order allocation schema differs")
        value = decode(payload)
        self.negotiate_metadata(value.get("metadata_contract"))
        from .pine_order_metadata import declaration, fill_annotation
        for detail in [*value["details"].values(), *(item[1] for item in value.get("staged_bindings", {}).values())]:
            if "metadata" in detail:
                metadata = declaration({"action": detail["kind"], "metadata": detail["metadata"]}, self.metadata_contract)
                fill_annotation(metadata, detail.get("metadata_role", "close"))
        if value.get("pine_entry_risk") is not None:
            self.entry_risk.configure(value["pine_entry_risk"])
        elif self.entry_risk.configuration is not None:
            raise BacktestError("CHECKPOINT_CORRUPT", "Pine risk configuration missing")
        self.bindings = {key: tuple(item) for key, item in value["bindings"].items()}
        self.details, self.lots, self.allocations = value["details"], value["lots"], value["allocations"]
        self.pyramiding = value["pyramiding"]
        self.staged_bindings = {key: tuple(item) for key, item in value.get("staged_bindings", {}).items()}
        if set(self.bindings) != set(self.details) or any(order.order_id not in self.bindings for order in self.kernel.orders):
            raise BacktestError("CHECKPOINT_CORRUPT", "host order ownership differs")
        self.feedback()

    def report(self):
        annotations = {key: {"metadata": dict(detail["metadata"]), "role": detail["metadata_role"]}
            for key, detail in self.details.items() if detail.get("metadata") is not None}
        return {"model":"HOST_NET_AVERAGE_COST_ENTRY_QUANTITY_FIFO_V1", "price_tick":None if self.price_tick is None else str(self.price_tick),
                "open_entries":[{**lot,"qty":str(lot["qty"]),"price":str(lot["price"])} for lot in self.lots],
                "fill_allocations":self.allocations,
                **({"order_annotations": annotations} if annotations else {}),
                **({"risk_contract":"candlescope.pine-entry-risk/1", "risk_configuration":self.entry_risk.configuration}
                    if self.entry_risk.configuration is not None else {})}
