"""Owner-only, actor-serialized checks and atomic activation of reviewed live grids."""

import uuid

from .agent_plans import stale
from .agent_tools import Refused, required
from .inventory_handoff import check_fill_links, checked_order_reports
from .models import ET, TW, StrategyInput, decimal, utcnow
from .recovery import digest
from .startup_grid import approved_exposure, changed


def _targets(actions, items):
    """Local evidence, re-read after slow calls and inside the activation transaction."""
    c, ticket = actions.core, actions.ticket
    ticket.check(c, "live")
    if actions.mode != "live" or c.fault or not c.live_armed:
        raise Refused("LIVE_SETTINGS", "請本人在工作台確認本次實單設定。")
    if c.session_order_limit is not None and c.session_order_count >= c.session_order_limit:
        raise Refused("LIMIT", "本次實單筆數額度已用完，請核對實單設定。")
    rows = []
    now = c.market_reading("live")[0].astimezone(TW).date()
    for item in items:
        ticket.check(c, *required(item.op, actions.mode))
        d = item.details
        row = actions.row(d["strategy_id"], d["revision"])
        sid = row["id"]
        if (row["status"] != "paused" or row["anchor"] != d["anchor"]
                or c.store.position(sid)["quantity"] != d["quantity"]
                or (c.reconnect_resume and sid in c.reconnect_resume["strategies"])):
            stale()
        if StrategyInput.model_validate(row["params"]).end_date < now:
            raise Refused("STOP_DATE", "已超過策略停止日期，請重新規劃。")
        rows.append(row)
    if not rows or len({r["id"] for r in rows}) != len(rows):
        stale()
    return rows


def _limits(c):
    return {"daily_buy_limit": str(c.account_limit) if c.account_limit is not None else None,
            "orders_limit": c.session_order_limit, "orders_used": c.session_order_count}


def _book(actions, rows):
    c = actions.core
    symbols = {r["params"]["symbol"] for r in rows}
    positions = [r for r in c.store.current_position_rows()
                 if r["owner"] == actions.owner and r["symbol"] in symbols]
    orders = [r for r in c.store.orders() if r["owner"] == actions.owner and r["symbol"] in symbols]
    pending = [o for o in c.store.pending() if o["owner"] == actions.owner]
    reserved = sum(decimal(o["price"]) * (o["quantity"] - o["filled"])
                   for o in pending if o["side"] == "buy")
    day = c.market_reading("live")[0].astimezone(ET).date().isoformat()
    spent = {r["strategy_id"]: decimal(r["limit_buy_value"]) for r in c.store.report(day)["rows"]
             if r["owner"] == actions.owner}
    for row in rows:
        params = row["params"]
        # A buy-only grid cannot make use of an exhausted budget. The actual
        # quote price and per-order limits remain checked at order dispatch.
        if params["direction"] == "buy":
            limit = params["daily_buy_limit"]
            if ((limit is not None and spent.get(row["id"], 0) >= decimal(limit))
                    or (c.account_limit is not None and sum(spent.values()) + reserved >= c.account_limit)):
                raise Refused("LIMIT", "買入額度已用完，請核對策略與帳戶每日買入上限。")
    return {"targets": rows, "positions": positions, "orders": orders,
            "pending_symbols": sorted({o["symbol"] for o in pending}),
            "context": (c.owner, c.generation), "timezone": c.broker.report_timezone,
            "limits": _limits(c), "reserved": reserved, "spent": spent}


def _symbol_check(c, symbol, book, positions, snapshot, cached):
    """No matching, adjustments or implicit allocation. One result per symbol."""
    allocated = sum(r["quantity"] for r in book["positions"] if r["symbol"] == symbol)
    data = {"symbol": symbol, "allocated": allocated, "broker": None}
    if not any(row["symbol"] == symbol for row in positions):
        return dict(data, status="blocked", reason="庫存報表未列出商品，無法確認為零股。")
    try:
        held = c.broker.holdings(symbol, positions)
    except (ArithmeticError, ValueError, TypeError, KeyError):
        return dict(data, status="blocked", reason="券商持股資料不完整，請重新查核。")
    data.update(broker=held, difference=held-allocated)
    if symbol in book["pending_symbols"]:
        return dict(data, status="blocked", reason="同商品有在途或未知委託，請先查單、對帳。")
    if held != allocated:
        return dict(data, status="blocked", reason="仍有未分配持股。" if held > allocated else "策略分配超過券商持股。")
    orders = [o for o in book["orders"] if o["symbol"] == symbol]
    part = {key: [r for r in records if r["symbol"] == symbol] for key, records in snapshot.items()}
    # A closed order can still have partial fills. Manual recovery can inspect
    # missing quantities, but automatic reconciliation cannot assume zero.
    if any(not row["exe_qty"].strip() for row in part["reports"]):
        return dict(data, status="blocked", reason="委託回報缺少累計成交股數，請查單確認。")
    try:
        reports, _ = checked_order_reports(c, symbol, orders, snapshot=part, cached=cached)
        check_fill_links(reports, part, require_time=True)
    except (ArithmeticError, ValueError, TypeError, KeyError):
        return dict(data, status="blocked", reason="委託、成交或來源時間待核對，請查單並確認成交時區。")
    return dict(data, status="matched", reason="庫存、委託與成交相符。")


