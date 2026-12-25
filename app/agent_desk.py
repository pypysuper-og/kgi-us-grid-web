"""Per-workbench permissions, admission, local owner reviews and operation receipts."""

from collections import deque
from dataclasses import dataclass, field, replace
from functools import cached_property
import os
import threading
import time
import uuid

from pydantic import ValidationError

from .agent_live import check_or_start
from .agent_plans import GridActions, stale
from .agent_tools import (
    ACCOUNT_MESSAGE, CAPABILITIES, MODES, TOOLS, Refused, account_generation,
    catalog, login_required, require, required, task_access, task_requirements,
)
from .agent_transport import Listener
from .grid_lab import GridLab
from .lab_history import HistoryError
from .models import utcnow
from .recovery import digest

PREVIEW_WAIT_SECONDS = 1.0
OWNER_WAIT_SECONDS = 9.0
PREVIEW_REFERENCES = 500  # No more than the actor's bounded command history.
PLAN_ITEMS = 128


@dataclass(frozen=True)
class Ticket:
    desk: object
    listener: Listener
    revision: int
    access: object
    context: tuple
    created: set
    drafts: set
    # Public preview references are never accepted as internal command IDs.
    previews: dict[str, str] = field(default_factory=dict)
    # Store only a final, permission-filtered result after the heavy preview is
    # evicted. The grant already limits lifetime submissions to 2,048.
    receipts: dict = field(default_factory=dict)

    def check(self, core, *caps, needs_account=True):
        with self.desk.lock:
            self.desk.validate(self, *caps)
            if core.closing or core.shutdown_requested.is_set() or (core.owner, core.generation) != self.context:
                raise Refused("CONTEXT_CHANGED", "帳戶或工作階段已變更，請回工作台重新連線。")
            if needs_account and self.access.mode != "demo" and (not core.owner or core.broker.disconnected.is_set()):
                raise login_required()


