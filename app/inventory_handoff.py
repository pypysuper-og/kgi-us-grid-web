"""Explicit, local ownership handoff; never sends a brokerage order."""

from copy import deepcopy
import json
import re
import time
import uuid

from .brokers.superpy import shares
from .models import TERMINAL, decimal
from .recovery import digest, normalized, report_identity, side
from .storage import encode


def checked_holdings(core, symbol):
    """Keep an omitted symbol distinct from an explicit zero position."""
    positions = core.broker.positions()
    if any(not isinstance(row.get("symbol"), str) or not row["symbol"] or "Qty" not in row for row in positions):
        raise ValueError("券商持股缺少商品或股數，請重新查核")
    if any(r["symbol"].strip().lower() in {"", "none", "nan", "null", "<na>"}
           or (r["symbol"].strip().upper() == symbol and r["symbol"] != symbol) for r in positions):
        raise ValueError("券商持股商品欄位不明確，請重新查核")
    listed = any(row["symbol"] == symbol for row in positions)
    if not listed:
        # A malformed result cannot serve as evidence of absence. Unrelated holdings
        # may be fractional, so only the requested symbol must be in whole shares.
        try:
            for row in positions:
                decimal(row["Qty"])
        except (ValueError, ArithmeticError) as exc:
            raise ValueError("券商庫存資料不完整，請重新查核") from exc
    return core.broker.holdings(symbol, positions), listed


def checked_live_inventory(core, symbol, orders):
    """Read-only evidence shared by handoffs and external fill postings."""
    held, listed = checked_holdings(core, symbol)
    reports, snapshot = checked_order_reports(core, symbol, orders)
    return held, reports, {**snapshot, "position_listed": listed}


def checked_order_reports(core, symbol, orders, *, snapshot=None, cached=None):
    if snapshot is None:
        snapshot = core.recovery.report_snapshot({symbol})
    reports, completed_orgs = [], set()
    for report in snapshot["reports"]:
        data = normalized(report, snapshot["executions"], core.broker.report_timezone)
        if data["status"] not in TERMINAL:
            raise ValueError("券商同商品仍有在途／未知委託，請先查核並處理")
        if data["broker_org"]:
            completed_orgs.add(data["broker_org"])
        local = [o for o in orders if o["broker_org"] and o["broker_org"] == data["broker_org"]]
        for order in local:
            if order["filled"] != data["filled"] or decimal(order["filled_value"]) != decimal(data["filled_value"]):
                raise ValueError("券商成交與本地帳本已變更，請先對帳再處理部位")
        reports.append({"org": data["broker_org"], "id": data["broker_id"], "status": data["status"],
                        "identity": report_identity(report),
                        "filled": data["filled"], "value": data["filled_value"], "side": side(report["BuySell"]),
                        "time": data["time"], "currency": report["settle_currency"], "local": bool(local)})
    for tracked in core.broker.reports() if cached is None else cached:
        if tracked["symbol"] != symbol:
            continue
        if tracked.get("fill_pending"):
            raise ValueError("原委託成交明細未齊，請先對帳再處理部位")
        if tracked.get("tracking_conflict") or tracked["status"] not in TERMINAL and tracked["broker_org"] not in completed_orgs:
            raise ValueError("同商品委託快取尚待查核，不能交接或調整")
    for sid in {o["strategy_id"] for o in orders if o["symbol"] == symbol and o["filled"] < o["quantity"]}:
        core.startup.require_settled(core.store.strategy(sid))
    return sorted(reports, key=digest), snapshot


def check_fill_links(reports, snapshot, *, require_time):
    """A full report must not silently drop orphan fills or count the same order twice."""
    for row in snapshot["reports"]:
        if not row["exe_qty"].strip():
            raise ValueError("委託回報缺少累計成交股數，請查單確認。")
    fills = set()
    for report in reports:
        if report["status"] == "filled" and not report["filled"]:
            raise ValueError("已成交委託缺少成交股數")
        if report["filled"]:
            key = (report["id"], report["side"])
            if not key[0] or key[1] == "unknown" or key in fills or (require_time and not report["time"]):
                raise ValueError("成交所屬委託、方向或日期待核對，請先查單")
            fills.add(key)
    for trade in snapshot["executions"]:
        if (not shares(trade["exe_qty"]) or decimal(trade["exe_price"]) <= 0
                or (trade["orderno"], side(trade["trade_type"])) not in fills):
            raise ValueError("有成交無法對應委託，請先核對委託與成交")


