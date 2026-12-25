"""Public tool contracts. No generic command bridge or owner consent is exposed."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, TypeAdapter, model_validator

from .lab_data import SYMBOL_PATTERN
from .lab_history import HistoryQuery, Present
from .models import StrategyInput
from .position_adjustment import ManualTrade

CAPABILITIES = {
    "read": "查看網格與試算",
    "lab": "網格實驗室（連線模式含 SuperPy 日線）",
    "lab_history": "查看過往研究（含手動與 CSV 結果）",
    "positions": "查詢已分配股數",
    "cost": "查詢成本與損益",
    "history": "查詢成交紀錄",
    "draft": "建立與查看草稿",
    "delete_draft": "刪除草稿",
    "create": "新增網格",
    "edit": "修改暫停網格",
    "reset": "重設網格基準",
    "archive": "封存與還原",
    "handoff": "交接部位與合併",
    "adjust": "調減部位與補登明細",
    "simulate": "啟動模擬監控",
    "exit": "結束模擬部位",
    "stop": "停止新單",
    "cancel": "嘗試撤銷未成交單",
    "live": "申請啟動實單監控",
}
MODES = {"demo": "離線展示", "paper": "行情模擬", "live": "正式交易"}
Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,80}$")]
Revision = Annotated[int, Field(strict=True, ge=1)]
Symbol = Annotated[str, Field(pattern=r"^[A-Z0-9./_-]{1,24}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Access(Strict):
    mode: Literal["demo", "paper", "live"] = "demo"
    capabilities: list[Id] = Field(default_factory=lambda: ["read"], max_length=24)
    # UI provenance only. A dependent query is still checked against capabilities.
    linked_queries: list[Literal["positions", "history"]] = Field(default_factory=list, max_length=2)
    symbols: list[Symbol] = Field(default_factory=list, max_length=30)
    # None selects the mode's grids. An explicit empty list selects no existing grid.
    strategy_ids: list[Id] | None = Field(default=None, max_length=100)
    new_limit: int = Field(default=1, strict=True, ge=0, le=15)
    minutes: Literal[0, 15, 60] = 0

    @model_validator(mode="after")
    def linked_scope(self):
        for query in self.linked_queries:
            sources = {"adjust"} if query == "history" else {"handoff", "adjust", "exit"}
            if query not in self.capabilities or not sources.intersection(self.capabilities):
                raise ValueError("請核對交接與部位查詢的連動權限")
        return self


class LabSettings(Strict):
    """Omit a field to use the same engine default as the interactive experiment."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    lookback: Literal["auto", 14, 21, 42, 63, 126, 252, 504] | None = None
    horizon: Literal[5, 10, 20, 40, 60] | None = None
    paths: Literal[1000, 2000, 5000, 10000, 20000] | None = None
    block: int | None = Field(default=None, ge=1, le=63)
    seed: int | None = Field(default=None, ge=1, le=4294967295)
    coverage: Literal[80, 90, 95, 99] | None = None
    model: Literal["bootstrap", "garch"] | None = None
    band: Literal["path", "center", "equal", "terminal"] | None = None
    grid: Literal["both", "linear", "log"] | None = None
    capital: float | None = Field(default=None, ge=1, le=1e9)
    fixed_quantity: int | None = Field(default=None, ge=1, le=1_000_000, description="固定每次整股股數。省略時依資金和格數換算。")
    initial_inventory: int | None = Field(default=None, ge=0, le=150_000_000, description="研究起始持股。以估計日收盤價計入模擬總資產。")
    bps: float | None = Field(default=None, ge=0, le=500)
    minFee: float | None = Field(default=None, ge=0, le=1000)
    drawdown: float | None = Field(default=None, ge=0.1, le=100)
    probability: float | None = Field(default=None, ge=0, le=100)
    maxFull: float | None = Field(default=None, ge=0, le=100)