class AgentDesk:
    def __init__(self, service, identity, directory):
        self.service = service
        self.name = "grid_mcp_" + identity[:32]
        self.lock = threading.RLock()
        self.lab = GridLab(self, directory)
        self.revision = 0
        self.ticket = None
        self.until = None
        self.instruction = ""
        self.last_seen = None
        self.events = deque(maxlen=12)
        self.cards = {}
        self.plans = {}
        self.requests = {}
        self.attention = None
        self.last_activation = None

    @cached_property
    def tools(self):
        return catalog()

    def event(self, kind, **data):
        with self.lock:
            self.events.appendleft({"id": uuid.uuid4().hex, "kind": kind, "at": utcnow().isoformat(), **data})
        self.service.audit.emit("mcp_" + kind, **data)

    def alert_owner(self, plan):
        """Once at the transition, never from state polling or from MCP input."""
        if (not self.attention or self.cards.get(plan.id) is not plan or plan.policy != self.revision
                or self._expired() or self.service.shutdown_requested.is_set() or "attention" in plan.notices):
            return
        plan.notices.add("attention")
        try:
            outcome = self.attention()
        except Exception:
            outcome = "unavailable"
        self.service.audit.emit("mcp_attention", plan_id=plan.id, stage=plan.stage or "owner_review",
                                attempt=plan.attempt, outcome=outcome)

    @staticmethod
    def live_summary(plans, items):
        """Small owner-only snapshot. Never expose a confirmation token or raw report."""
        first = plans[0]
        return {"plan_id": first.id, "group": list(first.live_group), **first.progress(),
                "waiting_reason": first.waiting_code,
                "grids": [{"id": i.details["strategy_id"], "revision": i.details["revision"],
                           "updated": bool({"create", "edit"}.intersection(i.steps)),
                           "status": i.status if i.status == "completed" else i.check.get("status")}
                          for i in items]}

    def _close(self):
        self.lab.clear()
        if self.ticket:
            self.ticket.listener.close()
            self.ticket = None
            self.revision += 1
            self.instruction = ""
            self.cards = {}
            self.last_activation = None
            self.requests = {}
            self.plans = {}
            self.last_seen = self.until = None
            self.event("closed")

    def close(self):
        with self.lock:
            self._close()

    def account_changed(self, action, state, success):
        """Called under the desk lock, atomically with the actor's state publication."""
        ticket = self.ticket
        if not ticket:
            return
        previous = self.service.state
        context = (state.get("owner"), state.get("generation"))
        if (self._expired() or self.service.shutdown_requested.is_set() or self.service.error
                or ticket.context != (previous.get("owner"), previous.get("generation"))):
            self._close()
            return
        if ticket.context == context:
            return
        # Carry unbound consent through the initial login and explicit selection only.
        # Never extend its deadline, expand its scope or revive an earlier proposal.
        owner, generation = ticket.context
        initial = ((action == "login" and context == (None, generation + 1))
                   or (action == "select_account" and context[0] and context[1] == generation))
        if owner or not success or not initial:
            self._close()
            return
        self.revision += 1
        self.cards.clear()
        self.last_activation = None
        self.lab.clear()
        self.ticket = replace(ticket, context=context, revision=self.revision, previews={}, receipts={})

    def _expired(self):
        return self.until is not None and time.monotonic() >= self.until

    def expire(self, listener):
        # A readiness probe makes several HTTP requests during configure().
        # The listener must not block the next accept while its owner holds the lock.
        if not self.lock.acquire(blocking=False):
            return
        try:
            if not self.ticket or self.ticket.listener is not listener:
                return
            state = self.service.state
            if (self._expired() or self.service.shutdown_requested.is_set() or self.service.error
                    or self.ticket.context != (state.get("owner"), state.get("generation"))):
                self._close()
        finally:
            self.lock.release()

    def connected(self, listener):
        with self.lock:
            if self.ticket and self.ticket.listener is listener and not self._expired():
                self.last_seen = utcnow().isoformat()
                return self.connection_status(self.ticket.access)
            return {}

    def connection_status(self, access):
        if account_generation(self.service) is not None:
            return {"account_status": "READY"}
        if access.mode == "demo" and "lab" not in access.capabilities:
            return {"account_status": "NOT_REQUIRED"}
        return {"account_status": "LOGIN_REQUIRED", "message": ACCOUNT_MESSAGE}

    def session_info(self, ticket):
        """Only local consent and readiness, even while the broker login is running."""
        access = ticket.access
        status = self.connection_status(access)
        lab_status = ("LOGIN_REQUIRED" if status["account_status"] != "READY" else
                      "READY" if "lab" in access.capabilities else "PERMISSION_DISABLED")
        return {**status, "mode": access.mode, "capabilities": access.capabilities,
                "symbols": access.symbols, "remaining_new": max(0, access.new_limit - len(ticket.created)),
                "lab_status": lab_status, "tasks": task_access(access, lab_status), "tool_index": list(TOOLS)}

    def validate(self, ticket, *caps):
        if (not self.ticket or self.ticket.listener is not ticket.listener or self._expired()
                or ticket.listener.retired.is_set() or self.service.shutdown_requested.is_set()):
            raise Refused("MCP_OFFLINE", "本次 MCP 已關閉或到期，請回工作台確認。")
        require(self.ticket.access, *caps)
        if self.ticket is not ticket:
            raise Refused("ACCESS_CHANGED", "權限已變更，請回工作台核對執行結果，勿重送。")

    def configure(self, change):
        with self.lock:
            if change.revision != self.revision:
                raise ValueError("另一個視窗已更新設定，請重開 AI 確認")
            a = change.access
            if not a:
                self._close()
                return self.view(True)
            if not set(a.capabilities) <= set(CAPABILITIES):
                raise ValueError("不支援的權限")
            if "lab_history" in a.capabilities and "lab" not in a.capabilities:
                raise ValueError("查看過往研究需同時開放網格實驗室。")
            if ("live" in a.capabilities or "adjust" in a.capabilities) and a.mode != "live":
                raise ValueError("正式交易權限僅適用於正式帳戶")
            if a.mode == "live" and {"simulate", "exit"} & set(a.capabilities):
                raise ValueError("正式交易不可使用模擬功能")
            state = self.service.state
            context = (state.get("owner"), state.get("generation"))
            if (self.service.error or self.service.shutdown_requested.is_set()
                    or state.get("closing") or context[1] is None):
                raise ValueError("交易引擎未就緒")
            if self._expired() or (self.ticket and self.ticket.context != context):
                self._close()
                raise ValueError("連線已到期或帳戶已變更，請重新開啟")
            if self.ticket and self.ticket.access == a:
                return self.view(True)
            if self.ticket:
                if self.ticket.access.mode != a.mode:
                    raise ValueError("切換模式請先關閉 MCP")
                listener = self.ticket.listener
                created, drafts = self.ticket.created, self.ticket.drafts
            else:
                listener = Listener(self, self.name)
                command = listener.start()
                shell = "PowerShell" if os.name == "nt" else "shell"
                self.instruction = (
                    f"這台電腦有美股網格工作台 MCP。請用 {shell} 執行下列本機指令，認識工具與用法。\n"
                    f"{command}\n連線後簡短告訴我已接通，若有登入提示請一併轉告我，等我下一則訊息。"
                )
                created, drafts = set(), set()
            if not self.ticket or self.ticket.access.minutes != a.minutes:
                self.until = time.monotonic() + a.minutes * 60 if a.minutes else None
            self.revision += 1
            self.cards.clear()
            self.last_activation = None
            self.lab.clear()
            self.ticket = Ticket(self, listener, self.revision, a, context, created, drafts)
            self.event("configured", revision=self.revision, mode=a.mode, capabilities=a.capabilities,
                       minutes=a.minutes, new_limit=a.new_limit, symbol_count=len(a.symbols),
                       scoped=a.strategy_ids is not None)
            return self.view(True)

    def view(self, full=False):
        with self.lock:
            if self._expired():
                self._close()
            cards = [p.card() for p in self.cards.values()] if full else None
            recent = self.events[0] if self.events else None
            data = {"enabled": bool(self.ticket), "revision": self.revision, "pending": len(self.cards),
                    "last_seen": self.last_seen, "last_event": recent,
                    "remaining": max(0, int(self.until - time.monotonic())) if self.until else None}
            # An unsubmitted preview has a deadline. Owner reviews never inherit it.
            now = time.monotonic()
            previews = [(p.until, p.id) for p in self.plans.values()
                        if p.policy == self.revision and p.status == "preview" and p.until is not None and p.until > now]
            if previews:
                until, plan_id = min(previews)
                data["unsubmitted"] = {"count": len(previews), "short_id": plan_id[:8],
                                       "seconds": int(until - now)}
            if self.cards:
                first = next(iter(self.cards.values()))
                data["pending_stage"] = first.stage or "owner_review"
            groups = []
            for plan in self.cards.values():
                if plan.live_group and plan.live_group[0] == plan.id:
                    if not all(key in self.cards for key in plan.live_group):
                        continue
                    plans = [self.cards[key] for key in plan.live_group]
                    groups.append(self.live_summary(plans, [i for p in plans for i in p.selected(True)]))
            data["live_groups"] = groups
            if self.last_activation and not self.cards:
                data["last_activation"] = self.last_activation
            data["account_ready"] = data["lab_ready"] = account_generation(self.service) is not None
            access = self.ticket.access if self.ticket else None
            data["awaiting_account"] = bool(access and not self.ticket.context[0] and access.capabilities
                                            and (access.mode != "demo" or "lab" in access.capabilities))
            if data["lab_ready"] and (job := self.lab.active()):
                data["research"] = {"id": job.id, "claimed": job.claimed}
            if notice := self.lab.current_notice():
                data["lab_notice"] = notice
            if offer := self.lab.grid_offer():
                data["lab_grid_offer"] = offer
            if full:
                data["task_caps"] = {mode: {key: caps for key, caps, _ in task_requirements(mode)}
                                     for mode in MODES}
                data.update(access=self.ticket.access.model_dump() if self.ticket else None,
                            labels=CAPABILITIES, instruction=self.instruction, cards=cards, events=list(self.events))
            return data

    def call(self, listener, tool, data):
        try:
            with self.lock:
                if not self.ticket or listener is not self.ticket.listener:
                    raise Refused("MCP_OFFLINE", "連線已關閉。")
                ticket = self.ticket
                self.validate(ticket)
                self.last_seen = utcnow().isoformat()
                if tool not in TOOLS:
                    raise Refused("UNKNOWN_TOOL", "未開放此工具。")
                if tool == "session.info":
                    TOOLS[tool][0].model_validate(data)
                    return self.session_info(ticket)
                if tool.startswith("lab."):
                    self.lab.require_login()
                elif (tool != "grid.preview" and ticket.access.mode != "demo"
                      and account_generation(self.service) is None):
                    raise login_required()
            args = TOOLS[tool][0].model_validate(data)
            if tool == "operation.status" and args.preview_id is not None:
                return self.preview_status(ticket, args.preview_id)
            if tool == "operation.status":
                with self.lock:
                    self.validate_readback(ticket)
                    plan = self.plans.get(args.plan_id)
                    # Report progress only. Final item outcomes still go through the actor
                    # after its command and workbench snapshot have been published together.
                    if plan and plan.policy == ticket.revision and plan.status in ("pending", "awaiting_live_confirmation"):
                        # A read must not queue behind the SDK call it is describing.
                        return plan.result()
                    if plan and plan.policy == ticket.revision and plan.status == "executing":
                        return {"status": "executing", "plan_id": plan.id,
                                "feedback": {"action": "poll", "tool": "operation.status",
                                             "arguments": {"plan_id": plan.id}, "retry_after_seconds": 2,
                                             "message": "正在處理原計畫，請查同一個計畫編號，勿重送。"}}
            if tool == "plan.preview":
                require(ticket.access, *(key for op in args.operations or [args.operation]
                                         for key in required(op, ticket.access.mode)))
            if tool.startswith("lab."):
                result = self.lab.call(ticket, args)
            else:
                result = self.enqueue(ticket, tool, args)
            with self.lock:
                self.validate(ticket)
            return result
        except ValidationError as exc:
            fields = [str(e["loc"][-1])[:48] for e in exc.errors() if e["loc"]]
            return Refused("INVALID_INPUT", "參數不符合工具格式，請核對欄位。", fields=fields[:8]).body
        except HistoryError as exc:
            return Refused("LAB_HISTORY_UNAVAILABLE", str(exc)).body
        except Refused as exc:
            self.denial(exc)
            return exc.body

    def denial(self, exc):
        self.event("denied", reason=exc.body["code"], capability=exc.body.get("capability"))

    def decide(self, decision, final=False, check=False):
        with self.lock:
            ticket = self.ticket
            if not ticket or decision.revision != self.revision:
                raise ValueError("權限已變更，請重新檢查")
            self.validate(ticket)
        return self.enqueue(ticket, "_check_live" if check else "_live" if final else "_review", decision)

    def notice(self, notice):
        with self.lock:
            plan = self.cards.get(notice.plan_id)
            if not plan or self.revision != notice.revision or self._expired():
                return {"recorded": False}
            stage = plan.stage or "owner_review"
            if notice.stage_at is not None and notice.stage_at != plan.progress()["stage_at"]:
                return {"recorded": False}
            if notice.kind not in ("displayed", "opened"):
                if notice.stage != stage or notice.attempt != plan.attempt:
                    return {"recorded": False}
                if notice.kind != "visibility" and notice.kind in plan.notices:
                    return {"recorded": True}
                plan.notices.add(notice.kind)
                self.service.audit.emit("mcp_review_ui", **notice.model_dump())
            elif notice.kind not in plan.notices:
                plan.notices.add(notice.kind)
                self.event(notice.kind, plan_id=notice.plan_id, action=plan.action, stage=stage,
                           attempt=plan.attempt)
            return {"recorded": True}

    def live_result(self, decision):
        """Recover a parked owner dialog without starting a second check or granting consent."""
        with self.lock:
            keys = (decision.plan_id, *decision.additional_ids)
            plans = [self.cards.get(k) for k in keys]
            if (not self.ticket or self.revision != decision.revision or decision.approve
                    or any(not p or p.live_group != keys or p.status != "awaiting_live_confirmation"
                           for p in plans) or not plans[0].owner_reply):
                raise ValueError("這份對帳結果已變更，請回工作台核對。")
            self.validate_readback(self.ticket)
            return plans[0].owner_reply

    def defer_live(self, decision):
        """Closing the final dialog retires that check, not the submitted request."""
        with self.lock:
            keys = (decision.plan_id, *decision.additional_ids)
            plans = [self.cards.get(k) for k in keys]
            if (not self.ticket or self.revision != decision.revision or decision.approve
                    or any(not p or p.live_group != keys or not p.live_check or
                           p.live_check[0] != decision.check_id for p in plans)):
                return {"deferred": False}
            for p in plans:
                p.live_check = None
                p.enter_stage("ready_to_check")
                for item in p.selected(True):
                    item.check = {}
                self.event("deferred", plan_id=p.id)
            return {"deferred": True}

    def validate_readback(self, ticket):
        """Read under the desk lock, even when the actor is waiting on a report."""
        self.validate(ticket)
        state = self.service.state
        if (state.get("owner"), state.get("generation")) != ticket.context:
            raise Refused("CONTEXT_CHANGED", "帳戶或工作階段已變更，請回工作台確認。")

    def preview_status(self, ticket, preview_id):
        """Read only a preview admitted by this grant, without queuing behind the broker."""
        with self.lock:
            self.validate_readback(ticket)
            cid = ticket.previews.get(preview_id)
            if not cid:
                raise Refused("NOT_FOUND", "本次授權找不到這筆預覽，請核對編號或回工作台確認，勿重送。")
            row = self.service.get_result(cid)
            expired = {"preview_id": preview_id, "status": "expired",
                       "message": "預覽已到期或紀錄已移除，請核對最新狀態後再決定是否重新預覽。"}
            if not row:
                return expired
            if row["status"] in ("queued", "running"):
                return {"preview_id": preview_id, "status": "running", "phase": row["status"],
                        "feedback": {"action": "poll", "tool": "operation.status", "retry_after_seconds": 2,
                                     "arguments": {"preview_id": preview_id},
                                     "message": "預覽尚未完成。只查詢此編號，不要重送預覽或提交計畫。"}}
            if row["status"] != "done":
                raise Refused("RESULT_UNKNOWN", "預覽未能完成，請回工作台核對，勿重送。", preview_id=preview_id)
            # A completed actor command can still contain a refusal or a question.
            result = row["result"]
            if "plan_id" in result:
                plan = self.plans.get(result["plan_id"])
                if not plan or plan.policy != ticket.revision:
                    return expired
                if plan.expired:
                    return expired
                if plan.status != "preview":
                    return {"preview_id": preview_id, "status": plan.status, "plan_id": plan.id,
                            "feedback": {"action": "check_status", "tool": "operation.status",
                                         "arguments": {"plan_id": plan.id}, "message": "此計畫已提交，請查原計畫，勿重送。"}}
                result["expires_seconds"] = max(0, int(plan.until - time.monotonic()))
            return {**result, "preview_id": preview_id}

    def enqueue(self, ticket, tool, args):
        cid = uuid.uuid4().hex
        preview_id = (args.preview_id or uuid.uuid4().hex) if tool == "plan.preview" else None
        with self.lock:
            self.validate(ticket)
            if preview_id and (preview_id in ticket.previews or preview_id in self.plans):
                raise Refused("REQUEST_CONFLICT", "預覽編號已使用，請用 operation.status 查原預覽，勿重送。",
                              preview_id=preview_id)
            try:
                self.service.submit("_agent", {"ticket": ticket, "tool": tool, "args": args}, cid)
            except ValueError:
                raise Refused("SERVICE_BUSY", "引擎無法受理，請回工作台確認狀態。") from None
            if preview_id:
                if len(ticket.previews) >= PREVIEW_REFERENCES:
                    ticket.previews.pop(next(iter(ticket.previews)))
                ticket.previews[preview_id] = cid
        owner = tool in ("_review", "_check_live", "_live")
        wait = OWNER_WAIT_SECONDS if owner else PREVIEW_WAIT_SECONDS if preview_id else 9
        deadline = time.monotonic() + wait
        while True:
            result = self.service.get_result(cid)
            if not result or result["status"] not in ("queued", "running") or time.monotonic() >= deadline:
                break
            time.sleep(0.025)
        if preview_id:
            return self.preview_status(ticket, preview_id)
        if result and result["status"] == "done":
            return result["result"]
        if owner and result and result["status"] in ("queued", "running"):
            # Only the owner workbench can call these actions or read their command receipt.
            return {"status": "processing", "plan_id": args.plan_id, "command_id": cid}
        return Refused("RESULT_UNKNOWN", "尚未取得結果，請用原計畫查詢狀態，勿重送。",
                       plan_id=getattr(args, "plan_id", None)).body

    def execute(self, core, ticket, tool, args):
        """Called only inside the existing Service actor, immediately before use."""
        try:
            ticket.check(core, needs_account=tool != "grid.preview")
            actions = GridActions(core, ticket)
            if tool == "plan.preview":
                plan = actions.compose(args)
                if isinstance(plan, dict):
                    return plan
                with self.lock:
                    self.validate(ticket)
                    while sum(len(p.items) for p in self.plans.values()) + len(plan.items) > PLAN_ITEMS:
                        old = next((key for key, p in self.plans.items() if p.expired
                                    or (p.status not in ("preview", "executing") and key not in self.cards)), None)
                        if not old:
                            raise Refused("LIMIT", "待處理提案已滿，請先在工作台處理待審計畫或等未送審的預覽失效。")
                        retired = self.plans.pop(old)
                        if retired.request_id and retired.policy == ticket.revision:
                            replaces = retired.replaces[0]["plan_id"] if retired.replaces else None
                            ticket.receipts[old] = (retired.request_id, replaces, retired.result())
                        self.cards.pop(old, None)
                    self.plans[plan.id] = plan
                return actions.public_preview(plan)
            if tool in {"plan.submit", "operation.status", "_review", "_live", "_check_live"}:
                return self.process(actions, tool, args)
            return actions.query(tool, args)
        except Refused as exc:
            self.denial(exc)
            return exc.body
        except (ValueError, ArithmeticError, TypeError, OverflowError, KeyError) as exc:
            return self.failure(exc, core)
        except Exception:
            return Refused("RESULT_UNKNOWN", "未能確認結果，請回工作台核對，勿重送。").body

    @staticmethod
    def failure(exc, core):
        if isinstance(exc, Refused):
            return exc.body
        if type(exc) is ValueError:
            return Refused("BLOCKED", core.audit.redactor.text(str(exc))[:240]).body
        return Refused("INVALID_INPUT", "請核對網格參數及操作條件。").body

    def lookup(self, key, t, tool):
        plan = self.plans.get(key)
        if not plan:
            raise Refused("NOT_FOUND", "找不到此計畫或紀錄已到期，請回工作台查核。")
        if tool != "operation.status":
            for item in plan.items:
                require(t.access, *required(item.op, t.access.mode))
        if plan.policy != self.revision:
            raise Refused("ACCESS_CHANGED", "權限已變更，請回工作台核對結果並重新預覽。")
        if plan.expired:
            plan.status = "expired"
            self.cards.pop(plan.id, None)
        return plan

    def replacement(self, plan, replaces):
        """One decision for overlapping grids. Replacement must be explicit and still pending."""
        targets = plan.targets()
        overlaps = [p for p in self.cards.values() if targets & p.targets()]
        if not overlaps and not replaces:
            return None
        if (len(overlaps) != 1 or replaces != overlaps[0].id or overlaps[0].status != "pending"
                or not plan.review or not overlaps[0].targets() <= targets):
            raise Refused("PLAN_CONFLICT", "同一目標尚有待處理計畫。請先核對原單，改送新版時指定取代的待審編號。")
        return overlaps[0]

    def process(self, actions, tool, args):
        t = actions.ticket
        if tool in ("_check_live", "_live"):
            return check_or_start(self, actions, args, final=tool == "_live")
        with self.lock:
            self.validate(t)
            if args.plan_id in t.receipts:
                request, replaces, receipt = t.receipts[args.plan_id]
                if tool == "operation.status":
                    return receipt
                if tool == "plan.submit":
                    if (args.request_id, args.replaces_plan_id) != (request, replaces):
                        raise Refused("REQUEST_CONFLICT", "請求識別與原計畫不一致。")
                    return receipt
                stale()
            plan = self.lookup(args.plan_id, t, tool)
            plans = [plan]
            if tool == "operation.status":
                return plan.result()
            if tool == "plan.submit":
                if self.requests.get(args.request_id, plan.id) != plan.id or (
                        plan.request_id and plan.request_id != args.request_id):
                    raise Refused("REQUEST_CONFLICT", "請求識別與原計畫不一致。")
                if plan.request_id and (plan.replaces[0]["plan_id"] if plan.replaces else None) != args.replaces_plan_id:
                    raise Refused("REQUEST_CONFLICT", "取代的計畫編號與原請求不一致。")
                if plan.status != "preview":
                    return plan.result()
                if len(self.requests) >= 2048:
                    raise Refused("LIMIT", "本次連線操作已達上限，請先確認結果。")
                old = self.replacement(plan, args.replaces_plan_id) if plan.review or args.replaces_plan_id else None
                self.requests[args.request_id] = plan.id
                plan.request_id = args.request_id
                if plan.review:
                    if old:
                        self.cards.pop(old.id)
                        old.status = "superseded"
                        old.error = {"superseded_by": plan.id}
                        plan.replaces = [{"plan_id": old.id, "objective": old.objective, "items": old.card()["items"]}]
                        self.event("superseded", plan_id=old.id, replacement=plan.id)
                    plan.wait_for_owner()
                    self.last_activation = None
                    self.cards[plan.id] = plan
                    self.event("pending", plan_id=plan.id, action=plan.action, count=len(plan.items))
                    self.alert_owner(plan)
                    return plan.result()
            else:
                # An owner may review several separately submitted proposals
                # together. Never include a plan that arrived after the click.
                plans.extend(self.lookup(key, t, tool) for key in args.additional_ids)
                if len({p.id for p in plans}) != len(plans):
                    stale()
                if not args.approve:
                    if any(p.status != plan.status or p.status not in
                           ("pending", "awaiting_live_confirmation") for p in plans):
                        stale()
                    if any(p.live_group and p.live_group != (args.plan_id, *args.additional_ids) for p in plans):
                        stale()
                    for p in plans:
                        self.cards.pop(p.id, None)
                        p.live_check = None
                        p.owner_reply = None
                        p.status = "partial" if any(i.steps for i in p.items) else "rejected"
                        for item in p.items:
                            if item.status != "completed":
                                item.status = "partial" if item.steps else "rejected"
                        self.event("rejected", plan_id=p.id, action=p.action)
                    return plan.result() if len(plans) == 1 else {"status": "rejected"}
                if any(p.status != "pending" for p in plans):
                    stale()
                items = [i for p in plans for i in p.items]
                for item in items:
                    if item.details.get("acknowledgement") and not args.acknowledge_unallocated:
                        raise Refused("ACKNOWLEDGEMENT_REQUIRED", item.details["acknowledgement"])
                for item in items:
                    if item.details.get("acknowledgement"):
                        item.proof["acknowledge_unallocated"] = True
                approval = uuid.uuid4().hex
                for p in plans:
                    self.cards.pop(p.id, None)
                    self.event("approved", plan_id=p.id, approval=approval, action=p.action, final=False,
                               count=len(p.items))
            for p in plans:
                p.status = "executing"
        return self.execute_plans(actions, plans)

    @staticmethod
    def handoff_failure(item, error):
        """A backup alone is not a transfer. Verify the ledger before saying so."""
        try:
            receipt = item.worker.completed(item.proof["operation_id"])
        except Exception:
            item.status = "unknown"
            return Refused("RESULT_UNKNOWN", "已完成備份，交接結果未確認，請核對工作台，勿重送。").body
        item.outcome["handoff_applied"] = receipt is not None
        if receipt is not None:
            item.status = "unknown"
            return Refused("RESULT_UNKNOWN", "帳本已有交接紀錄，後續結果未確認，請核對工作台，勿重送。").body
        item.status = "blocked"
        return {**error, "message": "本項已完成備份，未交接部位。" + error["message"]}

    def execute_plans(self, actions, plans):
        c, t = actions.core, actions.ticket
        work = [(p, i) for p in plans for i in p.items]
        previous = c.before_agent_commit
        error = {}
        active = None

        def check_commit():
            t.check(c, *required(active.op, t.access.mode))
            if deadline is not None and time.monotonic() >= deadline:
                raise Refused("EXPIRED", "計畫已到期，請重新預覽。")
            if active.op.action == "stop" and active.op.cancel:
                # Report synchronization may have discovered another order.
                if any(o["id"] not in pending_ids for o in c.store.pending(active.op.strategy_id)):
                    stale()

        deadline = min((p.until for p in plans if p.until is not None), default=None)
        try:
            # All local preconditions are checked together before the first effect.
            # Slow external observations are checked again at their own commit.
            if not work:
                stale()
            actions.validate_set([i.op for _, i in work])
            for _, item in work:
                t.check(c, *required(item.op, t.access.mode))
                if actions.witness(item.op) != item.witness:
                    stale()
            c.audit.require_writable()
            for p in plans:
                self.event("apply", plan_id=p.id, action=p.action, revision=t.revision,
                           change=digest([i.details for i in p.items]), mode=t.access.mode)
            c.before_agent_commit = check_commit
            for _, item in work:
                active = item
                pending_ids = ({o["id"] for o in c.store.pending(item.op.strategy_id)}
                               if item.op.action == "stop" and item.op.cancel else set())
                check_commit()
                actions.apply(item)
                if item.status == "awaiting_live_confirmation":
                    sid = item.outcome["strategy_id"]
                    row = actions.row(sid)
                    item.details.update(strategy_id=sid, revision=row["revision"],
                                        quantity=c.store.position(sid)["quantity"], anchor=row["anchor"])
                active = None
        except Exception as exc:
            if isinstance(exc, (Refused, ValueError)):
                error = self.failure(exc, c)
                if active is not None:
                    if active.op.action == "stop" and active.details["grid"]["status"] == "active":
                        sid = active.op.strategy_id
                        if c.store.strategy(sid)["status"] == "paused":
                            if not active.steps:
                                active.steps.append("stop")
                            active.outcome.update(strategy_id=sid, grid_status="paused",
                                                  pending_count=len(c.store.pending(sid)))
                    active.status = "partial" if active.steps else "blocked"
                    if active.op.action in ("handoff", "merge") and active.steps == ["backup"]:
                        error = self.handoff_failure(active, error)
            else:
                error = Refused("RESULT_UNKNOWN", "結果未確認，請回工作台核對，勿重送。").body
                if active is not None:
                    active.status = "unknown"
            if active is not None:
                active.outcome.update(error)
        finally:
            c.before_agent_commit = previous

        with self.lock:
            # Never return a new live confirmation after revocation or a failed sibling.
            if not error and any(p.selected(True) for p in plans):
                try:
                    self.validate(t, "live")
                except Refused as exc:
                    error = exc.body
            for p in plans:
                if error and any(i.status != "completed" for i in p.items):
                    for item in p.selected(True):
                        item.status = "partial" if item.steps else "not_started"
                    p.error = error
                    p.status = ("unknown" if any(i.status == "unknown" for i in p.items)
                                else "partial" if any(i.steps and i.status != "blocked" for i in p.items) else "blocked")
                elif p.selected(True):
                    p.status = "awaiting_live_confirmation"
                    p.enter_stage("ready_to_check" if c.live_armed else "live_settings")
                    p.live_group = tuple(x.id for x in plans if x.selected(True))
                    self.cards[p.id] = p
                else:
                    p.status = "completed"
                self.event("result", plan_id=p.id, action=p.action, status=p.status,
                           steps=[list(i.steps) for i in p.items])
            if not error:
                waiting = next((p for p in plans if p.stage == "live_settings" and p.id in self.cards), None)
                if waiting:
                    self.alert_owner(waiting)
            if len(plans) == 1:
                return plans[0].result()
            if error:
                status = ("partial" if any(p.status in ("completed", "partial") for p in plans)
                          else "unknown" if any(p.status == "unknown" for p in plans) else "blocked")
            else:
                status = "awaiting_live_confirmation" if any(p.selected(True) for p in plans) else "completed"
            return {"status": status, "plans": [p.result() for p in plans], **error}
