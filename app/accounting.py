"""Deterministic moving-average ledger projection, never a broker balance substitute."""

from collections import defaultdict
import hashlib
import json

from .models import ZERO, ET, decimal
from datetime import datetime


def manual_fills(row, data):
    """Project external executions without inventing grid orders or broker identities."""
    for index, trade in enumerate(data["trades"]):
        yield {
            "id": f"manual:{data['operation_id']}:{index}",
            "strategy_id": row["strategy_id"],
            "order_id": None,
            "side": trade["side"],
            "quantity": trade["quantity"],
            "value": str(decimal(trade["price"]) * trade["quantity"]),
            "settlement_currency": trade["settlement_currency"],
            "time": trade["time"],
            "time_quality": "source",
            "source_time": trade["time"],
            "received_at": row["time"],
            "origin": "手動補登",
            "manual_price": trade["price"],
            "manual_fee": trade["fee"],
            "reference": trade["reference"],
        }


def project(strategies, fills, ledger, day=None):
    fees = {}
    opening_costs = {}
    entries = []
    manual = []
    # Inventory changes apply to all shares already booked at confirmation, even
    # when UTC repeats or moves back. Between those boundaries a manual entry
    # can still precede a grid execution. Legacy rows retain their prior order.
    phases = defaultdict(int)
    postings = {}
    for seq, row in enumerate(ledger, 1):
        data = json.loads(row["data"])
        sid = row["strategy_id"]
        if row["kind"] == "fee":
            fees[data["order_id"]] = data
        elif row["kind"] == "opening_cost":
            opening_costs[row["strategy_id"]] = data["cost"]
        elif row["kind"] == "fill_receipt":
            postings[data["fill_id"]] = (phases[sid], seq)
        elif row["kind"] == "position_adjustment":
            for trade in manual_fills(row, data):
                postings[trade["id"]] = (phases[sid], seq)
                manual.append(trade)
        elif row["kind"] in {"opening", "inventory_handoff", "simulation_exit", "inventory_reduction"}:
            phase = 0
            if data.get("book_order"):
                phase = 2 * seq
                phases[sid] = phase + 1
                if row["kind"] == "inventory_handoff":
                    phases[data["target_id"]] = phase + 1
            entries.append(
                {
                    **data,
                    "_phase": phase,
                    "strategy_id": row["strategy_id"],
                    "time": row["time"],
                    "side": "handoff" if row["kind"] == "inventory_handoff" else row["kind"],
                    "order_id": None,
                }
            )
    totals = defaultdict(int)
    for fill in fills:
        totals[fill["order_id"]] += fill["quantity"]
    for fill in fills:
        fee = fees.get(fill["order_id"])
        allocated = (decimal(fee["amount"]) * fill["quantity"] / totals[fill["order_id"]]) if fee else ZERO
        entries.append({**fill, "fee": allocated, "fee_known": fee is not None})
    # A late entry has its own execution time. Its audit receipt stays at posting time.
    for fill in manual:
        entries.append({**fill, "received_at": fill["time"], "fee": decimal(fill["manual_fee"] or 0),
                        "fee_known": fill["manual_fee"] is not None})
    if manual:
        fills = [*fills, *manual]
        fills.sort(key=lambda f: (datetime.fromisoformat(f["time"]), f.get("received_at", "")))
    provisional = {f["strategy_id"] for f in fills if f.get("time_quality", "source") != "source"}
    # A provisional grid uses receipt order. A wall correction cannot put a sell
    # ahead of its buy. Adjust only the sort key, never a timestamp or budget day.
    previous = {}
    receipt_order = {}
    for entry in sorted((e for e in entries if e["strategy_id"] in provisional and e["order_id"]),
                        key=lambda e: postings.get(e["id"], (0, 0))[1]):
        phase, seq = postings.get(entry["id"], (0, 0))
        key = entry["strategy_id"], phase
        stamp = datetime.fromisoformat(entry["received_at"])
        previous[key] = max(previous.get(key, stamp), stamp)
        if seq:
            receipt_order[entry["id"]] = previous[key], seq

    def sort_key(entry):
        ref = entry.get("id")
        phase = postings.get(ref, (entry.get("_phase", 0), 0))[0]
        if ref in receipt_order:
            return phase, *receipt_order[ref], ""
        stamp = entry.get("received_at", entry["time"]) if entry["strategy_id"] in provisional else entry["time"]
        return phase, datetime.fromisoformat(stamp), 0, entry.get("received_at", "")

    entries.sort(key=sort_key)
    configs = {s["id"]: s for s in strategies}
    result = {}
    daily = defaultdict(lambda: {"realized": ZERO, "known": True, "buy_value": ZERO, "sell_value": ZERO})
    limit_buys = defaultdict(lambda: ZERO)
    handoffs = defaultdict(list)
    replaced_openings = set()
    for entry in entries:
        sid = entry["strategy_id"]
        if sid not in configs:
            continue
        state = result.setdefault(
            sid,
            {"quantity": 0, "cost": ZERO, "realized": ZERO, "realized_known": True, "fees_complete": True},
        )
        qty = entry["quantity"]
        if entry["side"] == "inventory_reduction":
            # Release shares from the grid at their moving-average basis. This
            # is not an execution, so neither daily turnover nor P&L changes.
            held = state["quantity"]
            if configs[sid]["mode"] != "live" or type(qty) is not int or not 0 < qty <= held:
                raise ValueError("調減股數與策略部位不符，請重新核對持股")
            state["quantity"] = held - qty
            if not state["quantity"]:
                state["cost"] = ZERO
            elif state["cost"] is not None:
                state["cost"] = state["cost"] * state["quantity"] / held
            continue
        if entry["side"] == "simulation_exit":
            if configs[sid]["mode"] not in {"demo", "paper"} or qty <= 0 or qty != state["quantity"]:
                raise ValueError("模擬結束紀錄與策略部位不符，需核對帳本")
            state["quantity"], state["cost"] = 0, ZERO
            continue
        if entry["side"] == "handoff":
            target = entry["target_id"]
            if target not in configs or configs[target]["owner"] != configs[sid]["owner"] or configs[target]["params"]["symbol"] != configs[sid]["params"]["symbol"]:
                raise ValueError("交接來源與目的身份不符，需核對帳本")
            destination = result.setdefault(target, {"quantity": 0, "cost": ZERO, "realized": ZERO, "realized_known": True, "fees_complete": True})
            if entry["duplicate_replaced"]:
                if destination["quantity"] != entry["discarded_quantity"]:
                    raise ValueError("交接前目的期初登記已變動，需核對帳本")
                destination["quantity"], destination["cost"] = 0, ZERO
                replaced_openings.add(target)
            if qty <= 0 or qty > state["quantity"]:
                raise ValueError("交接股數超過已歸屬部位，需對帳")
            # Derive cost at this ledger event, so later fee/opening-cost evidence
            # propagates through the handoff without rewriting its historical receipt.
            transferred_cost = state["cost"] if qty == state["quantity"] else None if state["cost"] is None else state["cost"] * qty / state["quantity"]
            state["quantity"] -= qty
            if state["cost"] is not None:
                state["cost"] -= transferred_cost
            if not state["quantity"]:
                state["cost"] = ZERO
            destination["quantity"] += qty
            destination["cost"] = None if destination["cost"] is None or transferred_cost is None else destination["cost"] + transferred_cost
            destination["fees_complete"] &= state["fees_complete"]
            if sid in provisional:
                provisional.add(target)
            handoffs[target].append({"source_id": sid, "source_name": entry["source_name"], "quantity": qty,
                                    "cost_at_confirmation": entry["source_cost_at_confirmation"],
                                    "operation_id": entry["operation_id"], "time": entry["time"]})
            continue
        dated = entry.get("time_quality", "source") == "source"
        d = datetime.fromisoformat(entry["time"]).astimezone(ET).date().isoformat() if dated else None
        bucket = daily[(sid, d)]
        if entry["side"] == "opening":
            state["quantity"] += qty
            cost = opening_costs.get(sid, entry["cost"])
            state["cost"] = None if cost is None else decimal(cost)
            continue
        value = decimal(entry["value"])
        fee = entry["fee"]
        state["fees_complete"] &= entry["fee_known"]
        if entry["side"] == "buy":
            state["quantity"] += qty
            if state["cost"] is not None:
                state["cost"] += value + fee
            bucket["buy_value"] += value
            limit_day = (
                datetime.fromisoformat(entry["time"] if dated else entry["received_at"])
                .astimezone(ET)
                .date()
                .isoformat()
            )
            # Existing spending limits concern only orders dispatched by this application.
            if entry["order_id"] is not None:
                limit_buys[(sid, limit_day)] += value
        else:
            if qty > state["quantity"]:
                raise ValueError("成交賣出數量超過已歸屬部位，需對帳")
            cost_out = None if state["cost"] is None else state["cost"] * qty / state["quantity"]
            pnl = None if cost_out is None else value - fee - cost_out
            state["quantity"] -= qty
            if state["cost"] is not None:
                state["cost"] -= cost_out
            if not state["quantity"]:
                state["cost"] = ZERO
            state["realized_known"] &= pnl is not None
            bucket["known"] &= pnl is not None
            if pnl is not None:
                state["realized"] += pnl
                bucket["realized"] += pnl
            bucket["sell_value"] += value
    rows = []
    for sid, strategy in configs.items():
        state = result.get(
            sid,
            {"quantity": 0, "cost": ZERO, "realized": ZERO, "realized_known": True, "fees_complete": True},
        )
        filtered = [v for (s, d), v in daily.items() if s == sid and (day is None or d == day)]
        period_known = all(v["known"] for v in filtered)
        period_realized = sum((v["realized"] for v in filtered), ZERO)
        average = (
            state["cost"] / state["quantity"] if state["quantity"] and state["cost"] is not None else None
        )
        rows.append(
            {
                "strategy_id": sid,
                "name": strategy["params"]["name"],
                "symbol": strategy["params"]["symbol"],
                "mode": strategy["mode"],
                "owner": strategy["owner"],
                "currency": "USD",
                "quantity": state["quantity"],
                "cost": None if state["cost"] is None else str(state["cost"]),
                "average_cost": None if average is None else str(average),
                "realized": str(period_realized)
                if period_known and not (day and sid in provisional)
                else None,
                "time_complete": sid not in provisional,
                "cost_provisional": sid in provisional,
                "undated_buy_value": str(daily[(sid, None)]["buy_value"]),
                "undated_sell_value": str(daily[(sid, None)]["sell_value"]),
                "limit_buy_value": str(
                    sum(
                        (v for (s, d), v in limit_buys.items() if s == sid and (day is None or day == d)),
                        ZERO,
                    )
                ),
                "fees_complete": state["fees_complete"],
                "buy_value": str(sum((v["buy_value"] for v in filtered), ZERO)),
                "sell_value": str(sum((v["sell_value"] for v in filtered), ZERO)),
                "handoffs": handoffs[sid],
                "opening_replaced": sid in replaced_openings,
                "manual_count": sum(1 for f in manual if f["strategy_id"] == sid),
            }
        )
    settlement = {}
    details = []
    for fill in fills:
        sid = fill["strategy_id"]
        dated = fill.get("time_quality", "source") == "source"
        date = datetime.fromisoformat(fill["time"]).astimezone(ET).date().isoformat() if dated else None
        if sid not in configs or (day is not None and date != day):
            continue
        currency = fill.get("settlement_currency", "unknown")
        bucket = settlement.setdefault(
            (sid, currency),
            {
                "strategy_id": sid,
                "name": configs[sid]["params"]["name"],
                "symbol": configs[sid]["params"]["symbol"],
                "settlement_currency": currency,
                "buy_quantity": 0,
                "sell_quantity": 0,
                "buy_value_usd": ZERO,
                "sell_value_usd": ZERO,
                "time_complete": True,
            },
        )
        bucket[fill["side"] + "_quantity"] += fill["quantity"]
        bucket[fill["side"] + "_value_usd"] += decimal(fill["value"])
        bucket["time_complete"] &= dated
        details.append(
            {
                **fill,
                "name": configs[sid]["params"]["name"],
                "symbol": configs[sid]["params"]["symbol"],
                "settlement_currency": currency,
            }
        )
    for row in rows:
        row["current_settlement_currency"] = configs[row["strategy_id"]]["params"].get("currency", "unknown")
        row["historical_settlement_currencies"] = sorted(
            {f.get("settlement_currency", "unknown") for f in fills if f["strategy_id"] == row["strategy_id"]}
        )
    settlement_rows = [
        {**r, "buy_value_usd": str(r["buy_value_usd"]), "sell_value_usd": str(r["sell_value_usd"])}
        for r in settlement.values()
    ]
    version = hashlib.sha256(json.dumps([fills, ledger], sort_keys=True, default=str).encode()).hexdigest()[
        :16
    ]
    return {
        "day": day,
        "timezone": "America/New_York",
        "method": "moving_average",
        "version": version,
        "rows": rows,
        "settlement_rows": settlement_rows,
        "fill_details": details,
        "holdings_as_of": "current",
    }