class LabRun(Strict):
    source: Literal["superpy", "apple", "range", "trend", "shock", "csv"]
    symbol: str | None = Field(default=None, pattern=SYMBOL_PATTERN)
    as_of: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    settings: LabSettings = Field(default_factory=LabSettings)
    csv: str | None = Field(default=None, min_length=1, max_length=55_000)
    strategy_id: Id | None = Field(default=None, description="唯讀帶入一個網格。多組請改用 strategy_ids。")
    strategy_ids: list[Id] | None = Field(default=None, min_length=1, max_length=15,
                                         description="同標的、方向、結算幣別和每次股數，合計各自獨立的帳本庫存。")
    target_id: Id | None = Field(default=None, description="可指定預計保留的網格。多組時不猜測接管方。")

    @model_validator(mode="after")
    def bind_source(self):
        fixed = {"apple": "AAPL", "range": "LAB-R", "trend": "LAB-T", "shock": "LAB-J"}
        if self.source in fixed:
            if self.symbol and self.symbol != fixed[self.source]:
                raise ValueError("指定代號與範例不符")
            self.symbol = fixed[self.source]
        if self.strategy_id is not None:
            if self.strategy_ids is not None:
                raise ValueError("請擇一指定網格")
            self.strategy_ids = [self.strategy_id]
        ids = self.strategy_ids or []
        if (len(ids) != len(set(ids)) or (self.target_id and self.target_id not in ids)
                or (ids and self.source in ("range", "trend", "shock"))):
            raise ValueError("請核對網格與研究來源")
        if not (self.symbol or ids) or (self.source == "csv") != (self.csv is not None):
            raise ValueError("SuperPy 和 CSV 需要代號，只有 CSV 接受日線文字")
        return self


class LabResult(Strict):
    research_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    view: Literal["summary", "paths", "comparison", "candidate", "history", "reveal"] = "summary"
    candidate: str | None = Field(default=None, pattern=r"^(linear|log)-(4|6|8|12|16|24|32|48|64)$")

    @model_validator(mode="after")
    def validate_candidate(self):
        if (self.view == "candidate" and not self.candidate) or (
            self.candidate and self.view not in {"candidate", "reveal"}
        ):
            raise ValueError("查閱單一格數需指定 candidate，只有 candidate、reveal 可用")
        return self


class Grid(Strict):
    strategy_id: Id


class Target(Grid):
    revision: Revision


class Trial(Strict):
    params: StrategyInput


class Create(Trial):
    action: Literal["create"]
    start: StrictBool = False


class Edit(Target):
    action: Literal["edit"]
    params: dict = Field(min_length=1, description="只傳要改的 StrategyInput 欄位，不能改商品、模式或期初帳。")
    reset_anchor: StrictBool = False
    pause_first: StrictBool = False
    start: StrictBool = False


class Lifecycle(Target):
    action: Literal["start", "archive", "restore", "simulation_exit"]


class Stop(Target):
    action: Literal["stop"]
    cancel: StrictBool | None = Field(default=None, description="有未成交單且未指定時，先回傳問題讓 Agent 詢問使用者。")


class SaveDraft(Trial):
    action: Literal["save_draft"]


class DraftId(Strict):
    entry_id: Id


class DeleteDraft(DraftId):
    action: Literal["delete_draft"]
    revision: Revision


class Transfer(Target):
    action: Literal["handoff", "merge"]
    target_id: Id
    target_revision: Revision
    replace_duplicate: StrictBool = Field(default=False, description="僅更正同一批持股的重複期初登記，不加總。")
    combine_positions: StrictBool = Field(default=False, description="目標有同股數期初時，經確認屬兩筆獨立部位才選此項。")


class Adjustment(Target):
    action: Literal["reduce", "record_trades"]
    trades: list[ManualTrade] | None = Field(default=None, min_length=1, max_length=50)
    keep_unallocated: Annotated[int, Field(strict=True, gt=0)] | None = None


class Submit(Strict):
    plan_id: Id
    request_id: Id
    replaces_plan_id: Id | None = Field(default=None, description="僅在使用者要求改送新版時填入原待審編號。")


