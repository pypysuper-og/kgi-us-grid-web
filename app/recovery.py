"""Broker-backed recovery; automatic reconnect never guesses order ownership."""

import hashlib
import json
import time
import uuid
from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta

from .brokers.order_diagnostics import (
    canceled_remainder, error_catalog, normalize_rows, report_matches, side,
    text as report_text,
)
from .brokers.superpy import execution_value, shares, source_time
from .models import ET, TERMINAL, TW, decimal, utcnow
from .market_clock import market_now, market_sample, market_tick
from .storage import encode


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode()
    ).hexdigest()


def report_identity(report):
    """Identify a previously seen order without storing its trade details."""
    return digest([report.get(k) for k in ("symbol", "orig_seqnum", "orderno", "create_time")])


def compatible(order, report):
    try:
        return (
            not report.get("identity_conflict")
            and order["symbol"] == report["symbol"]
            and order["side"] == side(report["BuySell"])
            and order["quantity"] == shares(report["qty"])
            and decimal(order["price"]) == decimal(report["price"])
            and bool(report["orig_seqnum"])
            and (not order["broker_org"] or order["broker_org"] == report["orig_seqnum"])
            and (not order["broker_id"] or not report["orderno"] or order["broker_id"] == report["orderno"])
        )
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return False


def normalized(report, executions, timezone):
    if report.get("identity_conflict"):
        raise ValueError("原始序號或委託號碼與其他委託衝突，請先查單")
    qty = shares(report["exe_qty"] or "0")
    action, status = report["action"], report["sales_status_code"]
    if action not in {"", "0", "1"}:
        raise ValueError("委託有改量／替換歷程，請逐筆核對原始單，不能直接認領")
    if canceled_remainder(report):
        if not report["exe_qty"] or (report["exe_status_code"] in {"1", "2"} and not qty):
            raise ValueError("刪單成功，成交股數仍待查核")
        requested = shares(report["qty"])
        if qty > requested:
            raise ValueError("累計成交超出委託股數，請重新對帳")
        state = "filled" if qty and qty == requested else "canceled"
    elif report["exe_status_code"] == "2":
        if not qty or qty != shares(report["qty"]):
            raise ValueError("全數成交通知與累計股數不符，請重新對帳")
        state = "filled"
    elif status in {"3", "6", "9"} and action != "1":
        state = "canceled" if qty else "rejected"
    elif status in {"4", "5"}:
        state = "expired" if status == "4" else "canceled"
    elif status in {"0", "2", "8"} and report["order_err_code"] in {"", "0"}:
        state = "partially_filled" if qty else "working"
    else:
        raise ValueError("券商尚無可確認的委託終態／有效狀態，先保留未知")
    value, stamp, raw_times = decimal(0), None, []
    fills = [r for r in executions if report["orderno"] and r.get("orderno") == report["orderno"]]
    direction = side(report["BuySell"])
    if any(r.get("symbol") != report["symbol"] or side(r.get("trade_type")) != direction for r in fills):
        raise ValueError("同一委託號碼有不同商品或方向的成交，請查單")
    if qty or fills:
        if not fills or sum(shares(r.get("exe_qty", 0)) for r in fills) != qty:
            raise ValueError("成交明細與委託累計量未吻合；請補查 ExecReport，不以均價猜入帳")
        raw_times = [str(r.get("trade_date", "")) for r in fills]
        try:
            dates = [source_time(t, timezone) for t in raw_times]
            if len({d.astimezone(ET).date() for d in dates}) == 1:
                stamp = max(dates).isoformat()
        except (ValueError, TypeError, OverflowError, OSError):
            pass  # A missing calendar attribution does not invalidate confirmed quantity/value.
        value = execution_value(direction, report["price"] or None,
                                ((r["exe_qty"], r["exe_price"]) for r in fills))
    return {
        "status": state,
        "filled": qty,
        "filled_value": str(value),
        "time": stamp,
        "source_time": " / ".join(raw_times),
        "time_warning": "成交時間／時區未完整確認；以接收時間記錄，日期報表待核對，不阻擋恢復"
        if qty and not stamp
        else "",
        "broker_org": report["orig_seqnum"],
        "broker_id": report["orderno"],
        "raw_status": (report["sales_status"] or report["sales_label"])
        + "："
        + (f"[{report['order_err_code']}] " if report["order_err_code"] not in {"", "0"} else "")
        + report["order_err_msg"],
        "message": (f"[{report['order_err_code']}] " if report["order_err_code"] not in {"", "0"} else "")
        + report["order_err_msg"],
    }


