"""Admission of startup orders and local changes that rely on their settlement."""
import json
import uuid
from contextlib import ExitStack, contextmanager

from .market_clock import market_tick
from .models import decimal, utcnow
from .startup_grid import alternatives, approved_exposure, changed, fresh_quote, quote_view, trial


class StartupGuard:
    def __init__(self, core):
        self.core = core
        self.issued = {}

    def latest(self, p, sid=None):
        """Use only current observations already owned by this session. Never fetch a quote here."""
        c = self.core
        if p.mode != "demo" and (not c.owner or c.broker.disconnected.is_set()):
            return None
        now, _ = c.market_reading(p.mode)
        return fresh_quote(p, c.quotes.get(sid), c.market.entries.get(p.symbol, {}),
                           c.generation, now, tick=market_tick(c.broker))

    def comparison(self, p, row, inventory, reset=False):
        same = row and row["mode"] == p.mode and row["params"]["symbol"] == p.symbol
        if same and p.mode != "demo" and row["owner"] != f"{p.mode}:{self.core.owner}":
            same = False
        sid = row["id"] if same else None
        quote = self.latest(p, sid)
        gate = self.core.store.startup_guard(sid) if sid else {}
        if row and row["params"].get("startup_policy", "continue") != p.startup_policy:
            gate = {}
        return alternatives(p, row["anchor"] if row else p.start_price, inventory, quote,
                            reset=reset or not row, guard=gate)

    def estimate(self, sid, *, issue=False):
        c = self.core
        row, p = c.params(sid)
        if p.mode != "demo" and row["owner"] != f"{p.mode}:{c.owner}":
            raise ValueError("請登入這組網格的帳戶再試算")
        gate = c.store.startup_guard(sid)
        qty = c.store.position(sid)["quantity"]
        result = trial(p, row["anchor"], qty, self.latest(p, sid), gate)
        if prior := gate.get("review"):
            result["previous_review"] = prior
            result["reuse_previous"] = (not result["quote"] and prior.get("revision") == row["revision"]
                                        and prior["inventory"] == qty and prior["anchor"] == result["anchor"])
        result.update(revision=row["revision"], cycle=row["cycle"], generation=c.generation)
        if issue:
            result["startup_id"] = uuid.uuid4().hex
            self.issued[sid] = result
        return result

    def consume(self, sid, token):
        if token is None:
            return None
        result = self.issued.get(sid)
        if not result or token != result["startup_id"]:
            raise ValueError("啟動試算已更新，請重新檢視")
        return self.issued.pop(sid)

    def original_orders(self, row, gate=None):
        """Follow the original orders even after the price segment has ended."""
        sid, db = row["id"], self.core.store
        released = set((db.startup_guard(sid) if gate is None else gate).get("released", ()))
        orders = self.symbol_orders(row["owner"], row["params"]["symbol"], terminal=True)
        if not released.issubset(o["id"] for o in orders if o["strategy_id"] == sid):
            raise ValueError("啟動補格的原委託紀錄不完整，請先查核")
        return orders

    def require_settled(self, row, gate=None):
        """A callback may arrive after the account check but before the local commit."""
        if row["mode"] != "live":
            return
        sid, c = row["id"], self.core
        if gate is None:
            gate = c.store.startup_guard(sid)
        originals = self.original_orders(row, gate) if row["owner"] == f"live:{c.owner}" else ()
        if gate.get("pending_deals") or (originals and c.broker.reported_deals(originals)):
            raise ValueError("原委託成交回報尚未確認，請稍後重新對帳")

    def watch_account(self, account, broker_id):
        """The actor loads local identities before installing the new account callback."""
        owner = "live:" + self.core.account_owner(account, broker_id)
        db = self.core.store
        orders = db.rows(
            "SELECT id,strategy_id,broker_org,broker_id,symbol,side,created_at,quantity,status FROM orders "
            "WHERE owner=? AND filled<quantity AND status<>'not_sent'", (owner,),
        )
        hints = self.execution_hints(owner) if orders else {}
        for order in orders:
            if order["id"] in hints:
                order["execution_hint"] = hints[order["id"]]
        return orders

    def execution_hints(self, owner):
        # One account-scoped read, even if there are many historical orders.
        rows = self.core.store.rows(
            "SELECT e.data FROM ledger_entries e JOIN orders o "
            "ON o.id=json_extract(e.data,'$.order_id') AND o.strategy_id=e.strategy_id "
            "WHERE e.kind='execution_hint' AND o.owner=? AND o.filled<o.quantity AND o.status<>'not_sent' "
            "ORDER BY e.id", (owner,),
        )
        return {hint["order_id"]: hint for hint in (json.loads(row["data"]) for row in rows)}

    def pending_ids(self, owner, symbol=None):
        return {r["oid"] for r in self.core.store.rows(
            "SELECT p.value AS oid FROM startup_guards AS g JOIN strategies AS s ON s.id=g.strategy_id "
            "JOIN json_each(g.data,'$.pending_deals') AS p WHERE s.owner=? "
            "AND (? IS NULL OR json_extract(s.params,'$.symbol')=?)", (owner, symbol, symbol)
        )}

    def symbol_orders(self, owner, symbol, *, terminal=False):
        """Include unselected grids. The local order determines the symbol, not the callback."""
        sql = "SELECT * FROM orders WHERE owner=? AND symbol=? AND filled<quantity AND status<>'not_sent'"
        if terminal:
            sql += " AND status IN ('canceled','expired','rejected')"
        return self.core.store.rows(sql, (owner, symbol))

    def unsettled(self, owner, symbol):
        if self.pending_ids(owner, symbol):
            return True
        c = self.core
        if owner != f"live:{c.owner}":
            return False
        return bool(c.broker.reported_deals(self.symbol_orders(owner, symbol)))

    def require_symbol_settled(self, owner, symbol):
        if self.unsettled(owner, symbol):
            raise ValueError("同商品的原委託成交回報尚未確認，請稍後重新對帳")

    @contextmanager
    def settlement(self, owner, symbol):
        """Check at the outer write boundary, including reentrant changes during the operation.

        Only the actor writes the ledger. Enter the callback lock *after* any SDK calls
        and keep it through COMMIT or rollback. A nested savepoint cannot replace
        the caller's final check.
        """
        c = self.core
        with ExitStack() as commit, c.store.transaction():
            yield
            if owner.startswith("live:"):
                commit.enter_context(c.broker.connection_lock)
                self.require_symbol_settled(owner, symbol)

    def checkpoint_deals(self):
        """Snapshot accepted callbacks on the actor before session retirement or backup."""
        c = self.core
        if not c.owner:
            return
        orders = c.store.rows(
            "SELECT * FROM orders WHERE owner=? AND filled<quantity AND status<>'not_sent'", (f"live:{c.owner}",)
        )
        hints = c.broker.execution_hints(orders)
        self.hold_deals(orders)
        if not hints:
            return
        previous = self.execution_hints(f"live:{c.owner}")
        for order in orders:
            hint = hints.get(order["id"])
            if hint and hint != previous.get(order["id"]):
                # The immutable local order scopes these observations. A later
                # replay can match a sequence; only a verified report posts a fill.
                with c.store.transaction():
                    c.store.db.execute(
                        "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                        (order["strategy_id"], "execution_hint", json.dumps(hint), utcnow().isoformat()),
                    )

    @staticmethod
    def same_reference(order, report):
        # A shared ID is sufficient to stop a new order, not to post a fill.
        return ((order["broker_org"] and order["broker_org"] == report["broker_org"])
                or (order["broker_id"] and order["broker_id"] == report["broker_id"])
                or order["client_ref"] in (report.get("client_ref"), report.get("tracked_ref")))

    def hold_deals(self, orders, incomplete=(), *, finalize=True):
        """A callback can stop reuse, but only a cumulative report can post a fill."""
        c, db = self.core, self.core.store
        if not orders:
            return
        minimums = {} if incomplete else c.broker.deal_requirements(orders)
        for report in incomplete:
            for o in orders:
                if self.same_reference(o, report):
                    need = o["quantity"] if report["status"] == "filled" else max(1, report["filled"])
                    minimums[o["id"]] = max(minimums.get(o["id"], 0), min(o["quantity"], need))
        if not minimums:
            return
        affected = {}
        for o in orders:
            minimum = minimums.get(o["id"], 0)
            if minimum > o["filled"] and o["owner"] == f"live:{c.owner}" and o["status"] != "not_sent":
                affected.setdefault(o["strategy_id"], {})[o["id"]] = minimum
        for sid, required in affected.items():
            gate = db.startup_guard(sid)
            pending = set(gate.get("pending_deals", ()))
            floors = gate.get("pending_minimum", {})
            if all(oid in pending and floors.get(oid, 1) >= n for oid, n in required.items()):
                continue
            # Unresolved evidence belongs to the order. Only the current segment
            # owns the quota adjustment in Store.apply_report.
            with db.transaction():
                gate["pending_deals"] = sorted(pending.union(required))
                for oid, n in required.items():
                    if n > floors.get(oid, 1):
                        floors[oid] = n
                if floors:
                    gate["pending_minimum"] = floors
                db.save_guard(sid, gate)
                if db.strategy(sid)["status"] != "archived":
                    c.fail(sid, "已收到原委託成交訊息，請等完整成交回報後重新對帳")
        if affected and finalize:
            c.sync_paused_rejections()

    def arm(self, sid, estimate):
        c, db = self.core, self.core.store
        row, p = c.params(sid)
        gate = db.startup_guard(sid)
        self.require_settled(row, gate)
        if p.mode != "live" and p.startup_policy == "continue" and not gate:
            return
        if estimate and (estimate["revision"] != row["revision"] or estimate["cycle"] != row["cycle"]
                         or estimate["generation"] != c.generation or decimal(estimate["anchor"]) != decimal(row["anchor"])
                         or estimate["inventory"] != db.position(sid)["quantity"]):
            raise ValueError("試算後錨點、帳戶或持股已變更，請重新核對啟動情境")
        prior = gate.pop("review", None)
        if prior and (not estimate or estimate.get("previous_review") != prior):
            raise ValueError("首筆行情與試算不同，請本人在工作台查看跨格明細並重新確認")
        # A prior trigger is only a quantity/side ceiling, never a quote for execution.
        # A fresh preview, when present, supersedes it.
        gate.update(first=True, expected=approved_exposure(estimate))
        db.save_guard(sid, gate)
        db.event("startup_policy", f"啟動跨格方式 {p.startup_policy}，等待有效新行情", sid)

    def allow(self, row, p, quantity, quote, action):
        """Called after the existing session, freshness and in-flight fences, before preparing an order."""
        c, db, sid = self.core, self.core.store, row["id"]
        gate = db.startup_guard(sid)
        if not gate:
            return True
        if gate.get("review") or gate.get("pending_deals"):
            return False
        side = action[0] if action else None
        anchor = decimal(row["anchor"])
        locked = gate.get("wait")
        segment = locked or gate.get("side")
        if segment:
            still_across = (quote.price <= anchor - p.price_gap if segment == "buy"
                            else quote.price >= anchor + p.price_gap)
            if still_across and locked:
                c.quote_warning(sid, "啟動補格已暫停，等待行情回到下一格內側後重新穿越")
                return False
            if still_across and not action:
                # A holding or grid boundary can prevent an order without a price reversal.
                return False
        if not action or (gate.get("side") and gate["side"] != side):
            # A genuine reversal/rebound ends this episode. A restart never does.
            recheck = bool(action and gate.get("first"))
            fresh = {"first": True, "expected": gate.get("expected")} if recheck else {}
            with db.transaction():
                db.save_guard(sid, fresh)
                if locked or gate.get("used"):
                    db.event("startup_rearmed", "行情已離開原觸價區，恢復一般網格判斷", sid)
            if not recheck:
                return True
            gate = fresh
        if not gate.get("first"):
            return True
        if p.startup_policy == "recross":
            with db.transaction():
                db.save_guard(sid, {"wait": side, "side": side})
                db.event("startup_wait", "首筆行情已觸價，等行情回到門檻內側後重新穿越", sid)
            c.quote_warning(sid, "首筆行情已觸價，等待重新穿越，尚未送單")
            return False
        estimate = trial(p, anchor, quantity, quote_view(quote), gate)
        if p.mode == "live" and changed(gate.get("expected"), estimate):
            name = "買進" if side == "buy" else "賣出"
            reason = (f"啟動行情變動，待本人確認 · 最多先{name} {estimate['allowed_levels']} 格、"
                      f"{estimate['allowed_shares']} 股，限價合計 USD {estimate['allowed_total']}。")
            if estimate["levels"] != estimate["allowed_levels"]:
                reason += f"已觸價 {estimate['levels']} 格、{estimate['shares']} 股，尚未套用上限。"
            reason += "尚未送單，請查看跨格試算。"
            with db.transaction():
                gate["review"] = dict(estimate, revision=row["revision"])
                db.save_guard(sid, gate)
                c.fail(sid, reason)
            c.audit.emit("startup_review_required", strategy_id=sid,
                         expected=gate.get("expected"), estimate=estimate)
            return False
        return True
