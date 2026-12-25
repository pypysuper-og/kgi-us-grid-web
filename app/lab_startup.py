"""Read-only workbench scenarios, separate from the Lab's daily-bar simulations."""
from datetime import date, time, timedelta
from decimal import Decimal
import re

from pydantic import BaseModel, ConfigDict, Field

from .models import StrategyInput, decimal, grid_action, utcnow
from .startup_grid import alternatives, fresh_quote, trial


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy_id: str | None = Field(default=None, min_length=1, max_length=80)
    anchor: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=2)
    inventory: int | None = Field(default=None, ge=0, le=10000000, strict=True)
    quantity: int | None = Field(default=None, gt=0, le=1000000, strict=True)
    lower_price: Decimal | None = Field(default=None, ge=1, max_digits=16, decimal_places=2)
    upper_price: Decimal | None = Field(default=None, ge=1, max_digits=16, decimal_places=2)
    start_price: Decimal | None = Field(default=None, ge=1, max_digits=16, decimal_places=2)
    gap: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=2)
    reference: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=6)
    replay: str = Field(default="", max_length=65536)


def parse_rows(text):
    """One session in order. TSV / CSV or the workbench handoff table, no trade IDs needed."""
    rows = []
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if len(rows) >= 500:
            raise ValueError("每次最多核對 500 筆成交")
        if "|" in line:
            cols = [v.strip() for v in line.strip().strip("|").split("|")]
            if cols[0] == "決策時間" or all(re.fullmatch(r"[-:]+", x) for x in cols):
                continue
            if len(cols) == 6:
                cols.pop()  # Do not retain audit sequence numbers.
        else:
            cols = [v.strip() for v in re.split(r"[,，\t]", line.strip())]
        if len(cols) not in (4, 5):
            raise ValueError(f"第 {i} 列請填時間、觸發行情、委託限價、成交價")
        try:
            stamp = time.fromisoformat(cols[0])
            if stamp.tzinfo or (rows and stamp < rows[-1][0]):
                raise ValueError()
            values = [decimal(x) for x in cols[1:]]
            if any(x <= 0 or x >= 10**12 or x.as_tuple().exponent < -8 for x in values):
                raise ValueError()
        except (ValueError, ArithmeticError):
            raise ValueError(f"第 {i} 列請核對同日時間順序與正價格") from None
        rows.append((stamp, values[0] if len(values) == 4 else None, *values[-3:]))
    if not rows:
        raise ValueError("請貼上盤中逐筆成交")
    return rows


def replay(p, anchor, inventory, records):
    """Audit an observed sequence of full fills; do not invent fills between daily bars."""
    steps, blocked = [], None
    limits = bought = sold = Decimal(0)
    anchor = decimal(anchor)
    for index, (stamp, expected_anchor, price, limit, fill) in enumerate(records, 1):
        action = grid_action(p, anchor, inventory, price)
        reason = None
        if expected_anchor is not None and anchor != expected_anchor:
            reason = f"成交前錨點應為 {anchor}，與貼入資料不同"
        elif not action:
            reason = "這筆行情未達可交易門檻，請核對方向、庫存與界線"
        elif action[1] != limit:
            reason = f"預期委託限價 {action[1]}，貼入限價 {limit}"
        elif (action[0] == "buy" and fill > limit) or (action[0] == "sell" and fill < limit):
            reason = "成交價超出這一側的委託限價"
        if reason:
            blocked = {"index": index, "reason": reason}
            break
        side = action[0]
        limits += limit * p.quantity
        if side == "buy":
            bought += fill * p.quantity
            inventory += p.quantity
        else:
            sold += fill * p.quantity
            inventory -= p.quantity
        steps.append({"time": stamp.isoformat(), "anchor": str(anchor), "trigger": str(price),
                      "side": side, "limit": str(limit), "fill": str(fill), "inventory": inventory})
        anchor = limit
    end = trial(p, anchor, inventory)
    return {"steps": steps, "blocked": blocked, "limit_total": str(limits), "buy_value": str(bought),
            "sell_value": str(sold), "fill_total": str(bought + sold), "inventory": inventory,
            "anchor": str(anchor), "next_buy": end["next_buy"], "next_sell": end["next_sell"]}


