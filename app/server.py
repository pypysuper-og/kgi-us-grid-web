import asyncio
from contextlib import asynccontextmanager
from datetime import date
import hashlib
from io import BytesIO
import os
import re
from pathlib import Path
import secrets
from urllib.parse import urlsplit
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .service import Service
from .endpoint import publish_endpoint
from .agent_desk import AgentDesk
from .agent_tools import ConfigChange, Decision, Refused, ReviewNotice
from .grid_lab import Completion, LAB_POLICY, LOGIN_MESSAGE, lab_document
from .lab_history import HistoryError, HistoryQuery, Save, StudyKey
from .lab_data import DailyRequest, DailyError
from .lab_grid import GridChoice, grid_draft, merge_note, research_grids
from .lab_startup import Scenario, attach_startup, scenario

STATIC = Path(__file__).parent / "static"


def showcase_document():
    """Use the maintained workbench markup and modules, with fake IO installed first."""
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    page = re.sub(r'<script src="/static/showcase-player\.js" defer></script>', '', page)
    page = page.replace('/static/', '/showcase/assets/')
    page = page.replace('</head>', '<link rel="stylesheet" href="/showcase/assets/showcase.css">'
                        '<script src="/showcase/assets/showcase-adapter.js" defer></script></head>')
    return page.replace('</body>', '<script src="/showcase/assets/showcase-ui.js" defer></script></body>')


def showcase_assets():
    return set(re.findall(r'/showcase/assets/([a-z0-9-]+\.(?:js|css|svg|ico))', showcase_document()))
ACTIONS = {
    "simulation_exit",
    "simulation_exit_status",
    "unarchive",
    "inventory_handoff",
    "inventory_handoff_status",
    "position_adjustment",
    "position_adjustment_status",
    "strategy_export",
    "strategy_import",
    "history",
    "grid_layout",
    "market_watch",
    "preview",
    "start_preview",
    "create",
    "edit",
    "archive",
    "start",
    "stop",
    "quote",
    "reconcile",
    "login",
    "select_account",
    "lookup",
    "logout",
    "fee",
    "opening_cost",
    "backup",
    "report",
    "import_legacy",
    "shutdown",
    "live_control",
    "reconnect",
    "order_diagnostics",
    "order_evidence",
    "retry_order",
    "recovery_preview",
    "recovery_confirm",
    "recovery_takeover",
    "bulk_stop",
    "ui_preferences",
    "library",
    "copy_params",
    "presentation_mode",
}


def runtime_path():
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    return Path(os.environ.get("KGI_GRID_RUNTIME", base / "KGI_US_Grid_Trading_Web" / "runtime"))


def runtime_identity(directory):
    normalized = os.path.normcase(os.path.abspath(directory))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class RuntimeLock:
    def __init__(self, path):
        self.path = path
        self.handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+b")
        self.handle.seek(0, 2)
        if self.handle.tell() == 0:
            self.handle.write(b"0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            self.handle = None
            raise RuntimeError("這個資料目錄已有工作台使用中") from None

    def release(self):
        if self.handle:
            self.handle.close()
            self.handle = None


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=80)
    payload: dict = Field(default_factory=dict)


