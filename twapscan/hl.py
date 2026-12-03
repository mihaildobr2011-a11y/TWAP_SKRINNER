"""Клиент Hyperliquid: Info API с лимитером веса и пул WebSocket-подписок на сделки."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections import deque
from typing import Awaitable, Callable

import aiohttp

log = logging.getLogger("hl")

INFO_URL = "https://api.hyperliquid.xyz/info"
WS_URL = "wss://api.hyperliquid.xyz/ws"
ZERO_HASH = "0x" + "0" * 64

# веса запросов Info API (документация Hyperliquid)
LIGHT = {"l2Book", "allMids", "clearinghouseState", "orderStatus", "spotClearinghouseState", "exchangeStatus"}


def make_session() -> aiohttp.ClientSession:
    # aiodns на Windows часто не видит DNS — используем системный резолвер
    conn = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver(), limit=20)
    return aiohttp.ClientSession(connector=conn, timeout=aiohttp.ClientTimeout(total=30))


class RateLimiter:
    """Токен-бакет по весу запросов. Штраф после 429."""

    def __init__(self, per_min: int) -> None:
        self.per_min = per_min
        self.rate = per_min / 60.0
        self.tokens = per_min * 0.2
        self.t = time.monotonic()
        self.lock = asyncio.Lock()
        self.history: deque[tuple[float, int]] = deque()

    def _refill(self) -> None:
        now = time.monotonic()
        self.tokens = min(self.per_min, self.tokens + (now - self.t) * self.rate)
        self.t = now

    async def acquire(self, w: int) -> None:
        async with self.lock:
            while True:
                self._refill()
                if self.tokens >= w:
                    self.tokens -= w
                    now = time.monotonic()
                    self.history.append((now, w))
                    return
                await asyncio.sleep(max(0.05, (w - self.tokens) / self.rate))

    def penalize(self) -> None:
        self._refill()
        self.tokens = min(self.tokens, -self.per_min * 0.25)

    def used_last_min(self) -> int:
        cut = time.monotonic() - 60
        while self.history and self.history[0][0] < cut:
            self.history.popleft()
        return sum(w for _, w in self.history)


class Info:
    def __init__(self, session: aiohttp.ClientSession, limiter: RateLimiter) -> None:
        self.s = session
        self.lim = limiter
        self.errors = 0
        self.calls = 0

    async def post(self, payload: dict, retries: int = 3):
        w = 2 if payload.get("type") in LIGHT else 20
        for attempt in range(retries):
            await self.lim.acquire(w)
            try:
                async with self.s.post(INFO_URL, json=payload) as r:
                    self.calls += 1
                    if r.status == 429:
                        self.lim.penalize()
                        self.errors += 1
                        await asyncio.sleep(2 + attempt * 3)
                        continue
                    r.raise_for_status()
                    return await r.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.errors += 1
                log.warning("info %s failed: %s", payload.get("type"), e)
                await asyncio.sleep(1 + attempt * 2)
        raise RuntimeError(f"info {payload.get('type')} failed")

    # --- удобные обёртки
    async def twap_history(self, user: str):
        return await self.post({"type": "twapHistory", "user": user})

    async def twap_slice_fills(self, user: str):
        return await self.post({"type": "userTwapSliceFills", "user": user})

    async def clearinghouse(self, user: str, dex: str = ""):
        p = {"type": "clearinghouseState", "user": user}
        if dex:
            p["dex"] = dex
        return await self.post(p)

    async def candles(self, coin: str, interval: str, start_ms: int, end_ms: int):
        return await self.post({"type": "candleSnapshot",
                                "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}})


TradesHandler = Callable[[list], None]


class _Conn:
    def __init__(self, idx: int) -> None:
        self.idx = idx
        self.coins: set[str] = set()
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.connected = False
        self.last_msg = 0.0
        self.reconnects = 0


class TradeFeed:
    """Пул WS-соединений, каждое держит до PER_CONN подписок trades."""

    PER_CONN = 180
    MAX_CONN = 8

    def __init__(self, session: aiohttp.ClientSession, on_trades: TradesHandler,
                 on_gap: Callable[[], Awaitable[None]] | None = None) -> None:
        self.s = session
        self.on_trades = on_trades
        self.on_gap = on_gap
        self.conns: list[_Conn] = []
        self.tasks: list[asyncio.Task] = []
        self.msgs = 0

    def add_coins(self, coins) -> None:
        for c in coins:
            if any(c in k.coins for k in self.conns):
                continue
            conn = min((k for k in self.conns if len(k.coins) < self.PER_CONN), key=lambda k: len(k.coins), default=None)
            if conn is None:
                if len(self.conns) >= self.MAX_CONN:
                    log.warning("WS limit reached, coin %s skipped", c)
                    continue
                conn = _Conn(len(self.conns))
                self.conns.append(conn)
                self.tasks.append(asyncio.create_task(self._run(conn)))
            conn.coins.add(c)
            if conn.connected and conn.ws is not None:
                asyncio.create_task(self._sub(conn.ws, c))

    @staticmethod
    async def _sub(ws, coin: str) -> None:
        try:
            await ws.send_json({"method": "subscribe", "subscription": {"type": "trades", "coin": coin}})
        except Exception:
            pass

    async def _run(self, conn: _Conn) -> None:
        backoff = 1.0
        while True:
            try:
                async with self.s.ws_connect(WS_URL, heartbeat=None, max_msg_size=0,
                                             timeout=aiohttp.ClientWSTimeout(ws_close=10)) as ws:
                    conn.ws = ws
                    conn.connected = True
                    conn.last_msg = time.time()
                    for c in list(conn.coins):
                        await self._sub(ws, c)
                        await asyncio.sleep(0.005)
                    if conn.reconnects and self.on_gap:
                        asyncio.create_task(self.on_gap())
                    backoff = 1.0
                    pinger = asyncio.create_task(self._ping(ws, conn))
                    try:
                        async for m in ws:
                            if m.type != aiohttp.WSMsgType.TEXT:
                                if m.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    break
                                continue
                            conn.last_msg = time.time()
                            if '"trades"' not in m.data[:48]:
                                continue  # pong / subscriptionResponse
                            d = json.loads(m.data)
                            if d.get("channel") == "trades":
                                self.msgs += 1
                                try:
                                    self.on_trades(d["data"])
                                except Exception:
                                    log.exception("trade handler")
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("ws#%d error: %s", conn.idx, e)
            conn.connected = False
            conn.ws = None
            conn.reconnects += 1
            await asyncio.sleep(backoff + random.random())
            backoff = min(backoff * 2, 30)

    @staticmethod
    async def _ping(ws, conn: _Conn) -> None:
        while True:
            await asyncio.sleep(20)
            try:
                await ws.send_json({"method": "ping"})
            except Exception:
                return
            if time.time() - conn.last_msg > 90:
                await ws.close()
                return

    def status(self) -> dict:
        return {"conns": len(self.conns), "up": sum(1 for c in self.conns if c.connected),
                "coins": sum(len(c.coins) for c in self.conns), "msgs": self.msgs}

    async def close(self) -> None:
        for t in self.tasks:
            t.cancel()