def current(state, sid):
    """Select only an active account's public strategy snapshot. Never issue a broker read."""
    row = next((r for r in state["strategies"] if r["id"] == sid and r["status"] != "archived"
                and r["owner"] == ("demo" if r["mode"] == "demo" else f'{r["mode"]}:{state["owner"]}')), None)
    position = next((x for x in state["report"]["rows"] if x["strategy_id"] == sid), None)
    if not row or not position:
        raise ValueError("網格已變更或不在本次帳戶，請重新選取")
    p = StrategyInput.model_validate(row["params"])
    return row, p, position["quantity"]


def scenario(state, request):
    raw = request.model_dump(exclude_none=True, exclude={"strategy_id", "anchor", "inventory", "reference", "replay"})
    quote, original, guard = None, None, {}
    if request.strategy_id:
        row, original, actual = current(state, request.strategy_id)
        base = row["params"]
        anchor = request.anchor if request.anchor is not None else decimal(row["anchor"])
        inventory = request.inventory if request.inventory is not None else actual
        if "gap" in raw:
            raw["gap_unit"] = "amount"
        p = StrategyInput.model_validate({**base, **raw})
        quote = snapshot_quote(state, p, row["id"])
        guard = state.get("startup_limits", {}).get(row["id"], {})
    else:
        if (request.inventory is None or request.anchor is None
                or set(raw) != {"start_price", "gap", "lower_price", "upper_price", "quantity"}):
            raise ValueError("請填完整的原錨點、股數、範圍、起始價與固定格距")
        p = StrategyInput(name="手動情境", symbol="LAB", end_date=date.max, **raw)
        anchor, inventory = request.anchor, request.inventory
    records = parse_rows(request.replay) if request.replay.strip() else None
    if request.reference is not None:
        quote = {"source": "手動情境", "price": str(request.reference)}
    elif records:
        quote = {"source": "回放首筆", "price": str(records[0][2]), "label": records[0][0].isoformat()}
    if not p.lower_price <= anchor <= p.upper_price and records:
        raise ValueError("回放原錨點必須在區間內")
    if inventory < p.min_inventory or (p.max_inventory is not None and inventory > p.max_inventory):
        raise ValueError("情境股數超出這組網格的庫存界線")
    path = alternatives(p, anchor, inventory, quote, guard=guard)
    if "keep" not in path["choices"]:
        path["selected"] = "reset"
    result = {"comparison": path, "symbol": p.symbol,
              "values": {"anchor": str(anchor), "inventory": inventory, "quantity": p.quantity,
                         "lower_price": str(p.lower_price), "upper_price": str(p.upper_price),
                         "start_price": str(p.start_price), "gap": str(p.price_gap)}}
    if original:
        result["current"] = trial(original, row["anchor"], actual, quote, guard)
        result["revision"] = row["revision"]
    if records:
        result["replay"] = replay(p, anchor, inventory, records)
    return result


def snapshot_quote(state, p, sid):
    if p.mode != "demo" and not state.get("broker_connected"):
        return None
    correction = (state.get("market_clock") or {}).get("correction_seconds") or 0
    now = utcnow() + timedelta(seconds=correction if p.mode != "demo" else 0)
    return fresh_quote(p, state.get("quotes", {}).get(sid), state.get("market", {}).get(p.symbol, {}),
                       state["generation"], now)


def attach_startup(draft, state):
    """Append an ephemeral comparison to a permitted research result, never to the study."""
    review = draft.get("review", {})
    if not review.get("target_id") or not review.get("retained"):
        return
    try:
        draft["startup"] = scenario(state, Scenario(strategy_id=review["target_id"],
            **{k: draft["levels"][k] for k in ("start_price", "gap", "lower_price", "upper_price")}))
    except (ValueError, ArithmeticError):
        draft["startup_unavailable"] = "現有網格與研究條件不符，請回到啟動試算重新選取。"
