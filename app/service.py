from collections import OrderedDict
from copy import deepcopy
from contextlib import contextmanager, nullcontext
from datetime import date, timedelta
from functools import partial
import hashlib
import json
from pathlib import Path
import queue
import sqlite3
import threading
import time
import uuid

from .brokers.paper import PaperBroker
from .brokers.superpy import DispatchNotSent, RejectionDispatchChanged, ReleasedOrderDeal, SuperPyBroker
from .brokers.snapshot_transport import SnapshotInterrupted
from .brokers.order_diagnostics import report_matches
from .calendar import MarketCalendar
from .lab_data import DailyFeed
from .editor_library import EditorLibrary, reusable_params
from .strategy_transfer import export_parameters, import_parameters
from .inventory_handoff import InventoryHandoff
from .position_adjustment import PositionAdjustment
from .simulation_exit import SimulationExit
from .models import (
    ET,
    TW,
    TERMINAL,
    GridLayout,
    Quote,
    StrategyInput,
    decimal,
    grid_action,
    plan_rows,
    plan_totals,
    utcnow,
)
from .market import MarketWatch
from .startup_guard import StartupGuard
from .market_clock import market_sample, market_tick
from .storage import Store, encode
from .recovery import Recovery, compatible
from .audit import Audit, AuditUnavailable, COMMAND, observed, broker_reference


class ShutdownBeforeDispatch(ValueError):
    pass


class MarketTimeChanged(ValueError):
    """The final time check refused a new order before the SDK was called."""


