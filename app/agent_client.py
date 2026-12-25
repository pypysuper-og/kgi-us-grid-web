"""Small, standalone client for an already enabled workbench. Never starts trading."""

from contextlib import closing, suppress
import http.client
import json
import os
from pathlib import Path
import re
import sys

VERSION = "2025-11-25"
MAX_BYTES = 65536


def credential(name):
    if not re.fullmatch("grid_mcp_[a-f0-9]{32}", name):
        raise ValueError("請使用工作台產生的連線指引")
    if os.name == "nt":
        from multiprocessing.shared_memory import SharedMemory
        with closing(SharedMemory(name)) as channel:
            data = bytes(channel.buf[:34])
    else:
        data = (Path.home() / ".local" / "state" / "us-grid" / name).read_bytes()
    if len(data) != 34 or not any(data[:2]):
        raise ConnectionError
    return int.from_bytes(data[:2]), data[2:].hex()


def call(name, tool=None, arguments=None, *, probe=False, timeout=15):
    """A single negotiation and at most one tool call, even on a lost reply."""
    port, token = credential(name)
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}

    def send(method, params, rid=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if rid is not None:
            message["id"] = rid
        data = json.dumps(message, ensure_ascii=False, allow_nan=False).encode()
        if len(data) > MAX_BYTES:
            raise ValueError("參數太長，請拆成較小的計畫")
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as conn:
            conn.request("POST", "/mcp", data, headers)
            with conn.getresponse() as response:
                if rid is None and response.status == 202:
                    return
                if response.status != 200:
                    raise ConnectionError
                reply = json.loads(response.read())
                if reply.get("id") != rid or "result" not in reply:
                    raise ConnectionError
                if method == "initialize":
                    session = response.getheader("Mcp-Session-Id")
                    if not session or reply["result"].get("protocolVersion") != VERSION:
                        raise ConnectionError
                    headers.update({"Mcp-Session-Id": session, "MCP-Protocol-Version": VERSION})
                return reply["result"]

    send("initialize", {"protocolVersion": VERSION, "capabilities": {},
                        "clientInfo": {"name": "grid-probe" if probe else "grid-client", "version": "1"}}, 1)
    try:
        send("notifications/initialized", {})
        if not tool:
            return send("tools/list", {}, 2)
        return send("tools/call", {"name": tool, "arguments": arguments or {}}, 2)
    finally:
        with suppress(OSError, http.client.HTTPException):
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                conn.request("DELETE", "/mcp", headers=headers)
                conn.getresponse().close()


def main(argv):
    if not 1 <= len(argv) <= 3:
        raise ValueError("請使用工作台產生的連線指引")
    if len(argv) == 1:
        discovery = call(argv[0])
        status = discovery.pop("_meta", {})
        return {"connected": True, **status, "tool_index": [item["name"] for item in discovery["tools"]], "usage": (
            "已握手。請等使用者交代工作。之後沿用原命令，在末尾加工具名稱，"
            "再加 - 並從 stdin 傳入 UTF-8 JSON 物件，無參數可省略。權限由工作台逐次檢查。"
            "多步任務先用 session.info 的 tasks 一次核對缺少的權限和資料。研究既有網格用 lab.run 的 strategy_ids。"
            "同一任務用一份 plan.preview 的 operations 整合所有項目。可先指定唯一 preview_id。"
            "若仍在 running 或沒有收到回覆，用 operation.status 加原 preview_id 查詢，不可重送。遇到 needs_input，"
            "先把 feedback.questions 一起問使用者，等答覆後修改並重新預覽，不可代選。"
            "預覽成功且有授權時才用 plan_id 提交 plan.submit 一次。待本人核准不倒數。"
            "收到 pending 或等待本人操作，回報計畫編號、內容和下一步後就停下，不輪詢、不重送。"
            "等使用者通知後用 operation.status 加原 plan_id 查詢，核對實際結果再繼續已授權的工作。"
            "實單設定、對帳差異及最終啟動由本人在工作台處理。核准提案不代表已啟動。"
        ), **discovery}
    raw = argv[2] if len(argv) == 3 else "{}"
    if raw == "-":
        raw = sys.stdin.buffer.read(MAX_BYTES + 1).decode("utf-8-sig")
    args = json.loads(raw)
    if not isinstance(args, dict):
        raise ValueError("工具參數須為 JSON 物件")
    return call(argv[0], argv[1], args)["structuredContent"]


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        result = main(sys.argv[1:])
    except FileNotFoundError:
        result = {"code": "MCP_OFFLINE", "message": "找不到本機 MCP，請在原工作台按 AI 確認已啟動。"}
    except (OSError, http.client.HTTPException, KeyError):
        result = {"code": "CONNECTION_LOST", "message": "連線中斷，請檢查工作台與本次操作狀態，勿重送。"}
    except (ValueError, RecursionError, OverflowError):
        result = {"code": "INVALID_INPUT", "message": "請核對指引與 UTF-8 JSON 參數。"}
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(1 if result.get("code") else 0)
