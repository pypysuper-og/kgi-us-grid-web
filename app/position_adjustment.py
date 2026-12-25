"""Adjust assigned inventory or record external executions, without placing orders."""

from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json
import time
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .brokers.superpy import shares, source_time
from .inventory_handoff import check_fill_links, checked_holdings, checked_live_inventory, checked_order_reports
from .models import ET, TERMINAL, decimal, utcnow
from .recovery import digest, side
from .storage import encode


class ManualTrade(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    side: Literal["buy", "sell"]
    quantity: int = Field(strict=True, gt=0, le=10_000_000)
    price: Decimal = Field(gt=0, max_digits=18, decimal_places=8)
    fee: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=8)
    time: str = Field(max_length=40)
    settlement_currency: Literal["MUT", "TWD", "unknown"] = "unknown"
    reference: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9_./-]*$")

    @field_validator("time")
    @classmethod
    def execution_time(cls, value, info):
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None or stamp > ((info.context or {}).get("now") or utcnow()):
            raise ValueError("成交時間須含時區且不可在未來")
        return stamp.astimezone(timezone.utc).isoformat()


def validated_trades(items, *, now=None):
    if not isinstance(items, list) or not 1 <= len(items) <= 50:
        raise ValueError("請填寫 1 至 50 筆已成交的手動買賣")
    trades = []
    for i, item in enumerate(items, 1):
        try:
            trade = ManualTrade.model_validate(item, context={"now": now})
        except (ValidationError, OverflowError) as exc:
            raise ValueError(f"第 {i} 筆請核對買賣方向、正整數股數、正成交價、非負費用、結算方式、單號及已發生的成交時間（含時區）") from exc
        row = trade.model_dump(mode="json")
        for field in ("price", "fee"):
            if row[field] is not None:
                row[field] = format(decimal(row[field]).normalize(), "f")
        trades.append(row)
    return sorted(trades, key=lambda t: datetime.fromisoformat(t["time"]))


def trade_day(stamp):
    return datetime.fromisoformat(stamp).astimezone(ET).date()


def sale_reference(reference, day):
    # A statement can outlive the broker's report. Retain only a lookup key.
    return digest([reference, day.isoformat() if day else None])


def overlaps_reduction(report, local):
    if report["identity"] in local["prior_sales"]:
        return True
    ref = report["id"]
    if report["side"] != "sell" or not ref:
        return False
    if not report["time"]:
        # A changed create_time may invalidate the composite fingerprint. A
        # newly undated row cannot rule out overlap with an earlier sale.
        return digest(ref) in local["prior_sale_numbers"]
    prior = local["prior_sale_refs"]
    if sale_reference(ref, trade_day(report["time"])) in prior:
        return True
    undated = prior.get(sale_reference(ref, None))
    return bool(undated and datetime.fromisoformat(report["time"]) <= datetime.fromisoformat(undated))


def trade_key(trade):
    stamp = datetime.fromisoformat(trade["time"]).astimezone(timezone.utc).replace(microsecond=0)
    return (stamp, trade["side"], trade["quantity"], decimal(trade["price"]))


def external_candidates(reports, snapshot, local, report_timezone):
    """Do not infer a price or a time zone from an aggregate or an unzoned report."""
    result = []
    for r in reports:
        if overlaps_reduction(r, local) or (local["reduced_at"] and r["time"]
                and datetime.fromisoformat(r["time"]) <= datetime.fromisoformat(local["reduced_at"])):
            continue
        if (not r["filled"] or r["local"] or r["id"] in local["order_refs"]
                or any(t["reference"] and t["reference"] == r["id"]
                       and (not r["time"] or trade_day(t["time"]) == trade_day(r["time"])) for t in local["previous"])):
            continue
        legs = {}
        for execution in snapshot["executions"]:
            if execution["orderno"] != r["id"] or side(execution["trade_type"]) != r["side"]:
                continue
            try:
                stamp = source_time(execution["trade_date"], report_timezone).isoformat()
            except (ValueError, TypeError, OSError, OverflowError):
                stamp = None
            price = str(decimal(execution["exe_price"]))
            key = (stamp, price)
            leg = legs.setdefault(key, {"time": stamp, "price": price, "quantity": 0})
            leg["quantity"] += shares(execution["exe_qty"])
        result.append({"reference": r["id"], "side": r["side"], "quantity": r["filled"], "value": r["value"],
                       "time": r["time"], "currency": r["currency"], "legs": list(legs.values())})
    return result


