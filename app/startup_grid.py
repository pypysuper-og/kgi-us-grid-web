"""Read-only fixed-price paths. The order engine still evaluates one fresh quote per level."""
from decimal import Decimal, ROUND_HALF_UP, localcontext

from .models import Quote, decimal, grid_action, plan_totals

CENT = Decimal("0.01")


def amount(anchor, gap, side, count, quantity):
    """Sum limit prices, including the tail beyond the 500-row layout display."""
    with localcontext() as ctx:
        ctx.prec = 70
        delta = gap * count * (count + 1) / 2
        value = (anchor * count + (delta if side == "sell" else -delta)) * quantity
        return str(value.quantize(CENT))


def trial(p, anchor, quantity, quote=None, guard=None):
    """Assume an unchanged market, one full fill per limit, and no other risk blocks."""
    anchor = decimal(anchor)
    gap, unit = p.price_gap, p.quantity
    guard = guard or {}
    limits = plan_totals(p, anchor, quantity)
    out = {
        "anchor": str(anchor), "gap": str(gap), "inventory": quantity, "quantity": unit,
        "next_buy": str(anchor - gap) if limits["buy_levels"] else None,
        "next_sell": str(anchor + gap) if limits["sell_levels"] else None,
        "quote": quote, "side": None, "levels": None, "shares": None, "limit_total": None,
        "inventory_after": None, "allowed_levels": None, "allowed_shares": None,
        "allowed_total": None, "allowed_inventory": None, "policy": p.startup_policy,
        "max_levels": p.startup_max_levels if p.startup_policy == "limit" else None,
        "used": guard.get("used", 0), "waiting_side": guard.get("wait"),
    }
    if quote is None:
        return out
    price = decimal(quote["price"])
    action = grid_action(p, anchor, quantity, price)
    side = action[0] if action else None
    count = min(limits[side + "_levels"], int(abs(price - anchor) // gap)) if side else 0
    allowed = count
    if p.startup_policy == "recross" or (side and guard.get("wait") == side):
        allowed = 0
    elif p.startup_policy == "limit":
        used = guard.get("used", 0) if guard.get("side") == side else 0
        allowed = min(count, max(0, p.startup_max_levels - used))
    step = -unit if side == "sell" else unit
    out.update(
        side=side, levels=count, shares=count * unit, limit_total=amount(anchor, gap, side, count, unit),
        inventory_after=quantity + count * step, allowed_levels=allowed, allowed_shares=allowed * unit,
        allowed_total=amount(anchor, gap, side, allowed, unit), allowed_inventory=quantity + allowed * step,
    )
    return out


def nearest_line(p, price):
    """Preview only. Align to start + n * gap, nearest line, ties towards higher price."""
    if not p.lower_price <= price <= p.upper_price:
        return None
    lowest = p.start_price - (p.start_price - p.lower_price) // p.price_gap * p.price_gap
    highest = p.start_price + (p.upper_price - p.start_price) // p.price_gap * p.price_gap
    n = ((price - lowest) / p.price_gap).to_integral_value(rounding=ROUND_HALF_UP)
    return min(highest, lowest + n * p.price_gap).quantize(CENT)


def alternatives(p, original, inventory, quote, *, reset=False, guard=None):
    keep = decimal(original)
    choices = {}
    if p.lower_price <= keep <= p.upper_price:
        choices["keep"] = trial(p, keep, inventory, quote, guard)
    choices["reset"] = trial(p, p.start_price, inventory, quote)
    if quote is not None:
        aligned = nearest_line(p, decimal(quote["price"]))
        if aligned is not None:
            choices["aligned_preview"] = trial(p, aligned, inventory, quote)
    return {"selected": "reset" if reset else "keep", "choices": choices}


def approved_exposure(estimate):
    """A bounded allowance is not an executable quote and never changes an anchor."""
    if not estimate:
        return None
    if not estimate["quote"]:
        if not estimate.get("reuse_previous"):
            return None
        estimate = estimate["previous_review"]
    return {k: estimate[k] for k in ("side", "levels", "shares", "allowed_shares", "limit_total")}


def changed(previous, estimate):
    if not estimate["allowed_shares"]:
        return False
    old = previous or {}
    if old.get("side") and old["side"] != estimate["side"]:
        return True
    if not old.get("shares"):
        return estimate["levels"] > 1
    return (estimate["shares"] > old["shares"]
            or estimate["allowed_shares"] > old["allowed_shares"])


def quote_view(q):
    return {"price": str(q.price), "source": q.source, "received_time": q.received_time.isoformat(),
            "source_time": q.source_time.isoformat() if q.source_time else None}


def fresh_quote(p, raw, entry, generation, now, *, tick=None):
    """Apply the same source, session and strategy-age rules to both read-only previews."""
    candidates = []
    if raw and raw.get("generation") == generation and raw.get("symbol") == p.symbol:
        candidates.append(raw)
    data = entry.get("quote")
    if (p.mode != "demo" and data and data.get("source_time") and data.get("kind") in {"trade", "snapshot"}
            and entry.get("status") not in {"error", "unavailable", "disconnected", "time_unverified"}):
        candidates.append(dict(data, generation=generation, symbol=p.symbol, received_tick=entry.get("received_tick")))
    valid = []
    for value in candidates:
        try:
            q = Quote.model_validate(value)
        except ValueError:
            continue
        if q.fresh(now, p.quote_max_age, tick=tick):
            valid.append(q)
    return quote_view(max(valid, key=lambda q: q.source_time or q.received_time)) if valid else None
