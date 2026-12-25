"""Optional, authenticated loopback MCP transport, separate from the workbench API."""

from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shlex
import sys
from threading import BoundedSemaphore, Event, Lock, Thread
import time

from . import agent_client


def client_command(name):
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    script = Path(agent_client.__file__).resolve()
    if not python.is_file() or not script.is_file():
        raise FileNotFoundError
    parts = [str(python), "-I", "-B", str(script), name]
    if os.name == "nt":
        return "& " + " ".join("'" + p.replace("'", "''") + "'" for p in parts)
    return shlex.join(parts)


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def log_message(self, *args):
        pass

    def respond(self, status, obj=None, session=None):
        data = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode() if obj is not None else b""
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        if data:
            self.send_header("Content-Type", "application/json")
        if status != 204:
            self.send_header("Content-Length", str(len(data)))
        if session:
            self.send_header("Mcp-Session-Id", session)
        if status == 405:
            self.send_header("Allow", "POST, DELETE")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def dispatch(self):
        h, server = self.headers, self.server
        if (h.get_all("Host") != [server.host] or h.get_all("Origin", []) not in ([], ["http://" + server.host])
                or h.get_all("Sec-Fetch-Site", []) not in ([], ["same-origin"], ["none"])):
            return self.respond(403)
        if self.path != "/mcp":
            return self.respond(404)
        if server.retired.is_set():
            return self.respond(410)
        if "Transfer-Encoding" in h or any(len(h.get_all(key, [])) > 1 for key in (
            "Content-Length", "Content-Type", "Authorization", "Mcp-Session-Id", "MCP-Protocol-Version"
        )):
            return self.respond(400)
        auth = h.get("Authorization", "")
        if not auth.isascii() or not secrets.compare_digest(auth, "Bearer " + server.secret.hex()):
            return self.respond(401)
        if self.command == "GET":
            return self.respond(405)
        session = h.get("Mcp-Session-Id")
        if self.command == "DELETE":
            with server.sessions_lock:
                found = server.sessions.pop(session, None)
            return self.respond(204 if found else 404)
        if h.get_content_type() != "application/json":
            return self.respond(415)
        if h.get("MCP-Protocol-Version", agent_client.VERSION) != agent_client.VERSION:
            return self.respond(400)
        try:
            length = int(h.get("Content-Length", "0"))
            if not 0 < length <= agent_client.MAX_BYTES:
                return self.respond(413)
            data = self.rfile.read(length)
            msg = json.loads(data.decode(), object_pairs_hook=unique_object)
            if (len(data) != length or not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0"
                    or not isinstance(msg.get("method"), str) or not isinstance(msg.get("params", {}), dict)
                    or ("id" in msg and type(msg["id"]) not in (str, int))):
                raise ValueError
            # Ensure even escaped surrogates and non-finite numbers cannot reach the actor.
            json.dumps(msg, allow_nan=False, ensure_ascii=False).encode()
        except (ValueError, RecursionError, OverflowError):
            return self.respond(400)
        return self.respond(*server.dispatch(msg, session))

    do_GET = do_POST = do_DELETE = dispatch


class Listener(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, desk, name):
        self.desk, self.name = desk, name
        self.retired = Event()
        self.slots = BoundedSemaphore(12)
        self.sessions, self.sessions_lock = {}, Lock()
        self.secret = secrets.token_bytes(32)
        self.channel = None
        super().__init__(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.timeout = 0.2
        self.thread = Thread(target=self.listen, daemon=True, name="grid-mcp")

    def start(self):
        data = self.server_port.to_bytes(2) + self.secret
        try:
            if os.name == "nt":
                from multiprocessing.shared_memory import SharedMemory
                self.channel = SharedMemory(name=self.name, create=True, size=len(data))
                self.channel.buf[:len(data)] = data
            else:
                folder = Path.home() / ".local" / "state" / "us-grid"
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                target = folder / self.name
                temp = target.with_suffix("." + secrets.token_hex(8))
                with os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
                    f.write(data)
                temp.replace(target)
                self.channel = target
            self.thread.start()
            response = agent_client.call(self.name, probe=True, timeout=3)
            if not response.get("tools"):
                raise ConnectionError
            return client_command(self.name)
        except BaseException:
            self.close()
            raise

    def listen(self):
        try:
            while not self.retired.is_set():
                self.handle_request()
                self.desk.expire(self)
        finally:
            self.server_close()

    def close(self):
        if self.retired.is_set():
            return
        self.retired.set()
        if self.channel is not None:
            if os.name == "nt":
                self.channel.buf[:34] = bytes(34)
                self.channel.close()
            else:
                with suppress(FileNotFoundError):
                    self.channel.unlink()
            self.channel = None
        if not self.thread.is_alive():
            self.server_close()

    def process_request(self, request, address):
        if not self.slots.acquire(False):
            return self.shutdown_request(request)
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Never print submitted JSON or local credentials to stderr.
        pass

    def dispatch(self, msg, session):
        method, params = msg["method"], msg.get("params", {})
        base = {"jsonrpc": "2.0", "id": msg.get("id")}

        def reply(result, new=None):
            return 200, {**base, "result": result}, new

        def error(code, message):
            return 200, {**base, "error": {"code": code, "message": message}}, None

        now = time.monotonic()
        with self.sessions_lock:
            if method == "initialize" and not session and "id" in msg:
                info = params.get("clientInfo")
                if not isinstance(info, dict) or not isinstance(params.get("capabilities"), dict):
                    return error(-32602, "初始化參數不完整")
                if len(self.sessions) >= 64:
                    self.sessions.pop(next(iter(self.sessions)))
                sid = secrets.token_urlsafe(24)
                self.sessions[sid] = {"ready": False, "probe": info.get("name") == "grid-probe", "time": now}
                return reply({"protocolVersion": agent_client.VERSION, "capabilities": {"tools": {}},
                              "serverInfo": {"name": "us-grid-workbench", "version": "1"}}, sid)
            peer = self.sessions.get(session)
            if not peer or now - peer["time"] > 900:
                return (404 if session else 400), None, None
            if "id" not in msg:
                if method == "notifications/initialized":
                    peer["ready"] = True
                return 202, None, None
            if not peer["ready"]:
                return error(-32002, "尚未完成握手")
        if method == "ping":
            return reply({})
        if method == "tools/list":
            status = {} if peer["probe"] else self.desk.connected(self)
            return reply({"_meta": status, "tools": self.desk.tools})
        if method == "tools/call" and not peer["probe"]:
            name, args = params.get("name"), params.get("arguments", {})
            if not isinstance(name, str) or not isinstance(args, dict):
                return error(-32602, "請提供工具名稱與參數物件")
            body = self.desk.call(self, name, args)
            return reply({"isError": "code" in body, "structuredContent": body,
                          "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}]})
        return error(-32601, "不支援此方法")
