"""Shared Grid Lab presentation and a bounded, read-only workbench worker for MCP."""

from base64 import b64encode
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
import threading
import time
import uuid

from pydantic import Field

from .agent_tools import LabResult, LabRun, Refused, account_generation, login_required, require
from .lab_data import DailyError
from .lab_grid import grid_draft, research_grids, review_layout
from .lab_startup import attach_startup
from .lab_history import HistoryError, HistoryQuery, Present, StudyKey, StudyStore

ROOT = Path(__file__).parent / "static" / "lab"
NOTICE = "僅供學術研究、教學示範與交流，不構成投資建議。歷史與模擬結果不代表未來績效。"
LOGIN_MESSAGE = "請先在工作台登入 SuperPy 並選定帳戶，才能使用網格實驗室。"
LAB_POLICY = (
    "default-src 'none'; script-src 'self'; worker-src 'self'; style-src 'unsafe-inline'; "
    "font-src data:; img-src data:; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'; object-src 'none'"
)


@lru_cache(maxsize=1)
def lab_document():
    """Inline the print assets so exported static reports also open without the server."""
    def read(name):
        return (ROOT / name).read_text(encoding="utf-8")

    def asset(name):
        return b64encode((ROOT / name).read_bytes()).decode("ascii")

    style = read("lab.css").replace("FONT_DATA", asset("noto-tc.woff2")).replace("BULL_DATA", asset("bull.webp"))
    style += "\n" + (ROOT.parent / "startup-view.css").read_text(encoding="utf-8")
    result = read("index.html")
    for key, value in (("STYLE", style), ("OFL", read("OFL.txt"))):
        if "</script" in value.lower() or "</style" in value.lower():
            raise ValueError("Invalid Grid Lab asset")
        result = result.replace(f"/*{key}*/", value)
    return result


class Completion(StudyKey):
    result: dict | None = None
    error: str | None = Field(default=None, max_length=300)


def problem(code, message):
    return Refused(code, message, feedback={
        "action": "ask_user",
        "message": "請與使用者確認資料來源、研究設定或工作台狀態。不要擅換標的、資料或權限。",
    })


