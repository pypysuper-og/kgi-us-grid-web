"""Session-scoped UTC for US quotes and trading hours. Never sets the OS clock."""
import asyncio
from dataclasses import dataclass, replace
from ipaddress import ip_address
from itertools import combinations
import secrets
import socket
from statistics import median
import struct
import sys
import time
import threading


SOURCES = ('time.stdtime.gov.tw', 'time.cloudflare.com', 'ntp.nict.jp', 'time.nist.gov')
POLL_SECONDS = 30 * 60
RETRY_SECONDS = 5 * 60
HOLD_SECONDS = 2 * 60 * 60
MAX_OFFSET = 60.0
MAX_SPREAD = .250
MAX_RTT = .500
NTP_EPOCH = 2_208_988_800
ERA = 1 << 32


@dataclass(frozen=True)
class Sample:
    source: str
    # UTC Unix seconds at monotonic zero. A later OS time adjustment is not added again.
    origin: float
    rtt: float
    peer: str = ''
    observed: float | None = None


class Refused(ValueError):
    """Stop asking a server which explicitly declines service."""


def decode(host, reply, nonce, sent, received, local, *, peer=''):
    if len(reply) < 48 or reply[24:32] != nonce:
        raise ValueError('unmatched reply')
    header, stratum = reply[:2]
    if header & 7 != 4 or (header >> 3) & 7 not in (3, 4):
        raise ValueError('unexpected server mode or version')
    if stratum == 0:
        raise Refused('server refused query')
    if header >> 6 == 3 or stratum > 15:
        raise ValueError('server unsynchronized')
    delay, dispersion = struct.unpack('!iI', reply[4:12])
    if abs(delay) / 131072 + dispersion / 65536 > 1:
        raise ValueError('server time uncertainty too large')
    rtt = received - sent
    if not 0 <= rtt <= MAX_RTT:
        raise ValueError('unreliable round trip')
    t2, t3 = struct.unpack('!QQ', reply[32:48])
    if not t2 or not t3:
        raise ValueError('missing server timestamps')

    def unix(t):
        stamp = t / ERA - NTP_EPOCH
        return stamp + round((local - stamp) / ERA) * ERA

    inbound, outbound = unix(t2), unix(t3)
    if not 0 <= outbound - inbound <= rtt + .002:
        raise ValueError('invalid processing time')
    # The two midpoints give the NTP offset without trusting the wall clock during I/O.
    return Sample(host, (inbound + outbound - sent - received) / 2, rtt, peer, received)


async def probe(host):
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        addresses = await loop.getaddrinfo(host, 123, type=socket.SOCK_DGRAM)
        addresses = [entry for entry in addresses if ip_address(entry[4][0]).is_global]
        if not addresses:
            raise OSError('no time service address')
        family, kind, protocol, _, address = addresses[0]
        with socket.socket(family, kind, protocol) as sock:
            sock.setblocking(False)
            await loop.sock_connect(sock, address)
            nonce = secrets.token_bytes(8)
            request = b'\x23' + bytes(39) + nonce
            sent = time.monotonic()
            await loop.sock_sendall(sock, request)
            reply = await loop.sock_recv(sock, 512)
            return decode(host, reply, nonce, sent, time.monotonic(), time.time(), peer=address[0])


