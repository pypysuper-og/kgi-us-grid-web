"""Interrupt only the read-only US snapshot HTTP wait, on the SDK owner thread."""

from concurrent.futures import Future
from threading import Condition, Thread
from types import FunctionType, SimpleNamespace


class SnapshotInterrupted(ValueError):
    pass


class SnapshotTransport:
    def __init__(self, wait_timeout=8):
        self.wait_timeout = wait_timeout
        self.condition = Condition()
        self.pending = None
        self.interrupted = False

    def interrupt(self):
        with self.condition:
            self.interrupted = True
            self.condition.notify_all()

    def post(self, send, *args, **kwargs):
        with self.condition:
            if self.interrupted:
                raise SnapshotInterrupted("關閉已受理；停止等待行情")
            if self.pending is not None:
                raise ValueError("上一筆行情 HTTP 尚未返回")
            job = Future()
            self.pending = job
            kwargs["timeout"] = (3, 5)
            worker = Thread(
                target=self._send, args=(job, send, args, kwargs),
                name="grid-snapshot-http", daemon=True,
            )
            try:
                worker.start()
            except BaseException:
                self.pending = None
                raise
            ready = self.condition.wait_for(
                lambda: self.interrupted or job.done(), timeout=self.wait_timeout
            )
            if self.interrupted:
                raise SnapshotInterrupted("關閉已受理；停止等待行情")
            if not ready:
                raise ValueError("行情快照等候逾時")
            return job.result()

    def _send(self, job, send, args, kwargs):
        try:
            response = send(*args, **kwargs)
        except BaseException as exc:
            with self.condition:
                job.set_exception(exc)
                self.pending = None
                self.condition.notify_all()
        else:
            with self.condition:
                job.set_result(response)
                self.pending = None
                self.condition.notify_all()

    def bind_sdk_method(self, method):
        # Give this call its own transport name without changing SDK/package globals.
        fn = getattr(method, "__func__", None)
        if not isinstance(fn, FunctionType) or fn.__module__ != "kgisuperpy.data.USdata":
            raise ValueError("目前 SDK 行情快照傳輸介面尚未驗證")
        sdk_post = getattr(fn.__globals__.get("requests"), "post", None)
        if not callable(sdk_post) or not {"requests", "post"} <= set(fn.__code__.co_names):
            raise ValueError("目前 SDK 行情快照傳輸介面尚未驗證")
        transport = SimpleNamespace(post=lambda *a, **kw: self.post(sdk_post, *a, **kw))
        globals_for_call = dict(fn.__globals__, requests=transport)
        snapshot = FunctionType(fn.__code__, globals_for_call, fn.__name__, fn.__defaults__, fn.__closure__)
        return snapshot.__get__(method.__self__)
