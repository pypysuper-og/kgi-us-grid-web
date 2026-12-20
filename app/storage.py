from .audit import observed
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import uuid

from .accounting import project
from .models import TERMINAL, StrategyInput, decimal, utcnow


def encode(value):
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


SCHEMA_VERSION = 7


SCHEMA = """
CREATE TABLE IF NOT EXISTS ui_preferences(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS live_preferences(owner TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS editor_library(
 id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('draft','template')), title TEXT NOT NULL,
 data TEXT NOT NULL, revision INTEGER NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS application_preferences(
 id INTEGER PRIMARY KEY CHECK(id=1), presentation_mode TEXT NOT NULL CHECK(presentation_mode IN ('desktop','browser')));
CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts(owner TEXT PRIMARY KEY, mode TEXT NOT NULL, identity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS strategies(
 id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES accounts(owner), mode TEXT NOT NULL,
 params TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'paused',
 anchor TEXT NOT NULL, cycle INTEGER NOT NULL DEFAULT 0, run_id TEXT, reconciled INTEGER NOT NULL DEFAULT 0,
 reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, import_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS strategy_runs(id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL REFERENCES strategies(id),
 revision INTEGER NOT NULL, started_at TEXT NOT NULL, ended_at TEXT, stop_policy TEXT);
CREATE TABLE IF NOT EXISTS order_intents(id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL REFERENCES strategies(id),
 kind TEXT NOT NULL, parent_id TEXT, request_key TEXT UNIQUE NOT NULL, outcome TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
 id TEXT PRIMARY KEY REFERENCES order_intents(id), strategy_id TEXT NOT NULL REFERENCES strategies(id),
 owner TEXT NOT NULL, mode TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
 quantity INTEGER NOT NULL CHECK(quantity>0), price TEXT NOT NULL, status TEXT NOT NULL,
 filled INTEGER NOT NULL DEFAULT 0, filled_value TEXT NOT NULL DEFAULT '0',
 broker_org TEXT, broker_id TEXT, client_ref TEXT UNIQUE NOT NULL, raw_status TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL, trade_date TEXT, unknown INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS fills(id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
 strategy_id TEXT NOT NULL REFERENCES strategies(id), side TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity>0),
 value TEXT NOT NULL, time TEXT NOT NULL, received_at TEXT NOT NULL, cumulative INTEGER NOT NULL,
 UNIQUE(order_id,cumulative));
CREATE TABLE IF NOT EXISTS ledger_entries(id INTEGER PRIMARY KEY AUTOINCREMENT,
 strategy_id TEXT NOT NULL REFERENCES strategies(id),kind TEXT NOT NULL,data TEXT NOT NULL,time TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS broker_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,owner TEXT NOT NULL,
 time TEXT NOT NULL,data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT,time TEXT NOT NULL,
 strategy_id TEXT,kind TEXT NOT NULL,message TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS orders_strategy ON orders(strategy_id);
CREATE INDEX IF NOT EXISTS fills_time ON fills(time);
CREATE INDEX IF NOT EXISTS fills_strategy ON fills(strategy_id);
CREATE INDEX IF NOT EXISTS events_strategy ON events(strategy_id,id);
CREATE INDEX IF NOT EXISTS orders_pending ON orders(strategy_id)
 WHERE status NOT IN ('filled','canceled','rejected','expired') OR unknown<>0;
CREATE TRIGGER IF NOT EXISTS fills_no_update BEFORE UPDATE ON fills BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS fills_no_delete BEFORE DELETE ON fills BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger_entries BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger_entries BEGIN SELECT RAISE(ABORT,'append only'); END;
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.receipt_clock = None
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        if self.db.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
            raise ValueError("資料庫版本較新；請使用對應程式，不會降版")
        self.db.executescript(SCHEMA)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(fills)")}
        if "time_quality" not in columns:
            self.db.execute("ALTER TABLE fills ADD COLUMN time_quality TEXT NOT NULL DEFAULT 'source'")
        if "source_time" not in columns:
            self.db.execute("ALTER TABLE fills ADD COLUMN source_time TEXT NOT NULL DEFAULT ''")
        order_columns = {r[1] for r in self.db.execute("PRAGMA table_info(orders)")}
        if "settlement_currency" not in order_columns:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "ALTER TABLE orders ADD COLUMN settlement_currency TEXT NOT NULL DEFAULT 'unknown'"
            )
            # Before v3, strategy currency was immutable. Capture it once; never
            # derive historical settlement from an editable strategy thereafter.
            for strategy in self.strategies():
                currency = strategy["params"].get("currency", "unknown")
                if currency not in {"TWD", "MUT"}:
                    currency = "unknown"
                self.db.execute(
                    "UPDATE orders SET settlement_currency=? WHERE strategy_id=?", (currency, strategy["id"])
                )
        # Version 5 readers would silently omit manual executions. Keep their
        # compatibility until the first such posting, then guard against downgrade.
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 5:
            self.db.execute("PRAGMA user_version=5")
        self.db.execute("INSERT OR IGNORE INTO schema_migrations VALUES(1,?)", (utcnow().isoformat(),))
        self.db.execute("INSERT OR IGNORE INTO schema_migrations VALUES(2,?)", (utcnow().isoformat(),))
        self.db.execute("INSERT OR IGNORE INTO schema_migrations VALUES(3,?)", (utcnow().isoformat(),))
        # Older applications cannot interpret ownership handoffs; reject downgrade.
        self.db.execute("INSERT OR IGNORE INTO schema_migrations VALUES(4,?)", (utcnow().isoformat(),))
        # Earlier applications would ignore a simulated-position retirement.
        self.db.execute("INSERT OR IGNORE INTO schema_migrations VALUES(5,?)", (utcnow().isoformat(),))
        self.db.execute("INSERT OR IGNORE INTO accounts VALUES('demo','demo','離線展示')")
        self.db.commit()
        # Connection-local display cache only. Trading/report queries remain fresh.
        # SQLite rolls this revision back with the data; never cache inside a transaction.
        self._summary_cache = None
        self._manual_originals = None
        self._summary_key = None
        self.db.executescript("CREATE TEMP TABLE display_revision(value INTEGER NOT NULL); INSERT INTO display_revision VALUES(0);")
        for name, operation, condition in (
            ("strategy_insert", "INSERT ON strategies", ""),
            ("strategy_delete", "DELETE ON strategies", ""),
            ("strategy_params", "UPDATE OF params,owner,mode ON strategies", ""),
            ("fill", "INSERT ON fills", ""),
            ("ledger", "INSERT ON ledger_entries", "WHEN NEW.kind IN ('opening','opening_cost','fee','inventory_handoff','simulation_exit','position_adjustment','inventory_reduction')"),
            ("settlement", "UPDATE OF settlement_currency ON orders", ""),
        ):
            self.db.execute(
                f"CREATE TEMP TRIGGER display_{name} AFTER {operation} {condition} "
                "BEGIN UPDATE display_revision SET value=value+1; END"
            )

    @contextmanager
    def transaction(self):
        if self.db.in_transaction:
            savepoint = "nested_" + uuid.uuid4().hex
            self.db.execute("SAVEPOINT " + savepoint)
            try:
                yield
                self.db.execute("RELEASE SAVEPOINT " + savepoint)
            except BaseException:
                self.db.execute("ROLLBACK TO SAVEPOINT " + savepoint)
                self.db.execute("RELEASE SAVEPOINT " + savepoint)
                raise
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def rows(self, sql, args=()):
        return [dict(r) for r in self.db.execute(sql, args)]

    def ensure_snapshot_index(self, progress):
        # This is the only full pass over an old ledger. Keep it separate from schema setup
        # so the startup watchdog can see actual SQLite work and interrupt a cancelled build.
        if self.db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='index' AND tbl_name='broker_snapshots' "
            "AND name='broker_snapshots_owner'"
        ).fetchone():
            return
        interval = 4096
        instructions = 0

        def advanced():
            nonlocal instructions
            instructions += interval
            return progress(instructions)

        if progress(0):
            raise InterruptedError("已停止建立帳本索引")
        self.db.set_progress_handler(advanced, interval)
        try:
            self.db.execute("CREATE INDEX IF NOT EXISTS broker_snapshots_owner ON broker_snapshots(owner)")
        finally:
            self.db.set_progress_handler(None, 0)

    def latest_paper_books(self):
        # Seek directly to the next owner. DISTINCT would still walk every index entry.
        # id is the rowid, so within one owner the same index supports a backwards seek.
        # A later position-only snapshot must not hide that owner's last saved book.
        return self.rows(
            """
            WITH RECURSIVE owners(owner) AS (
                SELECT min(owner) FROM broker_snapshots
                UNION ALL
                SELECT (SELECT min(b.owner) FROM broker_snapshots AS b WHERE b.owner > owners.owner)
                FROM owners WHERE owner IS NOT NULL
            )
            SELECT s.owner, s.data FROM owners
            JOIN broker_snapshots AS s ON s.id = (
                SELECT id FROM broker_snapshots
                WHERE owner = owners.owner AND json_type(data, '$.paper_book') IS NOT NULL
                ORDER BY id DESC LIMIT 1
            )
            WHERE owners.owner IS NOT NULL ORDER BY s.id
            """
        )

    def preferences(self):
        rows = self.rows("SELECT data FROM ui_preferences WHERE id=1")
        return json.loads(rows[0]["data"]) if rows else {"left": 50, "upper": 46, "font_size": 14}

    def set_preferences(self, values):
        limits = {"left": (25, 75), "upper": (20, 80), "font_size": (11, 22)}
        if set(values) != set(limits):
            raise ValueError("版面設定欄位不完整")
        for key, (low, high) in limits.items():
            if type(values[key]) not in (int, float) or not low <= values[key] <= high:
                raise ValueError("版面設定超出範圍")
        with self.transaction():
            self.db.execute(
                "INSERT INTO ui_preferences VALUES(1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (encode(values),),
            )
        return values

    def live_preferences(self, owner):
        if not owner:
            return {}
        rows = self.rows("SELECT data FROM live_preferences WHERE owner=?", (owner,))
        return json.loads(rows[0]["data"]) if rows else {}

    def set_live_preferences(self, owner, values):
        with self.transaction():
            self.db.execute(
                "INSERT INTO live_preferences VALUES(?,?) ON CONFLICT(owner) DO UPDATE SET data=excluded.data",
                (owner, encode(values)),
            )

    def event(self, kind, message, sid=None):
        self.db.execute(
            "INSERT INTO events(time,strategy_id,kind,message) VALUES(?,?,?,?)",
            (utcnow().isoformat(), sid, kind, message),
        )

    def strategies(self):
        rows = self.rows("SELECT * FROM strategies ORDER BY created_at,id")
        for row in rows:
            row["params"] = json.loads(row["params"])
        return rows

    def strategy(self, sid):
        return next((s for s in self.strategies() if s["id"] == sid), None)

    def orders(self, sid=None):
        return self.rows(
            "SELECT * FROM orders" + (" WHERE strategy_id=?" if sid else "") + " ORDER BY created_at,id",
            (sid,) if sid else (),
        )

    def pending(self, sid=None):
        return [o for o in self.orders(sid) if o["status"] not in TERMINAL or o["unknown"]]

    def append_position_adjustment(self, sid, data, posted_at, *, reduction=False):
        if not self.db.in_transaction:
            raise RuntimeError("部位調整須與帳本一併寫入")
        # A v6 reader ignores quantity-only reductions. Never let a subsequent
        # detailed posting remove the downgrade guard.
        required = 7 if reduction else 6
        current = self.db.execute("PRAGMA user_version").fetchone()[0]
        if current < required:
            self.db.execute(f"PRAGMA user_version={required}")
            self.db.executemany("INSERT OR IGNORE INTO schema_migrations VALUES(?,?)",
                                [(v, posted_at) for v in range(current + 1, required + 1)])
        self.db.execute("INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                        (sid, "inventory_reduction" if reduction else "position_adjustment", encode(data), posted_at))
        self._manual_originals = None

    def prior_sales(self, owner):
        return {row[0] for row in self.db.execute(
            "SELECT k.value FROM ledger_entries e, json_each(e.data,'$.prior_sales') k "
            "WHERE e.kind='inventory_reduction' AND json_extract(e.data,'$.owner')=?", (owner,)
        )}

    def manual_originals(self):
        """Original sequences already posted from matched external executions."""
        version = self.db.execute("PRAGMA data_version").fetchone()[0]
        if self._manual_originals is not None and self._manual_originals[0] == version:
            return self._manual_originals[1]
        keys = set()
        for row in self.db.execute("SELECT data FROM ledger_entries WHERE kind='position_adjustment'"):
            data = json.loads(row["data"])
            keys.update((data["owner"], data["receipt"]["symbol"], org) for org in data.get("originals", ()))
        if not self.db.in_transaction:
            self._manual_originals = version, keys
        return keys

    def report(self, day=None, *, preview_entry=None):
        ledger = self.rows("SELECT * FROM ledger_entries ORDER BY id")
        if preview_entry is not None:
            ledger.append(preview_entry)
        return project(
            self.strategies(),
            self.fills(),
            ledger,
            day,
        )

    def current_position_rows(self):
        current_ids = {row["id"] for row in self.strategies() if row["status"] != "archived"}
        return [row for row in self.report()["rows"] if row["strategy_id"] in current_ids]

    def report_summary(self):
        key = (self.db.execute("PRAGMA data_version").fetchone()[0],
               self.db.execute("SELECT value FROM display_revision").fetchone()[0])
        transactional = self.db.in_transaction
        if transactional or key != self._summary_key:
            report = self.report()
            report.pop("fill_details")
            report["summary_only"] = True
            if transactional:
                return report
            self._summary_cache, self._summary_key = report, key
        return deepcopy(self._summary_cache)

    def display_orders(self):
        pending = self.rows(
            "SELECT * FROM orders WHERE (status NOT IN ('filled','canceled','rejected','expired') OR unknown<>0) "
            "AND (status<>'not_sent' OR unknown<>0)"
        )
        recent = self.rows("SELECT * FROM orders ORDER BY rowid DESC LIMIT 50")
        latest = self.rows(
            "SELECT o.* FROM strategies s JOIN orders o ON o.rowid="
            "(SELECT MAX(rowid) FROM orders WHERE strategy_id=s.id)"
        )
        return sorted({o["id"]: o for o in pending + recent + latest}.values(), key=lambda o: (o["created_at"], o["id"]))

    def recent_fills(self):
        return self.rows("SELECT f.*,o.settlement_currency FROM fills f JOIN orders o ON o.id=f.order_id ORDER BY f.rowid DESC LIMIT 50")

    def history(self, sid, kind, before=None, limit=50):
        if kind not in {"orders", "fills", "events", "adjustments"} or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("歷史類型或每頁筆數不符")
        if before is not None and (type(before) is not int or before < 1):
            raise ValueError("歷史頁碼不符，請回到最新一頁")
        args = [sid]
        if kind == "adjustments":
            sql = ("SELECT id AS history_cursor,time,data FROM ledger_entries "
                   "WHERE strategy_id=? AND kind='position_adjustment'")
            cursor = "id"
        elif kind == "fills":
            sql = (
                "SELECT f.rowid AS history_cursor,f.*,o.price AS limit_price,o.settlement_currency "
                "FROM fills f JOIN orders o ON o.id=f.order_id WHERE f.strategy_id=?"
            )
            cursor = "f.rowid"
        else:
            sql = f"SELECT rowid AS history_cursor,* FROM {kind} WHERE " + ("(strategy_id=? OR strategy_id IS NULL)" if kind == "events" else "strategy_id=?")
            cursor = "rowid"
        if before is not None:
            sql += f" AND {cursor}<?"
            args.append(before)
        args.append(limit + 1)
        rows = self.rows(sql + f" ORDER BY {cursor} DESC LIMIT ?", args)
        more = len(rows) > limit
        if kind == "adjustments":
            for row in rows:
                row["trades"] = json.loads(row.pop("data"))["trades"]
        return {"rows": rows[:limit], "next": rows[limit - 1]["history_cursor"] if more else None}

    def fills(self):
        return self.rows(
            "SELECT f.*,o.settlement_currency FROM fills f JOIN orders o ON o.id=f.order_id ORDER BY f.time,f.id"
        )

    def position(self, sid):
        return next(r for r in self.report()["rows"] if r["strategy_id"] == sid)

    def ledger_time(self, mode):
        """Record the actual reading. Ledger sequence orders changes to inventory."""
        local = utcnow()
        if mode == "demo":
            return local.isoformat(), {}
        if self.receipt_clock is not None:
            instant, basis = self.receipt_clock(local)
            if basis is not None:
                return instant.isoformat(), {"book_order": True, "computer_time": local.isoformat(), "clock_basis": basis}
        return local.isoformat(), {"book_order": True}

    def add_strategy(self, params: StrategyInput, owner: str, import_key=None):
        sid = uuid.uuid4().hex
        with self.transaction():
            self.db.execute(
                "INSERT INTO strategies(id,owner,mode,params,anchor,reconciled,created_at,import_key) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    sid,
                    owner,
                    params.mode,
                    params.model_dump_json(),
                    str(params.start_price),
                    int(params.mode == "demo"),
                    utcnow().isoformat(),
                    import_key,
                ),
            )
            if params.initial_inventory:
                opened, clock = self.ledger_time(params.mode)
                self.db.execute(
                    "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                    (
                        sid,
                        "opening",
                        encode(
                            {
                                "quantity": params.initial_inventory,
                                "cost": None if params.initial_cost is None else str(params.initial_cost),
                                **clock,
                            }
                        ),
                        opened,
                    ),
                )
            self.db.execute(
                "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                (
                    sid,
                    "strategy_config",
                    encode({"revision": 1, "params": params.model_dump(mode="json")}),
                    utcnow().isoformat(),
                ),
            )
            self.event("strategy_created", "策略已建立，尚未啟動", sid)
        return sid

    def recover(self):
        with self.transaction():
            self.db.execute(
                "UPDATE strategies SET status='paused',reconciled=0,reason=CASE "
                "WHEN reason LIKE '系統異常：%' OR reason='交易處理失敗；請查核委託與帳本' "
                "THEN reason ELSE '重啟後請對帳' END WHERE status!='archived'"
            )
            self.db.execute(
                "UPDATE orders SET unknown=1 WHERE status NOT IN ('filled','canceled','rejected','expired','not_sent')"
            )
            self.db.execute(
                "UPDATE order_intents SET outcome='unknown' WHERE outcome IN ('prepared','dispatching','returned')"
            )
            self.event("recovery", "已恢復歷史資料；策略保持暫停，未重播任何委託")

    def prepare(self, sid, side, price, decision=None):
        strategy = self.strategy(sid)
        if not strategy or strategy["status"] != "active" or self.pending(sid):
            raise ValueError("策略未執行或仍有未結束委託")
        params = StrategyInput.model_validate(strategy["params"])
        oid = uuid.uuid4().hex
        key = f"{strategy['owner']}:{params.mode}:{sid}:{strategy['revision']}:{strategy['run_id']}:{strategy['cycle']}"
        now = utcnow().isoformat()
        with self.transaction():
            self.db.execute(
                "INSERT INTO order_intents VALUES(?,?,?,?,?,?,?)",
                (oid, sid, "create", None, key, "prepared", now),
            )
            self.db.execute(
                "INSERT INTO orders(id,strategy_id,owner,mode,symbol,side,quantity,price,status,client_ref,created_at,settlement_currency) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    oid,
                    sid,
                    strategy["owner"],
                    params.mode,
                    params.symbol,
                    side,
                    params.quantity,
                    str(price),
                    "prepared",
                    "G" + oid[:19],
                    now,
                    params.currency,
                ),
            )
            if decision is not None:
                self.db.execute(
                    "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                    (sid, "order_decision", encode({**decision, "order_id": oid, "request_key": key}), now),
                )
        return next(o for o in self.orders(sid) if o["id"] == oid)

    def order_evidence(self, oid):
        rows = self.rows(
            "SELECT kind,data FROM ledger_entries WHERE kind IN ('order_decision','order_pairing') "
            "AND json_extract(data,'$.order_id')=? ORDER BY id",
            (oid,),
        )
        evidence = {r["kind"]: json.loads(r["data"]) for r in rows}
        if "order_pairing" not in evidence:
            order = self.rows("SELECT strategy_id,created_at FROM orders WHERE id=?", (oid,))
            legacy = (
                self.rows(
                    "SELECT time,message FROM events WHERE strategy_id=? AND kind='recovery_pair' "
                    "AND instr(message,?)>0 ORDER BY id DESC LIMIT 1",
                    (order[0]["strategy_id"], oid),
                )
                if order
                else []
            )
            if legacy:
                message = legacy[0]["message"]
                basis = (
                    "manual"
                    if "：manual；" in message
                    else "identity"
                    if "：identity；" in message
                    else "unknown"
                )
                evidence["order_pairing"] = {
                    "order_id": oid,
                    "basis": basis,
                    "confirmed_at": legacy[0]["time"],
                    "local_created_at": order[0]["created_at"],
                    "provenance": "legacy_event",
                }
        return evidence

    def not_sent(self, intent_id, *, advance_cycle=False):
        with self.transaction():
            if advance_cycle:
                # Only a confirmed pre-call cancellation can consume the unused key.
                # A later observation gets a new key, never a replay of this intent.
                self.db.execute(
                    "UPDATE strategies SET cycle=cycle+1 WHERE id IN ("
                    "SELECT strategy_id FROM orders WHERE id=? AND status='awaiting_report' "
                    "AND filled=0 AND unknown=1)",
                    (intent_id,),
                )
            self.db.execute("UPDATE order_intents SET outcome='not_sent' WHERE id=?", (intent_id,))
            self.db.execute(
                "UPDATE orders SET status='not_sent',unknown=0 WHERE id=?", (intent_id,)
            )

    def mark_dispatch(self, oid):
        with self.transaction():
            self.db.execute("UPDATE order_intents SET outcome='dispatching' WHERE id=?", (oid,))
            self.db.execute("UPDATE orders SET status='awaiting_report',unknown=1 WHERE id=?", (oid,))

    def returned(self, oid, org, broker_id=""):
        with self.transaction():
            self.db.execute("UPDATE order_intents SET outcome='returned' WHERE id=?", (oid,))
            self.db.execute("UPDATE orders SET broker_org=?,broker_id=? WHERE id=?", (org, broker_id, oid))

    def bind_identity(self, oid, org, broker_id=""):
        """Persist proven identifiers even if fill time still needs reconciliation."""
        order = next(o for o in self.orders() if o["id"] == oid)
        if (org and order["broker_org"] and org != order["broker_org"]) or (
            broker_id and order["broker_id"] and broker_id != order["broker_id"]
        ):
            raise ValueError("券商委託識別衝突")
        if org and self.rows(
            "SELECT id FROM orders WHERE owner=? AND broker_org=? AND id<>?", (order["owner"], org, oid)
        ):
            raise ValueError("券商原始序號已歸屬另一委託")
        if (not org or org == order["broker_org"]) and (not broker_id or broker_id == order["broker_id"]):
            return
        with self.transaction():
            self.db.execute(
                "UPDATE orders SET broker_org=COALESCE(NULLIF(?,''),broker_org), "
                "broker_id=COALESCE(NULLIF(?,''),broker_id) WHERE id=?",
                (org, broker_id, oid),
            )

    def apply_report(
        self,
        oid,
        status,
        cumulative,
        cumulative_value,
        trade_time,
        raw_status="",
        org="",
        broker_id="",
        source_time="",
    ):
        order = next(o for o in self.orders() if o["id"] == oid)
        if type(cumulative) is not int or status not in TERMINAL | {
            "working",
            "partially_filled",
            "awaiting_report",
            "unknown",
        }:
            raise ValueError("成交數量或狀態格式不符")
        if (org and order["broker_org"] and org != order["broker_org"]) or (
            broker_id and order["broker_id"] and broker_id != order["broker_id"]
        ):
            raise ValueError("券商委託識別變更，需對帳")
        qty = int(cumulative)
        value = decimal(cumulative_value)
        if qty < order["filled"] or qty > order["quantity"] or value < decimal(order["filled_value"]):
            raise ValueError("成交累計倒退或超量，需對帳")
        if qty == order["filled"] and value != decimal(order["filled_value"]):
            raise ValueError("同成交數量金額改變，需處理成交更正")
        if order["status"] in TERMINAL and status not in TERMINAL:
            status = order["status"]
        if status == "filled" and qty != order["quantity"]:
            raise ValueError("成交終態數量不一致")
        if qty == order["quantity"]:
            status = "filled"
        delta = qty - order["filled"]
        quality = "source" if trade_time else "received"
        if delta:
            received, clock = self.ledger_time(order["mode"])
            when = datetime.fromisoformat(trade_time or received)
            if when.tzinfo is None or value <= decimal(order["filled_value"]):
                raise ValueError("成交時間或金額不足，需對帳")
        terminal_changed = status in TERMINAL and (order["status"] not in TERMINAL or order["unknown"])
        with self.transaction():
            if delta:
                fill_id = uuid.uuid4().hex
                self.db.execute(
                    "INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        fill_id,
                        oid,
                        order["strategy_id"],
                        order["side"],
                        delta,
                        str(value - decimal(order["filled_value"])),
                        trade_time or received,
                        received,
                        qty,
                        quality,
                        source_time,
                    ),
                )
                if clock:
                    self.db.execute(
                        "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                        (order["strategy_id"], "fill_receipt", encode({"fill_id": fill_id, **clock}), received),
                    )
                # Validate allocation before commit. Sell fills must not create a short ledger.
                self.position(order["strategy_id"])
                if quality == "received":
                    self.event(
                        "fill_time_warning",
                        "成交量價已確認；來源時間／時區待核對，接收時間僅供記錄及額度計算",
                        order["strategy_id"],
                    )
            self.db.execute(
                "UPDATE orders SET status=?,filled=?,filled_value=?,raw_status=?,unknown=?, "
                "broker_org=COALESCE(NULLIF(?,''),broker_org),broker_id=COALESCE(NULLIF(?,''),broker_id) WHERE id=?",
                (
                    status,
                    qty,
                    str(value),
                    raw_status,
                    int(status in {"unknown", "awaiting_report"}),
                    org,
                    broker_id,
                    oid,
                ),
            )
            if terminal_changed:
                self.db.execute(
                    "UPDATE order_intents SET outcome='resolved' WHERE id=? OR parent_id=?", (oid, oid)
                )
                if status == "filled":
                    self.db.execute(
                        "UPDATE strategies SET anchor=?,cycle=cycle+1 WHERE id=?",
                        (order["price"], order["strategy_id"]),
                    )
                else:
                    self.db.execute(
                        "UPDATE strategies SET status='paused',reconciled=0,cycle=cycle+1,reason=? WHERE id=?",
                        ("委託終止，請核對部位後重新啟動", order["strategy_id"]),
                    )
            if delta or terminal_changed:
                self.event("order_report", f"{order['symbol']} {status}：累計 {qty} 股", order["strategy_id"])
            if delta and order["status"] in TERMINAL:
                self.db.execute(
                    "UPDATE strategies SET status='paused',reconciled=0,reason='終態後收到新增成交，請重新對帳' WHERE id=?",
                    (order["strategy_id"],),
                )

    def set_fee(self, oid, amount, reason):
        order = next((o for o in self.orders() if o["id"] == oid), None)
        if not order or not order["filled"] or order["status"] not in TERMINAL:
            raise ValueError("請等待委託終態後核對費用")
        amount = decimal(amount)
        if amount < 0 or not reason.strip():
            raise ValueError("費用不可負數且須填來源／原因")
        with self.transaction():
            self.db.execute(
                "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                (
                    order["strategy_id"],
                    "fee",
                    encode(
                        {"order_id": oid, "amount": str(amount), "currency": "USD", "reason": reason[:200]}
                    ),
                    utcnow().isoformat(),
                ),
            )
            self.event("fee", "已追加美元費用核對／更正，損益將重算", order["strategy_id"])

    def set_opening_cost(self, sid, amount, reason):
        if any(json.loads(r["data"]).get("duplicate_replaced") for r in self.rows(
            "SELECT data FROM ledger_entries WHERE strategy_id=? AND kind='inventory_handoff_ref'", (sid,)
        )):
            raise ValueError("此策略的重複期初登記已由交接更正；請在原策略補正期初成本")
        if not self.rows("SELECT id FROM ledger_entries WHERE strategy_id=? AND kind='opening'", (sid,)):
            raise ValueError("此策略沒有期初部位")
        amount = decimal(amount)
        if amount < 0 or not reason.strip():
            raise ValueError("成本不可負數且須填來源／原因")
        with self.transaction():
            self.db.execute(
                "INSERT INTO ledger_entries(strategy_id,kind,data,time) VALUES(?,?,?,?)",
                (
                    sid,
                    "opening_cost",
                    encode({"cost": str(amount), "currency": "USD", "reason": reason[:200]}),
                    utcnow().isoformat(),
                ),
            )
            self.event("opening_cost", "已追加期初成本核對／更正，歷史損益將重算", sid)

    def backup(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"trading-{utcnow():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}.sqlite3"
        target = sqlite3.connect(path)
        try:
            self.db.backup(target)
            if (
                target.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or target.execute("PRAGMA foreign_key_check").fetchall()
            ):
                raise ValueError("備份完整性檢查失敗")
        finally:
            target.close()
        return path.name

    def close(self):
        self.db.close()


for _name in (
    "add_strategy",
    "prepare",
    "mark_dispatch",
    "returned",
    "apply_report",
    "set_fee",
    "set_opening_cost",
    "recover",
    "backup",
):
    setattr(Store, _name, observed(getattr(Store, _name)))
