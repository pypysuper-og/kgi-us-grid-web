"""Private, local research history. Uses a separate SQLite file, never the trading ledger."""

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
from typing import Literal
import zlib

from pydantic import BaseModel, ConfigDict, Field

from .lab_data import SYMBOL_PATTERN
from .models import StrategyInput, TW, decimal


class HistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin: Literal["manual", "agent"] | None = None
    search: str = Field(default="", max_length=40)
    before: int | None = Field(default=None, strict=True, ge=1, le=2**63-1)
    limit: int = Field(default=15, strict=True, ge=1, le=30)


class StudyKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    research_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Present(StudyKey):
    page: Literal["market", "paths", "interval", "spacing", "comparison", "history"] = "interval"
    candidate: str | None = Field(default=None, pattern=r"^(linear|log)-(4|6|8|12|16|24|32|48|64)$")


class Save(StudyKey):
    result: dict


class HistoryError(ValueError):
    pass


SOURCES = {"superpy", "apple", "range", "trend", "shock", "csv"}
SNAPSHOT_KEYS = {
    "symbol", "source", "market", "basis", "fp", "fullfp", "studyId", "version", "params", "start",
    "date", "index", "diag", "now", "check", "checkError", "checkEnd", "folds", "skips", "summary",
    "rows", "dataStart", "provenance",
}


def _safe_values(obj, depth=0):
    # Engine messages and labels are plain data. Never persist markup, paths or executable content.
    if depth > 20:
        return False
    if isinstance(obj, dict):
        return all(re.fullmatch(r"[a-zA-Z0-9_.-]{1,70}", k) and k not in {"__proto__", "prototype", "constructor"}
                   and _safe_values(v, depth + 1) for k, v in obj.items())
    if isinstance(obj, list):
        return all(_safe_values(v, depth + 1) for v in obj)
    if isinstance(obj, str):
        return len(obj) <= 500 and not re.search(r"""[<>&"'\x00-\x1f]""", obj)
    return obj is None or isinstance(obj, (int, float)) and math.isfinite(obj)


def study_grid_name(name, symbol, sid):
    """Use the same plain text limits as the saved chart and report."""
    return name if _safe_values(name) else f"{symbol} · {sid[-6:]}"


def _verify_sizing(params, now, symbol):
    """A linked snapshot must describe the same positions throughout the comparison."""
    if not isinstance(params, dict) or not isinstance(now, dict):
        raise ValueError
    fixed, initial = params.get("fixed_quantity"), params.get("initial_inventory")
    if not {"fixed_quantity", "initial_inventory", "portfolio"}.intersection(params):
        return  # Also supports studies saved before fixed sizing was available.
    for field, value, lo, hi in (("fixed_quantity", fixed, 1, 1_000_000),
                                 ("initial_inventory", initial, 0, 150_000_000)):
        if field in params and (type(value) is not int or not lo <= value <= hi):
            raise ValueError
    allocation = now["allocation"]
    if allocation["fixed_quantity"] != fixed:
        raise ValueError
    if now["pick"] is not None:
        selected = [c for c in now["list"] if c["id"] == now["pick"]]
        if (len(selected) != 1 or selected[0]["ok"] is not True or selected[0]["stats"]["avg"] <= 0
                or selected[0]["excess"] <= 0 or now["assessment"]["evaluated"] != now["pick"]):
            raise ValueError
    for row in [allocation, *now["list"], *now.get("originals", [])]:
        if initial is not None and (type(row["initial"]) is not int or row["initial"] != initial):
            raise ValueError
        if fixed and row is not allocation and (type(row["q"]) is not int or row["q"] != fixed):
            raise ValueError
    if "portfolio" not in params:
        return
    portfolio = params["portfolio"]
    grids = portfolio["grids"]
    if (not isinstance(grids, list) or not 1 <= len(grids) <= 15 or not fixed
            or len(grids) != len(now["originals"]) or allocation["inventory_source"] != "ledger"):
        raise ValueError
    first = grids[0]["settings"]
    ids = set()
    for grid, original in zip(grids, now["originals"]):
        sid, inventory, settings = grid["strategy_id"], grid["inventory"], grid["settings"]
        if (not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", sid) or sid in ids or grid["symbol"] != symbol
                or not isinstance(grid["name"], str) or not 1 <= len(grid["name"]) <= 40
                or type(grid["revision"]) is not int or grid["revision"] < 1
                or grid["status"] not in ("paused", "active") or type(inventory) is not int or inventory < 0
                or sid != original["strategy_id"] or inventory != original["inventory"]
                or settings["quantity"] != fixed or settings["currency"] != allocation["settlement"]
                or any(settings[k] != first[k] for k in ("mode", "direction"))):
            raise ValueError
        # Reuse the workbench's price and limit validation. No opening balance
        # or unit cost is accepted in an operating-settings snapshot.
        layout = dict(settings)
        date.fromisoformat(layout["end_date"])
        if "max_inventory" not in layout or decimal(layout.pop("anchor")) <= 0 or layout.keys() & {
                "name", "symbol", "initial_inventory", "initial_cost", "opening_confirmed"}:
            raise ValueError
        StrategyInput(name=grid["name"], symbol=symbol, initial_inventory=layout["min_inventory"],
                      opening_confirmed=True, **layout)
        ids.add(sid)
    if (portfolio["target_id"] is not None and portfolio["target_id"] not in ids
            or sum(g["inventory"] for g in grids) != initial):
        raise ValueError


