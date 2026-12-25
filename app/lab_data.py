"""Read-only daily bars for Grid Lab. No order methods, login or account data in the result."""

from concurrent.futures import Future
from datetime import date, datetime, timezone
import math
import re
import threading
import time
import uuid
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

TABLE = "日K價量資料(個股、ETF)-單檔股票多個區間"
SYMBOL_PATTERN = r"^[A-Z0-9][A-Z0-9.-]{0,14}$"
NEW_YORK = ZoneInfo("America/New_York")


class DailyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=SYMBOL_PATTERN)


class DailyError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}|\d{8}", text):
        return date.fromisoformat(text)
    raise ValueError


def _number(value):
    if isinstance(value, bool):
        raise ValueError
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def daily_snapshot(frame, symbol, now):
    """Project only the documented USData OHLCV columns. Dates are US session labels."""
    import exchange_calendars as xcals
    import pandas as pd

    if frame is None:
        raise DailyError("DATA_UNAVAILABLE", "SuperPy 未回傳日線，請檢查行情連線與資料權限。")
    if not isinstance(frame, pd.DataFrame) or not frame.columns.is_unique:
        raise DailyError("INVALID_DAILY", "SuperPy 回傳的日線格式不符，請確認資料表與版本。")
    if frame.empty:
        raise DailyError("NO_DAILY", "找不到此代號的美股日線，請確認代號或自行選擇其他來源。")
    fields = ["日期", "股票代號", "開盤價", "最高價", "最低價", "收盤價"]
    if not set(fields) <= set(frame.columns):
        raise DailyError("INVALID_DAILY", "美股日線缺少日期、股票代號或開高低收欄位。")
    if "成交量" in frame.columns:
        fields.append("成交量")
    if len(frame) > 100_000:
        raise DailyError("INVALID_DAILY", "日線超過 100,000 筆，請改用較短的 CSV。")
    calendar = xcals.get_calendar("XNYS", side="left")
    today = now.astimezone(NEW_YORK).date()
    try:
        latest = calendar.date_to_session(today, direction="previous")
        if calendar.session_close(latest) > now:
            latest = calendar.previous_session(latest)
    except (ValueError, KeyError, IndexError):
        raise DailyError("CALENDAR_UNAVAILABLE", "無法核對美股收盤時間，請確認時鐘與交易日曆。") from None
    rows, seen, incomplete = [], set(), 0
    try:
        for raw_date, key, op, hi, lo, close, *volume in frame[fields].itertuples(index=False, name=None):
            if str(key).strip().upper() != symbol:
                raise DailyError("SYMBOL_MISMATCH", "回傳的股票代號與查詢不符，已停止匯入。")
            day = _date(raw_date)
            if pd.isna(day) or day > today or day.weekday() >= 5 or day in seen:
                raise ValueError
            seen.add(day)
            if day > latest.date():
                incomplete += 1
                continue
            o, h, low, c = map(_number, (op, hi, lo, close))
            v = None if not volume or pd.isna(volume[0]) else _number(volume[0])
            if not 0 < low <= min(o, c) <= max(o, c) <= h <= 1e7 or (v is not None and v < 0):
                raise ValueError
            rows.append({"date": day.isoformat(), "o": o, "h": h, "l": low, "c": c, "v": v})
    except DailyError:
        raise
    except (ValueError, TypeError, OverflowError, AttributeError):
        raise DailyError("INVALID_DAILY", "日線日期重複、日期或價格異常，請核對來源。") from None
    if not rows:
        raise DailyError("NO_DAILY", "尚無已收盤的美股日線。")
    rows.sort(key=lambda row: row["date"])
    expected = latest.date().isoformat()
    warnings = ["資料表未確認交易時段與股息、分割調整方式，請先核對。"]
    if incomplete:
        warnings.append(f"已排除 {incomplete} 筆尚未收盤的日線。")
    if rows[-1]["date"] < expected:
        warnings.append(f"最後一筆為 {rows[-1]['date']}，早於最近收盤日 {expected}，請核對更新進度或停牌情況。")
    return {
        "symbol": symbol, "rows": rows,
        "provenance": {
            "provider": "SuperPy USData", "table": TABLE, "retrieved": now.isoformat(),
            "expected_session": expected, "last_session": rows[-1]["date"],
            "count": len(rows), "excluded_incomplete": incomplete, "warnings": warnings,
        },
    }


class DailyFeed:
    """The actor admits a read for one session. Only a bound USData.get runs off the actor.

    At most one read can be outstanding, even if the caller gives up waiting.
    Never hold an actor, broker, or permission lock during network IO.
    """

    def __init__(self, service):
        self.service = service
        self._slot = threading.Lock()

    def read(self, symbol, authorize=lambda: None, timeout=25):
        state = self.service.state
        context = (state.get("owner"), state.get("generation"))
        if not context[0] or not state.get("broker_connected"):
            raise DailyError("LOGIN_REQUIRED", "請先在工作台登入 SuperPy 並選定複委託帳戶，再取得日線。")
        if not self._slot.acquire(blocking=False):
            raise DailyError("LAB_BUSY", "上一筆 SuperPy 日線尚未回覆，請稍後再查詢。")
        future = Future()
        deadline = time.monotonic() + timeout
        try:
            self.service.submit("_lab_daily", {
                "symbol": symbol, "context": context, "authorize": authorize,
                "deadline": deadline, "future": future,
            }, uuid.uuid4().hex)
        except ValueError:
            self._slot.release()
            raise DailyError("LAB_UNAVAILABLE", "工作台目前無法受理日線查詢。") from None
        try:
            result = future.result(timeout=timeout)
        except TimeoutError:
            if future.cancel():
                self._slot.release()
            raise DailyError("DATA_TIMEOUT", "日線查詢逾時，未採用遲到的資料。請稍後再試。") from None
        self._check(context, authorize)
        return result

    def _check(self, context, authorize):
        authorize()
        state = self.service.state
        if (self.service.shutdown_requested.is_set() or self.service.stop_event.is_set()
                or not state.get("broker_connected") or self.service.error
                or context != (state.get("owner"), state.get("generation"))):
            raise DailyError("CONTEXT_CHANGED", "工作台連線或帳戶已變更，請重新取得日線。")

    def dispatch(self, core, *, symbol, context, authorize, deadline, future):
        # Actor-only binding prevents a queued request from following a later login.
        if not future.set_running_or_notify_cancel():
            return {}
        try:
            self._check(context, authorize)
            broker = core.broker
            if core.closing or context != (core.owner, core.generation):
                raise DailyError("CONTEXT_CHANGED", "帳戶已切換，請重新取得日線。")
            method, current = broker.lab_reader()

            def read():
                try:
                    self._check(context, authorize)
                    if time.monotonic() >= deadline or not current():
                        raise DailyError("CONTEXT_CHANGED", "行情連線已變更，請重新取得日線。")
                    try:
                        frame = method(TABLE, symbol)
                    except Exception:
                        raise DailyError("DATA_UNAVAILABLE", "SuperPy 日線查詢失敗，請核對連線與資料權限。") from None
                    snapshot = daily_snapshot(frame, symbol, datetime.now(timezone.utc))
                    self._check(context, authorize)
                    if not current():
                        raise DailyError("CONTEXT_CHANGED", "行情連線已變更，已捨棄舊資料。")
                    future.set_result(snapshot)
                except Exception as exc:
                    future.set_exception(exc)
                finally:
                    self._slot.release()

            threading.Thread(target=read, name="grid-lab-daily", daemon=True).start()
        except Exception as exc:
            self._slot.release()
            future.set_exception(exc)
        return {}
