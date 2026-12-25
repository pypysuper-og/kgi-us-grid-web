"""Grid-specific MCP queries and finite, version-bound plans. Runs on the trading actor."""

from dataclasses import dataclass, field
import time
import uuid

from .agent_tools import Refused, required, require
from .inventory_handoff import InventoryHandoff
from .models import StrategyInput, TW, decimal, utcnow
from .position_adjustment import PositionAdjustment
from .recovery import digest
from .simulation_exit import SimulationExit


def select(row, *keys):
    return {key: row[key] for key in keys if key in row}


def outside():
    raise Refused("OUT_OF_SCOPE", "不在本次開放的商品、網格或帳戶範圍內。")


def stale():
    raise Refused("STALE_PLAN", "網格、帳戶或操作條件已變更，請重新預覽。")


@dataclass
class Item:
    op: object
    review: bool
    details: dict
    witness: str
    worker: object = None
    proof: dict = field(default_factory=dict)
    until: float | None = field(default_factory=lambda: time.monotonic() + 180)
    status: str = "not_started"
    steps: list = field(default_factory=list)
    outcome: dict = field(default_factory=dict)
    check: dict = field(default_factory=dict)

    def result(self):
        data = {"action": self.op.action, "status": self.status, "steps": list(self.steps), **self.outcome}
        if self.check:
            data["reconciliation"] = dict(self.check)
        return data


LIVE_STAGES = {
    "live_settings": ("owner", "請本人在工作台確認實單設定，尚未啟動。"),
    "ready_to_check": ("owner", "請本人從 AI 入口繼續對帳，尚未啟動。"),
    "checking": ("workbench", "工作台正在查核庫存、委託與成交，尚未啟動。"),
    "discrepancy": ("owner", "請本人核對差異後重新查核。整批尚未啟動。"),
    "final_confirmation": ("owner", "查核一致，等待本人在工作台最終確認，尚未啟動。"),
    "rechecking": ("workbench", "本人已確認，工作台正在重新查核整批，請勿重送。"),
}


@dataclass
class Plan:
    items: list[Item]
    policy: int
    objective: str
    until: float | None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "preview"
    request_id: str = ""
    error: dict = field(default_factory=dict)
    submitted_at: str | None = None
    stage: str = ""
    live_group: tuple = ()
    live_check: tuple | None = None
    owner_reply: dict | None = field(default=None, repr=False)
    attempt: int = 0
    stage_at: str | None = None
    report_step: str = ""
    waiting_code: str = ""
    replaces: list = field(default_factory=list)
    notices: set = field(default_factory=set)

    def enter_stage(self, stage):
        self.owner_reply = None
        if stage == "checking":
            self.attempt += 1
        self.stage = stage
        self.stage_at = utcnow().isoformat()
        self.report_step = "contracts" if stage in ("checking", "rechecking") else ""
        self.notices.clear()

    def progress(self):
        return {"stage": self.stage or "owner_review", "stage_at": self.stage_at or self.submitted_at,
                "attempt": self.attempt, "report_step": self.report_step or None}

    def wait_for_owner(self):
        # The preview was submitted while valid. Human time never extends the
        # underlying access grant or substitutes for a fresh execution check.
        self.until = None
        for item in self.items:
            item.until = None
        self.status = "pending"
        self.submitted_at = utcnow().isoformat()

    def targets(self):
        ids = {getattr(i.op, attr) for i in self.items
               for attr in ("strategy_id", "target_id", "entry_id") if getattr(i.op, attr, None)}
        return ids | {i.details["strategy_id"] for i in self.items if i.details.get("strategy_id")}

    @property
    def review(self):
        return len(self.items) > 1 or self.items[0].review

    @property
    def expired(self):
        return self.status == "expired" or (
            self.status == "preview" and self.until is not None and time.monotonic() >= self.until
        )

    @property
    def action(self):
        return "batch" if len(self.items) > 1 else self.items[0].op.action

    def result(self):
        if len(self.items) == 1:
            result = self.items[0].result()
        else:
            result = {"items": [dict(item.result(), item=i) for i, item in enumerate(self.items, 1)],
                      "completed": sum(x.status == "completed" for x in self.items)}
        needs_review = self.review and self.status in ("preview", "pending", "awaiting_live_confirmation")
        result.update(plan_id=self.id, action=self.action, status=self.status, needs_review=needs_review)
        result.update(self.error)
        if self.submitted_at:
            result["submitted_at"] = self.submitted_at
        if self.status in ("pending", "awaiting_live_confirmation"):
            stage = self.stage or "owner_review"
            actor, message = LIVE_STAGES.get(stage, ("owner", "請本人在工作台 AI 入口核准或拒絕。"))
            result.update(**self.progress(), next_actor=actor, review_expires_at=None, needs_review=actor == "owner")
            if self.waiting_code:
                result["waiting_reason"] = self.waiting_code
            result["feedback"] = {
                "action": "wait_for_owner" if actor == "owner" else "wait_for_workbench",
                "tool": "operation.status", "arguments": {"plan_id": self.id},
                "message": message + " 回報計畫編號後暫停，不輪詢、不重送。等使用者通知，再查原單與實際結果。",
            }
        elif self.status in ("rejected", "superseded"):
            result["feedback"] = {"action": "stop", "message": "已拒絕或由新版取代，請勿執行或重送此計畫。"}
        elif self.status in ("partial", "unknown"):
            result["feedback"] = {"action": "check_workbench", "message": "請核對已完成步驟，勿重送整份計畫。"}
        return result

    def selected(self, final):
        return [i for i in self.items if not final or i.status == "awaiting_live_confirmation"]

    def card(self):
        items = self.selected(self.status == "awaiting_live_confirmation")
        return {"plan_id": self.id, "action": self.action, "status": self.status, "objective": self.objective,
                "submitted_at": self.submitted_at, **self.progress(),
                "group": list(self.live_group), "replaces": self.replaces, "waiting_reason": self.waiting_code,
                "items": [{"action": i.op.action, "details": dict(i.details),
                           "reconciliation": dict(i.check)} for i in items]}