class Recovery:
    SYSTEM_PREFIX = "系統異常："
    MARKET_CLOSED_CODE = "4001"
    MARKET_CLOSED_REASON = "交易時間已結束"

    def __init__(self, core):
        self.core = core
        self.plan = None
        self.states = {}
        self.retry_due = {}
        self.start_guard = lambda sid: nullcontext(True)
        self.publish = lambda: None

    @staticmethod
    def system_delay(attempt):
        # Bound the exponent as well as the delay, even after years of retries.
        return min(300, 2 ** min(max(attempt, 0), 9))

    def log_retry(self, sid, phase, **details):
        state = self.states.get(sid, {})
        if state.get("origin") != "system":
            return
        self.core.audit.emit(
            "system_recovery", strategy_id=sid, episode_id=state.get("episode_id"),
            source_run_id=state.get("source_run_id"), revision=state.get("revision"),
            generation=self.core.generation, phase=phase, attempt=state.get("attempt", 0),
            error_type=state.get("error_type"), evidence_id=state.get("evidence_id"),
            retry_at=state.get("retry_at"), next_delay_seconds=state.get("retry_delay_seconds"),
            message=state.get("message"), **details,
        )

    def schedule_retry(self, sid, now):
        state = self.states[sid]
        current_time = market_now(self.core.broker, utcnow())
        market_check = state.get("next_market_check") if state.get("origin") == "rejection" else None
        if market_check:
            retry_at = source_time(market_check)
            delay = max(0, (retry_at - current_time).total_seconds())
        else:
            delay = (
                self.system_delay(state["attempt"]) if state.get("origin") == "system"
                else min(300, 60 * 2 ** min(state["attempt"] - 1, 3))
            )
            retry_at = current_time + timedelta(seconds=delay)
        self.retry_due[sid] = now + delay
        state.update(state="retry_wait", retry_delay_seconds=delay, retry_at=retry_at.isoformat())
        self.log_retry(sid, "scheduled", next_attempt=state["attempt"] + 1)

    def complete(self, sid, restored_by):
        """Reset only after a successful start; audit keeps the completed episode."""
        state = self.states.get(sid)
        if state is None:
            return
        state.pop("next_market_check", None)
        if restored_by == "manual":
            state.pop("next_quote", None)
        previous_attempts = state.get("attempt", 0)
        already_complete = state.get("state") == "resumed" and previous_attempts == 0
        self.retry_due.pop(sid, None)
        intent = self.core.reconnect_resume
        if intent:
            intent["strategies"].pop(sid, None)
            if not intent["strategies"]:
                self.core.reconnect_resume = None
        state.update(state="resumed", attempt=0, retry_at=None, retry_delay_seconds=None,
                     message="監控已恢復；重試已停止，次數歸零")
        if not already_complete:
            self.log_retry(sid, "resumed", restored_by=restored_by, previous_attempts=previous_attempts)

    @staticmethod
    def manual_targets(action, payload, orders=()):
        if action in {"logout", "shutdown", "bulk_stop", "live_control", "select_account"}:
            return ["*"]
        if action in {"recovery_takeover", "recovery_preview"}:
            ids = payload.get("strategy_ids")
            return ["*"] if ids is None else ids if isinstance(ids, list) else []
        if action == "inventory_handoff":
            return [payload[key] for key in ("source_id", "target_id")
                    if isinstance(payload.get(key), str) and payload[key]]
        if action in {"start", "stop", "edit", "archive", "reconcile", "order_diagnostics", "opening_cost", "simulation_exit", "position_adjustment"}:
            return [payload["strategy_id"]] if payload.get("strategy_id") else []
        if action in {"retry_order", "fee"}:
            return [o["strategy_id"] for o in orders if o["id"] == payload.get("order_id")]
        return []

    def take_over(self, ids, action="manual"):
        c = self.core
        intent = c.reconnect_resume
        if not intent:
            return []
        targets = set(intent["strategies"]) if "*" in ids else set(ids) & set(intent["strategies"])
        for sid in targets:
            intent["strategies"].pop(sid, None)
            self.retry_due.pop(sid, None)
            state = self.states.setdefault(sid, {})
            state.pop("next_market_check", None)
            state.update(state="manual", retry_at=None, retry_delay_seconds=None,
                         message="使用者已接手；背景查核與自動恢復已停止")
            self.log_retry(sid, "cancelled", action=action)
            c.quote_warnings.pop(sid, None)
            c.audit.emit("reconnect_manual_takeover", strategy_id=sid, action=action)
            c.store.event("reconnect_manual_takeover", state["message"], sid)
        if targets and not c.broker.disconnected.is_set():
            if not intent["strategies"]:
                c.reconnect_resume = None
            self.update_stage(intent)
        return sorted(targets)

    def update_stage(self, intent):
        c = self.core
        active_count = sum(s["status"] == "active" and s["mode"] != "demo" for s in c.store.strategies())
        waiting = len(intent["strategies"])
        paused_ids = {s["id"] for s in c.store.strategies() if s["status"] == "paused"}
        manual = sum(sid in paused_ids and s.get("state") == "manual" for sid, s in self.states.items())
        background = any(s.get("origin") in {"system", "rejection"} for s in self.states.values())
        connected = "帳戶已連線" if background else "券商已重連"
        c.stage = f"{connected}；{active_count} 組監控已啟用"
        if waiting:
            c.stage += f"；{waiting} 組暫停，將定期自動查核，亦可由您接手"
        if manual:
            c.stage += f"；{manual} 組暫停，需由您處理"
        c.broker.status(phase="connected", attempt=0, retry_at=None, message=c.stage)

    def queue_rejection_check(self, saved, order, report, order_observation):
        c = self.core
        sid = saved["id"]
        if (
            saved["status"] != "active" or not saved["reconciled"]
            or saved["owner"] != f"live:{c.owner}" or not c.live_armed
            or c.closing or c.fault or c.broker.disconnected.is_set()
            or order["filled"] or report["filled"]
        ):
            return
        submitted = (c.store.order_evidence(order["id"]).get("order_decision") or {}).get("strategy", {})
        if (
            not saved["run_id"] or submitted.get("id") != sid
            or submitted.get("run_id") != saved["run_id"] or submitted.get("revision") != saved["revision"]
        ):
            c.fail(sid, "委託遭拒：無法確認原單屬於本輪監控，請查單與對帳")
            return
        if not (order["broker_org"] or report["broker_org"]):
            c.fail(sid, "委託遭拒：程式未取得原始委託序號，請查單")
            return
        with self.start_guard(sid) as allowed:
            if not allowed:
                return

        if c.reconnect_resume is None:
            c.reconnect_resume = {
                "owner": c.owner, "selected": deepcopy(c.broker.selected),
                "armed": c.live_armed, "strategies": {},
            }
        c.reconnect_resume["strategies"][sid] = saved
        message = "委託遭拒：正在按原始委託序號查詢券商回報"
        detected, basis = market_sample(c.broker, utcnow())
        self.states[sid] = {
            "origin": "rejection", "state": "checking", "attempt": 0, "cause": "委託遭拒",
            "order_id": order["id"], "detected_at": detected.isoformat(), "message": message,
            "detected_tick": market_tick(c.broker), "detected_basis": basis,
            "order_observation": order_observation,
        }
        self.retry_due[sid] = time.monotonic()
        c.fail(sid, message)

    def verify_rejected_order(self, row, saved, check):
        c = self.core
        state = self.states[row["id"]]
        orders = c.store.orders(row["id"])
        if row["run_id"] != saved["run_id"] or row["status"] != "paused" or not orders:
            raise ValueError("原監控已變更，請重新對帳")
        order = orders[-1]
        if (
            order["id"] != state["order_id"] or order["status"] != "rejected"
            or order["unknown"] or order["filled"] or not order["broker_org"]
        ):
            raise ValueError("本機無法確認原拒單及零成交，請查單")
        check["rejected_order_id"] = order["id"]
        check["order_observation"] = state["order_observation"]
        if c.broker.order_observation(order["symbol"]) != state["order_observation"]:
            raise ValueError("委託遭拒後的回報或券商會話已變更，請重新對帳")
        snapshot = self.report_snapshot(None, {order["broker_org"]}, evidence=check)
        check["broker_snapshot"] = snapshot
        reports = snapshot["reports"]
        if not reports:
            raise ValueError("券商當日委託報表未列出這筆原始委託序號，無法確認拒單原因。")
        if len(reports) != 1:
            raise ValueError("同一原始委託序號有多筆回報，請核對原單及後續操作。")
        report = reports[0]
        if (
            not compatible(order, report) or report["market"] != "US"
            or report["settle_currency"] != order["settlement_currency"]
        ):
            raise ValueError("原始委託序號相符，但商品、買賣別、量價、單號或結算方式不符。請查單。")
        if report["action"] != "0" or report["sales_status_code"] not in {"3", "6", "9"}:
            raise ValueError("券商報表未確認這筆新單已遭拒絕。請查單。")
        if not report["exe_qty"] or not report["exe_status_code"]:
            raise ValueError("券商報表缺少成交股數或成交狀態，無法確認零成交。")
        filled = shares(report["exe_qty"])
        if filled:
            raise ValueError(f"券商報表顯示已成交 {filled} 股。請核對成交及庫存。")
        if report["exe_status_code"] != "0":
            raise ValueError("券商報表的成交狀態與零成交股數不一致。請查單。")

        code = report["order_err_code"].strip()
        raw_reason = report["order_err_msg"].strip()
        reason = raw_reason or ("" if report["ini_ambiguous"] else report["ini_message"].strip())
        check["rejection_reason_source"] = "OrderReport" if raw_reason else "errMsg.ini" if reason else None
        details = " ".join(part for part in (f"[{code}]" if code not in {"", "0"} else "", reason) if part)
        if details:
            source_note = "（errMsg.ini 對照）" if check["rejection_reason_source"] == "errMsg.ini" else ""
            state["cause"] = f"委託遭拒：{details}{source_note}"
            with c.store.transaction():
                c.bind_live_identity(order["id"], order["broker_org"], report["orderno"])
                c.store.apply_report(
                    order["id"], "rejected", 0, "0", None, state["cause"], order["broker_org"], report["orderno"],
                )
        if not reason:
            if code in {"", "0"}:
                raise ValueError("券商確認拒單，但報表未提供可用的拒單代碼或原因。請查單。")
            if report["ini_ambiguous"]:
                raise ValueError("券商只回傳代碼，errMsg.ini 有多個不同定義。請向券商確認原因。")
            raise ValueError("券商只回傳代碼，errMsg.ini 查無對照原因。請向券商確認。")
        if code != self.MARKET_CLOSED_CODE or reason not in {
            self.MARKET_CLOSED_REASON, f"{self.MARKET_CLOSED_CODE} {self.MARKET_CLOSED_REASON}",
        }:
            raise ValueError("此原因目前無法自動驗證已解除。請先處理原因，再對帳。")
        detected = source_time(state["detected_at"])
        tick = market_tick(c.broker)
        now, basis = market_sample(c.broker, utcnow())
        if basis is not None and state.get("detected_basis") is None and "detected_tick" in state:
            # The first sync may have corrected a fast PC since detection. Keep
            # the recorded time, and check both events against the same clock.
            detected = now - timedelta(seconds=tick - state["detected_tick"])
            check["calibrated_detection"] = detected.isoformat()
        elif (basis is None and state.get("detected_basis") is not None
              and tick >= state["detected_tick"] and now < detected):
            # On fallback a slow PC may still precede a verified closed-session
            # observation. It can schedule the next opening but cannot start early.
            now = detected
        if now < detected or c.calendar.is_open(detected):
            raise ValueError("未能證實拒單時美股正常盤已結束，請查單")
        if not c.calendar.is_open(now):
            if check["attempt"] == 1:
                state["next_market_check"] = c.calendar.next_open(now).isoformat()
                check["retryable"] = True
                raise ValueError("美股正常盤尚未開放，下一個正常開盤時再查核一次")
            raise ValueError("美股正常盤尚未開放，請查單與對帳")
        if any(o["owner"] == row["owner"] and o["symbol"] == order["symbol"] for o in c.store.pending()):
            raise ValueError("同帳戶同商品仍有在途或未知委託，請對帳")
        if c.session_order_limit is not None and c.session_order_count >= c.session_order_limit:
            raise ValueError("本次會話實單筆數已達上限")
        if c.broker.rejection_has_conflicting_reports(order, report["orderno"]):
            raise ValueError("原單另有成交或與拒單矛盾的回報。請查單與對帳。")

    def pause_after_rejection(self, sid, message):
        state = self.states[sid]
        state.pop("next_quote", None)
        state.pop("next_market_check", None)
        self.retry_due.pop(sid, None)
        intent = self.core.reconnect_resume
        if intent:
            intent["strategies"].pop(sid, None)
            if not intent["strategies"]:
                self.core.reconnect_resume = None
        state.update(state="manual", retry_at=None, retry_delay_seconds=None, message=message)
        self.core.fail(sid, message)

    def invalidate_rejection_recoveries(self):
        intent = self.core.reconnect_resume
        waiting = intent["strategies"] if intent else {}
        for sid, state in self.states.items():
            fence = state.get("next_quote")
            if not fence and not (state.get("origin") == "rejection" and sid in waiting):
                continue
            row = self.core.store.strategy(sid)
            if row and row["status"] != "archived" and (row["status"] == "active" or sid in waiting):
                self.pause_after_rejection(sid, "委託遭拒後券商會話已中斷，請重新對帳")
            else:
                state.pop("next_quote", None)

    def accepts_quote_after_rejection(self, row, quote, fence):
        if fence is None:
            return True
        sid = row["id"]
        c = self.core
        if (
            fence["run_id"] != row["run_id"]
            or c.broker.disconnected.is_set()
            or c.broker.order_observation(quote.symbol) != fence["order_observation"]
        ):
            self.pause_after_rejection(sid, "委託遭拒後的回報或券商會話已變更，請重新對帳")
            return False
        tick = market_tick(c.broker)
        now, basis = c.market_reading()
        started = source_time(fence["after"])
        after_tick = fence.get("after_tick")
        if after_tick is not None and quote.received_tick is not None:
            # The receipt and commit share a process clock even across a UTC correction.
            arrived = quote.received_tick > after_tick
            if fence["clock_basis"] != basis or basis is None:
                started = now - timedelta(seconds=max(0., tick - after_tick))
        elif fence["clock_basis"] != basis:
            # Older observations lack a comparable elapsed-time reading.
            fence.update(after=now.isoformat(), clock_basis=basis, after_tick=market_tick(c.broker))
            arrived = False
        else:
            arrived = quote.clock_basis == basis and quote.received_time > started
        if not arrived or quote.source_time is None or quote.source_time <= started:
            c.quote_warning(sid, "拒單查核已完成，等待恢復後具有可確認來源時間的新行情")
            return False
        return True

    def stop_for_terminal_report(self, order, report):
        c = self.core
        sid = order["strategy_id"]
        intent = c.reconnect_resume
        if (
            report["status"] not in {"rejected", "canceled", "expired"}
            or (order["status"] in {"filled", "rejected", "canceled", "expired"} and not order["unknown"])
            or not intent
            or sid not in intent["strategies"]
        ):
            return False
        message = "券商已確認委託拒絕／撤銷／到期，停止自動恢復，保留部位待您處理：" + c.audit.redactor.text(
            report.get("message") or report.get("raw_status") or report["status"]
        )[:400]
        state = self.states.setdefault(sid, {})
        receipt = c.audit.clean(
            {
                "recovery_id": intent.get("recovery_id"),
                "strategy_id": sid,
                "order_id": order["id"],
                "previous_check_id": state.get("evidence_id"),
                "received_at": utcnow().isoformat(),
                "report": report,
                "local_order": next(o for o in c.store.orders(sid) if o["id"] == order["id"]),
                "local_position": c.store.position(sid),
                "orders_used": c.session_order_count,
                "orders_limit": c.session_order_limit,
                "outcome": "manual",
                "message": message,
            }
        )
        intent["strategies"].pop(sid)
        self.retry_due.pop(sid, None)
        state.update(
            state="manual", retry_at=None, retry_delay_seconds=None, message=message,
            terminal_order_id=order["id"], terminal_status=report["status"],
        )
        self.log_retry(sid, "stopped", terminal_status=report["status"])
        with c.store.transaction():
            c.fail(sid, message)
            c.store.db.execute(
                "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                (sid, "reconnect_terminal_stop", encode(receipt), receipt["received_at"]),
            )
        c.audit.emit("reconnect_terminal_stop", evidence=receipt)
        if not c.broker.disconnected.is_set():
            c.reconnect_resume = intent if intent["strategies"] else None
            self.update_stage(intent)
        return True

    def snapshot(self):
        result = deepcopy(self.states)
        for row in self.core.store.strategies():
            sid, reason = row["id"], row["reason"] or ""
            if row["status"] != "paused":
                continue
            system = reason.startswith(self.SYSTEM_PREFIX) or reason == "交易處理失敗；請查核委託與帳本"
            if (
                result.get(sid, {}).get("origin") == "rejection"
                and result[sid]["state"] != "connection_wait"
                and not reason.startswith("委託遭拒")
            ):
                result.pop(sid)
            if system and sid not in result:
                # The cause survives restart; permission to resume never does.
                result[sid] = {
                    "origin": "system", "state": "manual", "error_type": None,
                    "message": reason, "retry_at": None, "attempt": 0,
                }
            elif not system and result.get(sid, {}).get("origin") == "system":
                result.pop(sid)
        return result

    def system_error(self, saved, exc, phase="quote_evaluation"):
        """Park only the affected monitor, retaining custody and existing resume guards."""
        c, sid = self.core, saved["id"]
        state = self.states.setdefault(sid, {})
        error_type = type(exc).__name__[:80]
        cause = "記憶體不足（MemoryError）" if isinstance(exc, MemoryError) else f"程式處理異常（{error_type}）"
        reason = self.SYSTEM_PREFIX + cause
        transient = isinstance(exc, (MemoryError, TimeoutError, ConnectionError))
        selected = c.broker.selected
        current = c.store.strategy(sid)
        same_account = (
            saved["status"] == "active"
            and current["status"] == "active" and current["revision"] == saved["revision"]
            and current["run_id"] == saved["run_id"]
            and saved["owner"] == f"{saved['mode']}:{c.owner}"
            and selected is not None and c.owner is not None
        )
        intent = c.reconnect_resume
        if intent:
            same_account = same_account and intent["owner"] == c.owner and intent["selected"] == selected
        fence = state.get("next_quote")
        first_create_pending = bool(fence and not fence.get("committed"))
        eligible = (
            transient and same_account and not first_create_pending
            and not c.closing and not c.fault and (saved["mode"] != "live" or c.live_armed)
        )
        if not eligible:
            reason += "；已暫停，請先排除原因並核對委託與庫存"
            if first_create_pending:
                reason += "；拒單恢復後的首筆送單保護已中斷，請重新對帳"
            if current["reason"]:
                reason += "；原暫停原因：" + current["reason"][:400]
        else:
            reason += "；監控已暫停，將背景查核後恢復；既有委託不重送"
        with c.store.transaction():
            c.fail(sid, reason)
            c.store.event("system_error", reason, sid)
        self.retry_due.pop(sid, None)
        state.clear()
        state.update(
            origin="system", state="manual", error_type=error_type, cause=reason,
            message=reason, phase=phase, episode_id=uuid.uuid4().hex,
            source_run_id=saved["run_id"], revision=saved["revision"],
            attempt=0, retry_at=None, retry_delay_seconds=None,
        )
        self.log_retry(sid, "detected", automatic_recovery=eligible, source_phase=phase)
        if not eligible and intent:
            intent["strategies"].pop(sid, None)
            if not intent["strategies"]:
                c.reconnect_resume = None
        if eligible:
            if intent is None:
                intent = {
                    "owner": c.owner, "selected": deepcopy(selected),
                    "armed": c.live_armed, "strategies": {},
                }
            intent["strategies"][sid] = deepcopy(saved)
            c.reconnect_resume = intent
            if c.broker.disconnected.is_set():
                state["state"] = "connection_wait"
                self.log_retry(sid, "waiting_for_connection")
            else:
                self.schedule_retry(sid, time.monotonic())
                self.update_stage(intent)
        else:
            self.log_retry(sid, "stopped", stop_reason="automatic_recovery_ineligible")
        c.audit.emit(
            "strategy_system_error", strategy_id=sid, phase=phase, error_type=error_type,
            automatic_recovery=eligible, episode_id=state["episode_id"],
        )

    def retry(self, now=None):
        c = self.core
        if not c.reconnect_resume or c.broker.disconnected.is_set() or c.closing or c.fault:
            return
        observed_at = time.monotonic() if now is None else now
        due = []
        for sid, deadline in self.retry_due.items():
            # An opening is a market instant, not a fixed delay from the first
            # check. Corrections must neither consume the recheck early nor stall it.
            state = self.states.get(sid, {})
            opening = state.get("next_market_check") if state.get("origin") == "rejection" else None
            if opening:
                if market_now(c.broker, utcnow()) >= source_time(opening):
                    due.append(sid)
            elif deadline <= observed_at:
                due.append(sid)
        if due:
            # None preserves the real completion clock; a supplied clock is for deterministic replay.
            checked = {self.states[sid]["order_id"] for sid in due
                       if self.states.get(sid, {}).get("origin") == "rejection"}
            self.resume_reconnected(c.reconnect_resume, now, due)
            return checked

    def inventory_query(self, symbols, evidence=None, phase="initial"):
        observation = {
            "operation": "SubAccount.StockPositionReport",
            "phase": phase,
            "requested_at": utcnow().isoformat(),
            "state": "unknown",
            "rows": None,
        }
        if evidence is not None:
            evidence["inventory_queries"].append(observation)
        try:
            rows = self.core.broker.positions()
            observation.update(
                state="available",
                received_at=utcnow().isoformat(),
                rows=[r for r in rows if r.get("symbol") in symbols],
            )
            return rows
        except Exception as exc:
            observation.update(
                state="unavailable",
                received_at=utcnow().isoformat(),
                error_type=type(exc).__name__,
                message=self.core.audit.redactor.text(str(exc))[:400],
            )
            raise

    def persist_check(self, check, outcome, message=""):
        c = self.core
        check.update(outcome=outcome, message=message, recorded_at=utcnow().isoformat())
        clean = c.audit.clean(check)
        with c.store.transaction():
            c.store.db.execute(
                "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                (check["strategy_id"], "reconnect_check", encode(clean), check["recorded_at"]),
            )
        c.audit.emit("reconnect_strategy_check", evidence=clean)

    def resume_reconnected(self, intent, now=None, strategy_ids=None):
        c = self.core
        if intent is None:
            return []
        if strategy_ids is None:
            self.plan = None
        ids = set(intent["strategies"]) if strategy_ids is None else set(strategy_ids)
        if strategy_ids is None:
            # Reconnect should not consume the one recheck before the scheduled opening.
            for sid in tuple(ids):
                state = self.states.get(sid, {})
                market_check = state.get("next_market_check") if state.get("origin") == "rejection" else None
                if market_check and market_now(c.broker, utcnow()) < source_time(market_check):
                    self.schedule_retry(sid, time.monotonic() if now is None else now)
                    ids.remove(sid)
        scoped = {
            **intent,
            "strategies": {sid: row for sid, row in intent["strategies"].items() if sid in ids},
        }
        recovery_id = intent.setdefault("recovery_id", uuid.uuid4().hex)
        batch_id = uuid.uuid4().hex
        checks = {}
        for sid, saved in scoped["strategies"].items():
            state = self.states.setdefault(sid, {})
            attempt = state.get("attempt", 0) + 1
            checks[sid] = {
                "schema": 1,
                "id": uuid.uuid4().hex,
                "audit_run_id": c.audit.run_id,
                "recovery_id": recovery_id,
                "batch_id": batch_id,
                "strategy_id": sid,
                "revision": saved["revision"],
                "mode": saved["mode"],
                "strategy_config": deepcopy(saved["params"]),
                "symbol": saved["params"]["symbol"],
                "account_reference": intent["owner"],
                "selected_reference": digest(intent["selected"]),
                "current_account_reference": c.owner,
                "current_selected_reference": digest(c.broker.selected),
                "generation": c.generation,
                "limits": {
                    "orders_used": c.session_order_count,
                    "orders_limit": c.session_order_limit,
                    "daily_buy_limit": str(c.account_limit) if c.account_limit is not None else None,
                },
                "attempt": attempt,
                "origin": state.get("origin", "connection"),
                "episode_id": state.get("episode_id"),
                "started_at": utcnow().isoformat(),
                "retryable": state.get("origin") != "rejection",
                "local_before": {"position": c.store.position(sid), "orders": c.store.orders(sid)},
                "inventory_queries": [],
                "inventory": {
                    "broker_quantity": None,
                    "local_quantity": None,
                    "confirmed_external_quantity": c.inventory_offsets.get(
                        (saved["owner"], saved["params"]["symbol"]), 0
                    ),
                    "expected_quantity": None,
                    "difference": None,
                },
            }
            state.update(state="checking", attempt=attempt, retry_at=None, retry_delay_seconds=None)
            self.log_retry(sid, "check_started", check_id=checks[sid]["id"], recovery_id=recovery_id)
        self.publish()
        results = self._resume_once(scoped, checks)
        finished_at = time.monotonic() if now is None else now
        for result in results:
            sid, outcome = result["id"], result["status"]
            check, state = checks[sid], self.states[sid]
            state.update(
                last_checked_at=utcnow().isoformat(),
                message=result["message"],
                evidence_id=check["id"],
                inventory=deepcopy(check["inventory"]),
            )
            self.persist_check(check, outcome, result["message"])
            if outcome != "active":
                self.log_retry(sid, "check_failed", outcome=outcome, retryable=check["retryable"])
            if (
                state.get("state") == "manual" or outcome == "skipped"
                or (outcome == "blocked" and not check["retryable"])
            ):
                intent["strategies"].pop(sid, None)
                self.retry_due.pop(sid, None)
                state.pop("next_market_check", None)
                state.update(state="manual", retry_at=None, retry_delay_seconds=None)
                self.log_retry(sid, "stopped", stop_reason="manual_or_ineligible")
                continue
            if c.broker.disconnected.is_set():
                state.update(state="connection_wait", retry_at=None, retry_delay_seconds=None)
                self.retry_due.pop(sid, None)
                self.log_retry(sid, "waiting_for_connection")
                continue
            if outcome == "blocked" and check["retryable"] and sid in intent["strategies"]:
                self.schedule_retry(sid, finished_at)
            else:
                intent["strategies"].pop(sid, None)
                self.retry_due.pop(sid, None)
                if outcome == "active":
                    self.complete(sid, restored_by="automatic")
                else:
                    state.update(state="manual", retry_at=None, retry_delay_seconds=None)
        c.reconnect_resume = intent if intent["strategies"] else None
        if not c.broker.disconnected.is_set():
            self.update_stage(intent)
        return results

    def _resume_once(self, intent, checks):
        """Restore this process's previous run intent after a same-account reconnect.

        Confirmed reports are applied before inventory checks across sibling strategies.
        No order creation, cancellation, inferred identity, or budget refresh occurs here.
        """
        c = self.core
        results, ready = [], []

        def blocked(sid, exc, retryable=True):
            state = self.states[sid]
            prefix = (
                state["cause"] + "；背景查核待處理："
                if state.get("origin") in {"system", "rejection"} else "重連查核待處理："
            )
            message = prefix + c.audit.redactor.text(str(exc))[:400]
            checks[sid]["retryable"] = retryable
            checks[sid]["error_type"] = type(exc).__name__
            c.fail(sid, message)
            results.append({"id": sid, "status": "blocked", "message": message})

        same_account = (
            intent is not None
            and intent["owner"] == c.owner
            and intent["selected"] is not None
            and all(
                intent["selected"].get(k) == (c.broker.selected or {}).get(k)
                for k in ("account", "broker_id")
            )
        )
        if not same_account:
            for sid in (intent or {}).get("strategies", {}):
                blocked(sid, "帳戶已改變；不能沿用原會話的啟動授權", False)
        else:
            c.live_armed = bool(intent["armed"]) and not c.broker.disconnected.is_set()
            for sid, saved in intent["strategies"].items():
                row = c.store.strategy(sid)
                if row["revision"] != saved["revision"] or row["status"] == "archived":
                    results.append({"id": sid, "status": "skipped", "message": "策略已修改或封存，維持停止"})
                    continue
                try:
                    if row["params"]["end_date"] < market_now(c.broker, utcnow()).astimezone(TW).date().isoformat():
                        checks[sid]["retryable"] = False
                        raise ValueError("策略已超過停止日期，不自動恢復")
                    c.broker.require_selected()
                    if checks[sid]["origin"] == "rejection":
                        self.verify_rejected_order(row, saved, checks[sid])
                    elif row["mode"] == "live":
                        snapshot = self.fetch([row], checks[sid])
                        checks[sid]["broker_snapshot"] = snapshot
                        terminal_problem = ""
                        with c.store.transaction():
                            for order in c.store.pending(sid):
                                candidates = []
                                for report in snapshot["reports"]:
                                    identity = {
                                        "broker_org": report["orig_seqnum"],
                                        "broker_id": report["orderno"],
                                    }
                                    strong = report_matches(order, identity) or any(
                                        report_matches(order, cached)
                                        and cached["broker_org"] == report["orig_seqnum"]
                                        for cached in snapshot["cached"]
                                    )
                                    claimed = any(
                                        other["id"] != order["id"]
                                        and other["owner"] == order["owner"]
                                        and report_matches(other, identity)
                                        for other in c.store.orders()
                                    )
                                    if strong and not claimed and compatible(order, report):
                                        candidates.append(report)
                                if len(candidates) != 1:
                                    raise ValueError("委託無唯一可靠單號對應，請開啟對帳；未知單不重送")
                                data = normalized(
                                    candidates[0], snapshot["executions"], c.broker.report_timezone
                                )
                                c.apply_live_report(order["id"], data)
                                c.store.event("reconnect_order_reconciled", data["raw_status"], sid)
                                if data["status"] in {"rejected", "canceled", "expired"}:
                                    terminal_problem = (
                                        "委託已拒絕／撤銷／到期，保留部位待確認：" + data["raw_status"]
                                    )
                        if terminal_problem:
                            checks[sid]["retryable"] = False
                            raise ValueError(terminal_problem)
                    else:
                        check = c.reconcile_strategy(sid)
                        checks[sid]["paper_comparison"] = check
                        if not check["matched"] or check["unknown_orders"]:
                            raise ValueError("模擬帳本有未對應差異")
                    ready.append(sid)
                except Exception as exc:
                    blocked(sid, exc, checks[sid]["retryable"])

            # Requery holdings after applying all observed fills, not before them.
            positions, position_error = None, None
            final_observation = {"inventory_queries": []}
            if any(c.store.strategy(sid)["mode"] == "live" for sid in ready):
                try:
                    positions = self.inventory_query(
                        {c.store.strategy(sid)["params"]["symbol"] for sid in ready},
                        final_observation,
                        "final",
                    )
                except Exception as exc:
                    position_error = exc
            for sid in ready:
                try:
                    checks[sid]["inventory_queries"].extend(deepcopy(final_observation["inventory_queries"]))
                    row = c.store.strategy(sid)
                    c.broker.require_selected()
                    if row["mode"] == "live":
                        if position_error is not None:
                            raise position_error
                        symbol = row["params"]["symbol"]
                        allocations = [
                            r
                            for r in c.store.current_position_rows()
                            if r["owner"] == row["owner"] and r["symbol"] == symbol
                        ]
                        allocated = sum(r["quantity"] for r in allocations)
                        checks[sid]["local_allocations"] = [
                            {k: r[k] for k in ("strategy_id", "symbol", "quantity")} for r in allocations
                        ]
                        expected = allocated + c.inventory_offsets.get((row["owner"], symbol), 0)
                        if checks[sid]["origin"] == "rejection" and not any(r.get("symbol") == symbol for r in positions):
                            raise ValueError("券商報表缺少此商品的庫存列，無法確認股數")
                        held = c.broker.holdings(symbol, positions)
                        checks[sid]["inventory"] = {
                            "broker_quantity": held,
                            "local_quantity": allocated,
                            "confirmed_external_quantity": c.inventory_offsets.get((row["owner"], symbol), 0),
                            "expected_quantity": expected,
                            "difference": held - expected,
                        }
                        checks[sid]["local_after"] = {
                            "position": c.store.position(sid),
                            "orders": c.store.orders(sid),
                        }
                        if held != expected:
                            raise ValueError(
                                f"券商庫存 {held} 股／本地已分配 {allocated} 股＋已確認額外持股 {expected - allocated} 股＝預期 {expected} 股；差額 {held - expected:+d} 股，請核對外部成交或未對應委託"
                            )
                    if any(o["unknown"] for o in c.store.pending(sid)):
                        raise ValueError("仍有未知委託，不自動重送")
                    observation = checks[sid].get("order_observation")
                    if observation is not None and c.store.db.in_transaction:
                        raise ValueError("前次查核尚未完成寫入，暫不恢復監控")
                    with c.startup.settlement(row["owner"], row["params"]["symbol"]):
                        self.persist_check(checks[sid], "eligible")
                        c.audit.require_writable()
                        c.store.db.execute("UPDATE strategies SET reconciled=1,reason='' WHERE id=?", (sid,))
                        started = c.start_strategy(
                            sid,
                            row["revision"],
                            confirm_live=True,
                            automatic=True,
                            expected_generation=checks[sid]["generation"],
                            expected_order_observation=observation,
                        )
                        if observation is not None and not started.get("run_id"):
                            raise ValueError("策略執行狀態已變更，請重新查核")
                        recovery_event = {
                            "system": "system_recovered",
                            "rejection": "rejection_resumed",
                        }.get(checks[sid]["origin"], "reconnect_resumed")
                        c.store.event(recovery_event, "背景查核完成，恢復原監控；沿用剩餘額度", sid)
                    if observation is not None:
                        # start_strategy only released a savepoint. Sample after the outer
                        # commit, on the service actor, before another quote can be processed.
                        after, basis = c.market_reading(row["mode"])
                        self.states[sid]["next_quote"] = {
                            "run_id": started["run_id"], "after": after.isoformat(), "clock_basis": basis,
                            "after_tick": market_tick(c.broker),
                            "order_observation": observation, "order_id": checks[sid]["rejected_order_id"],
                        }
                    results.append({"id": sid, "status": "active", "message": "已自動恢復監控"})
                except Exception as exc:
                    blocked(sid, exc, checks[sid]["retryable"])

        if c.broker.disconnected.is_set():
            c.live_armed = False
            for sid in (intent or {}).get("strategies", {}):
                if c.store.strategy(sid)["status"] == "active":
                    c.fail(sid, "查核期間再次斷線；等待重連後自動查核")
            c.stage = "查核期間再次斷線；將繼續自動重連"
            # Keep intent for the next connection attempt; never restore from database on boot.
        else:
            count = sum(r["status"] == "active" for r in results)
            blocked_count = sum(r["status"] == "blocked" for r in results)
            background = any(check["origin"] in {"system", "rejection"} for check in checks.values())
            label = "背景查核完成" if background else "券商已重連"
            c.stage = f"{label}；自動恢復 {count} 組監控"
            if blocked_count:
                c.stage += f"；{blocked_count} 組需處理，請查看策略提示並開啟對帳"
            c.broker.status(phase="connected", attempt=0, retry_at=None, message=c.stage)
        c.audit.emit(
            "reconnect_recovery",
            results=results,
            live_armed=c.live_armed,
            orders_used=c.session_order_count,
            orders_limit=c.session_order_limit,
        )
        return results

    def local_state(self, ids):
        c = self.core
        return {
            "owner": c.owner,
            "generation": c.generation,
            "strategies": [s for s in c.store.strategies() if s["id"] in ids],
            "orders": c.store.orders(),
            "positions": c.store.current_position_rows(),
        }

    def fetch(self, strategies, evidence=None, *, confirming=False):
        c = self.core
        live = [s for s in strategies if s["mode"] == "live"]
        result = {"reports": [], "executions": [], "holdings": {}, "cached": []}
        if not live:
            return result
        c.broker.require_selected()
        symbols = {s["params"]["symbol"] for s in live}
        # The grid's old orders have proven identities. They are not the
        # unpaired in-flight orders below, which still need explicit consent.
        owner = f"live:{c.owner}"
        originals = {o["id"] for symbol in symbols
                     for o in c.startup.symbol_orders(owner, symbol, terminal=True)}
        if originals:
            if confirming:
                # Observe newly visible fills, but never use a stale projection to
                # authorize them. The final transaction checks their identities.
                c.broker.reports()
            else:
                c.sync_reports(owner, "live", originals_only=originals)
        try:
            positions = self.inventory_query(symbols, evidence)
            result["holdings"] = {symbol: c.broker.holdings(symbol, positions) for symbol in symbols}
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
            if evidence is not None:
                raise
            raise ValueError("券商庫存待確認") from exc
        if not any(c.store.pending(s["id"]) for s in live):
            return result
        result.update(self.report_snapshot(symbols, evidence=evidence))
        # A posted external execution cannot also satisfy an unresolved grid order.
        manual = c.store.manual_originals()
        # Reductions require a clean order book. Sales already present then
        # cannot belong to new grid orders, even when their price and size match.
        prior_sales = c.store.prior_sales(f"live:{c.owner}")
        result["reports"] = [r for r in result["reports"]
                             if (f"live:{c.owner}", r["symbol"], r["orig_seqnum"]) not in manual
                             and (not prior_sales or report_identity(r) not in prior_sales)]
        try:
            result["cached"] = [
                {k: r.get(k) for k in ("broker_org", "broker_id", "tracked_ref", "client_ref", "symbol",
                                      "side", "tracking_conflict", "fill_error")}
                for r in c.broker.reports()
            ]
            for report in result["reports"]:
                if self.cache_conflict(report, result["cached"]):
                    report["identity_conflict"] = True
        except Exception:
            pass  # Complete report remains useful; never infer an identity from a failed cache read.
        result["cached"].sort(key=digest)
        return result

    def report_snapshot(self, symbols, originals=None, evidence=None, *, full=False, on_query=None, order_ids=()):
        c = self.core
        result = {"reports": [], "executions": []}
        queries = evidence.setdefault("report_queries", []) if evidence is not None else []

        def query(operation, fn):
            observation = {"operation": operation, "requested_at": utcnow().isoformat(), "state": "unknown"}
            queries.append(observation)
            try:
                rows = c.broker.invoke(operation, fn).to_dict("records")
                observation.update(state="available", received_at=utcnow().isoformat())
                return rows
            except Exception as exc:
                observation.update(
                    state="unavailable",
                    received_at=utcnow().isoformat(),
                    error_type=type(exc).__name__,
                    message=c.audit.redactor.text(str(exc))[:400],
                )
                raise

        def validate_symbols(records, label):
            if not full:
                return
            if not isinstance(records, list):
                raise ValueError(f"券商{label}報表格式不符，無法核對")
            for row in records:
                code = row.get("symbol") if isinstance(row, dict) else None
                if (not isinstance(code, str) or code.strip().lower() in {"", "none", "nan", "null", "<na>"}
                        or (code.strip().upper() in symbols and code.strip().upper() != code)):
                    raise ValueError(f"券商{label}報表商品資料不明確，無法核對")

        if on_query:
            on_query("orders")
        rows = query("SubAccount.OrderReport", c.broker.api.SubAccount.OrderReport)
        duplicate_orgs, duplicate_numbers = c.broker.observe_order_rows(rows)
        validate_symbols(rows, "委託")
        rejection_lookup = symbols is None
        if originals is not None:
            # A symbol filter applied first could make a conflicting identity
            # look unique. Keep every row referring to the original order.
            rows = [r for r in rows if report_text(r.get("orig_seqnum")) in originals
                    or report_text(r.get("orderno")) in order_ids]
            symbols = {report_text(r.get("symbol")) for r in rows}
        catalog, _ = error_catalog()
        for symbol in sorted(symbols):
            result["reports"].extend(normalize_rows(rows, symbol, catalog, c.audit.redactor))
        order_ids = set(order_ids)
        for r in result["reports"]:
            if r["orderno"]:
                order_ids.add(r["orderno"])
            if r["orig_seqnum"] in duplicate_orgs or r["orderno"] in duplicate_numbers:
                r["identity_conflict"] = True
        queries[-1]["rows"] = deepcopy(result["reports"])
        if full or (not rejection_lookup and any(shares(r["exe_qty"] or "0") for r in result["reports"])):
            fields = ("symbol", "orderno", "trade_type", "exe_qty", "exe_price", "trade_date")
            if on_query:
                on_query("executions")
            fills = query("SubAccount.ExecReport", c.broker.api.SubAccount.ExecReport)
            c.broker.observe_execution_rows(fills)
            validate_symbols(fills, "成交")
            result["executions"] = [
                {k: report_text(r.get(k)) for k in fields} for r in fills
                if report_text(r.get("symbol")) in symbols or report_text(r.get("orderno")) in order_ids
            ]
            queries[-1]["rows"] = deepcopy(result["executions"])
        for key in ("reports", "executions"):
            result[key].sort(key=digest)
        return result

    def missing_reports(self, local, cached):
        """Resolve known orders whose cache entry is absent or lacks a usable status."""
        c = self.core
        pending_ids = {o["id"] for o in c.store.pending()}
        waiting = c.startup.pending_ids(f"live:{c.owner}")
        missing = []
        for order in local:
            if not order["broker_org"] or (order["id"] not in pending_ids and order["id"] not in waiting):
                continue
            matches = [r for r in cached if report_matches(order, r)]
            if order["id"] in waiting:
                # An older partial, like a stale zero, can require a fresh lookup.
                # A conflicting identity or invalid price must never be bypassed.
                related = [r for r in cached if c.startup.same_reference(order, r)]
                if related and (len(related) != 1 or related != matches
                                or related[0]["filled"] >= c.store.required_fill(order)
                                or related[0].get("fill_error")
                                or related[0].get("tracking_conflict")
                                or any(related[0][k] != order[k] for k in ("symbol", "side", "quantity"))
                                or decimal(related[0]["price"]) != decimal(order["price"])):
                    continue
                missing.append(order)
                continue
            if not matches or (
                len(matches) == 1
                and not matches[0].get("tracking_conflict")
                and (
                    matches[0]["status"] in {"unknown", "awaiting_report"}
                    or matches[0]["filled"] < order["filled"]
                )
                and all(matches[0][k] == order[k] for k in ("symbol", "side", "quantity"))
            ):
                missing.append(order)
        if not missing:
            return []
        result = []
        try:
            snapshot = self.report_snapshot(
                {o["symbol"] for o in missing}, {o["broker_org"] for o in missing},
                order_ids={o["broker_id"] for o in missing if o["broker_id"]},
            )
            for order in missing:
                if order["id"] in waiting:
                    related = [r for r in snapshot["reports"] if r["orig_seqnum"] == order["broker_org"]
                               or (order["broker_id"] and order["broker_id"] == r["orderno"])]
                    if len(related) != 1 or not shares(related[0]["exe_qty"] or "0"):
                        continue
                for report in snapshot["reports"]:
                    if not compatible(order, report) or order["broker_org"] != report["orig_seqnum"]:
                        continue
                    if self.cache_conflict(report, cached):
                        continue
                    try:
                        data = normalized(report, snapshot["executions"], c.broker.report_timezone)
                    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                        c.audit.emit("recovery_tracking_unconfirmed", error_type=type(exc).__name__)
                        continue
                    result.append(
                        {
                            **data,
                            "symbol": order["symbol"],
                            "side": order["side"],
                            "quantity": order["quantity"],
                            "price": order["price"],
                        }
                    )
        except Exception as exc:
            c.audit.emit("recovery_tracking_unconfirmed", error_type=type(exc).__name__)
            return []  # Existing sync marks unresolved orders for reconciliation; never fabricate fills.
        return result

    @staticmethod
    def cache_conflict(report, cached):
        org, number = report["orig_seqnum"], report["orderno"]
        return any(
            (org and r["broker_org"] == org or number and r["broker_id"] == number)
            and (r.get("tracking_conflict") or r.get("fill_error")
                 or (org and r["broker_org"] and r["broker_org"] != org)
                 or (number and r["broker_id"] and r["broker_id"] != number)
                 or (r.get("symbol") and r["symbol"] != report["symbol"])
                 or (r.get("side") and r["side"] != side(report["BuySell"])))
            for r in cached
        )

    def preview(self, strategy_ids=None, report_timezone=None):
        c = self.core
        self.plan = None
        if report_timezone not in {None, "UTC", "Asia/Taipei", "America/New_York"}:
            raise ValueError("請選擇已核對的成交來源時區")
        eligible = [
            s
            for s in c.store.strategies()
            if s["status"] != "archived" and (s["mode"] == "demo" or s["owner"] == f"{s['mode']}:{c.owner}")
        ]
        eligible_ids = {s["id"] for s in eligible}
        ids = [s["id"] for s in eligible] if strategy_ids is None else list(dict.fromkeys(strategy_ids))
        if not ids or len(ids) > 100 or any(sid not in eligible_ids for sid in ids):
            raise ValueError("請選取目前帳戶可管理的策略")
        strategies = [s for s in eligible if s["id"] in ids]
        snapshot = self.fetch(strategies)
        local = self.local_state(ids)
        # A definite late fill can pause a strategy and change its position.
        strategies = local["strategies"]
        inventory = {}
        for strategy in local["strategies"]:
            if strategy["mode"] != "live":
                continue
            symbol = strategy["params"]["symbol"]
            if symbol in inventory:
                continue
            owner = strategy["owner"]
            waiting = c.startup.unsettled(owner, symbol)
            positions = [
                {key: row[key] for key in ("strategy_id", "name", "quantity")}
                for row in local["positions"]
                if row["strategy_id"] in eligible_ids and row["owner"] == owner and row["symbol"] == symbol
            ]
            inventory[symbol] = {
                "symbol": symbol,
                "broker_quantity": snapshot["holdings"][symbol],
                "allocated_quantity": sum(row["quantity"] for row in positions),
                "positions": positions,
                "pending_original": waiting,
                "pending": waiting or any(
                    order["strategy_id"] in eligible_ids and order["owner"] == owner and order["symbol"] == symbol
                    and (order["unknown"] or order["status"] not in TERMINAL)
                    for order in local["orders"]
                ),
            }
        candidates = {}
        for r in snapshot["reports"]:
            key = digest(r)
            candidates[key] = r
        view = []
        for s in strategies:
            row = {
                "id": s["id"],
                "name": s["params"]["name"],
                "symbol": s["params"]["symbol"],
                "mode": s["mode"],
                "status": s["status"],
                "orders": [],
                "local_quantity": c.store.position(s["id"])["quantity"],
                "broker_quantity": snapshot["holdings"].get(s["params"]["symbol"]),
            }
            for order in c.store.pending(s["id"]):
                if s["mode"] != "live":
                    continue
                options, strong = [], []
                for key, r in candidates.items():
                    claimed = any(
                        o["id"] != order["id"]
                        and o["owner"] == order["owner"]
                        and o["broker_org"] == r["orig_seqnum"]
                        for o in c.store.orders()
                    )
                    if claimed or not compatible(order, r):
                        continue
                    auto = report_matches(order, {"broker_org": r["orig_seqnum"], "broker_id": r["orderno"]})
                    auto = auto or any(
                        report_matches(order, cached) and cached["broker_org"] == r["orig_seqnum"]
                        for cached in snapshot["cached"]
                    )
                    try:
                        data = normalized(
                            r, snapshot["executions"], report_timezone or c.broker.report_timezone
                        )
                        warning = data["time_warning"]
                        error = None
                    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                        error = str(exc)
                        warning = ""
                    options.append(
                        {
                            "key": key,
                            "org": r["orig_seqnum"],
                            "number": r["orderno"],
                            "quantity": r["qty"],
                            "price": r["price"],
                            "filled": r["exe_qty"],
                            "status": r["sales_status"] or r["sales_label"],
                            "message": r["order_err_msg"],
                            "time": r["create_time"],
                            "error": error,
                            "warning": warning,
                        }
                    )
                    if auto:
                        strong.append(key)
                chosen = strong[0] if len(strong) == 1 else options[0]["key"] if len(options) == 1 else ""
                row["orders"].append(
                    {
                        "id": order["id"],
                        "side": order["side"],
                        "quantity": order["quantity"],
                        "price": order["price"],
                        "created_at": order["created_at"],
                        "options": options,
                        "choice": chosen,
                        "basis": "identity" if len(strong) == 1 else "manual",
                    }
                )
            if s["status"] != "active" and not row["orders"]:
                row["startup"] = c.startup.estimate(s["id"], issue=True)
            view.append(row)
        version = digest([local, snapshot, report_timezone, [r.get("startup") for r in view]])
        self.plan = {
            "version": version,
            "ids": ids,
            "local": local,
            "snapshot": snapshot,
            "candidates": candidates,
            "view": view,
            "timezone": report_timezone,
            "created": time.monotonic(),
        }
        c.audit.emit("recovery_preview", version=version, strategies=view)
        return {
            "version": version,
            "strategies": view,
            "inventory": list(inventory.values()),
            "report_timezone": report_timezone,
            "queried_at": utcnow().isoformat(),
            "expires_seconds": 180,
        }

    def confirm(self, version, selections, confirm=False, start=False):
        c, plan = self.core, self.plan
        if confirm is not True or type(start) is not bool or not isinstance(selections, dict):
            raise ValueError("請核對配對與庫存後明確確認")
        if not plan or version != plan["version"] or time.monotonic() - plan["created"] > 180:
            raise ValueError("對帳預覽已過期，請重新查核")
        local = self.local_state(plan["ids"])
        if digest(local) != digest(plan["local"]):
            raise ValueError("本地委託／策略已更新，請重新查核")
        fresh = self.fetch(local["strategies"], confirming=True)
        if digest(fresh) != digest(plan["snapshot"]):
            raise ValueError("券商回報或庫存已更新，請重新查核後確認")
        allowed = {o["id"] for s in plan["view"] for o in s["orders"]}
        if set(selections) - allowed:
            raise ValueError("配對包含預覽以外的委託")
        used = set()
        for oid, key in selections.items():
            if not key:
                continue
            report = plan["candidates"].get(key)
            if not report or not report["orig_seqnum"] or report["orig_seqnum"] in used:
                raise ValueError("同一券商委託不能重複配對，請逐筆選擇")
            used.add(report["orig_seqnum"])
        results = []
        # Each strategy is atomic; a blocked sibling does not prevent a proven strategy from recovery.
        self.plan = None
        for s in plan["view"]:
            if s["status"] == "active":
                results.append(
                    {"id": s["id"], "name": s["name"], "status": "active", "message": "原已監控中"}
                )
                continue
            try:
                owner = f"live:{c.owner}" if s["mode"] == "live" else s["mode"]
                with c.startup.settlement(owner, s["symbol"]):
                    for item in s["orders"]:
                        key = selections.get(item["id"], "")
                        if key not in {o["key"] for o in item["options"]}:
                            raise ValueError("仍有未配對委託；請選擇券商單或保留待處理")
                        report = plan["candidates"][key]
                        data = normalized(
                            report, fresh["executions"], plan["timezone"] or c.broker.report_timezone
                        )
                        c.apply_live_report(item["id"], data)
                        basis = (
                            "identity" if item["basis"] == "identity" and key == item["choice"] else "manual"
                        )
                        c.store.db.execute(
                            "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                            (
                                s["id"],
                                "order_pairing",
                                encode(
                                    {
                                        "order_id": item["id"],
                                        "basis": basis,
                                        "confirmed_at": utcnow().isoformat(),
                                        "local_created_at": item["created_at"],
                                        "broker_create_time": report["create_time"],
                                        "broker_trade_date": report["trade_date"],
                                        "broker_org": data["broker_org"],
                                        "broker_id": data["broker_id"],
                                        "status": data["status"],
                                        "preview_version": plan["version"],
                                    }
                                ),
                                utcnow().isoformat(),
                            ),
                        )
                        c.store.event(
                            "recovery_pair",
                            f"確認配對 {item['id']}：{basis}；{data['raw_status']}",
                            s["id"],
                        )
                    pending = c.store.pending(s["id"])
                    if any(o["unknown"] for o in pending):
                        raise ValueError("仍有未知委託，保留暫停")
                    if s["mode"] == "live":
                        allocated = sum(
                            r["quantity"]
                            for r in c.store.current_position_rows()
                            if r["owner"] == f"live:{c.owner}" and r["symbol"] == s["symbol"]
                        )
                        if allocated > fresh["holdings"][s["symbol"]]:
                            raise ValueError("分配後持股超過券商持股，請核對外部成交或庫存")
                    else:
                        result = c.cmd_reconcile(s["id"])
                        if not result["matched"] or result["unknown_orders"]:
                            raise ValueError("模擬帳本仍有差異")
                    c.store.db.execute("UPDATE strategies SET reconciled=1,reason='' WHERE id=?", (s["id"],))
                    c.store.event("reconcile", "已確認配對、成交與庫存", s["id"])
                if plan["timezone"]:
                    c.broker.report_timezone = plan["timezone"]
                message, status = "已完成對帳", "reconciled"
                if start:
                    row = c.store.strategy(s["id"])
                    # Pairing a previous fill can advance the anchor and inventory.
                    # No pre-pairing projection may authorize a new multi-level episode.
                    c.cmd_start(s["id"], row["revision"], confirm_live=True,
                                startup_id=s.get("startup", {}).get("startup_id"))
                    message, status = "已恢復監控；在途委託持續追蹤、不重送", "active"
                if not c.store.position(s["id"])["time_complete"]:
                    message += "；成交時間待核對，不影響監控（日期損益暫不確定）"
                results.append({"id": s["id"], "name": s["name"], "status": status, "message": message})
            except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                results.append({"id": s["id"], "name": s["name"], "status": "blocked", "message": str(exc)})
        c.audit.emit(
            "recovery_confirmed", version=version, start=start, selections=selections, results=results
        )
        for s in plan["view"]:
            if (s["mode"] == "live" and s["status"] != "active"
                    and any(r["id"] == s["id"] and r["status"] != "blocked" for r in results)
                    and not c.startup.unsettled(f"live:{c.owner}", s["symbol"])):
                allocated = sum(
                    r["quantity"]
                    for r in c.store.current_position_rows()
                    if r["owner"] == f"live:{c.owner}" and r["symbol"] == s["symbol"]
                )
                c.inventory_offsets[(f"live:{c.owner}", s["symbol"])] = (
                    fresh["holdings"][s["symbol"]] - allocated
                )
        return {"results": results}
