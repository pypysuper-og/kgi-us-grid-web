"""Restore a verified backup into a NEW runtime directory; never overwrite a live DB."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3

from app.server import RuntimeLock
from app.storage import FILL_TIME_MIGRATION, SCHEMA, SCHEMA_VERSION, SETTLEMENT_MIGRATION


def _check_ledger(db):
    """Recognize the workbench schema without opening or upgrading it in Store."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not 1 <= version <= SCHEMA_VERSION:
        raise ValueError("來源 schema 不相容")
    # These base tables and columns have existed since v1. Store adds the
    # timing and settlement columns on migration, never to the source backup.
    required = {"schema_migrations", "accounts", "strategies", "strategy_runs", "order_intents",
                "orders", "fills", "ledger_entries", "broker_snapshots", "events"}
    if version >= 8:
        required.add("startup_guards")
    objects = {name.lower(): kind for name, kind in db.execute(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view', 'index')"
    )}
    tables = {name for name, kind in objects.items() if kind == "table"}
    if not required <= tables:
        raise ValueError("來源不是完整的網格帳本，缺少必要資料表")

    def columns(database, table):
        # Several writes use positional VALUES. A superset or a permutation can
        # pass integrity_check and still fail on open or put data in the wrong field.
        return [row[1:] for row in database.execute(f'PRAGMA table_xinfo("{table}")')]

    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(SCHEMA)
        known = {r[0] for r in reference.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )}
        # Older ledgers may already contain newer columns. Only layouts that
        # Store can append to in the correct order are valid for those versions.
        legacy = {}
        if version < 2:
            legacy["fills"] = columns(reference, "fills")
        if version < 3:
            legacy["orders"] = columns(reference, "orders")
        for statement in FILL_TIME_MIGRATION.values():
            reference.execute(statement)
        reference.execute(SETTLEMENT_MIGRATION)
        for table in sorted(known.intersection(objects)):
            if table not in tables:
                raise ValueError(f"網格帳本的 {table} 不是資料表")
            expected = columns(reference, table)
            actual = columns(db, table)
            if actual != expected and actual != legacy.get(table):
                raise ValueError(f"網格帳本的 {table} 欄位與版本不符")
    if not db.execute("SELECT 1 FROM schema_migrations WHERE version=1").fetchone():
        raise ValueError("網格帳本缺少初始版本紀錄")


def restore(source: Path, destination: Path):
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if destination.exists():
        raise ValueError("還原目的目錄必須尚不存在；保留現有帳本與 WAL")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        # Pin validation and the subsequent copy to the same SQLite read snapshot.
        original.execute("BEGIN")
        try:
            _check_ledger(original)
            if (
                original.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or original.execute("PRAGMA foreign_key_check").fetchall()
            ):
                raise ValueError("來源完整性檢查失敗")
        except sqlite3.DatabaseError as exc:
            raise ValueError("來源無法讀取，請選擇完整的網格帳本備份") from exc
        # mkdir without exist_ok arbitrates concurrent attempts before creating any DB.
        destination.mkdir(parents=True, exist_ok=False)
        guard = RuntimeLock(destination / "instance.lock")
        guard.acquire()
        try:
            target = destination / "trading.sqlite3"
            with closing(sqlite3.connect(target)) as restored:
                original.backup(restored)
                if (
                    restored.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    or restored.execute("PRAGMA foreign_key_check").fetchall()
                ):
                    raise ValueError("還原後完整性檢查失敗；保留失敗目錄供查核")
        finally:
            guard.release()
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("new_runtime", type=Path)
    args = parser.parse_args()
    try:
        restored = restore(args.backup, args.new_runtime)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"還原失敗：{exc}\n")
    print(f"已還原至 {restored}；下次啟動保持暫停，仍須重新對帳。")