class Status(Strict):
    plan_id: Id | None = None
    preview_id: Id | None = None

    @model_validator(mode="after")
    def one_reference(self):
        if (self.plan_id is None) == (self.preview_id is None):
            raise ValueError("請提供一個預覽編號或計畫編號")
        return self


class History(Grid):
    limit: int = Field(default=20, ge=1, le=50, strict=True)


class Decision(Strict):
    plan_id: Id
    approve: StrictBool
    revision: Revision
    acknowledge_unallocated: StrictBool = False
    additional_ids: list[Id] = Field(default_factory=list, max_length=127)
    check_id: Id | None = None


class ReviewNotice(Strict):
    plan_id: Id
    revision: Revision
    kind: Literal["displayed", "opened", "settings_opened", "settings_submitted", "received",
                  "rendered", "visible", "visibility", "confirm_clicked"]
    stage: Literal["owner_review", "live_settings", "ready_to_check", "checking", "rechecking",
                   "final_confirmation", "discrepancy"] | None = None
    attempt: int = Field(default=0, ge=0, strict=True)
    stage_at: str | None = Field(default=None, max_length=64)
    visible: StrictBool | None = None
    focused: StrictBool | None = None
    observed_ms: int | None = Field(default=None, ge=0, le=9_999_999_999_999, strict=True)


class ConfigChange(Strict):
    revision: int = Field(strict=True, ge=0)
    access: Access | None = None


Operation = Annotated[
    Create | Edit | Lifecycle | Stop | SaveDraft | DeleteDraft | Transfer | Adjustment,
    Field(discriminator="action"),
]


class Preview(Strict):
    preview_id: Id | None = Field(default=None, description="可預先指定唯一的查詢編號，遺失回覆時以此查詢。不可用來提交。")
    objective: str = Field(default="", max_length=120, pattern=r"^[^\x00-\x1f\x7f]*$")
    operations: list[Operation] | None = Field(default=None, min_length=1, max_length=30)
    operation: Operation | None = None

    @model_validator(mode="after")
    def one_form(self):
        if (self.operations is None) == (self.operation is None):
            raise ValueError("請用 operations 提交整份計畫，或用 operation 提交單一操作。")
        return self