@dataclass
class Research:
    ticket: object
    args: LabRun
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ready: threading.Event = field(default_factory=threading.Event)
    until: float = field(default_factory=lambda: time.monotonic() + 180)
    claimed: bool = False
    result: dict | None = None
    error: Refused | None = None
    provenance: dict | None = None
    portfolio: dict | None = None

    def finish(self, result=None, error=None):
        self.args.csv = None
        self.result, self.error = result, error
        self.until = time.monotonic() + 600
        self.ready.set()

    def answer(self, query, lab):
        if self.error:
            raise self.error
        meta = {"research_id": self.id, "symbol": self.args.symbol, "source": self.args.source}
        if not self.ready.is_set():
            return {**meta, "status": "running", "next": "請保持工作台開啟，使用原 research_id 查 lab.result。"}
        return self.render(query, self.result, lab)

    @staticmethod
    def render(query, r, lab):
        meta = {"research_id": query.research_id, "symbol": r["symbol"], "source": r["source"]}
        x, p = r["now"], r["params"]
        if isinstance(query, Present):
            if query.candidate and not any(c["id"] == query.candidate and not c.get("reason") for c in x["list"]):
                raise problem("INVALID_CANDIDATE", "本次沒有這個可觀察的組合，請先查 comparison。")
            lab.present(query, r)
            return {**meta, "status": "published", "page": query.page, "candidate": query.candidate,
                    "message": "已送到實驗室。請使用者按「查看結果」開啟指定研究，保留目前畫面。"}
        answer = {**meta, "status": "done", "view": query.view, "as_of": r["date"],
                  "study_id": r["studyId"], "notice": NOTICE,
                  "units": "金額為美元，報酬與機率為小數。設定中的風險與涵蓋率為百分數。"}
        if query.view == "summary":
            review = None
            if p.get("portfolio"):
                try:
                    layout = grid_draft(r, x["pick"]) if x.get("pick") else None
                    review = layout["review"] if layout else review_layout(r)
                    if layout:
                        attach_startup(layout, lab.desk.service.state)
                        if "startup" in layout:
                            review["startup"] = layout["startup"]
                except HistoryError as exc:
                    review = review_layout(r)
                    review["blockers"].append(str(exc))
            return {**answer, "version": r["version"], "settings": p, "start": r["start"],
                    "as_of_hash": r["fp"], "provenance": r["provenance"], "basis": r["basis"],
                    "market": r["market"], "quality": r["diag"], "features": x["desc"],
                    "base": x["base"], "bands": x["bands"], "interval": x["bands"][p["band"]],
                    "decision": x["status"], "pick": x["pick"], "front": x["front"],
                    "assessment": x.get("assessment"), "allocation": x.get("allocation"),
                    "suitability": x.get("suitability"),
                    "suitability_usage": "估計日雙向網格模擬達標比例，滿分 100。非獲利機率，不取代風控或授權。",
                    "originals": x.get("originals", []), "review": review,
                    "comparison_basis": "相同日線、路徑與起始持股，不交易。各原網格按合計庫存獨立試算，不相加。",
                    "interval_usage": "研究區間不等於採用參數。未入選不修改網格、不恢復監控。",
                    "baseline": x["baseline"], "hold": x["hold"], "historical": r["summary"],
                    "skipped": r["skips"], "candidates": [c["id"] for c in x["list"]],
                    "assumptions": "日線收盤判斷，次日開盤模擬整股調整。未計股息、稅與盤中撮合。涵蓋率不是勝率。"}
        if query.view == "paths":
            tail = (1 - p["coverage"] / 100) / 2
            return {**answer, "quantiles": [tail, .25, .5, .75, 1-tail], "daily": x["fan"], "seed": x["seed"]}
        if query.view == "comparison":
            rows = []
            for c in x["list"]:
                row = {key: c[key] for key in ("id", "reason", "minNet", "q", "initial", "cash0", "ok",
                                              "gates", "fail", "excess") if key in c}
                if "stats" in c:
                    row.update({k: c["stats"][k] for k in ("avg", "dd95", "ddBreak", "es", "tight", "paid")})
                rows.append(row)
            return {**answer, "candidates": rows, "pick": x["pick"], "decision": x["status"],
                    "originals": x.get("originals", []), "allocation": x.get("allocation"),
                    "assessment": x.get("assessment")}
        if query.view == "history":
            return {**answer, "summary": r["summary"], "skipped": r["skips"],
                    "periods": [{k: v for k, v in f.items() if k not in {"bands", "scores"}}
                                for f in r["folds"]]}
        candidate = next((c for c in x["list"] if c["id"] == query.candidate), None)
        if query.candidate and not candidate:
            raise problem("INVALID_CANDIDATE", "本次未試算此組合，請先查 comparison。")
        if query.view == "candidate":
            try:
                draft = grid_draft(r, query.candidate)
                attach_startup(draft, lab.desk.service.state)
            except HistoryError as exc:
                draft = {"unavailable": str(exc)}
            return {**answer, "candidate": candidate, "pick": x["pick"], "grid_preview": draft}
        check = r.get("check")
        if not check:
            raise problem("NO_VALIDATION", r.get("checkError") or "後續日線不足一期，請指定較早的估計日。")
        key = query.candidate or x["pick"]
        if key and key not in check["runs"]:
            raise problem("INVALID_CANDIDATE", "此組合無法建立，請查比較結果。")
        return {**answer, "through": r["checkEnd"], "actual": check["actual"], "observed": key,
                "result": check["runs"][key] if key else check["passive"], "baseline": check["passive"],
                "hold": check["hold"], "full_hash": r["fullfp"]}