def grid_settings(row):
    """Only operating settings, never opening balances, account identifiers or costs."""
    fields = ("mode", "direction", "currency", "quantity", "lower_price", "upper_price",
              "gap", "gap_unit", "start_price", "end_date", "min_inventory", "max_inventory",
              "max_order_value", "daily_buy_limit", "quote_max_age", "pause_buys_below_lower")
    settings = {key: row["params"].get(key) for key in fields}
    for key in ("startup_policy", "startup_max_levels"):
        if key in row["params"]:
            settings[key] = row["params"][key]
    return {**settings, "anchor": row["anchor"]}


class InventoryHandoff:
    def __init__(self, core, *, archive_source=False):
        self.core = core
        # Only an authorized merge plan owns the archive, never the manual handoff endpoint.
        self.archive_source = archive_source
        self.plan = None

    def completed(self, operation_id, kind="inventory_handoff"):
        if not isinstance(operation_id, str) or not re.fullmatch(r"[a-f0-9]{32}", operation_id):
            raise ValueError("交接識別不符，請重新查核")
        c = self.core
        for row in c.store.rows("SELECT strategy_id,data FROM ledger_entries WHERE kind=?", (kind,)):
            data = json.loads(row["data"])
            if data["operation_id"] == operation_id:
                source, params = c.params(row["strategy_id"])
                if source["owner"] != data["owner"]:
                    raise ValueError("原操作的策略歸屬已變更，請核對帳本")
                if params.mode == "live":
                    c.broker.require_selected()
                    if data["owner"] != f"live:{c.owner}":
                        raise ValueError("請先選擇交接原帳戶")
                return deepcopy(data["receipt"])
        return None

    def local(self, source_id, target_id, replace_duplicate, combine_positions=False):
        c = self.core
        if c.fault:
            raise ValueError("交易服務需先排除異常，再進行部位交接")
        if source_id == target_id:
            raise ValueError("來源與接管策略必須不同")
        source, sp = c.params(source_id)
        target, tp = c.params(target_id)
        if sp.mode != tp.mode or source["owner"] != target["owner"] or sp.symbol != tp.symbol:
            raise ValueError("部位交接限同模式、同帳戶、同商品的策略")
        if sp.mode == "live" and (not c.owner or source["owner"] != f"live:{c.owner}"):
            raise ValueError("請先登入並選擇策略所屬帳戶")
        if source["status"] != "paused" or target["status"] != "paused":
            raise ValueError("請先停止來源與接管策略；封存策略不能交接")
        strategies = [s for s in c.store.strategies() if s["owner"] == source["owner"] and s["params"]["symbol"] == sp.symbol]
        orders = [o for o in c.store.orders() if o["owner"] == source["owner"] and o["symbol"] == sp.symbol]
        if any(s["status"] == "active" for s in strategies):
            raise ValueError("請先停止此帳戶同商品的策略監控")
        if any(o["unknown"] or o["status"] not in TERMINAL for o in orders):
            raise ValueError("同商品仍有在途／未知委託，請先查核並處理")
        positions = [r for r in c.store.report()["rows"] if r["owner"] == source["owner"] and r["symbol"] == sp.symbol]
        before = {p["strategy_id"]: p for p in positions}
        source_position, target_position = before[source_id], before[target_id]
        quantity, existing = source_position["quantity"], target_position["quantity"]
        if quantity <= 0:
            raise ValueError("來源策略目前沒有可交接部位")
        ledger = c.store.rows("SELECT * FROM ledger_entries WHERE strategy_id IN (?,?) ORDER BY id", (source_id, target_id))
        duplicate = (existing == quantity == tp.initial_inventory
                     and not any(o["strategy_id"] == target_id for o in orders)
                     and not any(r["strategy_id"] == target_id and r["kind"] in {
                         "inventory_handoff", "inventory_handoff_ref", "position_adjustment", "inventory_reduction"
                     } for r in ledger))
        if replace_duplicate and not duplicate:
            raise ValueError("只能更正同股數、未交易也未異動的重複期初登記。兩筆獨立部位請選合併。")
        if combine_positions and not existing:
            raise ValueError("接管網格沒有部位，請改用移交空網格")
        needs_choice = duplicate and not (replace_duplicate or combine_positions)
        target_after = quantity + (0 if replace_duplicate else existing)
        if not needs_choice and ((tp.max_inventory is not None and target_after > tp.max_inventory)
                                 or target_after < tp.min_inventory):
            raise ValueError(f"交接後 {target_after} 股不符合接管網格的持股界線，請先核對上下限")
        allocated = sum(p["quantity"] for p in positions)
        destination_cost = source_position["cost"]
        if existing and not replace_duplicate:
            destination_cost = None if destination_cost is None or target_position["cost"] is None else str(decimal(destination_cost) + decimal(target_position["cost"]))
        local = {"strategies": strategies, "positions": positions, "orders": orders, "ledger": ledger,
                 "owner": c.owner, "generation": c.generation}
        def side_view(row, position):
            return {"id": row["id"], "name": row["params"]["name"], "revision": row["revision"],
                    "quantity": position["quantity"], "cost": position["cost"], "realized": position["realized"],
                    "fees_complete": position["fees_complete"], "settings": grid_settings(row)}

        view = {
            "source": side_view(source, source_position), "target": side_view(target, target_position),
            "symbol": sp.symbol, "mode": sp.mode, "strategy_owner": source["owner"],
            "kind": ("replace_duplicate" if replace_duplicate else "choose" if needs_choice
                     else "combine" if existing else "transfer"),
            "replace_duplicate": replace_duplicate, "has_duplicate": duplicate, "combine_positions": combine_positions,
            "source_status_after": "archived" if self.archive_source else "paused", "target_status_after": "paused",
            "reset_anchor": False, "realized_policy": "keep_each", "cost_currency": "USD",
            "source_after": 0, "target_after": target_after,
            "target_cost_after": destination_cost, "allocated_before": allocated,
            "allocated_after": allocated - (existing if replace_duplicate else 0),
            "context": {"owner": c.owner, "generation": c.generation},
        }
        return local, view

    def inspect(self, source_id, target_id, replace_duplicate, combine_positions=False):
        c = self.core
        local, view = self.local(source_id, target_id, replace_duplicate, combine_positions)
        choice = "接管網格有同股數期初。請明確勾選「合併獨立部位」或「更正重複期初」，再重新查核。"
        if view["mode"] != "live":
            book = deepcopy(c.paper(view["strategy_owner"]).book)
            held = book["positions"].get(view["symbol"], 0)
            if any(o["symbol"] == view["symbol"] and o["status"] not in TERMINAL for o in book["orders"].values()):
                raise ValueError("模擬帳本同商品仍有在途委託，請先停止並撤單")
            view.update(broker_quantity=held, reference_label="模擬帳本持股",
                        reference_after=held - (view["target"]["quantity"] if replace_duplicate else 0),
                        checked_at=c.market_reading(view["mode"])[0].isoformat(), can_apply=True, blocker="")
            if held != view["allocated_before"]:
                view.update(can_apply=False, blocker="模擬帳本與策略總分配不一致，請先核對庫存")
            elif view["kind"] == "choose":
                view.update(can_apply=False, blocker=choice)
            return digest(local), digest(book), view
        held, reports, _ = checked_live_inventory(c, view["symbol"], local["orders"])
        fresh, _ = self.local(source_id, target_id, replace_duplicate, combine_positions)
        if digest(local) != digest(fresh):
            raise ValueError("查核期間帳戶或本地部位已變更，請重新預覽")
        view.update(broker_quantity=held, reference_label="券商持股", reference_after=held,
                    checked_at=c.market_reading(view["mode"])[0].isoformat(), can_apply=True, blocker="")
        if view["kind"] == "choose":
            view.update(can_apply=False, blocker=choice)
        elif view["allocated_after"] > held:
            view.update(can_apply=False, blocker="交接後本地總分配仍超過券商持股，請先核對其他策略與庫存")
        return digest(local), digest({"held": held, "reports": sorted(reports, key=digest)}), view

    def command(self, source_id, target_id, replace_duplicate=False, confirm=False, version=None, operation_id=None,
                combine_positions=False):
        if any(type(v) is not bool for v in (replace_duplicate, combine_positions, confirm)):
            raise ValueError("請明確選擇交接與重複登記更正")
        if replace_duplicate and combine_positions:
            raise ValueError("合併獨立部位與更正重複期初只能擇一")
        inputs = (source_id, target_id, replace_duplicate, combine_positions)
        c = self.core
        if confirm:
            receipt = self.completed(operation_id)
            if receipt:
                if (receipt["source"]["id"], receipt["target"]["id"], receipt["replace_duplicate"],
                        receipt.get("combine_positions", False)) != inputs or (
                        receipt.get("source_status_after") == "archived") != self.archive_source:
                    raise ValueError("交接識別與原操作不符")
                return {**receipt, "already_applied": True}
            plan = self.plan
            if not plan or operation_id != plan["view"]["operation_id"] or version != plan["view"]["version"] or time.monotonic() > plan["expires"]:
                raise ValueError("交接預覽已過期或變更，請重新查核")
            if inputs != plan["inputs"] or plan["view"]["context"] != {"owner": c.owner, "generation": c.generation}:
                raise ValueError("交接策略或帳戶會話已變更，請重新查核")
            c.recovery.take_over([source_id, target_id], "inventory_handoff")
        local_hash, broker_hash, view = self.inspect(*inputs)
        if not confirm:
            view.update(operation_id=uuid.uuid4().hex, expires_seconds=180, applied=False)
            view["version"] = digest([local_hash, broker_hash, view["operation_id"], inputs, self.archive_source])
            self.plan = {"inputs": inputs, "local": local_hash,
                         "broker": broker_hash, "view": deepcopy(view), "expires": time.monotonic() + 180}
            return view
        if local_hash != plan["local"] or broker_hash != plan["broker"]:
            raise ValueError("部位、成本、委託或券商庫存已變更，請重新查核後確認")
        if not view["can_apply"]:
            raise ValueError(view["blocker"])
        c.audit.require_writable()
        c.before_agent_commit()
        completed, clock = c.store.ledger_time(view["mode"])
        receipt = {**view, "operation_id": operation_id, "version": version, "applied": True,
                   "completed_at": completed, "already_applied": False}
        data = {"operation_id": operation_id, "target_id": target_id, "source_name": view["source"]["name"],
                "owner": view["strategy_owner"], "mode": view["mode"], "quantity": view["source"]["quantity"],
                "duplicate_replaced": replace_duplicate, "discarded_quantity": view["target"]["quantity"] if replace_duplicate else 0,
                "source_cost_at_confirmation": view["source"]["cost"], "receipt": receipt, **clock}
        with c.startup.settlement(data["owner"], view["symbol"]):
            final, _ = self.local(*inputs)
            if digest(final) != local_hash:
                raise ValueError("交接前本地部位已變更，請重新查核")
            next_book = None
            if view["mode"] != "live":
                next_book = deepcopy(c.paper(data["owner"]).book)
                if digest(next_book) != broker_hash:
                    raise ValueError("模擬帳本已變更，請重新查核")
                next_book["positions"][view["symbol"]] = view["reference_after"]
                c.store.db.execute("INSERT INTO broker_snapshots(owner,data,time) VALUES(?,?,?)",
                                   (data["owner"], encode({"paper_book": next_book}), receipt["completed_at"]))
            c.store.db.execute("INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                               (source_id, "inventory_handoff", encode(data), receipt["completed_at"]))
            c.store.db.execute("INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                               (target_id, "inventory_handoff_ref", encode({"operation_id": operation_id, "source_id": source_id,
                                "duplicate_replaced": replace_duplicate, **clock}), receipt["completed_at"]))
            c.store.db.execute("UPDATE strategies SET reconciled=0,reason='部位已交接，請重新查核後啟動' WHERE id IN (?,?)", (source_id, target_id))
            c.store.event("inventory_handoff", f"已將 {view['source']['quantity']} 股交給 {view['target']['name']}，原歷史保留", source_id)
            c.store.event("inventory_handoff", f"承接 {view['source']['name']} 的 {view['source']['quantity']} 股與原成本；保持暫停", target_id)
            after = {p["strategy_id"]: p for p in c.store.report()["rows"]}
            if after[source_id]["quantity"] != 0 or after[target_id]["quantity"] != view["target_after"]:
                raise ValueError("交接投影核對失敗，整批未寫入")
            actual = after[target_id]["cost"]
            expected = view["target_cost_after"]
            if (actual is None) != (expected is None) or actual is not None and decimal(actual) != decimal(expected):
                raise ValueError("交接成本核對失敗，整批未寫入")
            if any(after[view[key]["id"]]["realized"] != view[key]["realized"] for key in ("source", "target")):
                raise ValueError("交接前後已實現損益不一致，整批未寫入")
            if self.archive_source:
                # cmd_archive uses a nested savepoint. Keep the receipt, allocation,
                # paper snapshot and archive in the same outer SQLite transaction.
                c.before_agent_commit()
                c.cmd_archive(source_id)
        if next_book is not None:
            c.paper(data["owner"]).book = next_book
        self.plan = None
        c.inventory_offsets.pop((data["owner"], view["symbol"]), None)
        for sid in (source_id, target_id):
            c.quotes.pop(sid, None)
            c.quote_warnings.pop(sid, None)
        return receipt