TOOLS = {
    "session.info": (Strict, "可在登入前查詢。account_status 說明帳戶是否可用，tasks 列出研究、整併、修改、草稿和啟動各缺哪些權限和資料。不含帳號。"),
    "lab.run": (LabRun, (
        "所有 lab 工具需使用者先登入 SuperPy 並選定帳戶。執行後新增一筆研究，完成時通知實驗室。"
        "source=superpy 取美股日線（行情模擬或正式模式），需大寫 symbol。"
        "apple 為 AAPL 歷史教學樣本，range/trend/shock 為合成資料，csv 需 symbol 及單檔日線文字 csv。"
        "請明確選來源，不能擅自替換。as_of 為美東估計日，預設最新一筆。settings.lookback 預設 auto，"
        "依截至估計日的資料選 14 至 252 日，至少需 15 筆。指定固定日數不自動縮短。settings 可省略，金額美元、bps 單邊基點、"
        "風險上限和涵蓋率用百分數。研究既有網格另需 read、positions。用 strategy_id 或 strategy_ids 帶入每次股數與合計庫存，"
        "同一批重複登記不能相加。可指定 target_id 比較接管設定。未帶入時可設 settings.fixed_quantity 與 initial_inventory。"
        "capital 是含持股市值的模擬總資產。等待時用原 research_id 查 lab.result。研究不會寫入網格或啟動監控。"
    )),
    "lab.history": (HistoryQuery, (
        "登入選帳後需另開過往研究權限。分頁讀取手動與 Agent 研究摘要，最新在前。origin=manual/agent，"
        "search 可輸入代號或日期，下一頁把 next 傳給 before。使用 research_id 查 lab.result 或 lab.show。"
    )),
    "lab.show": (Present, (
        "登入選帳後，把已完成的研究送到實驗室供使用者點選，可指定頁面 page 和觀察的 candidate。"
        "新研究已自動送達，僅在使用者要看指定研究時呼叫。不覆蓋編輯中的設定或自動揭曉後續。"
    )),
    "lab.result": (LabResult, (
        "登入選帳後查原研究。view=summary 含實際回看日數 settings.lookback、paths 路徑分位數、comparison 全部格數、candidate 格線成本與壓力情境"
        "（需 candidate 如 linear-12，grid_preview 是工作台固定價差的換算預覽）、history 逐期驗證。"
        "帶入網格時，review.merge_status 與 merge_blockers 說明能否單獨預覽整併。blockers 僅說明草稿限制。"
        "merge_operation、draft_operation 僅供取得授權後送 plan.preview，"
        "整併會封存來源，另存草稿不會修改接管網格。只有使用者要揭曉時用 reveal 讀估計日後結果，可指定 candidate。"
        "pick 為 null 時不可代選參數或據此送單。若另有整併需求，可單獨預覽保留接管方原設定的 merge_operation。"
    )),
    "grid.list": (Strict, "列出範圍內的網格、模式、狀態、版本和在途筆數。"),
    "grid.get": (Grid, "讀取網格設定。期初股數與成本另受權限限制。"),
    "grid.preview": (Trial, "以指定參數試算網格，不儲存、不啟動。金額可用十進位字串，日期為台灣 YYYY-MM-DD。"),
    "position.summary": (Grid, "查詢網格帳本的已分配股數。非券商可賣股數。"),
    "grid.fills": (History, "查詢所選網格的近期成交。"),
    "draft.list": (Strict, "查看範圍內具有商品與模式的草稿識別碼、名稱及版本。"),
    "draft.get": (DraftId, "查看所選草稿的設定。"),
    "plan.preview": (Preview, (
        "慢查核會先回 running 和 preview_id。請依 feedback 用 operation.status 查同一次預覽，不重送。"
        "可在呼叫前自行產生唯一 preview_id，以便回覆遺失時查詢。只有取得 status=preview 和 plan_id 才可提交。"
        "同一目標用一份 operations 陣列預覽所有項目，可提供簡短 objective。單項也接受 operation。"
        "一組網格只列一次。create/edit 可附 start=true，edit 可用 pause_first=true 先停沒有掛單的監控。"
        "正式網格改格線請先比較 startup 的保留與重設錨點試算，向本人說明首買賣點、已跨股數與限價合計。"
        "缺有效行情是待估。勿代選 reset_anchor 或把格線總數當成已觸價股數。"
        "startup_policy 可用 continue、limit 搭配 startup_max_levels 或 recross。"
        "若回傳 needs_input，請先在對話中詢問使用者，依選擇更新該項後重新預覽整份，未答覆不可代選。"
        "handoff 交接後兩邊保持暫停，merge 同時封存來源。空目標移交，有獨立部位時加總股數與成本，"
        "各自保留已實現損益，保留目標設定及錨點。同股數未異動期初須先詢問是 combine_positions 或 replace_duplicate。"
        "僅 delete_draft 會刪除，已建網格請 archive。reduce 只調減股數，record_trades 須真實明細。"
        "需本人確認的計畫由工作台審核，不能以文字或工具代批。"
    )),
    "plan.submit": (Submit, (
        "用原 plan_id 與唯一 request_id 提交一次。待本人審核不倒數。收到 pending 或等待本人操作時，"
        "回報編號、項目與下一步，暫停後續，不輪詢、不重送。等本人通知後用 operation.status 查原計畫。"
        "若本人要求用新版取代仍待審的舊版，可填 replaces_plan_id，必須涵蓋舊版目標並重新核准。"
    )),
    "operation.status": (Status, "唯讀查詢，編號二選一。預覽用 preview_id 查排隊、查核、拒絕、待補資料、到期或完整預覽。"
                          "提交後等使用者通知，再以 plan_id 核對階段、各項結果及下一步。"
                          "核准不等於啟動。確認實際結果後才繼續已授權工作。只限原授權，查詢不會執行或重送。"),
}