def _observe(actions, items, on_query):
    c = actions.core
    rows = _targets(actions, items)
    symbols = sorted({r["params"]["symbol"] for r in rows})
    book = _book(actions, rows)
    observations = {s: c.broker.order_observation(s) for s in symbols}
    missing_contracts = set()
    for symbol in symbols:
        try:
            c.broker.contract(symbol)
        except Exception:
            missing_contracts.add(symbol)
    on_query("positions")
    try:
        positions = c.broker.positions()
        if any(not r.get("symbol") for r in positions):
            raise ValueError("持股資料不完整")
    except Exception:
        raise Refused("INVENTORY_UNAVAILABLE", "庫存查詢未完成，請重新查核。") from None
    actions.ticket.check(c, "live")
    try:
        reports = c.recovery.report_snapshot(set(symbols), full=True, on_query=on_query)
        cached = c.broker.reports()
    except Refused:
        raise
    except Exception:
        raise Refused("REPORTS_UNAVAILABLE", "委託或成交查詢未完成，請重新查核。") from None
    on_query("compare")
    checks = {s: _symbol_check(c, s, book, positions, reports, cached) for s in symbols}
    for symbol in missing_contracts:
        checks[symbol].update(status="blocked", reason="此商品的合約查核未完成。")
    results = [dict(checks[r["params"]["symbol"]], strategy_id=r["id"], name=r["params"]["name"],
                    quantity=c.store.position(r["id"])["quantity"]) for r in rows]
    proof = digest([book, reports, results, observations])
    return results, proof, digest(book), observations

def _unchanged(actions, items, book_id, observations):
    c = actions.core
    if digest(_book(actions, _targets(actions, items))) != book_id:
        stale()
    _check_order_updates(c, observations)


def _check_order_updates(c, observations):
    if any(c.broker.order_observation(s) != v or c.startup.unsettled(f"live:{c.owner}", s)
           for s, v in observations.items()):
        raise Refused("ORDER_CHANGED", "查核途中收到新委託或成交回報，請重新查核。")


def _activate(desk, actions, items, book_id, observations, estimates):
    """One local commit before the actor can consume any quote for this group."""
    c = actions.core
    c.audit.require_writable()
    ids = [item.details["strategy_id"] for item in items]
    started_at = utcnow().isoformat()
    # No SDK operations inside either lock. Account commands share our actor.
    with c.broker.connection_lock, desk.lock, c.store.transaction():
        _unchanged(actions, items, book_id, observations)
        for item, sid in zip(items, ids):
            c.store.db.execute("UPDATE strategies SET reconciled=1,reason='' WHERE id=?", (sid,))
            c.store.event("reconcile", "啟動前重新核對庫存、委託與成交相符", sid)
            c.record_start(sid, item.details["revision"], uuid.uuid4().hex, started_at, estimates[sid])
        actions.ticket.check(c, "live")
        c.audit.require_writable()
        _check_order_updates(c, observations)


def _progress(item, result, access):
    # Never reveal other strategies' allocations through a restricted connection.
    data = {"status": result["status"], "strategy_id": item.details["strategy_id"]}
    if "read" in access.capabilities:
        data.update({k: result[k] for k in ("symbol", "name") if k in result})
    if "positions" in access.capabilities and "quantity" in result:
        data["quantity"] = result["quantity"]
        if "read" in access.capabilities and "startup" in result:
            data["startup"] = result["startup"]
    if access.strategy_ids is None and "positions" in access.capabilities:
        data.update({k: result[k] for k in ("broker", "allocated", "difference", "reason") if k in result})
    elif result["status"] == "blocked":
        data["reason"] = "請本人在工作台核對此項。"
    item.check = data