@lru_cache(maxsize=128)
def horizon_end(as_of, days):
    """Use scheduled US closes in the same time zone as the workbench stop date."""
    import exchange_calendars as xcals
    try:
        market = xcals.get_calendar("XNYS")
        start = date.fromisoformat(as_of) + timedelta(days=1)
        sessions = market.sessions_in_range(start.isoformat(), (start + timedelta(days=days*3 + 15)).isoformat())
        close = market.session_close(sessions[days - 1])
        return close.to_pydatetime().astimezone(TW).date().isoformat()
    except (ValueError, TypeError, IndexError, OverflowError):
        return None


def expiry_check(study):
    last = horizon_end(study["date"], study["params"]["horizon"])
    return {"last_close_tw": last, "calendar": "XNYS", "grids": [
        {"strategy_id": g["strategy_id"], "end_date": g["settings"]["end_date"],
         "exceeds": last > g["settings"]["end_date"] if last else None} for g in study["params"]["portfolio"]["grids"]]}


def _verify_suitability(params, now):
    """A saved score must refer to the evaluated grid and a nested set of paths."""
    if "suitability" not in now:
        return  # Earlier studies have no joint path counts.
    fit = now["suitability"]
    if now["status"] == "infeasible":
        if fit != {"score": None, "reason": "infeasible"}:
            raise ValueError
        return
    if "portfolio" in params and params["portfolio"]["grids"][0]["settings"]["direction"] in ("buy", "sell"):
        if fit != {"score": None, "reason": "one_way"}:
            raise ValueError
        return
    counts = [fit[k] for k in ("total", "twoWay", "positive", "ahead", "withinDrawdown", "passed")]
    total, passed = counts[0], counts[-1]
    if (any(type(n) is not int or n < 0 for n in counts) or not total or total != params["paths"]
            or counts != sorted(counts, reverse=True)
            or type(fit["score"]) is not int or fit["score"] != (200 * passed + total) // (2 * total)
            or fit["candidate"] != now["assessment"]["evaluated"]
            or not any(c["id"] == fit["candidate"] and not c.get("reason") for c in now["list"])):
        raise ValueError


def verify_snapshot(data):
    """Accept the fixed engine envelope and a bounded chart series, never an uploaded file."""
    try:
        if (set(data) != SNAPSHOT_KEYS or data["source"] not in SOURCES
                or not re.fullmatch(SYMBOL_PATTERN, data["symbol"]) or not _safe_values(data)):
            raise ValueError
        for key in ("fp", "fullfp", "studyId"):
            if not re.fullmatch(r"[0-9a-f]{64}", data[key]):
                raise ValueError
        for key in ("dataStart", "date", "start"):
            date.fromisoformat(data[key])
        rows, params, now = data["rows"], data["params"], data["now"]
        _verify_sizing(params, now, data["symbol"])
        _verify_suitability(params, now)
        index = min(data["index"], 125)
        if (not 1 <= index < len(rows) <= 186 or rows[index]["date"] != data["date"]
                or len(rows) > index + params["horizon"] + 1 or params["band"] not in now["bands"]
                or not 1 <= len(now["list"]) <= 18 or len(data["folds"]) > 12
                or len(now["fan"]) != params["horizon"]):
            raise ValueError
        for row in rows:
            date.fromisoformat(row["date"])
            if set(row) != {"date", "o", "h", "l", "c", "v"} or not all(
                isinstance(row[k], (float, int)) and 0 < row[k] <= 1e7 for k in ("o", "h", "l", "c")
            ):
                raise ValueError
        if any(a["date"] >= b["date"] for a, b in zip(rows, rows[1:])):
            raise ValueError
        if any(not re.fullmatch(r"(linear|log)-(4|6|8|12|16|24|32|48|64)", c["id"]) for c in now["list"]):
            raise ValueError
        if data["check"] and len(rows) != index + params["horizon"] + 1:
            raise ValueError
    except (IndexError, ValueError, TypeError, KeyError, ArithmeticError):
        raise HistoryError("研究格式不完整，無法保存或開啟。") from None