def catalog():
    return [{"name": name, "description": description, "inputSchema": TypeAdapter(model).json_schema()}
            for name, (model, description) in TOOLS.items()]


class Refused(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.body = {"code": code, "message": message, "retryable": False, **details}


ACCOUNT_MESSAGE = "請先在工作台登入 SuperPy 並選定帳戶，再使用需要帳戶的功能。"


def login_required(message=ACCOUNT_MESSAGE):
    return Refused("LOGIN_REQUIRED", message, feedback={
        "action": "ask_user",
        "message": "請使用者自行在工作台登入並選定帳戶。請勿索取登入資料或自動重送操作。",
    })


def account_generation(service):
    state = service.state
    if (state.get("owner") and state.get("broker_connected") and not state.get("closing")
            and not service.error and not service.shutdown_requested.is_set()):
        return state.get("generation")
    return None


def require(access, *codes):
    missing = [key for key in dict.fromkeys(codes) if key not in access.capabilities]
    if missing:
        labels = "、".join(CAPABILITIES[key] for key in missing)
        raise Refused("PERMISSION_DISABLED", f"使用者已關閉「{labels}」，請至工作台的 AI 權限設定確認。",
                      capability=missing[0], missing=missing,
                      feedback={"action": "inform_user", "message": "請一次列出本次任務缺少的權限。可改用已開放的功能，勿重送或自行開啟權限。"})


def monitor_cap(mode):
    return "live" if mode == "live" else "simulate"


def task_requirements(mode):
    """Shared descriptions for the owner form and session.info, never authorization."""
    return (
        ("research", ["lab"], ["選定帳戶", "至少 15 筆日線", "展示模式只用教學樣本或 CSV"]),
        ("study_grids", ["lab", "read", "positions"], ["同帳戶、模式、商品、方向、結算幣別與每次股數", "排除重複登記"]),
        ("merge", ["read", "positions", "handoff", "archive"], [
            "兩組同帳戶、模式與商品，來源有部位", "同商品全部暫停、無在途或未知委託",
            "分配須符合庫存與接管持股界線", "只能更正未異動的同股數期初", "每組每份計畫限一次，需本人核准"]),
        ("edit", ["read", "edit"], ["暫停、無在途，使用最新版本", "重設錨點需 reset，啟動另行確認"]),
        ("save_draft", ["draft"], ["草稿不會修改現有網格"]),
        ("start", [monitor_cap(mode)], ["指定網格與版本", "本人確認實單設定、對帳與啟動"] if mode == "live"
         else ["指定網格與版本", "啟動前對帳"]),
    )


def task_access(access, lab_status):
    """Advisory discovery only. Each tool still enforces access and live preconditions."""
    tasks = {}
    for name, caps, conditions in task_requirements(access.mode):
        tasks[name] = {"required": caps, "missing": [k for k in caps if k not in access.capabilities],
                       "conditions": conditions}
    for name in ("research", "study_grids"):
        tasks[name]["lab_status"] = lab_status
    tasks["merge"].update(supported=["transfer", "combine", "replace_duplicate"],
                          optional_missing=[] if "cost" in access.capabilities else ["cost"])
    return tasks


def required(op, mode):
    caps = {
        "create": ["create"], "edit": ["edit"], "save_draft": ["draft"],
        "delete_draft": ["draft", "delete_draft"], "stop": ["stop"], "start": [],
        "archive": ["archive"], "restore": ["archive"], "simulation_exit": ["exit", "positions", "archive"],
        "handoff": ["handoff", "positions"], "merge": ["handoff", "positions", "archive"],
        "reduce": ["adjust", "positions"], "record_trades": ["adjust", "positions", "history"],
    }[op.action]
    if getattr(op, "reset_anchor", False):
        caps.append("reset")
    if getattr(op, "pause_first", False):
        caps.append("stop")
    if getattr(op, "cancel", False):
        caps.append("cancel")
    if op.action == "start" or getattr(op, "start", False):
        caps.append(monitor_cap(mode))
    return caps