def check_entries(local, trades, reports):
    """An order reference represents the whole external order, including split fills."""
    seen, used = defaultdict(set), set()
    for previous in local["previous"]:
        seen[trade_key(previous)].add(previous["reference"])
        if previous["reference"]:
            used.add((trade_day(previous["time"]), previous["reference"]))
    for fill in local["grid_fills"]:
        seen[trade_key(fill)].add(fill["reference"])
    by_reference = defaultdict(list)
    for t in trades:
        stamp = datetime.fromisoformat(t["time"])
        if local["boundary"] and stamp <= datetime.fromisoformat(local["boundary"]):
            raise ValueError("成交時間須晚於本策略的期初登記、最近一次部位交接或調減股數，請勿重複計入")
        ref = t["reference"]
        day = trade_day(t["time"])
        refs = seen[trade_key(t)]
        if refs and (not ref or "" in refs or ref in refs):
            raise ValueError("同帳戶同商品已有相同時間、方向、數量與價格的成交，請勿重複補登")
        refs.add(ref)
        if not ref:
            continue
        if ref in local["order_refs"] or (day, ref) in used:
            raise ValueError("此單號已由網格管理或曾經補登，請勿重複入帳")
        by_reference[(day, ref)].append(t)

    verified, originals = 0, set()
    for (day, ref), group in by_reference.items():
        matched = [r for r in reports if r["id"] == ref and (not r["time"] or trade_day(r["time"]) == day)]
        if any(overlaps_reduction(r, local) for r in matched):
            raise ValueError("同帳戶同商品調減股數時已見這筆賣單，請核對帳本，避免重複計入")
        if any(t["side"] == "sell" for t in group) and (
            sale_reference(ref, day) in local["prior_sale_refs"]
            or (not any(r["time"] for r in matched) and sale_reference(ref, None) in local["prior_sale_refs"])
        ):
            raise ValueError("調減股數時曾出現相符的賣單單號，無法排除重複計入，請核對帳本")
        if not matched:
            continue  # Historical trades need the operator's own broker statement.
        qty = sum(t["quantity"] for t in group)
        value = sum(decimal(t["price"]) * t["quantity"] for t in group)
        if (len(matched) != 1 or matched[0]["local"] or matched[0]["filled"] != qty
                or decimal(matched[0]["value"]) != value
                or any(t["side"] != matched[0]["side"] for t in group)
                or any(t["settlement_currency"] != "unknown" and matched[0]["currency"] in {"MUT", "TWD"}
                       and t["settlement_currency"] != matched[0]["currency"] for t in group)):
            raise ValueError("所填單號與券商成交不符，請核對方向、總股數、總金額與結算方式，分筆成交請一併填寫")
        verified += len(group)
        if matched[0]["org"]:
            originals.add(matched[0]["org"])
    return verified, sorted(originals)


def summary(position):
    return {key: position[key] for key in
            ("quantity", "cost", "average_cost", "realized", "fees_complete", "time_complete", "manual_count")}