class GridLab:
    """Ephemeral grants and notifications are separate from the owner's research archive."""

    def __init__(self, desk, directory):
        self.desk = desk
        self.store = StudyStore(directory)
        self.jobs = {}
        self.notice = None
        self.notice_generation = None
        self._grid_offer = None

    def grid_offer(self):
        """One short-lived handoff to the editor, scoped to the current sign-in."""
        with self.desk.lock:
            if self._grid_offer:
                key, generation, deadline, _ = self._grid_offer
                if generation == self.generation() and time.monotonic() < deadline:
                    return key
                self._grid_offer = None
            return None

    def offer_grid(self, generation, draft):
        with self.desk.lock:
            if generation is None or generation != self.generation():
                raise HistoryError("帳戶已切換，請重新開啟研究。")
            if self.grid_offer():
                raise HistoryError("工作台尚有一份待開啟的研究。請先回工作台完成目前操作。")
            self._grid_offer = (uuid.uuid4().hex, generation, time.monotonic() + 90, draft)

    def take_grid(self, key):
        with self.desk.lock:
            if key != self.grid_offer():
                raise HistoryError("這份研究已開啟或逾時。請回實驗室重新帶入。")
            draft = self._grid_offer[3]
            self._grid_offer = None
            return draft

    def generation(self):
        """Only a connected, selected account can open or continue a study."""
        return account_generation(self.desk.service)

    def require_login(self):
        if self.generation() is None:
            raise login_required(LOGIN_MESSAGE)

    def current_notice(self):
        if self.notice_generation != self.generation():
            self.notice = None
        return self.notice

    def present(self, request, result, focus=True):
        self.notice_generation = self.generation()
        self.notice = {"id": uuid.uuid4().hex, **request.model_dump(), "focus": focus,
                       "symbol": result["symbol"], "date": result["date"]}

    def clear(self):
        for job in self.jobs.values():
            job.ready.set()
        self.jobs.clear()
        if self.notice:
            self.notice = {**self.notice, "focus": False}

    def _validate(self, ticket):
        self.require_login()
        self.desk.validate(ticket, "lab")
        state = self.desk.service.state
        if (state.get("owner"), state.get("generation")) != ticket.context or state.get("closing"):
            raise Refused("CONTEXT_CHANGED", "工作階段已變更，請重新開啟 MCP。")

    def active(self):
        now = time.monotonic()
        for key, job in list(self.jobs.items()):
            if job.until <= now:
                if not job.ready.is_set():
                    job.finish(error=problem("LAB_TIMEOUT", "研究逾時，請確認工作台視窗仍開啟。"))
                else:
                    self.jobs.pop(key)
            elif not job.ready.is_set():
                return job
        return None

    def bind_portfolio(self, ticket, args):
        require(ticket.access, "lab", "read", "positions")
        visible = {g["strategy_id"]: g for g in research_grids(self.desk.service.state, ticket)}
        if any(sid not in visible for sid in args.strategy_ids):
            raise Refused("OUT_OF_SCOPE", "網格不在本次授權範圍內，或已封存。")
        grids = [visible[sid] for sid in args.strategy_ids]
        first, settings = grids[0], args.settings
        if args.symbol and args.symbol != first["symbol"] or any(g["symbol"] != first["symbol"] for g in grids):
            raise problem("LAB_GRID_MISMATCH", "研究資料與所有網格須為同一標的。")
        args.symbol = first["symbol"]
        for key in ("quantity", "currency", "direction"):
            if any(g["settings"][key] != first["settings"][key] for g in grids):
                raise problem("LAB_GRID_MISMATCH", "每次股數、結算幣別或方向不同，請分開研究。")
        quantity, inventory = first["settings"]["quantity"], sum(g["inventory"] for g in grids)
        if (settings.fixed_quantity not in (None, quantity) or settings.initial_inventory not in (None, inventory)):
            raise problem("LAB_GRID_MISMATCH", "指定股數與帳本快照不同，請重新核對，或不帶入網格自行試算。")
        settings.fixed_quantity, settings.initial_inventory = quantity, inventory
        if settings.grid is None:
            settings.grid = "linear"
        return {"grids": grids, "target_id": first["strategy_id"] if len(grids) == 1 else args.target_id}

    def load_study(self, key, ticket=None):
        found = self.store.load(key, ticket.access if ticket else None)
        if not found:
            return None
        # A history grant alone must not reopen another account's positions or
        # bypass a later restriction to specific grids.
        portfolio = found["result"]["params"].get("portfolio")
        if portfolio:
            if ticket:
                require(ticket.access, "read", "positions")
            allowed = {g["strategy_id"] for g in research_grids(self.desk.service.state, ticket, include_archived=True)}
            if not all(g["strategy_id"] in allowed for g in portfolio["grids"]):
                return None
        return found

    def call(self, ticket, args):
        with self.desk.lock:
            if isinstance(args, LabRun) and args.strategy_ids:
                require(ticket.access, "lab", "read", "positions")
            self._validate(ticket)
            active = self.active()
            if isinstance(args, HistoryQuery):
                self.desk.validate(ticket, "lab_history")
                return self.store.browse(args, ticket.access)
            if isinstance(args, LabRun):
                portfolio = self.bind_portfolio(ticket, args) if args.strategy_ids else None
                if ticket.access.symbols and args.symbol not in ticket.access.symbols:
                    raise Refused("OUT_OF_SCOPE", "此代號不在本次開放的研究範圍內。")
                if args.source == "superpy" and ticket.access.mode == "demo":
                    raise problem("LAB_SOURCE_UNAVAILABLE", "離線展示不會取行情。請使用者改用「行情模擬」並開放實驗室權限。")
                if active:
                    raise Refused("LAB_BUSY", "已有研究進行中，請先查原研究。", research_id=active.id)
                while len(self.jobs) >= 6:
                    self.jobs.pop(next(iter(self.jobs)))
                job = Research(ticket, args, portfolio=portfolio)
                self.jobs[job.id] = job
                query = LabResult(research_id=job.id)
                self.desk.event("research", capability="lab", status="開始研究")
            else:
                query = args
                job = self.jobs.get(args.research_id)
                if not job or job.ticket is not ticket:
                    if "lab_history" not in ticket.access.capabilities:
                        raise Refused("LAB_NOT_FOUND", "本次沒有此研究，翻閱過往研究需另開權限。")
                    self.desk.validate(ticket, "lab_history")
                    found = self.load_study(args.research_id, ticket)
                    if not found:
                        raise Refused("LAB_NOT_FOUND", "找不到本次授權範圍內的研究。")
                    return Research.render(query, found["result"], self)
        # A slow study is resumable. Never hold the trading actor or permission lock while waiting.
        job.ready.wait(4)
        with self.desk.lock:
            self._validate(ticket)
            if self.jobs.get(job.id) is not job:
                raise Refused("LAB_NOT_FOUND", "本次研究已失效。")
            return job.answer(query, self)

    def _check(self, job):
        with self.desk.lock:
            self._validate(job.ticket)
            if self.active() is not job:
                raise Refused("LAB_NOT_FOUND", "研究已結束。")

    def claim(self, key):
        with self.desk.lock:
            job = self.active()
            if not job or job.id != key or job.claimed:
                raise Refused("LAB_NOT_FOUND", "研究已由另一個工作台視窗接手或已結束。")
            self._check(job)
            job.claimed = True
            data = job.args.model_dump(exclude_none=True, exclude={"strategy_id", "strategy_ids", "target_id"})
            if job.portfolio:
                data["settings"]["portfolio"] = job.portfolio
            if job.args.settings.fixed_quantity is not None or job.args.settings.initial_inventory is not None:
                data["settings"]["capital_source"] = ("specified" if job.args.settings.capital is not None else "default")
        try:
            if job.args.source == "superpy":
                feed = self.desk.service.lab_feed
                snapshot = feed.read(job.args.symbol, lambda: self._check(job))
                data["rows"] = snapshot["rows"]
                job.provenance = snapshot["provenance"]
            elif job.args.source != "csv":
                data["csv"] = (ROOT / "AAPL.csv").read_text(encoding="utf-8")
            self._check(job)
            return data
        except DailyError as exc:
            error = problem(exc.code, str(exc))
        except Refused as exc:
            error = exc
        except Exception:
            error = problem("DATA_UNAVAILABLE", "實驗室無法取得日線，請確認工作台連線與資料來源。")
        with self.desk.lock:
            if self.active() is job:
                job.finish(error=error)
        raise error

    def complete(self, completion):
        with self.desk.lock:
            job = self.active()
            if not job or job.id != completion.research_id or not job.claimed:
                raise Refused("LAB_NOT_FOUND", "本次研究已失效。")
            self._check(job)
            result = completion.result
            if completion.error:
                job.finish(error=problem("LAB_INPUT", completion.error))
            elif (not result or result.get("symbol") != job.args.symbol or result.get("source") != job.args.source
                  or not isinstance(result.get("params"), dict) or result["params"].get("portfolio") != job.portfolio
                  or any(result["params"].get(k) != getattr(job.args.settings, k)
                         for k in ("fixed_quantity", "initial_inventory"))
                  or (job.args.as_of and result.get("date") != job.args.as_of)
                  or not all(k in result for k in ("now", "params", "date", "studyId", "summary", "folds"))):
                job.finish(error=problem("LAB_INVALID", "研究回覆與提交資料不符，已捨棄。"))
            else:
                result["provenance"] = job.provenance
                try:
                    self.store.save(job.id, "agent", result)
                except HistoryError as exc:
                    job.finish(error=problem("LAB_SAVE_FAILED", str(exc)))
                    raise
                job.finish(result=result)
                self.present(Present(research_id=job.id), result, focus=False)
            self.desk.event("research", capability="lab", status="未完成" if job.error else "研究完成")
            return {"accepted": True}