def create_app(path=None, service_factory=Service):
    directory = Path(path) if path else runtime_path()
    service = service_factory(directory / "trading.sqlite3")
    agent = AgentDesk(service, runtime_identity(directory), directory)
    if isinstance(service, Service):
        service.agent = agent
    guard = RuntimeLock(directory / "instance.lock")
    token = secrets.token_urlsafe(32)
    instance = uuid.uuid4().hex

    @asynccontextmanager
    async def lifespan(app):
        guard.acquire()
        try:
            service.start()
            if app.state.listen_port:
                publish_endpoint(directory, {
                    "product": "kgi-us-grid-web", "protocol": 1,
                    "instance": instance, "pid": os.getpid(),
                    "runtime_id": runtime_identity(directory), "port": app.state.listen_port,
                    "launch_id": app.state.launch_id,
                })
            yield
        finally:
            try:
                agent.close()
                service.close()
            finally:
                # A blocked actor must retain custody of its DB lock until process exit.
                if not service.thread.is_alive() and service.cleanup_complete.is_set():
                    guard.release()

    app = FastAPI(
        title="KGI 美股網格工作台", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.service = service
    app.state.instance = instance
    app.state.shutdown_callback = None
    app.state.force_shutdown_callback = None
    app.state.activate_callback = None
    app.state.presentation_mode = "browser"
    app.state.desktop_ready = False
    app.state.listen_port = None
    app.state.launch_id = None

    @app.middleware("http")
    async def local_boundary(request: Request, call_next):
        host = request.headers.get("host", "")
        try:
            parsed = urlsplit("http://" + host)
            valid = parsed.hostname in ("127.0.0.1", "localhost") and parsed.username is None
        except ValueError:
            valid = False
        origin = request.headers.get("origin")
        # An opaque sandbox has a null origin. Only these credential-free, fixed
        # presentation assets may load from it; API and workbench guards stay intact.
        asset = request.url.path.removeprefix("/showcase/assets/")
        showcase_resource = request.method in {"GET", "HEAD"} and (
            request.url.path in {"/static/showcase.js", "/static/showcase.css"}
            or (request.url.path.startswith("/showcase/assets/") and asset in showcase_assets())
        )
        if (
            not valid
            or (not showcase_resource and (
                (origin and origin != f"http://{host}")
                or request.headers.get("sec-fetch-site") == "cross-site"
            ))
        ):
            return JSONResponse({"detail": "僅允許本機同來源操作"}, status_code=403)
        if request.method not in ("GET", "HEAD"):
            if not secrets.compare_digest(request.headers.get("x-grid-token", ""), token):
                return JSONResponse({"detail": "操作權杖失效，請重新整理"}, status_code=403)
            body = await request.body()
            if len(body) > 1_000_000:
                return JSONResponse({"detail": "請求過大"}, status_code=413)
        path = request.url.path
        lab_request = path == "/lab" or path.startswith(("/api/lab/", "/static/lab/"))
        if lab_request:
            generation = agent.lab.generation()
            if generation is None or request.headers.get("x-lab-generation", str(generation)) != str(generation):
                return JSONResponse({"code": "LOGIN_REQUIRED", "detail": LOGIN_MESSAGE}, status_code=401,
                                    headers={"Cache-Control": "no-store"})
            request.state.lab_generation = generation
        response = await call_next(request)
        if lab_request and agent.lab.generation() != generation:
            return JSONResponse({"code": "LOGIN_REQUIRED", "detail": LOGIN_MESSAGE}, status_code=401,
                                headers={"Cache-Control": "no-store"})
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if request.url.path in {"/lab", "/static/lab/index.html"}:
            response.headers["Content-Security-Policy"] = LAB_POLICY
        if request.url.path == "/static/showcase.html":
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                "connect-src 'none'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'; object-src 'none'"
            )
        return response

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/lab")
    @app.get("/static/lab/index.html", include_in_schema=False)
    def lab(request: Request):
        document = lab_document().replace("/*GENERATION*/", str(request.state.lab_generation))
        return Response(document, media_type="text/html")

    @app.get("/api/lab/ready")
    def lab_ready():
        # A locked window checks for a new sign-in without reading that account's data.
        return Response(status_code=204)

    @app.get("/static/showcase.html")
    def showcase():
        return Response(showcase_document(), media_type="text/html")

    @app.get("/showcase/assets/{name}")
    def showcase_asset(name: str):
        if name not in showcase_assets():
            raise HTTPException(404, "未知展示資源")
        return FileResponse(STATIC / name)

    @app.get("/api/session")
    def session():
        return {
            "token": token, "instance": instance, "version": "0.1.22",
            "force_shutdown_supported": app.state.force_shutdown_callback is not None,
        }

    @app.get("/api/health")
    def health():
        # Startup identity only; no credentials, account data or actor commands.
        return {
            "product": "kgi-us-grid-web",
            "protocol": 1,
            "instance": instance,
            "version": "0.1.22",
            "pid": os.getpid(),
            "runtime_id": runtime_identity(directory),
            "ready": service.thread.is_alive() and not service.stop_event.is_set() and service.error is None,
            "presentation_mode": app.state.presentation_mode,
            "desktop_ready": app.state.desktop_ready,
        }

    @app.get("/api/state")
    def state():
        return {**service.get_state(), "agent": agent.view()}

    def workbench_only(request):
        if (request.headers.get("origin") != "http://" + request.headers.get("host", "")
                or request.headers.get("sec-fetch-site") != "same-origin"):
            raise HTTPException(403, "請在工作台操作 AI 權限")

    @app.post("/api/lab/daily")
    def lab_daily(request: Request, query: DailyRequest):
        workbench_only(request)
        try:
            return service.lab_feed.read(query.symbol)
        except DailyError as exc:
            raise HTTPException(409, str(exc)) from None
        except Exception:
            raise HTTPException(409, "SuperPy 日線無法取得，請核對行情連線與資料權限。") from None

    @app.exception_handler(HistoryError)
    async def history_error(request: Request, exc: HistoryError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.post("/api/lab/grids")
    def lab_grids(request: Request):
        workbench_only(request)
        return {"grids": research_grids(service.get_state())}

    @app.post("/api/lab/startup")
    def lab_startup(request: Request, data: Scenario):
        workbench_only(request)
        try:
            return scenario(service.get_state(), data)
        except (ValueError, ArithmeticError) as exc:
            message = str(exc) if type(exc) is ValueError else "請檢查試算價格、間距與庫存範圍"
            raise HistoryError(message) from None

    @app.post("/api/lab/save")
    def lab_save(request: Request, study: Save):
        workbench_only(request)
        agent.lab.store.save(study.research_id, "manual", study.result)
        return {"saved": True, "research_id": study.research_id, "expiry": study.result["now"].get("expiry"),
                "merge_note": merge_note(study.result)}

    @app.post("/api/lab/history")
    def lab_history(request: Request, query: HistoryQuery):
        workbench_only(request)
        return agent.lab.store.browse(query)

    @app.post("/api/lab/study")
    def lab_study(request: Request, query: StudyKey):
        workbench_only(request)
        found = agent.lab.load_study(query.research_id)
        if not found:
            raise HTTPException(404, "找不到這份研究。")
        return {**found, "merge_note": merge_note(found["result"])}

    @app.post("/api/lab/grid")
    def lab_grid(request: Request, choice: GridChoice):
        workbench_only(request)
        study = agent.lab.load_study(choice.research_id)
        if not study:
            raise HistoryError("找不到這份研究，請確認已存入研究紀錄。")
        draft = grid_draft(study["result"], choice.candidate)
        if choice.action != "send":
            attach_startup(draft, service.get_state())
        if choice.action == "send":
            if "review" in draft and not draft["review"]["draft_operation"]:
                raise HistoryError("這組研究僅供對照，請核對候選與接管設定。")
            agent.lab.offer_grid(request.state.lab_generation, draft)
            if app.state.activate_callback:
                try:
                    app.state.activate_callback()
                except (OSError, ValueError):
                    pass  # The workbench can still receive the draft when it regains focus.
        return draft

    @app.post("/api/lab/grid/{key}")
    def lab_grid_take(request: Request, key: str):
        workbench_only(request)
        return agent.lab.take_grid(key)

    @app.post("/api/lab/notice")
    def lab_notice(request: Request):
        workbench_only(request)
        return agent.lab.current_notice()

    @app.post("/api/lab/seen")
    def lab_seen(request: Request, query: StudyKey):
        workbench_only(request)
        with agent.lock:
            if agent.lab.notice and agent.lab.notice["id"] == query.research_id:
                agent.lab.notice = None
        return {"seen": True}

    @app.post("/api/lab/claim")
    def lab_claim(request: Request, query: StudyKey):
        workbench_only(request)
        try:
            return agent.lab.claim(query.research_id)
        except Refused as exc:
            raise HTTPException(409, exc.body["message"]) from None

    @app.post("/api/lab/complete")
    def lab_complete(request: Request, report: Completion):
        workbench_only(request)
        try:
            return agent.lab.complete(report)
        except Refused as exc:
            raise HTTPException(409, exc.body["message"]) from None

    @app.post("/api/agent/view")
    def agent_view(request: Request):
        workbench_only(request)
        return agent.view(True)

    @app.post("/api/agent/config")
    def configure_agent(request: Request, change: ConfigChange):
        workbench_only(request)
        try:
            return agent.configure(change)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except Exception:
            raise HTTPException(503, "MCP 未就緒，請確認本機工具可用後再重試。") from None

    @app.post("/api/agent/notice")
    def review_notice(request: Request, notice: ReviewNotice):
        workbench_only(request)
        return agent.notice(notice)

    @app.post("/api/agent/{action}")
    def decide_agent(request: Request, action: str, decision: Decision):
        workbench_only(request)
        if action == "defer-live":
            return agent.defer_live(decision)
        if action == "live-result":
            try:
                return agent.live_result(decision)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
        if action not in ("review", "check-live", "confirm-live"):
            raise HTTPException(404, "未知操作")
        try:
            return agent.decide(decision, final=action == "confirm-live", check=action == "check-live")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/api/desktop/activate")
    def activate_desktop():
        if not app.state.activate_callback:
            raise HTTPException(409, "目前不是桌面模式或視窗尚未就緒")
        try:
            return app.state.activate_callback()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get("/api/diagnostics")
    def diagnostics():
        result = service.audit.snapshot()
        result["actor_alive"] = service.thread.is_alive()
        return result

    @app.get("/api/audit/download")
    def audit_download():
        # Only the application's redacted audit; never vendor logs, credentials or DB.
        with service.audit.lock:
            data = service.audit.path.read_bytes()
        return Response(
            data,
            media_type="application/x-ndjson",
            headers={"Content-Disposition": f'attachment; filename="{service.audit.path.name}"'},
        )

    @app.post("/api/commands/{action}", status_code=202)
    def command(action: str, body: Command):
        if action not in ACTIONS:
            raise HTTPException(404, "未知操作")
        try:
            cid = service.submit(action, body.payload, body.request_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        result = service.get_result(cid) if action == "shutdown" else None
        return {
            "command_id": cid,
            "status": result["status"] if result else "queued",
            **({"shutdown_progress": result["shutdown_progress"]} if result else {}),
        }

    @app.post("/api/shutdown/force", status_code=202)
    async def force_shutdown(body: dict):
        if body != {"confirm": True, "instance": instance} or body.get("confirm") is not True:
            raise HTTPException(409, "請確認強制關閉這一個工作台")
        callback = app.state.force_shutdown_callback
        if callback is None:
            raise HTTPException(409, "此工作台沒有啟用強制關閉")
        try:
            scheduled = service.schedule_force_shutdown()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if scheduled:
            asyncio.get_running_loop().call_later(0.3, callback)
        return {"force_shutdown": "requested"}

    @app.get("/api/commands/{cid}")
    async def command_result(cid: str):
        result = service.get_result(cid)
        if not result:
            raise HTTPException(404, "操作紀錄已過期；請查詢帳本，不要重送交易")
        if result.get("result", {}).get("shutdown") and app.state.shutdown_callback:
            asyncio.get_running_loop().call_later(0.5, app.state.shutdown_callback)
        return result

    @app.get("/api/export.xlsx")
    async def export(day: str | None = None):
        if day:
            try:
                date.fromisoformat(day)
            except ValueError:
                raise HTTPException(422, "日期格式需為 YYYY-MM-DD") from None
        cid = service.submit("report", {"day": day}, uuid.uuid4().hex)
        for _ in range(100):
            result = service.get_result(cid)
            if result["status"] in ("done", "error"):
                break
            await asyncio.sleep(0.1)
        if result["status"] != "done":
            raise HTTPException(503, "報表尚未可用；請稍後再查")
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill

        report = result["result"]
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "損益與目前持倉"
        sheet.append(
            ["日期範圍", day or "全部", "成交日期時區", "America/New_York", "成本法", "移動加權平均"]
        )
        sheet.append(
            ["注意", "持倉與成本為目前值；成交時間不完整時成本依接收順序暫估、單日損益未知。非券商對帳單。"]
        )
        sheet.append(
            [
                "策略",
                "模式",
                "商品",
                "成本幣別",
                "目前股數",
                "目前總成本",
                "目前均價",
                "區間已實現",
                "費用完整",
                "版本",
                "成交時間完整",
                "成本順序暫估",
                "目前設定結算方式",
                "歷史成交結算方式",
            ]
        )
        for row in report["rows"]:
            values = [
                row[k]
                for k in (
                    "name",
                    "mode",
                    "symbol",
                    "currency",
                    "quantity",
                    "cost",
                    "average_cost",
                    "realized",
                    "fees_complete",
                )
            ] + [
                report["version"],
                row["time_complete"],
                row["cost_provisional"],
                row["current_settlement_currency"],
                ", ".join(row["historical_settlement_currencies"]),
            ]
            sheet.append(
                [
                    ("'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v)
                    for v in values
                ]
            )
        for cell in sheet[3]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = PatternFill("solid", fgColor="163D5A")
        for col in sheet.columns:
            sheet.column_dimensions[col[0].column_letter].width = 22
        sheet.freeze_panes = "A4"
        for title, headers, keys, records in (
            (
                "結算方式彙總",
                [
                    "策略",
                    "商品",
                    "送單結算方式",
                    "買入股數",
                    "賣出股數",
                    "買入金額 USD",
                    "賣出金額 USD",
                    "來源日期完整",
                ],
                [
                    "name",
                    "symbol",
                    "settlement_currency",
                    "buy_quantity",
                    "sell_quantity",
                    "buy_value_usd",
                    "sell_value_usd",
                    "time_complete",
                ],
                report["settlement_rows"],
            ),
            (
                "成交明細",
                [
                    "策略",
                    "商品",
                    "委託識別",
                    "送單結算方式",
                    "方向",
                    "股數",
                    "成交金額 USD",
                    "記錄時間",
                    "時間品質",
                    "來源時間",
                    "補登來源",
                    "補登成交價 USD",
                    "補登費用 USD",
                    "外部單號",
                    "入帳時間",
                ],
                [
                    "name",
                    "symbol",
                    "order_id",
                    "settlement_currency",
                    "side",
                    "quantity",
                    "value",
                    "time",
                    "time_quality",
                    "source_time",
                    "origin",
                    "manual_price",
                    "manual_fee",
                    "reference",
                    "received_at",
                ],
                report["fill_details"],
            ),
        ):
            extra = workbook.create_sheet(title)
            extra.append(
                [
                    "說明",
                    "TWD=台幣結算；MUT=外幣結算。金額皆為 USD，未換匯或推估實際扣款。單日報表排除來源日期未知成交。",
                ]
            )
            extra.append(headers)
            for record in records:
                values = [record.get(k, "") for k in keys]
                extra.append(
                    [
                        "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v
                        for v in values
                    ]
                )
            extra.freeze_panes = "A3"
            for cell in extra[2]:
                cell.font = Font(color="FFFFFF", bold=True)
                cell.fill = PatternFill("solid", fgColor="163D5A")
            for col in extra.columns:
                extra.column_dimensions[col[0].column_letter].width = 24
        output = BytesIO()
        workbook.save(output)
        return Response(
            output.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="grid-pnl-{day or "all"}.xlsx"'},
        )

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
