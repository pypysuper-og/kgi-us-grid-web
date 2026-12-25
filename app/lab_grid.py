"""Convert one observed research grid to an editable fixed-cent layout. No trading actions."""

from decimal import Decimal
from typing import Literal

from pydantic import Field

from .inventory_handoff import grid_settings
from .lab_history import HistoryError, StudyKey, study_grid_name
from .models import GridLayout, StrategyInput, decimal


def research_grids(state, ticket=None, *, include_archived=False):
    """A single published workbench snapshot. No account ID, costs or trade history."""
    a = ticket.access if ticket else None
    positions = {r["strategy_id"]: r["quantity"] for r in state["report"]["rows"]}
    result = []
    for row in state["strategies"]:
        sid, mode, symbol = row["id"], row["mode"], row["params"]["symbol"]
        if row["owner"] != ("demo" if mode == "demo" else f'{mode}:{state["owner"]}'):
            continue
        if a and (a.mode != mode or a.symbols and symbol not in a.symbols or
                  a.strategy_ids is not None and sid not in a.strategy_ids and sid not in ticket.created):
            continue
        if (not include_archived and row["status"] == "archived") or sid not in positions:
            continue
        result.append({"strategy_id": sid, "revision": row["revision"], "symbol": symbol,
                       "name": study_grid_name(row["params"]["name"], symbol, sid),
                       "inventory": positions[sid], "status": row["status"], "settings": grid_settings(row)})
    return result


def review_layout(study, draft=None):
    """Build a read-only diff. Any write still requires the ordinary, freshly validated plan."""
    p = study["params"]
    portfolio = p.get("portfolio")
    if not portfolio:
        return None
    grids = portfolio["grids"]
    target = next((g for g in grids if g["strategy_id"] == portfolio.get("target_id")), None)
    review = {"target_id": portfolio.get("target_id"), "reset_anchor": False, "start": False,
              "expiry": study["now"].get("expiry"), "blockers": [], "draft_operation": None,
              "merge_operation": None, "merge_blockers": [], "merge_status": "blocked",
              "manual_steps": ["核對最新股數、期限及錨點。整併與修改接管方需分次預覽。",
                               "研究不修改網格。整併需本人核准，啟動另行確認。"]}
    if not study["now"].get("pick"):
        review["blockers"].append("未選出候選，不採用新格線或建立研究草稿。")
    elif not draft or not draft["selected"]:
        review["blockers"].append("這組僅供觀察，未提供可採用的草稿。")
    if len(grids) < 2:
        review["merge_status"] = "not_applicable"
        review["merge_blockers"].append("只帶入一組網格，沒有另一組可整併。")
    elif len(grids) > 2:
        review["merge_blockers"].append("一次整併兩組，每次完成後重新讀回股數及版本。")
    if not target:
        review["blockers"].append("尚未指定接管網格，請先核對要保留的設定。")
        if len(grids) >= 2:
            review["merge_blockers"].append("請先指定接管網格。")
        return review
    before = target["settings"]
    review["target_name"] = target["name"]
    review["retained"] = before
    review["status"] = target["status"]
    review["inventory"] = p["initial_inventory"]
    # These requirements apply to both paths. Candidate selection only governs
    # a new draft; a merge retains the target's existing parameters and anchor.
    shared = []
    if target["status"] != "paused":
        shared.append("接管網格尚未暫停。")
    if (p["initial_inventory"] < before["min_inventory"] or
            before["max_inventory"] is not None and p["initial_inventory"] > before["max_inventory"]):
        shared.append("合計股數超出接管網格的持股界線。")
    review["blockers"].extend(shared)
    review["merge_blockers"].extend(shared)
    if len(grids) == 2:
        source = next(g for g in grids if g is not target)
        if source["status"] != "paused":
            review["merge_blockers"].append("來源網格尚未暫停。")
        if not source["inventory"]:
            review["merge_blockers"].append("來源網格沒有可交接的部位。")
        if not review["merge_blockers"]:
            # A proposed input only. plan.preview owns all position and broker checks,
            # including whether equal openings need an explicit duplicate decision.
            review["merge_status"] = "ready_for_preview"
            review["merge_operation"] = {
                "action": "merge", "strategy_id": source["strategy_id"], "revision": source["revision"],
                "target_id": target["strategy_id"], "target_revision": target["revision"],
            }
            review["merge_message"] = ("可單獨預覽整併，保留接管網格的設定、錨點與停止日，不啟動監控。"
                                       "仍須查核最新庫存、在途委託與分配，整併須本人核准。")
            review["manual_steps"].append(review["merge_message"])
    if not draft:
        return review
    levels = draft["levels"]
    review["differences"] = {k: {"before": before[k], "proposed": v} for k, v in levels.items()
                             if (before[k] != v if k == "gap_unit" else decimal(before[k]) != decimal(v))}
    anchor = decimal(before["anchor"])
    review["anchor_differs"] = anchor != decimal(levels["start_price"])
    review["anchor_on_grid"] = (decimal(levels["lower_price"]) <= anchor <= decimal(levels["upper_price"])
                                and (anchor - decimal(levels["lower_price"])) % decimal(levels["gap"]) == 0)
    if review["anchor_differs"]:
        review["manual_steps"].insert(0, "換算起始價與原錨點不同。保留原錨點，若要重設須另行明確確認。")
    if before["min_inventory"]:
        review["blockers"].append("新增草稿不抄入期初帳，請先人工核對最少持股。")
    if not review["blockers"]:
        params = {k: v for k, v in before.items() if k != "anchor"}
        params.update(levels, symbol=study["symbol"], name=f'{study["symbol"]} 研究 {study["date"]}')
        params = StrategyInput.model_validate(params)
        review["draft_operation"] = {"action": "save_draft", "params": params.model_dump(mode="json")}
    return review