class PositionAdjustment:
    def __init__(self, core):
        self.core = core
        self.plan = None

    def local(self, sid):
        c = self.core
        row, params = c.params(sid)
        if params.mode != "live" or not c.owner or row["owner"] != f"live:{c.owner}":
            raise ValueError("請登入並選擇這組正式策略所屬的帳戶")
        if c.fault or c.closing or c.shutdown_requested.is_set():
            raise ValueError("服務異常或正在結束，暫時不能調整部位")
        c.broker.require_selected()
        selected = c.broker.selected
        if not selected or c.account_owner(selected.get("account"), selected.get("broker_id")) != c.owner:
            raise ValueError("券商選定帳戶與策略所屬帳戶不符，請重新選帳")
        owner, symbol = row["owner"], params.symbol
        group = [s for s in c.store.strategies() if s["owner"] == owner and s["params"]["symbol"] == symbol
                 and s["status"] != "archived"]
        if row["status"] != "paused" or any(s["status"] != "paused" for s in group):
            raise ValueError("請先停止同帳戶、同商品的策略監控，封存策略不可調整")
        ids = [s["id"] for s in group]
        if set(ids).intersection((c.reconnect_resume or {}).get("strategies", {})):
            raise ValueError("同商品仍有背景恢復，請先停止自動恢復後再調整")
        orders = [o for o in c.store.orders() if o["owner"] == owner and o["symbol"] == symbol]
        if any(o["unknown"] or o["status"] not in TERMINAL for o in orders):
            raise ValueError("同商品仍有在途或未知委託，請先查單與對帳")
        rows = [p for p in c.store.current_position_rows() if p["strategy_id"] in ids]
        position = next(p for p in rows if p["strategy_id"] == sid)
        entries = c.store.rows(
            "SELECT l.strategy_id,l.kind,l.time,l.data FROM ledger_entries l JOIN strategies s ON s.id=l.strategy_id "
            "WHERE s.owner=? AND json_extract(s.params,'$.symbol')=? AND l.kind IN "
            "('position_adjustment','opening','inventory_handoff','inventory_handoff_ref','inventory_reduction') ORDER BY l.id",
            (owner, symbol),
        )
        previous, boundary, reduced_at = [], None, None
        prior_sales, prior_sale_refs, prior_sale_numbers = [], {}, []
        for entry in entries:
            if entry["kind"] == "position_adjustment":
                previous.extend(json.loads(entry["data"])["trades"])
                continue
            if entry["kind"] == "inventory_reduction":
                # Sales seen at a balance check may overlap across sibling grids.
                # This is evidence of possible duplication, not an allocation of fills.
                data = json.loads(entry["data"])
                prior_sales.extend(data.get("prior_sales", []))
                prior_sale_refs.update(dict.fromkeys(data.get("prior_sale_refs", []), entry["time"]))
                prior_sale_numbers.extend(data.get("prior_sale_numbers", []))
            if entry["strategy_id"] == sid:
                boundary = entry["time"]
                if entry["kind"] == "inventory_reduction":
                    reduced_at = boundary
        grid_fills = c.store.rows(
            "SELECT f.time,f.side,f.quantity,f.value,coalesce(o.broker_id,'') AS reference "
            "FROM fills f JOIN orders o ON o.id=f.order_id WHERE o.owner=? AND o.symbol=? ORDER BY f.rowid",
            (owner, symbol),
        )
        for fill in grid_fills:
            fill["price"] = str(decimal(fill["value"]) / fill["quantity"])
        return {"owner": owner, "symbol": symbol, "name": params.name, "generation": c.generation,
                "observation": c.broker.order_observation(symbol), "grid_fills": grid_fills,
                "group": group, "orders": orders, "positions": rows, "before": summary(position),
                "allocated": sum(p["quantity"] for p in rows), "previous": previous, "boundary": boundary,
                "reduced_at": reduced_at, "prior_sales": prior_sales, "prior_sale_refs": prior_sale_refs,
                "prior_sale_numbers": prior_sale_numbers,
                "order_refs": sorted({ref for o in orders for ref in (o["broker_id"], o["broker_org"]) if ref})}

    def reduction(self, view, local, operation_id):
        held, assigned = view["broker_quantity"], view["allocated_before"]
        missing = assigned - held
        current = view["before"]["quantity"]
        reason = ""
        if not view["position_listed"] and not view.get("flat_review"):
            reason = ("券商未列出這檔股票，其他策略仍有分配，請先核對所有同商品部位。"
                      if assigned > current else "券商未列出這檔股票，本策略沒有可調減的股數。")
        elif missing == 0:
            reason = "策略分配與券商持股一致，無需調整。"
        elif missing < 0:
            reason = f"有 {abs(missing)} 股未分配。要計入手動買進，請補登買賣明細。"
        elif missing > current:
            reason = "只減少這組策略的股數仍會超過券商持股，請先核對其他策略。"
        view.update(align=True, operation_id=operation_id, blocker=reason, reduction=0,
                    after=view["before"], allocated_after=assigned, expires_seconds=180)
        if not reason:
            entry = {"strategy_id": view["strategy_id"], "kind": "inventory_reduction",
                     "time": view["checked_at"], "data": encode({"quantity": missing, "book_order": True})}
            report = self.core.store.report(preview_entry=entry)
            after = summary(next(p for p in report["rows"] if p["strategy_id"] == view["strategy_id"]))
            cost = view["before"]["cost"]
            expected = None if cost is None else str(decimal(cost) * (current - missing) / current)
            if (after["quantity"] != current - missing or after["realized"] != view["before"]["realized"]
                    or after["quantity"] and after["cost"] != expected):
                raise ValueError("部位與預期不符，請重新核對持股")
            view.update(can_apply=view["position_listed"], reduction=missing, after=after,
                        allocated_after=held, unallocated=0)
            if not view["position_listed"]:
                view.update(blocker="券商未列出持股。請本人在工作台的「部位調整」核對賣單及零庫存後確認歸零。",
                            expires_seconds=None)
        return view, {"local": digest(local), "held": held, "listed": view["position_listed"],
                      "projection": digest(view["after"])}

    def inspect(self, sid, trades, operation_id, *, align=False, confirm=False, flat=False):
        c = self.core
        local = self.local(sid)
        proof = None
        if align:
            # A listed balance retains the cheap position-only preview. For an omitted
            # symbol bind both full report sets, then read the balance last at commit.
            if confirm:
                snapshot = c.recovery.report_snapshot({local["symbol"]}, full=True) if flat else None
                reports, snapshot = checked_order_reports(c, local["symbol"], local["orders"], snapshot=snapshot)
            held, listed = checked_holdings(c, local["symbol"])
            if not listed and local["allocated"] == local["before"]["quantity"] > 0 and (not confirm or flat):
                if not confirm:
                    snapshot = c.recovery.report_snapshot({local["symbol"]}, full=True)
                    reports, _ = checked_order_reports(c, local["symbol"], local["orders"], snapshot=snapshot)
                check_fill_links(reports, snapshot, require_time=False)
                candidates = external_candidates(reports, snapshot, local, c.broker.report_timezone)
                sales = [x for x in candidates if x["side"] == "sell"]
                proof = {"sold": sum(x["quantity"] for x in sales),
                         "bought": sum(x["quantity"] for x in candidates if x["side"] == "buy"),
                         "sales": len(sales), "all_filled": bool(sales) and all(
                             r["status"] == "filled" for r in reports
                             if r["side"] == "sell" and any(x["reference"] == r["id"] for x in sales))}
        else:
            held, reports, snapshot = checked_live_inventory(c, local["symbol"], local["orders"])
            listed = snapshot["position_listed"]
        if digest(local) != digest(self.local(sid)):
            raise ValueError("查核期間帳戶或本地帳本已變更，請重新預覽")
        now = c.market_reading()[0].isoformat()
        view = {
            "strategy_id": sid, "name": local["name"], "symbol": local["symbol"],
            "context": {"owner": c.owner, "generation": c.generation}, "checked_at": now,
            "before": local["before"], "broker_quantity": held, "allocated_before": local["allocated"],
            "position_listed": listed,
            "positions": [{"name": p["name"], "quantity": p["quantity"]} for p in local["positions"]],
            "applied": False, "can_apply": False,
        }
        if align:
            if confirm:
                observed = [r for r in reports if r["side"] == "sell" and r["filled"]
                            and not r["local"] and r["id"] not in local["order_refs"]]
                view["prior_sales"] = sorted({r["identity"] for r in observed} - set(local["prior_sales"]))
                view["prior_sale_refs"] = sorted({
                    sale_reference(r["id"], trade_day(r["time"]) if r["time"] else None)
                    for r in observed if r["id"]
                })
                view["prior_sale_numbers"] = sorted({digest(r["id"]) for r in observed if r["id"]}
                                                    - set(local["prior_sale_numbers"]))
            if proof:
                view["flat_review"] = proof
            result, witness = self.reduction(view, local, operation_id)
            if proof:
                witness["reports"] = digest([reports, snapshot])
            return result, witness
        if trades is None:
            view["external"] = external_candidates(reports, snapshot, local, c.broker.report_timezone)
            return view, None
        verified, originals = check_entries(local, trades, reports)
        entry = {"strategy_id": sid, "kind": "position_adjustment", "time": now,
                 "data": encode({"operation_id": operation_id, "trades": trades})}
        report = c.store.report(preview_entry=entry)
        after = summary(next(p for p in report["rows"] if p["strategy_id"] == sid))
        allocated = local["allocated"] - local["before"]["quantity"] + after["quantity"]
        blocker = ""
        if allocated > held:
            blocker = f"調整後同商品仍分配 {allocated} 股，超過券商持股 {held} 股。請一併補齊成交或核對其他策略。"
        view.update(operation_id=operation_id, trades=trades, after=after, allocated_after=allocated,
                    unallocated=held - allocated, verified_count=verified, can_apply=not blocker,
                    blocker=blocker, expires_seconds=180)
        # Fresh evidence must include the executions, not just the net position.
        witness = {"local": digest(local), "broker": digest([held, reports, snapshot]),
                   "projection": digest(after), "originals": originals}
        return view, witness

    def command(self, strategy_id, trades=None, confirm=False, operation_id=None, version=None,
                acknowledge_unallocated=False, *, align=False, acknowledge_flat=False):
        if type(acknowledge_flat) is not bool or (acknowledge_flat and not (align and confirm)):
            raise ValueError("只有本人確認未列持股的清倉預覽時可確認歸零")
        if type(align) is not bool or (align and (trades is not None or acknowledge_unallocated)):
            raise ValueError("只調減股數時不可同時補登成交")
        if type(confirm) is not bool or type(acknowledge_unallocated) is not bool:
            raise ValueError("請明確確認是否補登及保留未分配持股")
        c = self.core
        receipt = self.completed(operation_id) if confirm else None
        if trades is not None:
            now = c.market_reading()[0]
            # An identical, already validated plan survives a backward clock step.
            # The full normalized input and the original witnesses are checked below.
            prior = receipt or self.plan
            if confirm and prior and (strategy_id, operation_id, version) == (
                    prior["strategy_id"], prior["operation_id"], prior["version"]):
                for trade in prior.get("trades") or ():
                    now = max(now, datetime.fromisoformat(trade["time"]))
            trades = validated_trades(trades, now=now)
        if confirm:
            if receipt:
                if (receipt["strategy_id"] != strategy_id or receipt.get("align", False) != align
                        or receipt.get("owner_confirmed_flat", False) != acknowledge_flat
                        or receipt.get("trades") != trades or receipt["version"] != version):
                    raise ValueError("調整識別與原補登內容不符")
                return {**receipt, "already_applied": True}
            plan = self.plan
            if (not plan or operation_id != plan["operation_id"] or version != plan["version"]
                    or align != plan["align"] or trades != plan["trades"] or strategy_id != plan["strategy_id"]
                    or (plan["expires"] is not None and time.monotonic() > plan["expires"])):
                raise ValueError("調整預覽已過期或內容變更，請重新查核")
            if acknowledge_flat != plan["flat"]:
                raise ValueError("請本人另外核對已全部賣出、券商持股為零，並確認本次歸零")
        else:
            operation_id = uuid.uuid4().hex
        c.recovery.take_over([strategy_id], "position_adjustment")
        view, witness = self.inspect(strategy_id, trades, operation_id, align=align, confirm=confirm,
                                     flat=acknowledge_flat)
        if trades is None and not align:
            return view
        if not confirm:
            view["version"] = digest([operation_id, strategy_id, align, trades, witness])
            self.plan = {"operation_id": operation_id, "version": view["version"], "strategy_id": strategy_id,
                         "align": align, "trades": deepcopy(trades), "witness": witness,
                         "flat": bool(view.get("flat_review")),
                         "expires": None if view.get("flat_review") else time.monotonic() + 180}
            return view
        if (plan["expires"] is not None and time.monotonic() > plan["expires"]) or witness != plan["witness"]:
            raise ValueError("部位、帳戶、成交或券商資料已變更或預覽已過期，請重新查核")
        if not view["can_apply"] and not (acknowledge_flat and view.get("flat_review")
                                          and view["allocated_after"] == view["after"]["quantity"] == 0):
            raise ValueError(view["blocker"])
        if view["unallocated"] and not acknowledge_unallocated:
            raise ValueError("調整後仍有未分配持股，請另外核對並確認股數")
        if not view["position_listed"] and not (acknowledge_unallocated or acknowledge_flat):
            raise ValueError("庫存報表未列出此商品，請另行確認已全部賣出且券商持股為零")
        c.audit.require_writable()
        c.before_agent_commit()
        now, clock = c.store.ledger_time("live")
        if align:
            # Keep just enough to recover a lost response. A quantity change
            # has no fill, price, trade date, broker order or P&L of its own.
            receipt = {"strategy_id": strategy_id, "align": True, "applied": True,
                       "version": version, "operation_id": operation_id,
                       "after": {"quantity": view["after"]["quantity"]}}
            if acknowledge_flat:
                receipt.update(owner_confirmed_flat=True, position_listed=False)
        else:
            receipt = {**view, "version": version, "applied": True, "completed_at": now,
                       "acknowledge_unallocated": acknowledge_unallocated}
        with c.broker.connection_lock, c.startup.settlement(f"live:{c.owner}", view["symbol"]):
            local = self.local(strategy_id)
            if digest(local) != witness["local"]:
                raise ValueError("寫入前本地部位已變更，請重新查核")
            data = {"operation_id": operation_id, "owner": local["owner"], "receipt": receipt, **clock}
            if align:
                data["quantity"] = view["reduction"]
                if acknowledge_flat:
                    data.update(owner_confirmed_flat=True, broker_evidence=witness["reports"])
                    c.store.event("inventory_reduction", f"庫存未列，經本人確認已賣清，僅調減 {view['reduction']} 股至 0 股。未送單",
                                  strategy_id)
                if view["prior_sales"]:
                    data["prior_sales"] = view["prior_sales"]
                if view["prior_sale_refs"]:
                    data["prior_sale_refs"] = view["prior_sale_refs"]
                if view["prior_sale_numbers"]:
                    data["prior_sale_numbers"] = view["prior_sale_numbers"]
            else:
                data.update(trades=trades, broker_evidence=witness["broker"], originals=witness["originals"])
            c.store.append_position_adjustment(strategy_id, data, now, reduction=align)
            c.store.db.executemany(
                "UPDATE strategies SET reconciled=0,reason='同商品部位已調整，請重新對帳' WHERE id=?",
                [(s["id"],) for s in local["group"]],
            )
            if not align:
                lines = "、".join(f"{'買進' if t['side'] == 'buy' else '賣出'} {t['quantity']} 股 × {t['price']} USD"
                                 for t in trades)
                holding = f"券商持股 {view['broker_quantity']} 股" if view["position_listed"] else "券商未列出此商品，已自行核對為零"
                c.store.event("position_adjustment",
                              f"手動補登 {lines}。策略 {view['before']['quantity']} → {view['after']['quantity']} 股，"
                              f"{holding}。保持暫停，未送單", strategy_id)
            after = summary(c.store.position(strategy_id))
            if after != view["after"]:
                raise ValueError("調整後股數或成本與預覽不符，整批未寫入")
        self.plan = None
        c.inventory_offsets.pop((local["owner"], local["symbol"]), None)
        for s in local["group"]:
            c.quotes.pop(s["id"], None)
            c.quote_warnings.pop(s["id"], None)
        return receipt

    def completed(self, operation_id):
        lookup = self.core.inventory_handoff.completed
        return lookup(operation_id, "inventory_reduction") or lookup(operation_id, "position_adjustment")