class GridActions:
    """An actor-side view of a single connection. No raw snapshots leave this boundary."""

    def __init__(self, core, ticket):
        self.core, self.ticket = core, ticket
        self.access = ticket.access
        self.mode = self.access.mode
        self.owner = "demo" if self.mode == "demo" else f"{self.mode}:{core.owner}"

    def visible(self, row):
        a = self.access
        return (row["owner"] == self.owner and row["mode"] == self.mode
                and (not a.symbols or row["params"]["symbol"] in a.symbols)
                and (a.strategy_ids is None or row["id"] in a.strategy_ids or row["id"] in self.ticket.created))

    def check_params(self, params):
        if params.mode != self.mode or (self.access.symbols and params.symbol not in self.access.symbols):
            outside()

    def row(self, sid, revision=None):
        row = self.core.store.strategy(sid)
        if not row or not self.visible(row):
            outside()
        if revision is not None and row["revision"] != revision:
            stale()
        return row

    def public_params(self, params):
        result = dict(params)
        if "positions" not in self.access.capabilities:
            result.pop("initial_inventory", None)
            result.pop("opening_confirmed", None)
        if "cost" not in self.access.capabilities:
            result.pop("initial_cost", None)
        return result

    def describe(self, row):
        info = {**select(row, "id", "mode", "status", "revision", "reconciled", "anchor"),
                **select(row["params"], "name", "symbol"), "pending_count": len(self.core.store.pending(row["id"]))}
        if (row["status"] == "paused" and {"read", "positions"}.issubset(self.access.capabilities)
                and self.core.store.startup_guard(row["id"]).get("review")):
            info.update(startup_review_required=True, next_step="請本人在工作台核對啟動跨格試算，尚未送出首筆。")
        return info

    def draft(self, key):
        try:
            entry = self.core.editor_library.get(key)
        except ValueError:
            outside()
        params = entry["data"].get("params", {})
        # The shared editor library is not owned by an account. Expose only
        # drafts written through this connection or eligible offline drafts.
        if (entry["kind"] != "draft" or not params.get("symbol")
                or params.get("mode") != self.mode
                or (self.access.symbols and params["symbol"] not in self.access.symbols)
                or ((self.mode != "demo" or self.access.strategy_ids is not None)
                    and key not in self.ticket.drafts)):
            outside()
        return entry

    def query(self, name, args):
        c, a = self.core, self.access
        if name == "grid.preview":
            require(a, "read")
            self.check_params(args.params)
            return c.cmd_preview(args.params.model_dump(mode="json"))
        if name == "grid.list":
            require(a, "read")
            return {"grids": [self.describe(r) for r in c.store.strategies() if self.visible(r)]}
        if name in ("draft.list", "draft.get"):
            require(a, "draft")
            if name == "draft.get":
                entry = self.draft(args.entry_id)
                return {**select(entry, "id", "title", "revision"),
                        "params": self.public_params(entry["data"]["params"])}
            result = []
            for entry in c.editor_library.entries():
                if entry["kind"] == "draft":
                    try:
                        self.draft(entry["id"])
                    except Refused:
                        continue
                    result.append(select(entry, "id", "title", "revision"))
            return {"drafts": result}
        require(a, {"grid.get": "read", "grid.fills": "history", "position.summary": "positions"}[name])
        row = self.row(args.strategy_id)
        if name == "grid.get":
            return {**self.describe(row), "params": self.public_params(row["params"])}
        if name == "grid.fills":
            history = c.store.history(args.strategy_id, "fills", limit=args.limit)
            return {"fills": [select(fill, "side", "time", "quantity", "value", "limit_price")
                              for fill in history["rows"]]}
        position = c.store.position(args.strategy_id)
        result = select(position, "quantity")
        if "cost" in a.capabilities:
            result.update(select(position, "cost", "realized"))
        return {"strategy_id": args.strategy_id, "symbol": row["params"]["symbol"], **result}

    def witness(self, op):
        c = self.core
        proof = []
        for attr, rev in (("strategy_id", "revision"), ("target_id", "target_revision")):
            sid = getattr(op, attr, None)
            if sid:
                row = self.row(sid, getattr(op, rev))
                # The workbench's manual commands take over recovery. A proposal
                # must not cancel a scheduled resume, even during its preview.
                if op.action != "stop" and c.reconnect_resume and sid in c.reconnect_resume["strategies"]:
                    raise ValueError("請先在工作台處理此網格的自動恢復")
                proof.append([row, c.store.position(sid), c.store.pending(sid)])
        if op.action == "delete_draft":
            entry = self.draft(op.entry_id)
            if entry["revision"] != op.revision:
                stale()
            proof.append(entry)
        if self.mode == "live":
            proof.append([c.live_armed, c.account_limit, c.session_order_limit, c.session_order_count])
        return digest(proof)

    def validate_set(self, ops):
        # Check the entire scope before accessing a broker or applying the first
        # change. Never assume the first item can authorize another item.
        seen = set()
        creates = len(self.ticket.created)
        slots = 15 - sum(s["status"] != "archived" for s in self.core.store.strategies())
        for index, op in enumerate(ops, 1):
            require(self.access, *required(op, self.mode))
            if op.action == "create":
                creates += 1
                if creates > self.access.new_limit:
                    raise Refused("NEW_LIMIT", "整份計畫超過本次新增網格上限。", item=index)
            if op.action in ("create", "restore"):
                slots -= 1
                if slots < 0:
                    raise Refused("GRID_LIMIT", "計畫會超過 15 組有效策略，請先調整計畫。", item=index)
            elif op.action in ("archive", "merge", "simulation_exit"):
                slots += 1
            for attr in ("strategy_id", "target_id", "entry_id"):
                key = getattr(op, attr, None)
                if key is None:
                    continue
                target = ("draft" if attr == "entry_id" else "grid", key)
                if target in seen:
                    raise Refused("PLAN_CONFLICT", "同一網格或草稿重複出現。請整併成一項，編輯可附 pause_first 和 start。", item=index)
                seen.add(target)

    def compose(self, args):
        ops = args.operations or [args.operation]
        self.validate_set(ops)
        items, questions = [], []
        for index, op in enumerate(ops, 1):
            try:
                self.ticket.check(self.core, *required(op, self.mode))
                item = self.preview(op)
            except Refused as exc:
                exc.body["item"] = index
                raise
            except ValueError as exc:
                # Model errors may contain submitted data. Let the caller
                # sanitize those; never echo a raw model error to the Agent.
                if type(exc) is ValueError:
                    raise ValueError(f"第 {index} 項：{exc}") from None
                raise
            items.append(item)
            question = item.details.pop("question", None)
            if question:
                question.update(item=index, action=op.action)
                questions.append(question)
        if questions:
            # No plan identifier or executable state until every choice is known.
            return {"status": "needs_input", "feedback": {"action": "ask_user", "questions": questions,
                    "message": "請集中詢問使用者，等答覆後依選擇修改原項目，再重新預覽整份計畫。不要猜測或自行核准。",
                    "resume": "plan.preview"}}
        return Plan(items, self.ticket.revision, args.objective.strip(), min(i.until for i in items))


    def preview(self, op):
        c, a, action = self.core, self.access, op.action
        require(a, *required(op, self.mode))
        witness = self.witness(op)
        details, proof, worker = {"mode": self.mode}, {}, None
        row = self.row(op.strategy_id, op.revision) if hasattr(op, "strategy_id") else None
        review = (action not in ("create", "edit", "save_draft", "start", "stop")
                  or (self.mode == "live" and action != "save_draft")
                  or getattr(op, "cancel", False) or getattr(op, "reset_anchor", False)
                  or getattr(op, "pause_first", False))
        if row:
            details.update(grid=self.describe(row), before=row["params"],
                           quantity=c.store.position(row["id"])["quantity"])
            if (row["status"] == "archived") != (action == "restore"):
                raise ValueError("封存狀態不符，請重新查詢網格")
            if action not in ("stop", "restore") and details["grid"]["pending_count"]:
                raise ValueError("請先處理在途或未確認的委託，再重新規劃")
            if action != "stop" and row["status"] == "active":
                if action != "edit" or "stop" not in a.capabilities:
                    raise ValueError("請先停止監控")
                if not op.pause_first:
                    details["question"] = {"prompt": "這組網格正在監控。要先暫停再修改，還是維持原狀？",
                        "options": [{"label": "暫停再修改", "patch": {"pause_first": True}},
                                    {"label": "維持原狀", "action": "omit"}]}
                else:
                    details["pause_first"] = True
        if action in ("create", "save_draft", "edit"):
            if action == "edit":
                if op.params.keys() & {"mode", "symbol", "initial_inventory", "initial_cost", "opening_confirmed"}:
                    raise ValueError("不能修改商品、模式或期初帳")
                params = StrategyInput.model_validate({**row["params"], **op.params})
                qty = details["quantity"]
                if qty < params.min_inventory or (params.max_inventory is not None and qty > params.max_inventory):
                    raise ValueError("新界線不涵蓋目前部位")
                details["reset_anchor"] = op.reset_anchor
            else:
                params = op.params
                if action == "create" and len(self.ticket.created) >= a.new_limit:
                    raise Refused("NEW_LIMIT", "已達本次新增網格上限。")
                if params.initial_inventory:
                    review = True
            self.check_params(params)
            details["after"] = params.model_dump(mode="json")
            layout = c.cmd_preview(details["after"], row["id"] if row else None,
                                   row["revision"] if row else None, getattr(op, "reset_anchor", False))
            details.update(anchor=layout["anchor"], totals=layout["totals"], startup=layout["startup"])
            if (action == "edit" and self.mode == "live" and "reset_anchor" not in op.model_fields_set
                    and "question" not in details and "reset" in a.capabilities
                    and decimal(row["anchor"]) != params.start_price
                    and any(k in op.params for k in ("start_price", "gap", "gap_unit", "lower_price", "upper_price"))):
                question = {"prompt": "起始價與目前錨點不同。請比較啟動跨格股數，由本人選擇錨點。",
                            "options": [{"label": "保留目前錨點", "patch": {"reset_anchor": False}},
                                        {"label": "重設為新起始價", "patch": {"reset_anchor": True}}]}
                if {"read", "positions"}.issubset(a.capabilities):
                    question["startup"] = layout["startup"]
                details["question"] = question
        if action == "delete_draft":
            details["draft"] = select(self.draft(op.entry_id), "title", "id", "revision")
        if action == "archive" and details["quantity"]:
            raise ValueError("仍有部位，請先完成交接或結束模擬")
        if action == "stop":
            if op.cancel is None and details["grid"]["pending_count"]:
                options = [{"label": "保留未成交單", "patch": {"cancel": False}}]
                if "cancel" in a.capabilities:
                    options.append({"label": "嘗試撤銷未成交單", "patch": {"cancel": True}})
                options.append({"label": "先不停止", "action": "omit"})
                details["question"] = {"prompt": "停止監控後，原有未成交單要怎麼處理？", "options": options}
            details["cancel"] = bool(op.cancel)
        if action in ("handoff", "merge", "simulation_exit", "reduce", "record_trades"):
            # Each proposal owns its preview. Never replace an editor's open preview.
            if action in ("handoff", "merge"):
                worker = InventoryHandoff(c, archive_source=action == "merge")
                args = {"source_id": op.strategy_id, "target_id": op.target_id,
                        "replace_duplicate": op.replace_duplicate, "combine_positions": op.combine_positions}
            elif action == "simulation_exit":
                worker = SimulationExit(c)
                args = {"strategy_id": op.strategy_id}
            else:
                if (action == "record_trades") != bool(op.trades):
                    raise ValueError("補登須提供成交明細，調減不能附成交")
                if action == "reduce" and op.keep_unallocated is not None:
                    raise ValueError("調減部位不能同時指定保留未分配股數")
                if c.reconnect_resume:
                    raise ValueError("請先在工作台處理自動恢復")
                worker = PositionAdjustment(c)
                args = {"strategy_id": op.strategy_id, "align": action == "reduce",
                        "trades": [t.model_dump(mode="json") for t in op.trades] if op.trades else None}
            view = worker.command(**args)
            if view.get("kind") == "choose":
                details["question"] = {
                    "prompt": "接管網格有同股數的期初。是兩筆獨立部位，還是同一批持股重複登記？",
                    "options": [{"label": "獨立部位，加總股數與成本", "patch": {"combine_positions": True}},
                                {"label": "同一批，僅更正重複期初", "patch": {"replace_duplicate": True}},
                                {"label": "暫不交接", "action": "omit"}]}
                return Item(op, review, details, witness)
            if view.get("can_apply") is False:
                raise ValueError(view["blocker"])
            proof = {**args, **select(view, "version", "operation_id"), "confirm": True}
            if action == "record_trades":
                remainder = view["unallocated"]
                if op.keep_unallocated is not None and (
                        op.keep_unallocated != remainder or a.strategy_ids is not None):
                    stale()
                if not view["position_listed"]:
                    details["acknowledgement"] = "庫存報表未列出此商品。我已另行確認全部賣出，券商持股為零。"
                elif remainder:
                    details["acknowledgement"] = f"補登後仍有 {remainder} 股未分配，核准將保留這些股數。"
                    # An account-wide difference would leak other grids' holdings
                    # when access is restricted. Only the owner sees it then.
                    if op.keep_unallocated is None and a.strategy_ids is None:
                        details["question"] = {
                            "prompt": f"補登後仍有 {remainder} 股未分配。要保留、修正成交明細，還是取消這項補登？",
                            "options": [{"label": "保留未分配", "patch": {"keep_unallocated": remainder}},
                                        {"label": "修正實際成交明細", "action": "revise"},
                                        {"label": "取消這項補登", "action": "omit"}]}
            details["change"] = select(view, "source", "target", "replace_duplicate", "source_after", "kind",
                                       "source_status_after", "target_status_after", "reset_anchor", "realized_policy",
                                       "cost_currency", "allocated_before", "allocated_after",
                                       "target_after", "target_cost_after", "quantity", "quantity_after",
                                       "before", "after", "trades", "unallocated", "broker_quantity",
                                       "reduction", "book_before", "book_after", "position_listed")
        if action == "start" or getattr(op, "start", False):
            params = StrategyInput.model_validate(details.get("after") or details["before"])
            if params.end_date < c.market_reading(self.mode)[0].astimezone(TW).date():
                raise ValueError("策略已超過台灣停止日期")
            details["start"] = True
            if action == "start":
                details["startup"] = c.startup.comparison(params, row, details["quantity"])
            if self.mode == "live":
                details["limits"] = {"armed": c.live_armed,
                                     "daily_buy_limit": str(c.account_limit) if c.account_limit else None,
                                     "remaining": None if c.session_order_limit is None
                                     else c.session_order_limit - c.session_order_count}
        return Item(op, review, details, witness, worker, proof)

    def public_preview(self, plan):
        result = plan.result()
        result["expires_seconds"] = max(0, int(plan.until - time.monotonic()))
        for index, item in enumerate(plan.items):
            target = result["items"][index] if "items" in result else result
            self.describe_preview(item, target)
        return result

    def describe_preview(self, plan, result):
        details = plan.details
        if "startup" in details and {"read", "positions"}.issubset(self.access.capabilities):
            result["startup"] = details["startup"]
        if "read" in self.access.capabilities and "after" in details:
            result["params"] = self.public_params(details["after"])
            if "positions" in self.access.capabilities or plan.op.action != "edit":
                result.update(select(details, "anchor", "totals"))
        if "change" in details:
            change = details["change"]
            public = result["change"] = select(change, "source_after", "target_after", "quantity_after", "reduction")
            if plan.op.action in ("merge", "handoff"):
                public.update(select(change, "kind", "source_status_after", "target_status_after", "reset_anchor",
                                     "realized_policy", "replace_duplicate"))
                if "cost" in self.access.capabilities:
                    public.update(select(change, "target_cost_after", "cost_currency"))
            for k in ("source", "target", "before", "after"):
                if k in change:
                    public[k] = select(change[k], "quantity")
                    if k in ("source", "target"):
                        if "read" in self.access.capabilities:
                            public[k].update(select(change[k], "id", "name", "revision", "settings"))
                        if "cost" in self.access.capabilities:
                            public[k].update(select(change[k], "cost", "realized", "fees_complete"))

    def refresh_worker(self, item):
        """Renew a short-lived local preview, never the owner's decision or its scope."""
        if not item.worker or time.monotonic() < item.worker.plan["expires"]:
            return
        candidate = self.preview(item.op)
        if not candidate.worker or candidate.witness != item.witness or candidate.details != item.details:
            stale()
        # A matching visible summary alone does not prove that the underlying
        # orders and ledger are still the same. Preserve each worker's own proof.
        for key in ("local", "broker", "fingerprint", "witness"):
            if item.worker.plan.get(key) != candidate.worker.plan.get(key):
                stale()
        if item.proof.get("acknowledge_unallocated"):
            candidate.proof["acknowledge_unallocated"] = True
        item.worker, item.proof = candidate.worker, candidate.proof

    def apply(self, plan):
        c, op = self.core, plan.op
        action = op.action
        caps = required(op, self.mode)
        sid = getattr(op, "strategy_id", None)

        def check():
            self.ticket.check(c, *caps)
            if plan.until is not None and time.monotonic() >= plan.until:
                raise Refused("EXPIRED", "計畫已到期，請重新預覽。")
            c.audit.require_writable()

        def step(name, **payload):
            check()
            value = c.handle(name, payload)
            plan.steps.append(name)
            return value

        check()
        if self.witness(op) != plan.witness:
            stale()
        if action == "create":
            if len(self.ticket.created) >= self.access.new_limit:
                raise Refused("NEW_LIMIT", "已達本次新增網格上限。")
            sid = step("create", params=plan.details["after"])["id"]
            self.ticket.created.add(sid)
        elif action == "edit":
            if plan.details.get("pause_first"):
                step("stop", strategy_id=sid, cancel=False)
            step("edit", strategy_id=sid, revision=op.revision, params=plan.details["after"],
                 reset_anchor=op.reset_anchor)
        elif action == "stop":
            step("stop", strategy_id=sid, cancel=plan.details["cancel"])
            # Stopping and cancelling are distinct effects. A permission can be
            # revoked after the strategy paused but before dispatching a cancel.
            c.before_agent_commit()
        elif action == "archive":
            step("archive", strategy_id=sid)
        elif action == "restore":
            step("unarchive", strategy_id=sid, revision=op.revision)
        elif action == "save_draft":
            entry = step("library", operation="save", kind="draft", data={"params": plan.details["after"]})
            self.ticket.drafts.add(entry["id"])
            plan.outcome.update(select(entry, "id", "revision"))
        elif action == "delete_draft":
            step("library", operation="delete", entry_id=op.entry_id, revision=op.revision)
        elif plan.worker:
            self.refresh_worker(plan)
            if action in ("handoff", "merge"):
                step("backup")
            check()
            plan.worker.command(**plan.proof)
            plan.steps.append("handoff" if action == "merge" else action)
            if action == "merge":
                plan.steps.append("archive")
            if hasattr(op, "target_id"):
                plan.outcome.update(target_id=op.target_id, target_status=self.row(op.target_id)["status"],
                                    target_after=plan.details["change"]["target_after"], source_after=0)
        if sid:
            row = self.row(sid)
            plan.outcome.update(strategy_id=sid, revision=row["revision"], grid_status=row["status"])
            if action == "stop":
                plan.outcome.update(pending_count=len(c.store.pending(sid)), cancel_requested=plan.details["cancel"])
        if plan.details.get("start"):
            if self.mode == "live":
                # Only a workbench user can complete the existing live settings,
                # reconciliation and final confirmation. No MCP call arms or starts live.
                plan.status = "awaiting_live_confirmation"
                return
            snapshot = step("reconcile", strategy_id=sid)
            step("reconcile", strategy_id=sid, confirm=True, version=snapshot["version"])
            step("start", strategy_id=sid, revision=row["revision"])
            plan.outcome["grid_status"] = self.row(sid)["status"]
        plan.status = "completed"