def merge_note(study):
    """Explain the stored inputs without changing the study or checking a live account."""
    review = review_layout(study)
    if not review or review["merge_status"] == "not_applicable":
        return None
    if review["merge_blockers"]:
        return "這份研究尚無法直接預覽整併。" + "".join(review["merge_blockers"])
    grids = study["params"]["portfolio"]["grids"]
    source = next(g for g in grids if g["strategy_id"] != review["target_id"])
    return (f"可單獨預覽整併「{source['name']}」→「{review['target_name']}」。"
            "請 Agent 查核最新庫存、未成交委託與分配。本人核准後，接管網格會保留原設定、錨點和停止日，並維持暫停。")


class GridChoice(StudyKey):
    candidate: str = Field(pattern=r"^(linear|log)-(4|6|8|12|16|24|32|48|64)$")
    action: Literal["preview", "send"] = "preview"


def grid_draft(study, candidate):
    """The editor has a single fixed gap. Quantize around the interval midpoint
    so both endpoints share the rounding error, then anchor on an interior line.
    Only the symbol and layout are taken from the selected study.
    """
    if study["source"] in {"range", "trend", "shock"}:
        raise HistoryError("合成情境沒有對應的美股代號。請改用美股日線再帶入。")
    now = study["now"]
    grid = next((item for item in now["list"] if item["id"] == candidate), None)
    if not grid or grid.get("reason"):
        raise HistoryError("請選擇有完整格線的研究組合。")
    try:
        kind, count = candidate.split("-")
        count = int(count)
        levels = [decimal(price) * 100 for price in grid["levels"]]
        if (len(levels) != count + 1 or grid["n"] != count or grid["kind"] != kind
                or any(p != int(p) or not 0 < p <= 1_000_000_000 for p in levels)
                or any(a >= b for a, b in zip(levels, levels[1:]))):
            raise ValueError
        low, high = int(levels[0]), int(levels[-1])
        base = decimal(now["base"]) * 100
        if not low < base < high:
            raise ValueError
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise HistoryError("這筆研究的格線不完整，請重新試算。") from None
    if low < 100:
        raise HistoryError("研究下界低於工作台可設定的 1 美元。請調整研究範圍。")
    gap = (high - low + count // 2) // count
    start = max(100, (low + high - count * gap + 1) // 2)
    lines = [start + i * gap for i in range(count + 1)]
    anchor = min(lines[1:-1], key=lambda p: abs(p - base))
    def dollars(cents):
        return Decimal(cents).scaleb(-2).quantize(Decimal("0.01"))

    layout = GridLayout(lower_price=dollars(start), upper_price=dollars(lines[-1]),
                        start_price=dollars(anchor), intervals=count)
    checked = layout.calculate()
    draft = {
        "symbol": study["symbol"], "as_of": study["date"], "source": study["source"],
        "candidate": candidate, "selected": now.get("pick") == candidate,
        "passed_risk": grid.get("ok") is True, "intervals": count,
        "original": {"lower_price": str(dollars(low)), "upper_price": str(dollars(high)),
                     "close": str(dollars(base))},
        "levels": {"lower_price": str(layout.lower_price), "upper_price": str(layout.upper_price),
                   "gap": checked["gap"], "gap_unit": "amount", "start_price": checked["start_price"]},
        "max_difference": str(dollars(max(abs(a - b) for a, b in zip(lines, levels)))),
    }
    if study.get("params", {}).get("portfolio"):
        draft["review"] = review_layout(study, draft)
    return draft