class Core:
    def __init__(self, path: Path, broker=None, calendar=None, audit=None, *, startup_progress=None):
        self.audit = audit or Audit(path.parent / "logs")

        def step(phase, **details):
            if startup_progress is not None and startup_progress(phase):
                raise InterruptedError("工作台初始化已停止")
            self.audit.emit("startup_step", phase=phase, **details)

        def index_progress(instructions):
            if not instructions:
                step("snapshot_index")
            elif startup_progress is not None:
                return startup_progress("snapshot_index", sqlite_steps=instructions)
            return False

        step("database")
        self.store = Store(path)
        try:
            self.store.ensure_snapshot_index(index_progress)
        except BaseException:
            self.store.close()
            raise
        self.editor_library = EditorLibrary(self.store)
        self.store.audit = self.audit
        self.store.recover()
        self.broker = broker or SuperPyBroker(audit=self.audit)
        self.broker.audit = self.audit
        self.store.receipt_clock = partial(market_sample, self.broker)
        self.market = MarketWatch(self.broker)
        self.startup = StartupGuard(self)
        if isinstance(self.broker, SuperPyBroker):
            self.broker.before_order_reset = self.startup.checkpoint_deals
            self.broker.account_orders = self.startup.watch_account
        self.market_consumers = {}
        self.live_armed = False
        self.reconnect_enabled = False
        self.reconnect_attempt = 0
        self.reconnect_due = None
        self.reconnect_resume = None
        self.inventory_offsets = {}
        self.session_order_limit = 0
        self.session_order_count = 0
        step("market_calendar")
        self.calendar = calendar or MarketCalendar()
        self.generation = 0
        self.owner = None
        self.quotes = {}
        self.quote_warnings = {}
        self.stage = "離線展示就緒"
        self.last_poll = 0.0
        self.books = {}
        self.reconciliation = {}
        self.account_limit = None
        self.fault = None
        self.closing = False
        self.shutdown_requested = threading.Event()
        self.shutdown_phase = lambda phase: None
        self.authorize_dispatch = lambda action: None
        self.before_agent_commit = lambda: None
        self.match_observations = {}
        self.recovery = Recovery(self)
        self.inventory_handoff = InventoryHandoff(self)
        self.position_adjustment = PositionAdjustment(self)
        self.simulation_exit = SimulationExit(self)
        step("restore_books")
        saved_books = self.store.latest_paper_books()
        for row in saved_books:
            data = json.loads(row["data"])
            self.books[row["owner"]] = PaperBroker(data["paper_book"])
        self.books.setdefault("demo", PaperBroker())
        step("books_restored", books_loaded=len(saved_books))

    def paper(self, owner):
        return self.books.setdefault(owner, PaperBroker())

    def save_book(self, owner):
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO broker_snapshots(owner,time,data) VALUES(?,?,?)",
                (owner, utcnow().isoformat(), encode({"paper_book": self.paper(owner).book})),
            )

    def fail(self, sid, reason):
        self.quote_warnings.pop(sid, None)
        self.reconciliation.pop(sid, None)
        current = self.store.strategy(sid)
        if (
            current
            and current["status"] == "paused"
            and not current["reconciled"]
            and current["reason"] == reason
        ):
            return
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE strategies SET status='paused',reconciled=0,reason=? WHERE id=?", (reason, sid)
            )
            self.store.event("needs_attention", reason, sid)

    def market_reading(self, mode="live"):
        local = utcnow()
        return (local, None) if mode == "demo" else market_sample(self.broker, local)

    def quote_warning(self, sid, message=None):
        if self.quote_warnings.get(sid) == message:
            return
        if message:
            self.quote_warnings[sid] = message
        else:
            self.quote_warnings.pop(sid, None)
        with self.store.transaction():
            self.store.event(
                "quote_warning" if message else "quote_recovered", message or "行情已恢復，繼續監控", sid
            )
        self.audit.emit("quote_warning" if message else "quote_recovered", strategy_id=sid, message=message)

    def params(self, sid):
        row = self.store.strategy(sid)
        if not row:
            raise ValueError("找不到策略")
        return row, StrategyInput.model_validate(row["params"])

    def handle(self, action, payload):
        if (self.closing or self.shutdown_requested.is_set()) and action != "shutdown":
            raise ValueError("程式正在結束")
        method = getattr(self, "cmd_" + action, None)
        if method is None:
            raise ValueError("不支援的操作")
        if action != "recovery_takeover":
            orders = self.store.orders() if action in {"retry_order", "fee"} else ()
            self.recovery.take_over(self.recovery.manual_targets(action, payload, orders), action)
        result = method(**payload)
        if self.recovery.states and self.owner and not self.closing and not self.broker.disconnected.is_set():
            self.recovery.update_stage(self.reconnect_resume or {"strategies": {}})
        return result

    def cmd_recovery_takeover(self, strategy_ids=None):
        if strategy_ids is not None and (
            not isinstance(strategy_ids, list) or any(not isinstance(sid, str) for sid in strategy_ids)
        ):
            raise ValueError("策略識別必須是文字清單")
        ids = ["*"] if strategy_ids is None else strategy_ids
        return {"taken_over": self.recovery.take_over(ids, "manual")}

    def cmd_preview(self, params, strategy_id=None, revision=None, reset_anchor=False):
        p = StrategyInput.model_validate(params)
        row = None
        anchor, inventory = p.start_price, p.initial_inventory
        if type(reset_anchor) is not bool:
            raise ValueError("重設網格基準必須明確選擇")
        if strategy_id:
            row, _ = self.params(strategy_id)
            if row["revision"] != revision:
                raise ValueError("策略版本已變更，請重新開啟編輯")
            inventory = self.store.position(strategy_id)["quantity"]
            if not reset_anchor:
                anchor = decimal(row["anchor"])
            if not p.lower_price <= anchor <= p.upper_price:
                raise ValueError("新價格界線不涵蓋目前網格基準；請調整界線或明確重設基準")
        return {
            "rows": plan_rows(p, anchor, inventory),
            "totals": plan_totals(p, anchor, inventory),
            "price_gap": str(p.price_gap),
            "anchor": str(anchor),
            "inventory": inventory,
            "startup": self.startup.comparison(p, row, inventory, reset_anchor),
        }

    def cmd_start_preview(self, strategy_id, revision):
        row, _ = self.params(strategy_id)
        if row["revision"] != revision or row["status"] != "paused":
            raise ValueError("策略版本或狀態已變更，請重新選取")
        return self.startup.estimate(strategy_id, issue=True)

    def cmd_grid_layout(self, draft=False, **values):
        return GridLayout.model_validate(values).calculate(draft=draft)

    def cmd_history(self, strategy_id, kind, before=None, limit=50):
        self.params(strategy_id)
        return self.store.history(strategy_id, kind, before, limit)

    def cmd_library(self, operation="list", **values):
        if operation == "list":
            return {"entries": self.editor_library.entries()}
        if operation == "get":
            return self.editor_library.get(**values)
        if operation == "save":
            return self.editor_library.save(**values)
        if operation == "delete":
            return self.editor_library.delete(**values)
        raise ValueError("不支援的草稿／模板操作")

    def cmd_copy_params(self, strategy_id, revision):
        row, params = self.params(strategy_id)
        if row["revision"] != revision:
            raise ValueError("原策略已變更，請重新複製")
        values = reusable_params(params.model_dump(mode="json"))
        values["name"] = (values["name"][:35] + " 副本")[:40]
        return {"params": values}

    def cmd_strategy_export(self, selections):
        return export_parameters(self, selections)

    def cmd_inventory_handoff(self, source_id, target_id, replace_duplicate=False, confirm=False, version=None,
                              operation_id=None, combine_positions=False):
        return self.inventory_handoff.command(source_id, target_id, replace_duplicate, confirm, version, operation_id,
                                              combine_positions)

    def cmd_inventory_handoff_status(self, operation_id):
        receipt = self.inventory_handoff.completed(operation_id)
        return {"found": receipt is not None, "receipt": receipt}

    def cmd_position_adjustment(self, strategy_id, trades=None, confirm=False, operation_id=None, version=None,
                                acknowledge_unallocated=False, align=False, acknowledge_flat=False):
        return self.position_adjustment.command(strategy_id, trades, confirm, operation_id, version,
                                                acknowledge_unallocated, align=align, acknowledge_flat=acknowledge_flat)

    def cmd_position_adjustment_status(self, operation_id):
        receipt = self.position_adjustment.completed(operation_id)
        return {"found": receipt is not None, "receipt": receipt}

    def cmd_simulation_exit(self, strategy_id, confirm=False, version=None, operation_id=None):
        return self.simulation_exit.command(strategy_id, confirm, version, operation_id)

    def cmd_simulation_exit_status(self, operation_id):
        receipt = self.inventory_handoff.completed(operation_id, "simulation_exit")
        return {"found": receipt is not None, "receipt": receipt}

    def cmd_strategy_import(self, document, apply=False, selected=None, preview_token=None):
        return import_parameters(self, document, apply, selected, preview_token)

    def cmd_presentation_mode(self, mode):
        if mode not in {"desktop", "browser"}:
            raise ValueError("不支援的啟動介面")
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO application_preferences VALUES(1,?) ON CONFLICT(id) "
                "DO UPDATE SET presentation_mode=excluded.presentation_mode", (mode,),
            )
        return {"mode": mode, "applies_on_next_start": True}

    def cmd_create(self, params):
        p = StrategyInput.model_validate(params)
        if len([s for s in self.store.strategies() if s["status"] != "archived"]) >= 15:
            raise ValueError("最多 15 組有效策略")
        if p.mode != "demo" and not self.owner:
            raise ValueError("請先登入並選擇帳戶")
        if p.mode != "demo":
            self.broker.contract(p.symbol)
        self.before_agent_commit()
        owner = "demo" if p.mode == "demo" else f"{p.mode}:{self.owner}"
        with self.store.transaction():
            self.store.db.execute("INSERT OR IGNORE INTO accounts VALUES(?,?,?)", (owner, p.mode, owner))
        sid = self.store.add_strategy(p, owner)
        if p.mode != "live":
            self.paper(owner).opening(p.symbol, p.initial_inventory)
            self.save_book(owner)
        return {"id": sid}

    def cmd_edit(self, strategy_id, params, revision, reset_anchor=False):
        self.recovery.take_over([strategy_id], "edit")
        row, previous = self.params(strategy_id)
        if row["status"] == "archived":
            raise ValueError("策略已封存，請先還原為暫停後再編輯")
        p = StrategyInput.model_validate(params)
        if type(reset_anchor) is not bool:
            raise ValueError("重設網格基準必須明確選擇")
        if row["status"] == "active" or self.store.pending(strategy_id) or revision != row["revision"]:
            raise ValueError("請先停止並處理在途單，且使用最新策略版本")
        for key in ("symbol", "mode", "initial_inventory", "initial_cost"):
            if getattr(previous, key) != getattr(p, key):
                raise ValueError("商品、模式與期初帳不可覆寫；請另建策略")
        qty = self.store.position(strategy_id)["quantity"]
        if qty < p.min_inventory or (p.max_inventory is not None and qty > p.max_inventory):
            raise ValueError("新界線不涵蓋目前部位")
        anchor = str(p.start_price) if reset_anchor else row["anchor"]
        if not p.lower_price <= decimal(anchor) <= p.upper_price:
            raise ValueError("新價格界線不涵蓋目前網格基準；請調整界線或明確重設基準")
        with self.startup.settlement(row["owner"], p.symbol):
            if p.startup_policy != "continue" or p.startup_max_levels != 1:
                self.store.require_schema(8)
            if reset_anchor or previous.startup_policy != p.startup_policy:
                self.startup.require_settled(row)
                self.store.save_guard(strategy_id, {})
            elif p.startup_policy == "limit" and previous.startup_max_levels != p.startup_max_levels:
                gate = self.store.startup_guard(strategy_id)
                if gate.get("used", 0) >= p.startup_max_levels:
                    gate["wait"] = gate["side"]
                    self.store.save_guard(strategy_id, gate)
            self.store.db.execute(
                "UPDATE strategies SET params=?,revision=revision+1,anchor=?,reason='',reconciled=0 WHERE id=?",
                (p.model_dump_json(), anchor, strategy_id),
            )
            self.store.db.execute(
                "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                (
                    strategy_id,
                    "strategy_config",
                    encode(
                        {
                            "revision": revision + 1,
                            "params": p.model_dump(mode="json"),
                            "anchor_before": row["anchor"],
                            "anchor_after": anchor,
                            "reset_anchor": reset_anchor,
                            "cycle": row["cycle"],
                        }
                    ),
                    utcnow().isoformat(),
                ),
            )
            self.store.event(
                "strategy_edit",
                f"已更新策略；{'明確重設' if reset_anchor else '保留'}網格基準 {anchor}，請重新對帳",
                strategy_id,
            )
        self.quotes.pop(strategy_id, None)
        return {"id": strategy_id}

    def cmd_archive(self, strategy_id):
        row, _ = self.params(strategy_id)
        if (
            row["status"] == "active"
            or self.store.pending(strategy_id)
            or self.store.position(strategy_id)["quantity"]
        ):
            raise ValueError("有部位、在途单或仍啟動的策略不可封存")
        with self.startup.settlement(row["owner"], row["params"]["symbol"]):
            self.store.db.execute("UPDATE strategies SET status='archived' WHERE id=?", (strategy_id,))
            self.store.event("archive", "已封存，歷史仍保留", strategy_id)
        return {"archived": True}

    def cmd_unarchive(self, strategy_id, revision):
        row, _ = self.params(strategy_id)
        if row["status"] != "archived" or row["revision"] != revision:
            raise ValueError("封存策略已變更，請重新整理後再還原")
        if sum(s["status"] != "archived" for s in self.store.strategies()) >= 15:
            raise ValueError("工作台最多保留15組未封存策略，請先封存其他策略")
        with self.store.transaction():
            self.store.db.execute("UPDATE strategies SET status='paused',revision=revision+1,reconciled=0,reason='已從封存還原，請核對後啟動' WHERE id=?", (strategy_id,))
            self.store.event("unarchive", "已還原為暫停；未啟動策略或變更實單授權", strategy_id)
        return {"restored": True}

    def cmd_start(self, strategy_id, revision, confirm_live=False, startup_id=None):
        self.recovery.take_over([strategy_id], "start")
        result = self.start_strategy(strategy_id, revision, confirm_live,
                                     startup=self.startup.consume(strategy_id, startup_id))
        if not result.get("already_active"):
            self.recovery.complete(strategy_id, restored_by="manual")
        return result

    def start_strategy(
        self, strategy_id, revision, confirm_live=False, automatic=False, expected_generation=None,
        expected_order_observation=None, startup=None,
    ):
        if self.fault:
            raise ValueError(self.fault)
        row, p = self.params(strategy_id)
        if row["revision"] != revision or row["status"] == "archived":
            raise ValueError("策略版本已變更或已封存")
        if row["status"] == "active":
            return {"already_active": True}
        if p.end_date < self.market_reading(p.mode)[0].astimezone(TW).date():
            raise ValueError("策略已超過台灣停止日期")
        if not row["reconciled"] or any(o["unknown"] for o in self.store.pending(strategy_id)):
            raise ValueError("尚未完成對帳或仍有在途／未知委託")
        if p.mode != "demo" and row["owner"] != f"{p.mode}:{self.owner}":
            raise ValueError("策略與目前帳戶不一致")
        if p.mode != "demo":
            self.broker.contract(p.symbol)
        if p.mode == "live":
            if not confirm_live or not self.live_armed or self.broker.disconnected.is_set():
                raise ValueError("請先在實單控制中明確啟用本次會話")
        rid = uuid.uuid4().hex
        if automatic:
            self.audit.require_writable()
        guard = self.recovery.start_guard(strategy_id) if automatic else nullcontext(True)
        order_guard = self.broker.connection_lock if expected_order_observation is not None else nullcontext()
        with order_guard, guard as allowed:
            if automatic:
                intent = self.reconnect_resume
                same_account = (
                    intent
                    and intent["owner"] == self.owner
                    and all(
                        intent["selected"].get(k) == (self.broker.selected or {}).get(k)
                        for k in ("account", "broker_id")
                    )
                )
                if not allowed or not intent or strategy_id not in intent["strategies"]:
                    self.recovery.take_over([strategy_id], "queued_manual_command")
                    raise ValueError("使用者已接手；不再自動恢復")
                if (
                    not same_account
                    or expected_generation != self.generation
                    or self.broker.disconnected.is_set()
                ):
                    raise ValueError("會話或帳戶已改變；本次查核不能恢復監控")
                if expected_order_observation is not None and (
                    self.broker.order_observation(p.symbol) != expected_order_observation
                    or not self.calendar.is_open(self.market_reading()[0])
                ):
                    raise ValueError("查核期間的委託回報或交易時段已變更，請重新對帳")
            self.before_agent_commit()
            started_at = utcnow().isoformat()
            with self.startup.settlement(row["owner"], p.symbol):
                self.record_start(strategy_id, revision, rid, started_at, startup)
        self.clear_start_quotes(strategy_id)
        return {"run_id": rid}

    def record_start(self, strategy_id, revision, rid, started_at, startup=None):
        """The caller owns the transaction and all authority checks. No broker calls here."""
        self.startup.arm(strategy_id, startup)
        self.store.db.execute(
            "INSERT INTO strategy_runs VALUES(?,?,?,?,NULL,NULL)",
            (rid, strategy_id, revision, started_at),
        )
        self.store.db.execute(
            "UPDATE strategies SET status='active',run_id=?,reason='' WHERE id=?", (rid, strategy_id)
        )
        self.store.event("start", "策略已啟動；等待新行情", strategy_id)

    def clear_start_quotes(self, strategy_id):
        self.quotes.pop(strategy_id, None)
        self.quote_warnings.pop(strategy_id, None)

    def cmd_stop(self, strategy_id, cancel):
        if not isinstance(cancel, bool):
            raise ValueError("請明確選擇保留或撤銷未成交單")
        row, p = self.params(strategy_id)
        if row["status"] == "archived":
            raise ValueError("策略已封存，請先還原為暫停後再管理")
        if cancel and p.mode == "live" and row["owner"] != f"live:{self.owner}":
            raise ValueError("不可透過其他帳戶撤單；請登入原委託帳戶")
        self.before_agent_commit()
        self.recovery.take_over([strategy_id], "stop")
        self.quote_warnings.pop(strategy_id, None)
        with self.store.transaction():
            self.store.db.execute(
                "UPDATE strategies SET status='paused',reason=? WHERE id=?",
                ("已停止新單；" + ("撤單追蹤中" if cancel else "保留未成交單"), strategy_id),
            )
            self.store.db.execute(
                "UPDATE strategy_runs SET ended_at=?,stop_policy=? WHERE id=?",
                (utcnow().isoformat(), "cancel" if cancel else "keep", row["run_id"]),
            )
            self.store.event(
                "stop", "停止新單，" + ("撤銷本策略未成交單" if cancel else "保留未成交單"), strategy_id
            )
        self.recovery.states.get(strategy_id, {}).pop("next_quote", None)
        outcomes = []
        if cancel:
            if p.mode == "live":
                self.authorize_dispatch("cancel")
            self.sync_reports(row["owner"], p.mode)
            for order in self.store.pending(strategy_id):
                self.before_agent_commit()
                if p.mode == "live" and not order["broker_org"]:
                    message = "缺少原始委託序號，未送出撤單；請至券商查核"
                    outcomes.append({"order": order["id"], "result": message})
                    self.audit.emit("cancel_not_dispatched", order_id=order["id"], reason=message)
                    continue
                existing = self.store.rows(
                    "SELECT * FROM order_intents WHERE parent_id=? AND kind='cancel'", (order["id"],)
                )
                if existing and existing[0]["outcome"] != "not_sent":
                    outcomes.append({"order": order["id"], "result": "撤單已送過，請查核而非重送"})
                    continue
                cid = existing[0]["id"] if existing else uuid.uuid4().hex
                with self.store.transaction():
                    if existing:
                        self.store.db.execute("UPDATE order_intents SET outcome='dispatching' WHERE id=?", (cid,))
                    else:
                        self.store.db.execute(
                            "INSERT INTO order_intents VALUES(?,?,?,?,?,?,?)",
                            (cid, strategy_id, "cancel", order["id"], "cancel:" + order["id"],
                             "dispatching", utcnow().isoformat()),
                        )
                try:
                    if p.mode == "live":
                        self.audit.emit("effect_dispatch", kind="cancel", order_id=order["id"], intent_id=cid)
                        self.audit.require_writable()
                        self.authorize_dispatch("cancel")
                    try:
                        self.before_agent_commit()
                    except ValueError as exc:
                        # The intent exists, but the broker has not seen a cancel.
                        raise ShutdownBeforeDispatch(str(exc)) from exc
                    if p.mode == "live":
                        self.broker.cancel(order["broker_org"])
                        self.audit.emit("effect_returned", kind="cancel", order_id=order["id"], intent_id=cid)
                    else:
                        self.paper(row["owner"]).cancel(order["broker_org"])
                        self.save_book(row["owner"])
                    outcomes.append({"order": order["id"], "result": "已要求撤單；以回報為準"})
                except (ShutdownBeforeDispatch, DispatchNotSent) as exc:
                    self.store.not_sent(cid)
                    self.audit.emit("cancel_not_dispatched", order_id=order["id"], reason=str(exc))
                    outcomes.append({"order": order["id"], "result": str(exc)})
                    if isinstance(exc, DispatchNotSent):
                        self.fail(strategy_id, str(exc))
                        return {"orders": outcomes, "position_preserved": True}
                    break
                except Exception as exc:
                    with self.store.transaction():
                        self.store.db.execute("UPDATE order_intents SET outcome='unknown' WHERE id=?", (cid,))
                        self.store.db.execute("UPDATE orders SET unknown=1 WHERE id=?", (order["id"],))
                    message = self.audit.redactor.text(str(exc))[:500]
                    outcomes.append({"order": order["id"], "result": "撤單結果未明；" + message})
                    self.audit.emit("cancel_unconfirmed", order_id=order["id"], message=message)
            self.sync_reports(row["owner"], p.mode)
        return {"orders": outcomes, "position_preserved": True}

    def cmd_quote(self, symbol, price, fill_limit=None):
        value = decimal(price)
        if value <= 0 or (fill_limit is not None and (type(fill_limit) is not int or fill_limit < 0)):
            raise ValueError("行情／成交股數不合法")
        symbol = symbol.strip().upper()
        now = utcnow()
        q = Quote(
            symbol=symbol,
            price=value,
            source_time=now,
            received_time=now,
            generation=self.generation,
            source="離線情境行情",
        )
        completed = self.paper("demo").quote(symbol, value, fill_limit)
        self.save_book("demo")
        self.sync_reports("demo", "demo", paper_pending_only=True)
        for row in self.store.strategies():
            if row["mode"] == "demo" and row["params"]["symbol"] == symbol:
                self.on_quote(row["id"], row["revision"], q, fill_limit, paper_completed=completed)
        return {"symbol": symbol, "price": str(value)}

    def on_quote(self, sid, revision, quote, fill_limit=None, *, paper_completed=()):
        if self.shutdown_requested.is_set():
            return
        row, p = self.params(sid)
        if revision != row["revision"] or quote.generation != self.generation or quote.symbol != p.symbol:
            return
        self.quotes[sid] = quote.observation()
        # A quote that completes a working simulated order is already used by that
        # strategy. A later poll can use the same price if it is still fresh.
        if p.mode in ("demo", "paper") and sid in paper_completed:
            return
        self._evaluate_grid_level(row, p, quote, fill_limit)

    def _check_original_orders(self, row, originals):
        """Use the latest polled report for both the old fills and sell reservations."""
        reports = self.sync_reports(row["owner"], "live")
        symbol = row["params"]["symbol"]
        self.startup.hold_deals(self.startup.symbol_orders(row["owner"], symbol, terminal=True))
        sid = row["id"]
        if self.store.strategy(sid)["status"] != "active":
            return None
        if self.startup.unsettled(row["owner"], symbol):
            self.fail(sid, "同商品的原委託成交回報尚未確認，請稍後重新對帳")
            return None
        if self.broker.untracked_deal(originals[0]["symbol"]):
            self.fail(sid, "成交通知缺少可核對的委託識別，請重新連線並對帳")
            return None
        # Conflicting identifiers can prevent a positive report from matching.
        # Never interpret that as confirmation that the old order is still empty.
        if any((r["filled"] > o["filled"] or r.get("fill_pending")) and self.startup.same_reference(o, r)
               for o in originals for r in reports):
            self.fail(sid, "原委託成交回報無法唯一核對，請先查單並重新對帳")
            return None
        return reports

    def _evaluate_grid_level(self, row, p, quote, fill_limit):
        sid = row["id"]
        if self.fault or row["status"] != "active" or not row["reconciled"] or self.store.pending(sid):
            return
        now, _ = self.market_reading(p.mode)
        if p.end_date < now.astimezone(TW).date():
            self.cmd_stop(sid, False)
            return
        if not quote.fresh(now, p.quote_max_age, tick=market_tick(self.broker)):
            self.quote_warning(sid, "暫無新行情；保持監控，收到有效行情後繼續評估")
            return
        recovery_fence = self.recovery.states.get(sid, {}).get("next_quote")
        if not self.recovery.accepts_quote_after_rejection(row, quote, recovery_fence):
            return
        if p.pause_buys_below_lower and p.direction in ("both", "buy") and quote.price < p.lower_price:
            self.quote_warning(
                sid, "行情低於買價下界；不新增買單，保持監控，回到範圍後自動恢復；已送委託不會自動撤銷"
            )
            return
        if p.mode != "demo":
            if row["owner"] != f"{p.mode}:{self.owner}":
                self.fail(sid, "會話身分或連線已失效")
                return
            if self.broker.disconnected.is_set():
                # Capture active monitoring before pausing; a callback can arrive mid-quote.
                self.recover_connection()
                return
            if not self.calendar.is_open(now):
                return
        if p.mode == "live" and not self.live_armed:
            self.fail(sid, "本次會話尚未啟用實單")
            return
        pos = self.store.position(sid)
        action = grid_action(p, decimal(row["anchor"]), pos["quantity"], quote.price)
        gate = self.store.startup_guard(sid) if p.mode == "live" else {}
        originals = self.startup.original_orders(row, gate) if p.mode == "live" else ()
        ending = gate.get("released") and (not action or action[0] != gate.get("side"))
        if originals and (ending or self.broker.reported_deals(originals)):
            # Check before allow() can clear the segment on a genuine reversal.
            if self._check_original_orders(row, originals) is None:
                return
        if not self.startup.allow(row, p, pos["quantity"], quote, action):
            return
        self.quote_warning(sid)
        if not action:
            return
        side, price = action
        if p.max_order_value is not None and price * p.quantity > p.max_order_value:
            self.fail(sid, "觸價金額超過單筆上限")
            return
        today = now.astimezone(ET).date().isoformat()
        broker_held, sell_reserved = None, None
        account_spent, reserved = None, None
        if p.mode == "live":
            self.broker.contract(p.symbol)
            self.audit.require_writable()
            if self.session_order_limit is not None and self.session_order_count >= self.session_order_limit:
                self.fail(sid, "已達本次會話實單筆數上限")
                return
            held = self.broker.holdings(p.symbol) if side == "sell" else None
            if originals:
                reports = self._check_original_orders(row, originals)
                if reports is None:
                    return
            else:
                reports = self.broker.reports() if side == "sell" or recovery_fence else ()
            if recovery_fence:
                original = next((o for o in self.store.orders(sid) if o["id"] == recovery_fence["order_id"]), None)
                if (
                    not original or original["status"] != "rejected" or original["unknown"] or original["filled"]
                    or self.broker.rejection_has_conflicting_reports(original, reports=reports, require_rejected=True)
                ):
                    self.recovery.pause_after_rejection(sid, "委託遭拒後原單回報已變更或無法確認，請重新對帳")
                    return
            if side == "sell":
                reserved = sum(
                    max(0, r["quantity"] - r["filled"])
                    for r in reports
                    if r["symbol"] == p.symbol and r["side"] == "sell" and r["status"] not in TERMINAL
                )
                if held - reserved < p.quantity:
                    self.fail(sid, "券商持股扣除未結賣單後不足；不把持股視為已確認可賣量")
                    return
                broker_held, sell_reserved = held, reserved
        report = self.store.report(today)
        spent = sum(
            (decimal(r["limit_buy_value"]) for r in report["rows"] if r["strategy_id"] == sid), decimal(0)
        )
        if side == "buy" and p.daily_buy_limit is not None and spent + price * p.quantity > p.daily_buy_limit:
            self.fail(sid, "超過策略每日買入上限")
            return
        if p.mode == "live":
            account_spent = sum(
                (decimal(r["limit_buy_value"]) for r in report["rows"] if r["owner"] == row["owner"]),
                decimal(0),
            )
            reserved = sum(
                (
                    decimal(o["price"]) * (o["quantity"] - o["filled"])
                    for o in self.store.pending()
                    if o["owner"] == row["owner"] and o["side"] == "buy"
                ),
                decimal(0),
            )
            if (
                side == "buy"
                and self.account_limit is not None
                and account_spent + reserved + price * p.quantity > self.account_limit
            ):
                self.fail(sid, "超過帳戶每日買入預算")
                return
        decision_now, _ = self.market_reading(p.mode)
        # Contract/holding/report calls can block; their return does not keep an old quote fresh.
        if not quote.fresh(decision_now, p.quote_max_age, tick=market_tick(self.broker)):
            self.quote_warning(sid, "送單前查核期間暫無新行情；保持監控，等待下一筆有效行情")
            return
        if p.mode != "demo":
            if self.broker.disconnected.is_set():
                self.recover_connection()
                return
            if not self.calendar.is_open(decision_now) or p.end_date < decision_now.astimezone(TW).date():
                return
        if decision_now.astimezone(ET).date().isoformat() != today:
            self.quote_warning(sid, "送單前預算日期已切換；保持監控，下一筆行情重新計算預算")
            return
        decision = {
            "schema": 1,
            "evaluated_at": decision_now.isoformat(),
            "generation": self.generation,
            "account_reference": hashlib.sha256(row["owner"].encode()).hexdigest()[:24],
            "strategy": {
                "id": sid,
                "revision": row["revision"],
                "run_id": row["run_id"],
                "cycle": row["cycle"],
                "anchor": row["anchor"],
                "price_gap": str(p.price_gap),
                "params": p.model_dump(mode="json", exclude={"name"}),
            },
            "quote": quote.observation(),
            "position": {
                "quantity": pos["quantity"],
                "broker_held": broker_held,
                "broker_reserved_sells": sell_reserved,
            },
            "order": {
                "symbol": p.symbol,
                "mode": p.mode,
                "side": side,
                "price": str(price),
                "quantity": p.quantity,
                "value": str(price * p.quantity),
                "currency": p.currency,
            },
            "checks": {
                "result": "allowed",
                "quote_fresh": True,
                "pending_orders": 0,
                "session": "offline" if p.mode == "demo" else "XNYS_normal",
                "budget_day": today,
                "budget_day_timezone": "America/New_York",
                "strategy_buy_spent": str(spent),
                "strategy_daily_limit": str(p.daily_buy_limit) if p.daily_buy_limit is not None else None,
                "account_buy_spent": str(account_spent) if account_spent is not None else None,
                "reserved_buys": str(reserved) if reserved is not None else None,
                "account_daily_limit": str(self.account_limit)
                if p.mode == "live" and self.account_limit is not None
                else None,
                "session_orders_used": self.session_order_count if p.mode == "live" else None,
                "session_orders_limit": self.session_order_limit if p.mode == "live" else None,
            },
        }
        if not self.recovery.accepts_quote_after_rejection(row, quote, recovery_fence):
            return
        clock = getattr(self.broker, "market_clock", None) if p.mode != "demo" else None
        check_time = p.mode != "demo" and (clock is not None or getattr(self.broker, "clock_factory", None) is not None)
        if clock is not None:
            decision["market_clock"] = clock.status()

        def time_guard():
            check, _ = self.market_reading(p.mode)
            if (not quote.fresh(check, p.quote_max_age, tick=market_tick(self.broker))
                    or not self.calendar.is_open(check) or p.end_date < check.astimezone(TW).date()
                    or check.astimezone(ET).date().isoformat() != today):
                raise MarketTimeChanged("交易時段、日期或行情時效已變更，這筆未送出，繼續監控行情")

        expires_at = (
            min(quote.source_time, quote.received_time) + timedelta(seconds=p.quote_max_age)
            if recovery_fence else None
        )
        order = self.store.prepare(sid, side, price, decision)
        self.audit.emit("order_decision", order_id=order["id"], strategy_id=sid, decision=decision)
        self.audit.emit(
            "effect_prepared",
            order_id=order["id"],
            strategy_id=sid,
            mode=p.mode,
            owner=row["owner"],
            symbol=p.symbol,
            side=side,
            quantity=p.quantity,
            price=str(price),
        )
        if p.mode == "live":
            self.audit.require_writable()
            self.session_order_count += 1
        self.store.mark_dispatch(order["id"])
        self.audit.emit("effect_dispatch", order_id=order["id"], strategy_id=sid, mode=p.mode)
        if p.mode == "live":
            self.audit.require_writable()
        try:
            if p.mode == "live":
                self.authorize_dispatch("create")
                org, bid = self.broker.create(
                    order, order["settlement_currency"], recovery_fence=recovery_fence, expires_at=expires_at,
                    **({"originals": originals} if originals else {}),
                    **({"time_guard": time_guard} if check_time else {}),
                )
            else:
                if check_time:
                    time_guard()
                org, bid = self.paper(row["owner"]).create(order)
                self.save_book(row["owner"])
            self.store.returned(order["id"], org, bid)
            self.audit.emit(
                "effect_returned",
                order_id=order["id"],
                broker_org=org,
                broker_order_id=bid,
                broker_reference=broker_reference(org, bid),
            )
            if p.mode != "live":
                # Existing orders already saw this update. Only match the newly created order.
                self.paper(row["owner"]).quote(p.symbol, quote.price, fill_limit, only_org=org, at=decision_now)
                self.save_book(row["owner"])
            if not self.shutdown_requested.is_set():
                self.sync_reports(row["owner"], p.mode, paper_pending_only=p.mode != "live")
        except (ShutdownBeforeDispatch, DispatchNotSent, RejectionDispatchChanged, MarketTimeChanged) as exc:
            if p.mode == "live":
                self.session_order_count -= 1
            if isinstance(exc, MarketTimeChanged):
                self.store.not_sent(order["id"], advance_cycle=True)
                self.quote_warning(sid, str(exc))
            else:
                self.store.not_sent(order["id"])
            if isinstance(exc, RejectionDispatchChanged):
                self.recovery.pause_after_rejection(sid, str(exc))
            elif isinstance(exc, DispatchNotSent):
                self.fail(sid, str(exc))
            self.audit.emit("effect_not_dispatched", order_id=order["id"], reason=str(exc))
            if isinstance(exc, ReleasedOrderDeal):
                self.startup.hold_deals(originals)
                self.sync_reports(row["owner"], "live")
        except MemoryError as exc:
            self.recovery.system_error(row, exc, "order_result")
        except Exception:
            self.fail(sid, "送單結果未明，保留意圖與保留量，請對帳")
        finally:
            state = self.recovery.states.get(sid, {})
            if recovery_fence and recovery_fence.get("committed") and state.get("next_quote") is recovery_fence:
                state.pop("next_quote")

    def sync_paused_rejections(self):
        """A report can stop a resumed strategy before its first fresh quote."""
        for sid, state in self.recovery.states.items():
            fence = state.get("next_quote")
            if not fence or fence.get("committed"):
                continue
            row = self.store.strategy(sid)
            if row and row["status"] == "paused" and row["owner"] == f"live:{self.owner}":
                self.recovery.pause_after_rejection(sid, row["reason"] or "原委託已變更，請重新對帳")

    def bind_live_identity(self, order_id, org, broker_id):
        self.store.bind_identity(order_id, org, broker_id)
        self.broker.watch_orders([{"broker_org": org, "broker_id": broker_id}])

    def apply_live_report(self, oid, report, raw_status=None):
        """Bind and post together, checking the new identity and latest evidence before either write."""
        with self.broker.connection_lock:
            order = self.store.rows("SELECT * FROM orders WHERE id=?", (oid,))[0]
            org = report["broker_org"] or order["broker_org"]
            number = report["broker_id"] or order["broker_id"]
            candidate = {**order, "broker_org": org, "broker_id": number}
            minimum = self.broker.deal_requirements([candidate]).get(oid, 0)
            if report["filled"] < max(minimum, self.store.required_fill(order)):
                if minimum > report["filled"]:
                    # A notice can precede the first link between order number and
                    # sequence. Keep its floor on the original even if the next
                    # lookup omits the number or an outer transaction rolls back.
                    self.broker.observe_execution(org, number, order["symbol"], minimum)
                    self.startup.hold_deals([candidate], finalize=False)
                raise ValueError("原委託成交明細未齊，請稍後重新對帳")
            with self.store.transaction():
                self.bind_live_identity(oid, org, number)
                self.store.apply_report(
                    oid, report["status"], report["filled"], report["filled_value"], report["time"],
                    raw_status if raw_status is not None else report["raw_status"], org, number,
                    source_time=report.get("source_time", ""),
                )

    def sync_reports(self, owner, mode, *, paper_pending_only=False, originals_only=None, queried=()):
        try:
            return self._sync_reports(owner, mode, paper_pending_only, originals_only, queried)
        finally:
            # A notification can pause the strategy before this same batch posts
            # its full cumulative amount. Publish only the final reason, even on error.
            if mode == "live":
                self.sync_paused_rejections()

    def _sync_reports(self, owner, mode, paper_pending_only, originals_only, queried):
        local = [o for o in self.store.orders() if o["owner"] == owner]
        selected = local if originals_only is None else [o for o in local if o["id"] in originals_only]
        if mode == "live":
            remaining = [o for o in selected if o["filled"] < o["quantity"] and o["status"] != "not_sent"]
            originals = [o for o in remaining if o["status"] in TERMINAL]
            self.broker.watch_orders(remaining)
            self.startup.hold_deals(originals, finalize=False)
        reports = self.broker.reports() if mode == "live" else self.paper(owner).reports()
        polled = reports
        if mode == "live":
            # Include hints first observed during this read, even if the cache has
            # no matching cumulative quantity or a conflicting symbol.
            self.startup.hold_deals(originals, finalize=False)
            incomplete = [r for r in reports if r.get("fill_pending")]
            if incomplete:
                self.startup.hold_deals(remaining, incomplete, finalize=False)
            # A rejection check already read these original orders this tick.
            # Keep any new hold, but do not issue the same daily query twice.
            lookup = [o for o in selected if o["id"] not in queried] if queried else selected
            recovered = self.recovery.missing_reports(lookup, reports)
            self.startup.hold_deals(originals, finalize=False)
            recovered_orgs = {r["broker_org"] for r in recovered}
            reports = [r for r in reports if r["broker_org"] not in recovered_orgs] + recovered
            manual = self.store.manual_originals()
            reports = [r for r in reports if (owner, r.get("symbol"), r.get("broker_org")) not in manual]
        for order in selected:
            # PaperBroker.quote skips terminal orders. Keep their identities for ambiguity
            # checks, but don't replay them at every grid level. Reconciliation still scans all.
            if paper_pending_only and mode != "live" and order["status"] in TERMINAL and not order["unknown"]:
                continue
            matches = [r for r in reports if not r.get("tracking_conflict") and report_matches(order, r)]
            ambiguous_owner = len(matches) == 1 and sum(report_matches(o, matches[0]) for o in local) != 1
            observation = (len(reports), len(matches), ambiguous_owner)
            if mode == "live" and self.match_observations.get(order["id"]) != observation:
                self.match_observations[order["id"]] = observation
                self.audit.emit(
                    "order_match",
                    order_id=order["id"],
                    report_count=len(reports),
                    match_count=len(matches),
                    ambiguous_owner=ambiguous_owner,
                    original_reference=broker_reference(order["broker_org"], ""),
                )
            if len(matches) != 1 or ambiguous_owner:
                if mode == "live" and order in self.store.pending():
                    if (not matches and self.broker.awaiting_identity(order["client_ref"])
                            and not any(self.startup.same_reference(order, r) for r in reports)):
                        continue
                    self.fail(order["strategy_id"], "未唯一匹配券商委託；保留未知，不重送")
                continue
            report = matches[0]
            if (mode == "live" and order["status"] in TERMINAL and not order["unknown"]
                    and report["filled"] < order["filled"]):
                # A delayed cache snapshot cannot reopen an already settled order
                # or pause the next, independent order in this grid.
                continue
            if report.get("fill_pending"):
                # No cumulative quantity to post or zero-fill release to infer.
                if report.get("fill_error"):
                    self.fail(order["strategy_id"], report["fill_error"])
                continue
            if mode == "live" and report["filled"]:
                if (decimal(report["price"]) != decimal(order["price"])
                        or sum(1 for r in reports if self.startup.same_reference(order, r)) != 1):
                    self.fail(order["strategy_id"], "原委託成交的單號或限價不一致，請查單並重新對帳")
                    continue
            if (
                order["status"] in TERMINAL
                and not order["unknown"]
                and report["status"] not in TERMINAL
                and report["filled"] <= order["filled"]
            ):
                continue  # A stale SDK cache must not erase a confirmed terminal report.
            if order["status"] != report["status"] or order["filled"] != report["filled"] or order["unknown"]:
                self.audit.emit(
                    "order_observed",
                    order_id=order["id"],
                    strategy_id=order["strategy_id"],
                    mode=mode,
                    previous_status=order["status"],
                    broker_reference=broker_reference(report.get("broker_org"), report.get("broker_id")),
                    report=report,
                )
            if (
                report["symbol"] != order["symbol"]
                or report["side"] != order["side"]
                or report["quantity"] != order["quantity"]
            ):
                self.fail(order["strategy_id"], "委託識別欄位不一致")
                continue
            new_rejection = report["status"] == "rejected" and (order["status"] != "rejected" or order["unknown"])
            message = (report.get("message") or "").strip(" \t\r\n|")
            was_pending = order["status"] not in TERMINAL or order["unknown"]
            saved = (
                self.store.strategy(order["strategy_id"])
                if mode == "live" and new_rejection and was_pending and not message else None
            )
            order_observation = self.broker.order_observation(order["symbol"]) if saved else None
            raw_status = report.get("raw_status", report["status"])
            if message and message not in raw_status:
                raw_status += "：" + message
            elif order["status"] == report["status"] == "rejected" and not message and not order["unknown"]:
                raw_status = order["raw_status"] or raw_status
            try:
                if mode == "live":
                    if (report["filled"] < self.store.required_fill(order)
                            and (not report["broker_id"] or report["broker_id"] == order["broker_id"])):
                        continue
                    self.apply_live_report(order["id"], report, raw_status)
                else:
                    self.store.bind_identity(order["id"], report["broker_org"], report["broker_id"])
                    self.store.apply_report(
                        order["id"], report["status"], report["filled"], report["filled_value"],
                        report["time"], raw_status, report["broker_org"], report["broker_id"],
                        source_time=report.get("source_time", ""),
                    )
                terminal_stopped = mode == "live" and self.recovery.stop_for_terminal_report(order, report)
                if not terminal_stopped and new_rejection:
                    self.fail(order["strategy_id"], "委託遭拒：" + (message or "未取得原因，請查詢券商委託"))
                    if saved:
                        self.recovery.queue_rejection_check(saved, order, report, order_observation)
                if mode != "live" and report["status"] in TERMINAL and report["filled"]:
                    fee_exists = self.store.rows(
                        "SELECT id FROM ledger_entries WHERE kind='fee' AND data LIKE ?",
                        ("%" + order["id"] + "%",),
                    )
                    if not fee_exists:
                        self.store.set_fee(order["id"], "0", "離線撮合費用預設；可另行核對")
            except (ValueError, sqlite3.IntegrityError):
                self.fail(order["strategy_id"], "成交累計或成本資料不一致，請對帳")
        return polled

    def cmd_order_evidence(self, order_id):
        order = next((o for o in self.store.orders() if o["id"] == order_id), None)
        if order is None:
            raise ValueError("找不到委託")
        evidence = self.store.order_evidence(order_id)
        return {
            "order": order,
            "decision": evidence.get("order_decision"),
            "pairing": evidence.get("order_pairing"),
            "note": "決策快照記錄送單當時資料；缺少代表舊版本未留存，不能用目前行情補猜。人工配對不是原始送單的識別證明。",
        }

    def diagnostics_history(self, strategy_id):
        rows = self.store.rows(
            "SELECT id,time,data FROM ledger_entries WHERE strategy_id=? "
            "AND kind='broker_query' ORDER BY id DESC LIMIT 20",
            (strategy_id,),
        )
        return [
            {
                "id": r["id"],
                "queried_at": r["time"],
                "available": json.loads(r["data"])["available"],
                "match_counts": json.loads(r["data"]).get("match_counts", {}),
            }
            for r in rows
        ]

    def cmd_order_diagnostics(self, strategy_id, refresh=True, snapshot_id=None):
        row, p = self.params(strategy_id)
        if not refresh:
            saved = self.store.rows(
                "SELECT data FROM ledger_entries WHERE strategy_id=? "
                "AND kind='broker_query' AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1",
                (strategy_id, snapshot_id, snapshot_id),
            )
            if not saved:
                raise ValueError("此策略尚無已保存的券商查核；登入後請先查詢")
            result = json.loads(saved[0]["data"])
            result["saved"] = True
            result["snapshot_id"] = snapshot_id
            result["history"] = self.diagnostics_history(strategy_id)
            return result
        if p.mode != "live" or row["owner"] != f"live:{self.owner}":
            raise ValueError("請登入並選定此正式策略所屬帳戶，再查詢券商委託")
        result = self.broker.order_diagnostics(p.symbol)
        local = self.store.orders(strategy_id)
        partition = [o for o in self.store.orders() if o["owner"] == row["owner"] and o["symbol"] == p.symbol]
        manual = self.store.manual_originals()
        for report in result["rows"]:
            matches = [
                o["id"]
                for o in partition
                if report_matches(o, {"broker_org": report["orig_seqnum"], "broker_id": report["orderno"]})
            ]
            report["local_orders"] = matches
            matched = next((o for o in partition if matches == [o["id"]]), None)
            if (row["owner"], p.symbol, report["orig_seqnum"]) in manual:
                report["match"] = "manual_adjustment" if not matches else "conflict"
            elif matched:
                report["match"] = "matched" if compatible(matched, report) else "conflict"
                if report["match"] == "matched" and matched["strategy_id"] != strategy_id:
                    report["match"] = "other_strategy"
            else:
                report["match"] = "ambiguous" if matches else "unmatched"
            report["original_reference"] = broker_reference(report["orig_seqnum"], "")
            report["pairing"] = (
                self.store.order_evidence(matched["id"]).get("order_pairing") if matched else None
            )
        result["local_orders"] = [
            {
                k: o[k]
                for k in (
                    "id",
                    "symbol",
                    "side",
                    "quantity",
                    "price",
                    "status",
                    "filled",
                    "unknown",
                    "broker_org",
                    "broker_id",
                )
            }
            for o in local
        ]
        result["symbol"] = p.symbol
        result["note"] = "僅查詢此帳戶此商品報表；不以商品價格猜配，不自動改帳、重送或撤單。"
        result["coverage_note"] = (
            "券商報表只提供美股當日最新委託與成交。已保存的查核是本機快照。均價空白或 0 時保留既有成交資料。"
        )
        result["match_counts"] = {
            label: sum(r["match"] == label for r in result["rows"])
            for label in ("matched", "other_strategy", "unmatched", "ambiguous", "conflict", "manual_adjustment")
        }
        result["saved"] = False
        with self.store.transaction():
            self.store.db.execute(
                "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                (strategy_id, "broker_query", encode(result), result["queried_at"]),
            )
            if (
                result["match_counts"]["unmatched"]
                or result["match_counts"]["ambiguous"]
                or result["match_counts"]["conflict"]
            ):
                self.store.event(
                    "broker_query_attention",
                    "券商查核有未配對或識別衝突；已保留查核快照，不自動認領或重送",
                    strategy_id,
                )
        result["history"] = self.diagnostics_history(strategy_id)
        self.audit.emit("order_diagnostics", strategy_id=strategy_id, result=result)
        return result

    def cmd_recovery_preview(self, strategy_ids=None, report_timezone=None):
        self.recovery.take_over(["*"] if strategy_ids is None else strategy_ids, "recovery_preview")
        return self.recovery.preview(strategy_ids, report_timezone)

    def cmd_recovery_confirm(self, version, selections, confirm=False, start=False):
        return self.recovery.confirm(version, selections, confirm, start)

    def cmd_ui_preferences(self, values):
        return self.store.set_preferences(values)

    def cmd_bulk_stop(self, cancel=False):
        if type(cancel) is not bool:
            raise ValueError("請明確選擇停止時的委託處理方式")
        results = []
        for row in self.store.strategies():
            if row["status"] == "archived":
                continue
            # Always stop monitoring before an optional account-scoped cancellation.
            self.cmd_stop(row["id"], False)
            try:
                outcome = self.cmd_stop(row["id"], True) if cancel else {"orders": []}
                results.append(
                    {
                        "id": row["id"],
                        "name": row["params"]["name"],
                        "status": "paused",
                        "message": "已停止監控",
                        "orders": outcome["orders"],
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "id": row["id"],
                        "name": row["params"]["name"],
                        "status": "paused",
                        "message": "已停止；撤單未確認：" + self.audit.redactor.text(str(exc)),
                    }
                )
        return {"results": results}

    def cmd_retry_order(self, order_id, revision, confirm=False):
        order = next((o for o in self.store.orders() if o["id"] == order_id), None)
        if not order or not confirm:
            raise ValueError("請明確確認拒單後建立新委託")
        row, p = self.params(order["strategy_id"])
        if p.mode != "live" or row["owner"] != f"live:{self.owner}":
            raise ValueError("請登入原委託帳戶")
        self.sync_reports(row["owner"], "live")
        orders = self.store.orders(row["id"])
        order = next(o for o in orders if o["id"] == order_id)
        if (
            orders[-1]["id"] != order_id
            or order["status"] != "rejected"
            or order["unknown"]
            or order["filled"]
            or self.store.pending(row["id"])
        ):
            raise ValueError("僅最新一筆已確認拒單且零成交、無其他在途單，才可建立新委託")
        if row["status"] == "active" or row["revision"] != revision or not row["reconciled"]:
            raise ValueError("請先停止策略並完成對帳；設定版本必須一致")
        if not self.live_armed or self.fault:
            raise ValueError("請先啟用本次實單並排除故障")
        q = self.broker.quote(p.symbol, self.generation)
        if self.shutdown_requested.is_set():
            raise ShutdownBeforeDispatch("關閉已受理；本機未送出")
        action = grid_action(p, decimal(row["anchor"]), self.store.position(row["id"])["quantity"], q.price)
        now, _ = self.market_reading()
        if (
            not q.fresh(now, p.quote_max_age, tick=market_tick(self.broker))
            or not self.calendar.is_open(now)
            or p.quantity != order["quantity"]
            or action != (order["side"], decimal(order["price"]))
        ):
            raise ValueError("最新行情、盤別或網格參數不符合原單；請重新檢視策略，不直接重送")
        self.cmd_start(row["id"], revision, True)
        self.audit.emit("retry_requested", previous_order_id=order_id, strategy_id=row["id"])
        self.on_quote(row["id"], revision, q)
        after = self.store.orders(row["id"])
        if len(after) == len(orders):
            reason = self.store.strategy(row["id"])["reason"] or "新委託未通過交易檢查"
            self.fail(row["id"], reason)
            raise ValueError(reason)
        self.audit.emit("retry_created", previous_order_id=order_id, order_id=after[-1]["id"])
        return {"order_id": after[-1]["id"], "status": after[-1]["status"], "previous_order_id": order_id}

    def cmd_reconcile(self, strategy_id, confirm=False, version=None):
        self.recovery.take_over([strategy_id], "reconcile")
        return self.reconcile_strategy(strategy_id, confirm, version)

    def reconcile_strategy(self, strategy_id, confirm=False, version=None):
        row, p = self.params(strategy_id)
        if row["status"] == "archived":
            raise ValueError("策略已封存，請先還原為暫停後再對帳")
        if p.mode != "demo" and row["owner"] != f"{p.mode}:{self.owner}":
            raise ValueError("請先選定策略所屬帳戶")
        self.sync_reports(row["owner"], p.mode)
        if p.mode == "live":
            snapshot = self.broker.positions()
            allocated = sum(
                r["quantity"]
                for r in self.store.current_position_rows()
                if r["owner"] == row["owner"] and r["symbol"] == p.symbol
            )
            held = self.broker.holdings(p.symbol, snapshot)
            matched = allocated <= held
            explanation = f"本地已分配 {allocated} 股／券商持股 {held} 股。請核對未分配部位、外部委託與可賣量；Qty只用作持股上限，不是券商可賣量保證。"
            self.startup.hold_deals(self.startup.symbol_orders(row["owner"], p.symbol, terminal=True))
            if self.startup.unsettled(row["owner"], p.symbol):
                matched = False
                explanation += " 同商品的原委託已收到成交通知，請等完整成交回報後重新對帳。"
        else:
            snapshot = self.paper(row["owner"]).positions()
            expected = {}
            for position in self.store.report()["rows"]:
                if position["owner"] == row["owner"]:
                    expected[position["symbol"]] = expected.get(position["symbol"], 0) + position["quantity"]
            matched = all(
                snapshot.get(symbol, 0) == expected.get(symbol, 0)
                for symbol in snapshot.keys() | expected.keys()
            )
            explanation = "獨立模擬帳本與本地成交帳比對"
        unknown = [o for o in self.store.pending(strategy_id) if o["unknown"]]
        fingerprint = hashlib.sha256(
            encode(
                [
                    snapshot, self.store.position(strategy_id), self.store.orders(strategy_id),
                    row["revision"], allocated if p.mode == "live" else expected,
                ]
            ).encode()
        ).hexdigest()
        result = {
            "version": fingerprint,
            "matched": matched,
            "unknown_orders": len(unknown),
            "position": self.store.position(strategy_id),
            "broker": snapshot,
            "explanation": explanation,
        }
        if confirm:
            self.reconciliation.pop(strategy_id, None)
            if version != fingerprint or not matched or unknown:
                raise ValueError("對帳版本已變或仍有差異／未知委託，不能確認")
            self.before_agent_commit()
            with self.startup.settlement(row["owner"], p.symbol):
                self.startup.require_settled(row)
                self.store.db.execute(
                    "UPDATE strategies SET reconciled=1,reason='' WHERE id=?", (strategy_id,)
                )
                self.store.event("reconcile", "已重新核對並確認；需另按啟動", strategy_id)
            if p.mode == "live":
                self.inventory_offsets[(row["owner"], p.symbol)] = held - allocated
            self.quotes.pop(strategy_id, None)
        self.reconciliation[strategy_id] = result
        return result

    def cmd_login(self, person_id, password, confirm_production=False):
        if not confirm_production:
            raise ValueError("請確認這是正式環境登入；此操作不授權送單")
        if self.owner:
            raise ValueError("請先登出")
        self.stage = "正在登入與查詢複委託帳戶"
        try:
            accounts = self.broker.login(person_id, password)
            self.reconnect_enabled = True
            self.generation += 1
            self.stage = "登入完成，請明確選擇帳戶"
            return {"accounts": accounts}
        except Exception:
            self.stage = "登入失敗；請核對 API 資格、憑證與帳密"
            raise ValueError(self.stage) from None

    @staticmethod
    def account_owner(account, broker_id):
        return hashlib.sha256(f"production:US:{broker_id}:{account}".encode()).hexdigest()[:24]

    def cmd_select_account(self, account, broker_id):
        if self.owner:
            raise ValueError("單帳戶會話已選定，切換前請登出")
        self.broker.select(account, broker_id)
        self.owner = self.account_owner(account, broker_id)
        self.stage = "正式帳戶已選定；實單尚未啟用"
        return {"selected": True}

    def cmd_live_control(
        self, enable, confirm=False, daily_buy_limit=None, max_orders=None, report_timezone=None
    ):
        if type(enable) is not bool:
            raise ValueError("啟用欄位需為布林值")
        if not enable:
            self.live_armed = False
            self.recovery.take_over(
                [s["id"] for s in self.store.strategies() if s["mode"] == "live"], "disable"
            )
            if self.reconnect_resume is not None:
                self.reconnect_resume["armed"] = False
                self.reconnect_resume["strategies"] = {
                    sid: saved
                    for sid, saved in self.reconnect_resume["strategies"].items()
                    if saved["mode"] != "live"
                }
            for row in self.store.strategies():
                if row["mode"] == "live" and row["status"] == "active":
                    self.cmd_stop(row["id"], False)
            return {"enabled": False}
        self.broker.require_selected()
        if self.fault:
            raise ValueError(self.fault)
        if not self.owner or confirm is not True:
            raise ValueError("請先選帳並明確確認實單")
        self.audit.require_writable()
        budget = None if daily_buy_limit in (None, "") else decimal(daily_buy_limit)
        if budget is not None and budget <= 0:
            raise ValueError("選用每日買入上限時，請填入正數")
        if max_orders is not None and (type(max_orders) is not int or not 1 <= max_orders <= 100):
            raise ValueError("選用送單筆數限制時，請填入1至100筆")
        if report_timezone not in (None, "Asia/Taipei", "America/New_York", "UTC"):
            raise ValueError("不支援的成交回報時區")
        self.store.set_live_preferences(
            self.owner,
            {
                "daily_buy_limit": str(budget) if budget is not None else None,
                "max_orders": max_orders,
                "report_timezone": report_timezone,
            },
        )
        self.account_limit = budget
        self.session_order_limit = self.session_order_count + max_orders if max_orders is not None else None
        self.broker.report_timezone = report_timezone
        self.live_armed = True
        self.audit.emit(
            "live_armed",
            owner=self.owner,
            budget=str(budget) if budget is not None else None,
            max_additional_orders=max_orders,
            report_timezone=report_timezone,
        )
        return {"enabled": True, "requires_strategy_start": True}

    def cmd_reconnect(self):
        if not getattr(self.broker, "api", None):
            raise ValueError("請先登入")
        self.broker.disconnected.set()
        self.reconnect_enabled = True
        self.reconnect_due = None
        self.reconnect_attempt = 0
        return {"scheduled": True}

    def recover_connection(self, now=None):
        if self.shutdown_requested.is_set():
            return
        realtime = now is None
        now = time.monotonic() if now is None else now
        if (
            not self.reconnect_enabled
            or not self.broker.disconnected.is_set()
            or not getattr(self.broker, "api", None)
        ):
            return
        if self.reconnect_due is None:
            self.recovery.invalidate_rejection_recoveries()
            if self.reconnect_resume is None:
                self.reconnect_resume = {
                    "owner": self.owner,
                    "selected": deepcopy(self.broker.selected),
                    "armed": self.live_armed,
                    "strategies": {
                        row["id"]: row
                        for row in self.store.strategies()
                        if row["status"] == "active"
                        and row["mode"] != "demo"
                        and row["owner"] == f"{row['mode']}:{self.owner}"
                    },
                }
                self.audit.emit(
                    "reconnect_resume_saved",
                    strategy_ids=list(self.reconnect_resume["strategies"]),
                    live_armed=self.live_armed,
                    orders_used=self.session_order_count,
                    orders_limit=self.session_order_limit,
                )
            else:
                # Retain blocked strategies and also capture monitors active before this new disconnect.
                self.reconnect_resume["strategies"].update(
                    {
                        row["id"]: row
                        for row in self.store.strategies()
                        if row["status"] == "active"
                        and row["mode"] != "demo"
                        and row["owner"] == f"{row['mode']}:{self.owner}"
                    }
                )
            self.live_armed = False
            self.generation += 1
            self.quotes.clear()
            self.market.invalidate()
            self.stage = "券商斷線；等待重連後自動查核並恢復原監控"
            for sid in self.reconnect_resume["strategies"]:
                state = self.recovery.states.setdefault(sid, {})
                if self.store.strategy(sid)["status"] == "active":
                    state["attempt"] = 0
                    state["origin"] = "connection"
                reason = "券商斷線；重連後自動查核並恢復監控"
                if state.get("origin") == "system":
                    reason = state["cause"] + "；券商斷線，等待重連後查核"
                self.fail(sid, reason)
                state.update(state="connection_wait", retry_at=None, retry_delay_seconds=None,
                             message="等待券商重連後查核")
                self.recovery.retry_due.pop(sid, None)
                self.recovery.log_retry(sid, "waiting_for_connection")
            self.reconnect_due = now + 1
            self.broker.status(
                phase="reconnect_wait",
                attempt=0,
                retry_at=utcnow().timestamp() + 1,
                message="等待指數退避重連",
            )
            self.recovery.publish()
        if now < self.reconnect_due:
            return
        self.reconnect_attempt += 1
        self.broker.status(phase="reconnecting", attempt=self.reconnect_attempt, retry_at=None)
        try:
            self.broker.reconnect()
        except Exception as exc:
            self.broker.disconnected.set()
            self.audit.emit("reconnect_failed", attempt=self.reconnect_attempt, error_type=type(exc).__name__)
            self.reconnect_due = (time.monotonic() if realtime else now) + min(
                300, 2 ** min(self.reconnect_attempt, 9)
            )
            self.broker.status(
                phase="reconnect_wait",
                message="重連未成功，等待下一次嘗試",
                attempt=self.reconnect_attempt,
                retry_at=utcnow().timestamp() + min(300, 2 ** min(self.reconnect_attempt, 9)),
            )
            return
        self.reconnect_due = None
        self.reconnect_attempt = 0
        if not self.owner or not self.broker.selected:
            self.reconnect_resume = None
            self.stage = "重連成功，請先選擇帳戶"
            self.broker.status(phase="select_account", attempt=0, retry_at=None, message=self.stage)
            return
        self.stage = "券商已重連；自動查核委託、成交與庫存"
        self.broker.status(phase="connected", attempt=0, retry_at=None, message=self.stage)
        # Broker login succeeded. Reconciliation errors must not restart login or replenish limits.
        self.recovery.resume_reconnected(self.reconnect_resume)

    def cmd_lookup(self, symbol, consumer="lookup"):
        import re

        symbol = symbol.strip().upper()
        if not re.fullmatch(r"[A-Z0-9./_-]{1,24}", symbol) or len(consumer) > 80:
            raise ValueError("商品代號格式不符")
        self.broker.require_selected()
        self.broker.contract(symbol)
        if consumer not in self.market_consumers and len(self.market_consumers) >= 32:
            raise ValueError("行情查詢視窗過多，請關閉不用的視窗")
        self.market_consumers[consumer] = (symbol, time.monotonic() + 90)
        if symbol in self.market.entries and self.market.entries[symbol]["status"] == "error":
            self.market.remove(symbol)
        self.update_market()
        return {"symbol": symbol, "generation": self.generation, "market": self.market.snapshot().get(symbol)}

    def cmd_market_watch(self, consumer, release=False):
        if release:
            self.market_consumers.pop(consumer, None)
        elif consumer in self.market_consumers:
            symbol, _ = self.market_consumers[consumer]
            self.market_consumers[consumer] = (symbol, time.monotonic() + 90)
        return {"watching": consumer in self.market_consumers}

    def update_market(self):
        now = time.monotonic()
        self.market_consumers = {k: v for k, v in self.market_consumers.items() if v[1] > now}
        symbols = {v[0] for v in self.market_consumers.values()}
        symbols.update(
            s["params"]["symbol"]
            for s in self.store.strategies()
            if s["status"] != "archived" and s["mode"] != "demo" and s["owner"] == f"{s['mode']}:{self.owner}"
        )
        self.market.sync(symbols)

    def release_market(self):
        try:
            self.market.close()
        except Exception as exc:
            self.audit.emit("market_cleanup_unconfirmed", error_type=type(exc).__name__)
        # The caller still must obtain broker logout confirmation.

    def cmd_logout(self, cancel=False):
        self.recovery.take_over(["*"], "logout")
        self.reconnect_resume = None
        for row in self.store.strategies():
            if (
                row["mode"] != "demo"
                and row["owner"] == f"{row['mode']}:{self.owner}"
                and row["status"] != "archived"
            ):
                self.cmd_stop(row["id"], cancel)
        if cancel and any(o for o in self.store.pending() if o["mode"] == "live"):
            raise ValueError("撤單尚未確認，保留會話供查核")
        self.live_armed = False
        self.reconnect_enabled = False
        self.release_market()
        self.broker.logout()
        self.market = MarketWatch(self.broker)
        self.market_consumers.clear()
        self.reconnect_due = None
        self.reconnect_attempt = 0
        self.owner = None
        self.generation += 1
        self.quotes.clear()
        self.stage = "已登出，未成交委託依選擇保留；離線展示仍可使用"
        return {"logged_out": True}

    def cmd_fee(self, order_id, amount, reason):
        self.store.set_fee(order_id, amount, reason)
        return {"updated": True}

    def cmd_opening_cost(self, strategy_id, amount, reason):
        self.store.set_opening_cost(strategy_id, amount, reason)
        return {"updated": True}

    def cmd_backup(self):
        self.startup.checkpoint_deals()
        return {"file": self.store.backup(self.store.path.parent / "backups")}

    def cmd_report(self, day=None):
        if day:
            date.fromisoformat(day)
        return {**self.store.report(day), "summary_version": self.store.report_summary()["version"]}

    def cmd_import_legacy(self, records, apply=False):
        if not isinstance(records, list) or len(records) > 15:
            raise ValueError("匯入需為最多15組策略的JSON陣列")
        preview = []
        for record in records:
            try:
                start = decimal(record["start_price"])
                p = StrategyInput(
                    name=str(record["strategy_name"]),
                    symbol=str(record["symbol"]),
                    mode="demo",
                    direction={
                        "雙邊買賣": "both",
                        "單邊買": "buy",
                        "單邊買進": "buy",
                        "單邊賣": "sell",
                        "單邊賣出": "sell",
                    }[record["strategy_type"]],
                    start_price=start,
                    gap=record["grid_gap"],
                    gap_unit="percent" if record.get("grid_gap_unit") == "%" else "amount",
                    quantity=int(record["order_qty"]),
                    min_inventory=0,
                    initial_inventory=0,
                    max_inventory=int(record["max_inventory"]),
                    lower_price=decimal(record.get("buy_lower") or 1) or decimal(1),
                    upper_price=decimal(record.get("sell_upper") or start * 2) or start * 2,
                    max_order_value=start * int(record["order_qty"]) * 2,
                    daily_buy_limit=start * int(record["max_inventory"]) * 2,
                    end_date=date.fromisoformat(record["end_date"].replace("/", "-")),
                )
                key = hashlib.sha256(
                    json.dumps(record, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest()
                exists = self.store.rows("SELECT id FROM strategies WHERE import_key=?", (key,))
                item = {
                    "name": p.name,
                    "params": p.model_dump(mode="json"),
                    "existing": bool(exists),
                    "note": "僅匯入離線參數；期初庫存不認領，金額界線為待核對建議",
                }
                if apply and not exists:
                    if len([s for s in self.store.strategies() if s["status"] != "archived"]) >= 15:
                        raise ValueError("策略數已達上限")
                    sid = self.store.add_strategy(p, "demo", key)
                    item["id"] = sid
                preview.append(item)
            except (KeyError, ValueError, TypeError):
                preview.append(
                    {
                        "name": str(record.get("strategy_name", "")) if isinstance(record, dict) else "",
                        "error": "格式不符或策略數已達上限，未匯入",
                    }
                )
        return {"rows": preview, "applied": apply}

    def cmd_shutdown(self, cancel=False):
        if not isinstance(cancel, bool):
            raise ValueError("請明確選擇是否嘗試撤單")
        self.live_armed = False
        self.recovery.take_over(["*"], "shutdown")
        self.reconnect_resume = None
        self.reconnect_enabled = False
        self.shutdown_phase("stopping")
        outcomes = {}
        to_stop = [
            row["id"] for row in self.store.strategies()
            if row["status"] == "active" or self.store.pending(row["id"])
        ]
        for sid in to_stop:
            self.cmd_stop(sid, False)
        if cancel:
            self.shutdown_phase("cancelling")
            for sid in to_stop:
                try:
                    result = self.cmd_stop(sid, True)
                    outcomes.update({o["order"]: o["result"] for o in result["orders"]})
                except Exception as exc:
                    reason = self.audit.redactor.text(str(exc))[:500]
                    for order in self.store.pending(sid):
                        outcomes[order["id"]] = "撤單未確認：" + reason
        unresolved = [
            {
                k: o[k]
                for k in (
                    "id",
                    "symbol",
                    "side",
                    "quantity",
                    "price",
                    "filled",
                    "status",
                    "broker_org",
                    "broker_id",
                )
            }
            | {
                "reason": outcomes.get(
                    o["id"], "撤單未確認，請至券商手動查核" if cancel else "依選擇保留委託，請至券商查核"
                )
            }
            for o in self.store.pending()
            if o["mode"] == "live"
        ]
        self.audit.emit("shutdown_pending_orders", cancel_requested=cancel, orders=unresolved)
        self.shutdown_phase("market_cleanup")
        self.release_market()
        self.shutdown_phase("logging_out")
        self.broker.logout()
        self.shutdown_phase("cleanup")
        self.audit.emit("shutdown_ready", logout_confirmed=True, unresolved_orders=unresolved)
        self.closing = True
        self.stage = "程式即將結束；歷史與帳本已保存"
        return {"shutdown": True, "logout_confirmed": True, "unresolved_orders": unresolved}

    def tick(self):
        if self.shutdown_requested.is_set():
            return
        poll_clock = getattr(self.broker, "poll_clock", None)
        if poll_clock is not None:
            poll_clock()
        clock = getattr(self.broker, "market_clock", None)
        self.audit.retry_pending()
        for row in self.store.strategies():
            if (
                row["status"] == "active"
                and date.fromisoformat(row["params"]["end_date"]) < self.market_reading(row["mode"])[0].astimezone(TW).date()
            ):
                self.cmd_stop(row["id"], False)
        if self.broker.disconnected.is_set() and getattr(self.broker, "api", None):
            self.recover_connection()
            return
        queried = self.recovery.retry()
        if self.owner:
            self.update_market()
        if self.shutdown_requested.is_set():
            return
        if not self.owner or (time.monotonic() - self.last_poll < 3 and not self.broker.dirty.is_set()):
            return
        dirty = self.broker.take_order_updates()
        self.last_poll = time.monotonic()
        active = [s for s in self.store.strategies() if s["status"] == "active" and s["mode"] != "demo"]
        watch_symbols = {s["params"]["symbol"] for s in active}
        paper_symbols = {
            s["params"]["symbol"] for s in active if s["owner"] == f"paper:{self.owner}"
        }
        paper_symbols.update(o["symbol"] for o in self.store.pending() if o["owner"] == f"paper:{self.owner}")
        watch_symbols.update(paper_symbols)
        for mode in ("paper", "live"):
            orders = self.store.orders() if mode == "live" and dirty else self.store.pending()
            if (any(o["owner"] == f"{mode}:{self.owner}" for o in orders)
                    or mode == "live" and self.startup.pending_ids(f"live:{self.owner}")):
                self.sync_reports(f"{mode}:{self.owner}", mode, paper_pending_only=mode == "paper", queried=queried)
        for symbol in watch_symbols:
            if self.shutdown_requested.is_set():
                return
            try:
                quote = self.broker.quote(symbol, self.generation)
            except SnapshotInterrupted:
                return
            except MemoryError as exc:
                for s in active:
                    if s["params"]["symbol"] == symbol:
                        self.recovery.system_error(s, exc, "quote_read")
                continue
            except Exception:
                for s in active:
                    if s["params"]["symbol"] == symbol:
                        self.quote_warning(s["id"], "行情暫不可用；保持監控，等待來源恢復")
                continue
            paper_completed = ()
            try:
                max_age = min(
                    (
                        s["params"]["quote_max_age"]
                        for s in self.store.strategies()
                        if s["params"]["symbol"] == symbol
                    ),
                    default=15,
                )
                now, _ = self.market_reading()
                if clock is not None:
                    clock.observe(symbol, quote.source_time, quote.received_time, max_age)
                if (symbol in paper_symbols and self.calendar.is_open(now)
                        and quote.fresh(now, max_age, tick=market_tick(self.broker))):
                    book_owner = f"paper:{self.owner}"
                    paper_completed = self.paper(book_owner).quote(symbol, quote.price, at=now)
                    self.save_book(book_owner)
                    self.sync_reports(book_owner, "paper", paper_pending_only=True)
            except AuditUnavailable:
                for s in active:
                    if s["params"]["symbol"] == symbol and s["mode"] == "paper" and self.store.pending(s["id"]):
                        self.fail(s["id"], "稽核寫入中斷且有未結委託意圖；請查核，不自動重送")
            except Exception as exc:
                for s in active:
                    if s["params"]["symbol"] == symbol and s["mode"] == "paper":
                        self.recovery.system_error(s, exc, "paper_matching")
            for s in active:
                if s["params"]["symbol"] != symbol or self.store.strategy(s["id"])["status"] != "active":
                    continue
                try:
                    self.on_quote(s["id"], s["revision"], quote, paper_completed=paper_completed)
                except AuditUnavailable:
                    # Keep monitoring when no intent exists; uncertain effects retain custody.
                    if self.store.pending(s["id"]):
                        self.fail(s["id"], "稽核寫入中斷且有未結委託意圖；請查核，不自動重送")
                except Exception as exc:
                    self.audit.emit(
                        "strategy_tick_error", strategy_id=s["id"],
                        phase="quote_evaluation", error_type=type(exc).__name__,
                    )
                    self.recovery.system_error(s, exc)

    def snapshot(self):
        audit_status = self.audit.status()
        strategies = self.store.strategies()
        ages = {}
        for s in strategies:
            if s["mode"] != "demo":
                symbol = s["params"]["symbol"]
                ages[symbol] = min(ages.get(symbol, 60), s["params"]["quote_max_age"])
        # Local calendar/session facts for read-only status explanations; no broker query.
        connected = bool(self.owner and not self.broker.disconnected.is_set())
        clock = getattr(self.broker, "market_clock", None)
        clock_status = clock.status() if clock is not None else None
        if connected and clock_status is None and getattr(self.broker, "_next_clock_attempt", 0):
            clock_status = {"state": "unavailable", "issue": "unavailable", "sources": 0}
        return {
            "audit_seq": audit_status["seq"],
            "audit_error": audit_status["error"],
            "ui_preferences": self.store.preferences(),
            "presentation_mode": next((r["presentation_mode"] for r in self.store.rows("SELECT presentation_mode FROM application_preferences WHERE id=1")), "desktop"),
            "live_preferences": self.store.live_preferences(self.owner),
            "position_adjustment_supported": True,
            "inventory_reduction_supported": True,
            "updated_at": utcnow().isoformat(),
            "stage": self.stage,
            "generation": self.generation,
            "broker_connected": connected,
            "market_open": self.calendar.is_open(self.market_reading()[0]) if connected else None,
            "market_clock": clock_status,
            "owner": self.owner,
            "accounts": self.broker.accounts,
            "selected": self.broker.selected,
            "live_available": self.live_armed
            and not self.broker.disconnected.is_set()
            and not self.audit.error,
            "live_limits": {
                "daily_buy_limit": str(self.account_limit) if self.account_limit else None,
                "orders_used": self.session_order_count,
                "orders_limit": self.session_order_limit,
            },
            "live_reason": "實單已啟用：僅已確認啟動的正式策略可送單"
            if self.live_armed
            else "實單未啟用：先登入、選帳，再明確確認本次實單；額外限制可選填",
            "strategies": strategies,
            "orders": self.store.display_orders(),
            "fills": self.store.recent_fills(),
            "history_version": self.store.db.total_changes,
            "drafts": [e for e in self.editor_library.entries() if e["kind"] == "draft"],
            "events": self.store.rows("SELECT * FROM events ORDER BY id DESC LIMIT 100"),
            "report": self.store.report_summary(),
            "quotes": deepcopy(self.quotes),
            "startup_limits": self.store.startup_limits(),
            "ledger": self.store.ledger_status(),
            "quote_warnings": deepcopy(self.quote_warnings),
            "market": self.market.snapshot(ages),
            "reconciliation": deepcopy(self.reconciliation),
            "recovery_status": self.recovery.snapshot(),
            "fault": self.fault,
            "closing": self.closing,
        }

    def close(self):
        try:
            if not self.closing:
                self.release_market()
                self.broker.logout()
        finally:
            if isinstance(self.broker, SuperPyBroker):
                self.broker.stop_clock()
            self.store.close()


for _name in [n for n in vars(Core) if n.startswith("cmd_")] + ["on_quote", "sync_reports", "fail"]:
    setattr(Core, _name, observed(getattr(Core, _name)))


class Service:
    """One actor owns trading, session changes and SQLite, and admits isolated market reads."""

    # Only a phase transition or measured SQLite progress can extend a slow startup.
    STARTUP_STEP_TIMEOUT = 90
    DEFAULT_STARTUP_TIMEOUT = 300

    def __init__(self, path, core_factory=Core, startup_timeout=DEFAULT_STARTUP_TIMEOUT):
        self.path = Path(path)
        self.agent = None
        self.lab_feed = DailyFeed(self)
        self.audit = Audit(self.path.parent / "logs")
        self.core_factory = core_factory
        self.commands = queue.Queue(maxsize=64)
        self.results = OrderedDict()
        self.seen = set()
        self.lock = threading.Lock()
        self.work_available = threading.Condition(self.lock)
        self.shutdown_requested = threading.Event()
        self.shutdown_request = None
        self.shutdown_progress = None
        self.shutdown_since = None
        self.active_sdk = None
        self.interrupt_snapshot = lambda: None
        self.force_scheduled = False
        self.state = {
            "stage": "初始化中",
            "strategies": [],
            "orders": [],
            "events": [],
            "report": {"rows": []},
        }
        self.stop_event = threading.Event()
        self.cleanup_complete = threading.Event()
        self.ready = threading.Event()
        self.error = None
        self.startup_timeout = startup_timeout
        self.startup_failure = None
        self._startup_progress = None
        self.thread = threading.Thread(target=self.run, name="grid-actor", daemon=True)

    def _mark_startup_phase(self, phase, *, sqlite_steps=0):
        with self.lock:
            previous, _, steps = self._startup_progress or (None, None, 0)
            if previous != phase or (phase == "snapshot_index" and sqlite_steps > steps):
                self._startup_progress = (phase, time.monotonic(), sqlite_steps)
        return self.stop_event.is_set()

    def start(self):
        wait_for = min(self.STARTUP_STEP_TIMEOUT, self.startup_timeout)
        self.audit.emit("actor_initializing", timeout_seconds=self.startup_timeout, step_timeout_seconds=wait_for)
        started = time.monotonic()
        deadline = started + self.startup_timeout
        self.thread.start()
        while not self.ready.wait(wait_for):
            with self.lock:
                phase, since, _ = self._startup_progress or (None, started, 0)
            step_deadline = since + self.STARTUP_STEP_TIMEOUT
            wait_for = min(step_deadline, deadline) - time.monotonic()
            if wait_for > 0:
                continue
            if self.ready.is_set():
                break
            self.stop_event.set()
            self.startup_failure = {
                "stage": "actor_initialization",
                "reason": "timeout",
                "timeout_seconds": self.startup_timeout if deadline <= step_deadline else self.STARTUP_STEP_TIMEOUT,
            }
            if phase is not None:
                self.startup_failure.update(phase=phase, limit="total" if deadline <= step_deadline else "phase")
            self.audit.emit("startup_failed", **self.startup_failure)
            raise TimeoutError("工作台初始化逾時，請查看初始化階段紀錄")
        if self.error:
            self.startup_failure = {
                "stage": "actor_initialization",
                "reason": "actor_error",
                "error_type": type(self.error).__name__,
            }
            self.audit.emit("startup_failed", **self.startup_failure)
            raise RuntimeError("工作台初始化失敗，請檢查 DB 與環境") from self.error

    def submit(self, action, payload, request_id):
        if len(request_id) > 80 or not request_id:
            raise ValueError("缺少操作識別")
        with self.work_available:
            if action == "shutdown" and self.shutdown_request:
                return self.shutdown_request[0]
            if request_id in self.results:
                if action == "shutdown" or self.results[request_id].get("action") not in (None, action):
                    raise ValueError("操作識別已用於另一項操作")
                return request_id
            if request_id in self.seen:
                raise ValueError("操作紀錄已過期；請查核結果，不可重送")
            if self.error or not self.thread.is_alive():
                raise ValueError("背景服務未運作，請保留資料並重新啟動")
            if self.stop_event.is_set() or self.shutdown_requested.is_set() or self.state.get("closing"):
                raise ValueError("程式正在關閉")
            if action == "shutdown":
                cancel = payload.get("cancel", False)
                if not isinstance(cancel, bool) or payload.keys() - {"cancel"}:
                    raise ValueError("請明確選擇是否嘗試撤單")
                self.shutdown_request = (request_id, cancel)
                self.shutdown_since = time.monotonic()
                self.shutdown_requested.set()
                self._shutdown_phase("accepted")
                self.results[request_id] = {"id": request_id, "status": "queued", "action": action}
                self.seen.add(request_id)
                self.interrupt_snapshot()
                self.work_available.notify()
                return request_id
            if self.commands.full():
                raise ValueError("命令佇列已滿，請稍後查核")
            self.results[request_id] = {"id": request_id, "status": "queued", "action": action}
            self.seen.add(request_id)
            self.results[request_id]["recovery_targets"] = Recovery.manual_targets(
                action, payload, self.state.get("orders", [])
            )
            self.commands.put_nowait((request_id, action, payload))
            self.work_available.notify()
        return request_id

    def _shutdown_phase(self, phase):
        self.shutdown_progress = {
            "phase": phase, "since": utcnow().isoformat(),
            "id": self.shutdown_request[0], "cancel": self.shutdown_request[1],
        }

    def set_shutdown_phase(self, phase):
        with self.lock:
            if self.shutdown_request:
                self._shutdown_phase(phase)

    def set_sdk_operation(self, operation):
        with self.lock:
            self.active_sdk = operation

    @contextmanager
    def dispatch_guard(self, action):
        with self.lock:
            if self.stop_event.is_set():
                raise ShutdownBeforeDispatch("程式正在關閉；本機未送出")
            if self.shutdown_requested.is_set():
                cid, cancel = self.shutdown_request
                if action != "cancel" or not cancel or COMMAND.get() != cid:
                    raise ShutdownBeforeDispatch("關閉已受理；本機未送出")
            yield

    def authorize_dispatch(self, action):
        with self.dispatch_guard(action):
            pass

    def _progress_snapshot(self):
        if self.shutdown_progress is None:
            return None
        progress = {**self.shutdown_progress, "sdk_operation": self.active_sdk}
        progress["force_available"] = self._force_available()
        return progress

    def _force_available(self):
        return bool(
            self.error or (self.ready.is_set() and not self.thread.is_alive()
                           and not self.cleanup_complete.is_set())
            or (self.shutdown_request and (
                self.results[self.shutdown_request[0]]["status"] == "error"
                or (not self.cleanup_complete.is_set() and time.monotonic() - self.shutdown_since >= 15)
            ))
        )

    def schedule_force_shutdown(self):
        with self.lock:
            if self.force_scheduled:
                return False
            if not self._force_available():
                raise ValueError("請先等待正常關閉，或查核目前錯誤")
            self.force_scheduled = True
            return True

    def get_state(self):
        with self.lock:
            state = deepcopy(self.state)
            if self.shutdown_requested.is_set():
                state.update(live_available=False, shutdown_progress=self._progress_snapshot())
            state["force_shutdown_available"] = self._force_available()
            return state

    @contextmanager
    def recovery_guard(self, sid):
        # Submission and automatic activation share this lock. No SDK call runs under it.
        with self.lock:
            allowed = not self.shutdown_requested.is_set() and not any(
                row["status"] in {"queued", "running"}
                and ("*" in row.get("recovery_targets", []) or sid in row.get("recovery_targets", []))
                for row in self.results.values()
            )
            yield allowed

    def get_result(self, cid):
        with self.lock:
            result = deepcopy(self.results.get(cid))
            if result and self.shutdown_request and cid == self.shutdown_request[0]:
                result["shutdown_progress"] = self._progress_snapshot()
            return result

    def next_command(self):
        with self.work_available:
            def shutdown_queued():
                return (self.shutdown_request
                        and self.results[self.shutdown_request[0]]["status"] == "queued")

            self.work_available.wait_for(
                lambda: self.stop_event.is_set() or shutdown_queued() or not self.commands.empty(),
                timeout=0.25,
            )
            if self.stop_event.is_set():
                return None, None, None
            if shutdown_queued():
                cid, cancel = self.shutdown_request
                action, payload = "shutdown", {"cancel": cancel}
                self._shutdown_phase("stopping")
            else:
                try:
                    cid, action, payload = self.commands.get_nowait()
                except queue.Empty:
                    return None, None, None
            self.results[cid]["status"] = "running"
            self.state["stage"] = "處理中：" + action
            return cid, action, payload

    def publish_core(self, core):
        state = core.snapshot()
        with self.lock:
            self.state = state

    def run(self):
        core = None
        shutdown_result = None
        initialized_at = time.monotonic()
        try:
            core = (
                Core(self.path, audit=self.audit, startup_progress=self._mark_startup_phase)
                if self.core_factory is Core
                else self.core_factory(self.path)
            )
            if self.stop_event.is_set():
                return
            core.audit = self.audit
            core.broker.audit = self.audit
            core.store.audit = self.audit
            core.shutdown_requested = self.shutdown_requested
            core.shutdown_phase = self.set_shutdown_phase
            core.authorize_dispatch = self.authorize_dispatch
            if isinstance(core.broker, SuperPyBroker):
                self.interrupt_snapshot = core.broker.snapshot_transport.interrupt
                core.broker.sdk_operation = self.set_sdk_operation
                core.broker.authorize_dispatch = self.authorize_dispatch
                core.broker.dispatch_guard = self.dispatch_guard
            core.recovery.start_guard = self.recovery_guard
            core.recovery.publish = lambda: self.publish_core(core)
            self.state = core.snapshot()
            self.audit.emit("actor_ready", elapsed_seconds=round(time.monotonic() - initialized_at, 3))
            self.ready.set()
            while not self.stop_event.is_set():
                cid, action, payload = self.next_command()
                if cid:
                    account_desk = self.agent if action in {"shutdown", "logout", "select_account", "login"} else None
                    context = COMMAND.set(cid)
                    # Keep receipt writes on the actor, outside the admission lock.
                    self.audit.emit("command_received", action=action)
                    if action == "shutdown":
                        self._retire_commands(cid, retire_running=False)
                    self.audit.emit("command_started", action=action)
                    try:
                        if action == "_lab_daily":
                            value = self.lab_feed.dispatch(core, **payload)
                        elif action == "_agent" and self.agent:
                            value = self.agent.execute(core, **payload)
                        else:
                            if account_desk and (core.owner or action in {"shutdown", "logout"}):
                                account_desk.close()
                            value = core.handle(action, payload)
                        result = {"id": cid, "status": "done", "result": value}
                    except Exception as exc:
                        # Never expose vendor exception payloads or submitted credentials.
                        message = (
                            str(exc)
                            if isinstance(exc, ValueError) and action != "login"
                            else "操作未完成；請檢查狀態並核對，不要重送交易"
                        )
                        if action == "login":
                            message = "登入未完成；請核對 API 資格、憑證與帳密"
                        result = {
                            "id": cid,
                            "status": "error",
                            "message": self.audit.redactor.text(message)[:500],
                        }
                    finally:
                        payload.clear()
                    self.audit.emit(
                        "command_finished",
                        action=action,
                        status=result["status"],
                        result=None if action == "_agent" else result.get("result"),
                        message=result.get("message"),
                    )
                    COMMAND.reset(context)
                    # A completed command and its state are one publication. Background
                    # SDK work may block; it must not leave readers with pre-command state.
                    command_state = core.snapshot()
                    # Never hold the desk lock over a broker call. Publish the first
                    # account binding and its state together, before exposing success.
                    with account_desk.lock if account_desk else nullcontext(), self.lock:
                        if account_desk:
                            account_desk.account_changed(action, command_state, result["status"] == "done")
                        self.state = command_state
                        if core.closing and result.get("result", {}).get("shutdown"):
                            # Publish terminal success only after DB/SDK cleanup below.
                            shutdown_result = (cid, result)
                        else:
                            self.results[cid] = result
                        while len(self.results) > 500:
                            self.results.popitem(last=False)
                    if core.closing:
                        break  # No queued trading command may run after shutdown.
                try:
                    if self.shutdown_requested.is_set() or self.stop_event.is_set():
                        continue
                    core.tick()
                    state = core.snapshot()
                    with self.lock:
                        self.state = state
                except Exception as exc:
                    self.audit.emit("actor_tick_error", error_type=type(exc).__name__)
                    core.fault = "帳本或背景處理異常；暫停新效果，請保留資料並檢查"
                    for s in core.store.strategies():
                        if s["status"] == "active":
                            core.fail(s["id"], core.fault)
                    with self.lock:
                        self.state["fault"] = core.fault
        except BaseException as exc:
            self._publish_failure(exc)
            self.audit.emit("actor_failed", error_type=type(exc).__name__)
            self.ready.set()
        finally:
            self._retire_commands(shutdown_result[0] if shutdown_result else None)
            cleanup_ok = False
            if shutdown_result:
                self.set_shutdown_phase("cleanup")
            try:
                if core:
                    core.close()
            except BaseException as exc:
                self._publish_failure(exc)
                self.audit.emit("actor_cleanup_failed", error_type=type(exc).__name__)
            else:
                # A factory that never returned a Core cannot attest to its partial resources.
                cleanup_ok = core is not None or self.error is None
            if shutdown_result:
                cid, result = shutdown_result
                if not cleanup_ok:
                    result = {
                        "id": cid,
                        "status": "error",
                        "message": "登出後的帳本／背景清理尚未完成；請保留資料並查核，不要重送交易",
                    }
            self.audit.emit("actor_stopped", cleanup_complete=cleanup_ok)
            if cleanup_ok:
                self.cleanup_complete.set()
            if shutdown_result:
                with self.lock:
                    self.results[cid] = result
                    self._shutdown_phase("done" if cleanup_ok else "cleanup_failed")

    def _publish_failure(self, exc):
        self.error = exc
        with self.lock:
            self.state["fault"] = "背景服務已停止；請保留資料並核對操作結果，不要重送交易"
            self.state["stage"] = "背景服務已停止，等待人工查核"

    def _retire_commands(self, shutdown_id=None, *, retire_running=True):
        # Every actor exit retires admitted work, including failures before a
        # completed command could publish its snapshot. Never infer no effect
        # for a command that had already started.
        retired = []
        while True:
            try:
                queued_id, action, payload = self.commands.get_nowait()
            except queue.Empty:
                break
            payload.clear()
            with self.lock:
                self.results[queued_id] = {
                    "id": queued_id,
                    "status": "error",
                    "outcome": "not_executed",
                    "message": "程式已停止接收操作；此排隊命令未執行",
                }
            retired.append({"command_id": queued_id, "action": action})
        if retired:
            # Record skipped commands together so shutdown does not sync once per item.
            self.audit.emit(
                "commands_canceled_by_shutdown" if shutdown_id is not None else "commands_canceled_by_actor_stop",
                commands=retired,
            )
        if not retire_running:
            return
        with self.lock:
            interrupted = [pending_id for pending_id, row in self.results.items()
                           if row["status"] == "running" and (shutdown_id is None or pending_id != shutdown_id)]
            for pending_id in interrupted:
                self.results[pending_id] = {
                    "id": pending_id,
                    "status": "error",
                    "outcome": "unknown",
                    "message": "背景服務中斷，操作結果未確認；請核對帳本與券商，不要重送交易",
                }
        for pending_id in interrupted:
            self.audit.emit("command_outcome_unknown", command_id=pending_id)

    def close(self):
        with self.work_available:
            self.stop_event.set()
            self.interrupt_snapshot()
            self.work_available.notify_all()
        self.thread.join(timeout=10)
        if self.thread.is_alive():
            raise RuntimeError("SDK 尚未返回；不可宣稱已安全關閉")