def _voters(samples):
    # Only count each operator once. No single host, split vote or ambiguous chain.
    sources = {s.source: s for s in samples}
    values = sorted({s.peer or s.source: s for s in sources.values()}.values(), key=lambda s: s.origin)
    for size in range(len(values), max(1, len(values) // 2), -1):
        groups = [g for g in combinations(values, size) if g[-1].origin - g[0].origin <= MAX_SPREAD]
        if groups:
            return groups[0] if len(groups) == 1 else None
    return None


def consensus(samples):
    group = _voters(samples)
    return (median(s.origin for s in group), len(group)) if group else None


@dataclass(frozen=True)
class Fix:
    origin: float
    checked: float
    sources: int
    adjustment: float = 0
    basis: int = 1
    applied: float | None = None

    def instant(self, tick):
        # Move smoothly between good observations. Each refresh spans at most 250 ms.
        start = self.checked if self.applied is None else self.applied
        return self.origin + tick - self.adjustment * max(0., 1 - (tick - start) / 30)


def _sleep_bias():
    """Measure accumulated Windows sleep time independently of clock adjustments."""
    if sys.platform != 'win32':
        return None
    try:
        import ctypes
        kernel = ctypes.windll.kernel32
        uptime = kernel['GetTickCount64']
        uptime.restype = ctypes.c_uint64
        awake = ctypes.c_uint64()
        if kernel.QueryUnbiasedInterruptTime(ctypes.byref(awake)):
            return uptime() / 1000 - awake.value / 10_000_000
    except (AttributeError, ImportError, OSError):
        pass
    return None


def market_now(broker, local):
    clock = getattr(broker, "market_clock", None)
    return clock.now(local) if clock is not None else local


def market_sample(broker, local):
    clock = getattr(broker, "market_clock", None)
    return clock.sample(local) if clock is not None else (local, None)


def market_tick(broker):
    """Elapsed time is independent of UTC calibration and the computer wall clock."""
    clock = getattr(broker, "market_clock", None)
    return getattr(clock, "monotonic", time.monotonic)()


class MarketClock:
    """Only the service actor publishes a fix. Workers have no access to the SDK or account."""

    def __init__(self, *, query=probe, monotonic=time.monotonic, wall=time.time, sleep_bias=_sleep_bias):
        self.query, self.monotonic, self.wall = query, monotonic, wall
        self.sleep_bias = sleep_bias
        self.fix = None
        self.issue = "checking"
        self.refused = set()
        self._closed = threading.Event()
        self._task = None
        self._reply = None
        self._polling = False
        self._due = self._next_extra = self._last_resume = 0.
        self._last_bias = None
        self._warning = {}
        self._wake = False

    async def _observe_reply(self, host):
        reply = await self.query(host)
        if isinstance(reply, Sample) and reply.observed is None:
            return replace(reply, observed=self.monotonic())
        return reply

    async def _measure(self, hosts):
        task = asyncio.current_task()
        self._task = task
        try:
            if self._closed.is_set():
                return []
            return await asyncio.gather(*(self._observe_reply(h) for h in hosts), return_exceptions=True)
        finally:
            self._task = None

    def _worker(self, hosts):
        # Even a slow resolver must not hold up quotes, account changes, or shutdown.
        replies = []
        try:
            replies = asyncio.run(self._measure(hosts))
        except (Exception, asyncio.CancelledError):
            pass
        finally:
            self._reply = (self.monotonic(), hosts, replies)

    def close(self):
        self._closed.set()
        task = self._task
        if task is not None:
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # The background loop already finished.
        self.fix = None
        self._warning.clear()

    def _apply(self, checked, hosts, replies):
        self.refused.update(h for h, r in zip(hosts, replies) if isinstance(r, Refused))
        tick = self.monotonic()
        # A stalled resolver or suspend can span the lifetime of earlier replies.
        # Expire votes individually, before asking for an independent majority.
        samples = [r for h, r in zip(hosts, replies)
                   if isinstance(r, Sample) and r.source == h and r.observed is not None
                   and r.observed <= checked <= tick and tick - r.observed < HOLD_SECONDS]
        group = _voters(samples)
        if not group:
            self.issue = "disagreement" if len(samples) >= 2 else "unavailable"
            return
        origin = median(s.origin for s in group)
        observed = min(s.observed for s in group)
        if abs(origin + tick - self.wall()) > MAX_OFFSET:
            self.issue = "out_of_range"
            return
        previous = self._current(tick)
        adjustment = 0.
        if previous:
            adjustment = origin + tick - previous.instant(tick)
            if abs(adjustment) > MAX_SPREAD:
                self.issue = "disagreement"
                return
        basis = previous.basis if previous else (self.fix.basis + 1 if self.fix else 1)
        self.fix = Fix(origin, observed, len(group), adjustment, basis, tick)
        self.issue = None

    def _request(self, tick):
        if not self._polling and not self.issue and tick >= self._next_extra:
            self._due = tick
            self._next_extra = tick + RETRY_SECONDS

    def observe(self, symbol, stamp, received, limit=15):
        """Count consecutive bad packets, never UI refreshes of a cached price."""
        if stamp is None or -2 <= (received - stamp).total_seconds() <= limit:
            self._warning.pop(symbol, None)
            return
        if self._warning.pop(symbol, None) is not None:
            self._request(self.monotonic())
        else:
            if len(self._warning) >= 512:
                self._warning.pop(next(iter(self._warning)))
            self._warning[symbol] = True

    def poll(self):
        """Called on login and on the service thread between full workbench cycles."""
        if self._closed.is_set():
            return
        tick = self.monotonic()
        if not self._last_resume or tick - self._last_resume >= 1:
            bias = self.sleep_bias()
            if bias is not None and self._last_bias is not None:
                if bias - self._last_bias > .25:
                    self._wake = True
            elif self._last_resume and tick - self._last_resume >= 5:
                self._request(tick)
            self._last_bias, self._last_resume = bias, tick
        if self._reply is not None:
            checked, hosts, replies = self._reply
            self._reply = None
            self._polling = False
            self._apply(checked, hosts, replies)
            self._due = checked + RETRY_SECONDS if self.issue else self.fix.checked + POLL_SECONDS
        if self._polling or (not self._wake and tick < self._due):
            return
        if self._wake:
            self._wake = False
            self._next_extra = tick + RETRY_SECONDS
        hosts = tuple(h for h in SOURCES if h not in self.refused)
        self._polling = True
        try:
            threading.Thread(target=self._worker, args=(hosts,), name="market-time", daemon=True).start()
        except (RuntimeError, OSError):
            self._reply = (tick, hosts, [])

    def _current(self, tick):
        fix = self.fix
        return fix if fix and 0 <= tick - fix.checked < HOLD_SECONDS else None

    def sample(self, local):
        tick = self.monotonic()
        current = self._current(tick)
        if current is None:
            return local, None
        return local.fromtimestamp(current.instant(tick), local.tzinfo), current.basis

    def now(self, local):
        return self.sample(local)[0]

    def status(self):
        tick = self.monotonic()
        current = self._current(tick)
        state = ("holdover" if self.issue else "synced") if current else ("expired" if self.fix else self.issue)
        return dict(state=state, issue=self.issue, sources=self.fix.sources if self.fix else 0,
                    age_seconds=int(tick - self.fix.checked) if self.fix else None,
                    correction_seconds=round(current.instant(tick) - self.wall(), 3) if current else None)