def check_or_start(desk, actions, args, *, final):
    """Only the local owner's check-live and confirm-live endpoints enter this path."""
    c, t = actions.core, actions.ticket
    keys = (args.plan_id, *args.additional_ids)
    with desk.lock:
        desk.validate(t, "live")
        plans = [desk.lookup(k, t, "_live") for k in keys]
        if (not args.approve or any(p.status != "awaiting_live_confirmation" or p.live_group != keys
                                    for p in plans)):
            stale()
        previous = plans[0].live_check
        if final and (not previous or args.check_id != previous[0] or any(p.live_check != previous for p in plans)):
            raise Refused("CHECK_REQUIRED", "這份對帳與確認內容已變更，請重新查核。")
        items = [item for p in plans for item in p.selected(True)]
        for p in plans:
            p.enter_stage("rechecking" if final else "checking")
            p.waiting_code = ""
            p.live_check = None  # Single use, including failed final attempts.
            desk.event("live_check", plan_id=p.id, status=p.stage, attempt=p.attempt)
        for item in items:
            _progress(item, {"status": "checking"}, t.access)

    def on_query(step):
        # Publish just the phase, releasing the desk before the next SDK call.
        with desk.lock:
            t.check(c, "live")
            for p in plans:
                p.report_step = step

    checks, issue, approval = [], None, None
    committed = False
    try:
        checks, proof, book_id, observations = _observe(actions, items, on_query)
        if any(x["status"] != "matched" for x in checks):
            raise Refused("RECONCILE_REQUIRED", "對帳仍有差異，請先處理標示的項目，整批保持暫停。")
        _unchanged(actions, items, book_id, observations)
        estimates = {}
        for check in checks:
            sid = check["strategy_id"]
            check["startup"] = estimates[sid] = c.startup.estimate(sid)
        if final:
            if proof != previous[1]:
                raise Refused("CHECK_CHANGED", "持股、委託、成交或限額已改變，請重新查核後再確認。")
            if any(changed(approved_exposure(previous[2][k]), new) for k, new in estimates.items()):
                # All grids remain paused. Only the owner receives this new single-use confirmation.
                approval = (uuid.uuid4().hex, proof, estimates)
                raise Refused("STARTUP_CHANGED", "啟動跨格試算已變動，整批尚未啟動。請核對最新方向與股數後重新確認。")
            for p in plans:
                desk.event("approved", plan_id=p.id, action=p.action, final=True, count=len(p.selected(True)))
            _activate(desk, actions, items, book_id, observations, previous[2])
            committed = True
            # A post-commit notification failure must never turn a successful
            # activation into a second, retryable owner decision.
            for item in items:
                c.clear_start_quotes(item.details["strategy_id"])
            for item in items:
                c.recovery.complete(item.details["strategy_id"], restored_by="manual")
        else:
            approval = (uuid.uuid4().hex, proof, estimates)
    except Refused as exc:
        issue = exc
    except Exception:
        issue = Refused("CHECK_FAILED", "啟動查核或寫入失敗，請核對各組狀態。")
    if not checks:
        checks = [{"strategy_id": item.details["strategy_id"], "status": "blocked",
                   "reason": str(issue)} for item in items]

    with desk.lock:
        for item, result in zip(items, checks):
            _progress(item, result, t.access)
        if committed:
            for item in items:
                item.steps.extend(["reconcile", "start"])
                item.outcome.update(grid_status="active")
                item.status = "completed"
            for p in plans:
                p.status = "completed"
                p.enter_stage("completed")
                desk.cards.pop(p.id, None)
                desk.event("result", plan_id=p.id, action=p.action, status="completed",
                           steps=[list(i.steps) for i in p.items])
            if desk.ticket is t:
                desk.last_activation = desk.live_summary(plans, items)
            if len(plans) == 1:
                return plans[0].result()
            return {"status": "completed", "plans": [p.result() for p in plans]}

        # On a lost session or edit, never recreate removed cards or reveal their data.
        desk.validate(t, "live")
        stage = "final_confirmation" if approval else "discrepancy"
        if issue and issue.body["code"] == "LIVE_SETTINGS":
            stage = "live_settings"
        for p in plans:
            p.enter_stage(stage)
            p.live_check = approval
            p.waiting_code = issue.body["code"] if issue else ""
            desk.event("live_check", plan_id=p.id, status=stage, attempt=p.attempt,
                       reason=issue.body["code"] if issue else "")
        t.check(c, "live")
        desk.alert_owner(plans[0])
        reply = {"status": "awaiting_live_confirmation", **plans[0].progress(), "checks": checks,
                 "limits": _limits(c), "plan_id": args.plan_id}
        if approval:
            reply["check_id"] = approval[0]
            if issue:
                reply["message"] = issue.body["message"]
        elif issue:
            reply.update(issue.body)
        if stage in ("final_confirmation", "discrepancy"):
            plans[0].owner_reply = reply
        return reply