class StudyStore:
    def __init__(self, directory):
        self.path = Path(directory) / "grid-lab.sqlite3"

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
            hash TEXT PRIMARY KEY, content BLOB NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS studies (
            seq INTEGER PRIMARY KEY, research_id TEXT UNIQUE NOT NULL, created TEXT NOT NULL,
            origin TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL,
            as_of TEXT NOT NULL, model TEXT NOT NULL, horizon INTEGER NOT NULL, paths INTEGER NOT NULL,
            study_id TEXT NOT NULL, hash TEXT NOT NULL REFERENCES snapshots(hash))""")
        return db

    def save(self, key, origin, data):
        verify_snapshot(data)
        if "portfolio" in data["params"]:
            data["now"]["expiry"] = expiry_check(data)
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(raw) > 950_000:
            raise HistoryError("研究快照過大，請減少模擬期間後再試。")
        compressed, fingerprint = zlib.compress(raw), sha256(raw).hexdigest()
        settings = data["params"]
        try:
            with closing(self.connect()) as db, db:
                db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?)", (fingerprint, compressed))
                db.execute("""INSERT OR IGNORE INTO studies VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?)""", (
                    key, datetime.now(timezone.utc).isoformat(), origin, data["symbol"], data["source"],
                    data["date"], settings["model"], settings["horizon"], settings["paths"],
                    data["studyId"], fingerprint,
                ))
                row = db.execute("SELECT hash, origin FROM studies WHERE research_id=?", (key,)).fetchone()
                if not row or (row["hash"], row["origin"]) != (fingerprint, origin):
                    raise HistoryError("此研究編號已有其他紀錄，未覆蓋既有資料。")
        except sqlite3.Error:
            raise HistoryError("無法寫入本機研究紀錄，請確認工作台資料夾可寫入與剩餘空間。") from None

    @staticmethod
    def scope(access):
        clauses, values = [], []
        if access and access.symbols:
            clauses.append("symbol IN (" + ",".join("?" for _ in access.symbols) + ")")
            values.extend(access.symbols)
        if access and access.mode == "demo":
            clauses.append("source != 'superpy'")
        return clauses, values

    def browse(self, query, access=None):
        if not self.path.exists():
            return {"studies": [], "next": None}
        clauses, values = self.scope(access)
        if query.origin:
            clauses.append("origin=?")
            values.append(query.origin)
        if query.before:
            clauses.append("seq < ?")
            values.append(query.before)
        if q := query.search.strip():
            clauses.append("(instr(symbol, upper(?)) OR instr(as_of, ?) OR instr(study_id, lower(?)) "
                           "OR instr(date(created, 'localtime'), ?))")
            values.extend([q] * 4)
        where = " AND ".join(clauses) or "1"
        sql = ("SELECT seq,research_id,created,origin,symbol,source,as_of,model,horizon,paths,study_id "
               f"FROM studies WHERE {where} ORDER BY seq DESC LIMIT ?")
        try:
            with closing(self.connect()) as db:
                rows = [dict(row) for row in db.execute(sql, [*values, query.limit + 1])]
        except sqlite3.Error:
            raise HistoryError("無法讀取本機研究紀錄，請確認研究資料庫可用。") from None
        return {"studies": rows[:query.limit],
                "next": rows[query.limit - 1]["seq"] if len(rows) > query.limit else None}

    def load(self, key, access=None):
        if not self.path.exists():
            return None
        clauses, values = self.scope(access)
        clauses.append("research_id=?")
        where = " AND ".join(clauses)
        try:
            with closing(self.connect()) as db:
                row = db.execute(f"""SELECT origin,created,hash,content FROM studies JOIN snapshots USING (hash)
                                    WHERE {where}""", [*values, key]).fetchone()
            if not row:
                return None
            decoder = zlib.decompressobj()
            raw = decoder.decompress(row["content"], 950_001)
            if not decoder.eof or len(raw) > 950_000 or sha256(raw).hexdigest() != row["hash"]:
                raise HistoryError("這份研究的資料不完整，其他紀錄仍可使用。")
            data = json.loads(raw)
            verify_snapshot(data)
            return {"research_id": key, "origin": row["origin"], "created": row["created"], "result": data}
        except (sqlite3.Error, zlib.error, json.JSONDecodeError, UnicodeError, TypeError, RecursionError):
            raise HistoryError("這份研究無法讀取，請選擇其他紀錄。") from None
