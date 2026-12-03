"""HTTP/WS для демо-терминала: /demo, /api/demo/*, /ws/demo."""
from __future__ import annotations

import asyncio
import json
import logging
import os

from aiohttp import WSMsgType, web

from .autotrader import AutoTrader
from .bus import Bus
from .config import ROOT
from .console import Console
from .demo import ACCOUNTS, DemoEngine, DemoError

log = logging.getLogger("demo_srv")
WEB = os.path.join(ROOT, "web")


def _dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"), default=str)


def _ok(d) -> web.Response:
    return web.json_response(d, dumps=_dumps)


def _err(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"error": msg}, status=status, dumps=_dumps)


class DemoRoutes:
    def __init__(self, app: web.Application, engine: DemoEngine, auto: AutoTrader, console: Console,
                 bus: Bus) -> None:
        self.e = engine
        self.auto = auto
        self.con = console
        self.clients: dict[web.WebSocketResponse, dict] = {}
        bus.sub(self._on_bus)
        r = app.router
        r.add_get("/demo", self.page)
        r.add_get("/api/demo/markets", self.markets)
        r.add_get("/api/demo/account/{acct}", self.account)
        r.add_get("/api/demo/history/{acct}/{what}", self.history)
        r.add_get("/api/demo/auto", self.auto_status)
        r.add_post("/api/demo/auto", self.auto_set)
        r.add_post("/api/demo/order", self.order)
        r.add_post("/api/demo/cancel", self.cancel)
        r.add_post("/api/demo/close", self.close)
        r.add_post("/api/demo/leverage", self.leverage)
        r.add_post("/api/demo/margin", self.margin)
        r.add_post("/api/demo/tpsl", self.tpsl)
        r.add_post("/api/demo/console", self.console)
        r.add_get("/ws/demo", self.ws)

    async def page(self, req):
        return web.FileResponse(os.path.join(WEB, "demo.html"), headers={"Cache-Control": "no-cache"})

    @staticmethod
    def _acct(v) -> str:
        if v not in ACCOUNTS:
            raise web.HTTPBadRequest(text="bad account")
        return v

    # ------------------------------------------------------------------ чтение
    async def markets(self, req):
        out = []
        for m in self.e.mk.m.values():
            if m.kind not in ("perp", "hip3") or m.day_vol <= 0:
                continue
            mark = self.e.mark(m.coin)
            out.append({"coin": m.coin, "display": m.display, "kind": m.kind, "max_lev": m.max_lev,
                        "sz_dec": m.sz_dec, "mark": mark, "chg24": (mark / m.prev_day_px - 1) * 100 if m.prev_day_px and mark else 0,
                        "day_vol": m.day_vol, "funding": m.funding, "oi_usd": m.oi_usd, "only_isolated": m.only_isolated})
        out.sort(key=lambda x: -x["day_vol"])
        return _ok(out)

    async def account(self, req):
        return _ok(self.e.public_account(self._acct(req.match_info["acct"])))

    async def history(self, req):
        acct = self._acct(req.match_info["acct"])
        what = req.match_info["what"]
        if what == "performance":
            return _ok(self.e.performance(acct))
        if what not in ("fills", "orders", "ledger", "trades"):
            raise web.HTTPNotFound()
        return _ok(self.e.history(acct, what, int(req.query.get("limit", 300))))

    async def auto_status(self, req):
        return _ok(self.auto.status())

    async def auto_set(self, req):
        b = await req.json()
        if "enabled" in b:
            self.auto.set_enabled(bool(b["enabled"]))
        allowed = {"risk_pct", "max_leverage", "max_positions", "max_position_pct", "min_stars"}
        patch = {k: float(v) for k, v in (b.get("settings") or {}).items() if k in allowed}
        if patch:
            self.auto.cfg.update({"autotrader": patch})
        if b.get("enter_open"):
            msg = await self.auto.enter_open_signals()
            return _ok({**self.auto.status(), "msg": msg})
        return _ok(self.auto.status())

    # ------------------------------------------------------------------ торговля
    async def _wrap(self, coro):
        try:
            return _ok(await coro if asyncio.iscoroutine(coro) else coro)
        except DemoError as ex:
            return _err(str(ex))

    async def order(self, req):
        b = await req.json()
        acct = self._acct(b.get("acct"))
        try:
            coin = self.e.resolve_coin(b["coin"])
            side = "B" if b.get("side") in ("B", "buy") else "A"
            sz = float(b["sz"])
            if b.get("lev"):
                self.e.set_leverage(acct, coin, int(b["lev"]), b.get("cross"))
            tp = float(b.get("tp") or 0)
            sl = float(b.get("sl") or 0)
            if b.get("type") == "limit":
                r = await self.e.limit_order(acct, coin, side, sz, float(b["px"]), b.get("tif", "Gtc"),
                                             bool(b.get("reduce_only")), tp=tp, sl=sl)
            else:
                r = await self.e.market_order(acct, coin, side, sz, bool(b.get("reduce_only")),
                                              slippage=min(0.08, float(b.get("slippage") or 0.08)))
                for kind, px in (("tp", tp), ("sl", sl)):
                    if px:
                        try:
                            self.e.trigger_order(acct, coin, kind, px)
                        except DemoError as ex:
                            r[f"{kind}_error"] = str(ex)
            return _ok(r)
        except DemoError as ex:
            return _err(str(ex))
        except (KeyError, ValueError):
            return _err("Неверные параметры ордера")

    async def cancel(self, req):
        b = await req.json()
        acct = self._acct(b.get("acct"))
        try:
            if b.get("all"):
                return _ok({"n": self.e.cancel_all(acct, b.get("coin"))})
            return _ok({"msg": self.e.cancel(acct, int(b["oid"]))})
        except DemoError as ex:
            return _err(str(ex))

    async def close(self, req):
        b = await req.json()
        acct = self._acct(b.get("acct"))
        try:
            if b.get("limit_px"):
                p = self.e.account(acct).positions.get(b["coin"])
                if not p:
                    raise DemoError("Позиции нет")
                sz = abs(p.szi) * float(b.get("frac", 1))
                return _ok(await self.e.limit_order(acct, b["coin"], "A" if p.szi > 0 else "B", sz,
                                                    float(b["limit_px"]), reduce_only=True))
            return _ok(await self.e.close_position(acct, b["coin"], float(b.get("frac", 1))))
        except DemoError as ex:
            return _err(str(ex))

    async def leverage(self, req):
        b = await req.json()
        try:
            return _ok({"msg": self.e.set_leverage(self._acct(b.get("acct")), self.e.resolve_coin(b["coin"]),
                                                   int(b["lev"]), b.get("cross"))})
        except DemoError as ex:
            return _err(str(ex))

    async def margin(self, req):
        b = await req.json()
        try:
            return _ok({"msg": self.e.adjust_margin(self._acct(b.get("acct")), b["coin"], float(b["delta"]))})
        except DemoError as ex:
            return _err(str(ex))

    async def tpsl(self, req):
        b = await req.json()
        acct = self._acct(b.get("acct"))
        out = {}
        try:
            for kind in ("tp", "sl"):
                v = b.get(kind)
                if v is None:
                    continue
                if v in ("", 0, "0"):
                    a = self.e.account(acct)
                    for oid, o in list(a.orders.items()):
                        if o.coin == b["coin"] and o.kind == kind:
                            self.e.cancel(acct, oid)
                    out[kind] = "снят"
                else:
                    out[kind] = self.e.trigger_order(acct, b["coin"], kind, float(v))
            return _ok(out)
        except DemoError as ex:
            return _err(str(ex))

    async def console(self, req):
        b = await req.json()
        return _ok(await self.con.run(self._acct(b.get("acct", "manual")), str(b.get("line", ""))[:500]))

    # ------------------------------------------------------------------ WebSocket
    async def ws(self, req):
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(req)
        st = {"coin": None, "acct": "manual", "last_trade": 0}
        self.clients[ws] = st
        pusher = asyncio.create_task(self._push(ws, st))
        try:
            async for m in ws:
                if m.type != WSMsgType.TEXT:
                    if m.type == WSMsgType.ERROR:
                        break
                    continue
                try:
                    d = json.loads(m.data)
                except ValueError:
                    continue
                if d.get("acct") in ACCOUNTS:
                    st["acct"] = d["acct"]
                if d.get("watch"):
                    try:
                        coin = self.e.resolve_coin(d["watch"])
                    except DemoError:
                        continue
                    if coin != st["coin"]:
                        if st["coin"]:
                            self.e.feed.unwatch_coin(st["coin"])
                        self.e.feed.watch_coin(coin)
                        st["coin"] = coin
                        st["last_trade"] = 0
                        try:
                            await self.e.book(coin)
                        except Exception:
                            pass
        finally:
            pusher.cancel()
            self.clients.pop(ws, None)
            if st["coin"]:
                self.e.feed.unwatch_coin(st["coin"])
        return ws

    async def _push(self, ws, st: dict) -> None:
        tick = 0
        while not ws.closed:
            await asyncio.sleep(0.4)
            tick += 1
            try:
                coin = st["coin"]
                if coin:
                    b = self.e.feed.books.get(coin) or {}
                    c = self.e.feed.ctx.get(coin) or {}
                    tr = [t for t in self.e.trades.get(coin, ()) if t[0] > st["last_trade"]]
                    if tr:
                        st["last_trade"] = tr[-1][0]
                    mk = self.e.mk.m.get(coin)
                    await ws.send_str(_dumps({
                        "type": "md", "coin": coin,
                        "book": {"bids": b.get("bids", [])[:20], "asks": b.get("asks", [])[:20], "time": b.get("time")},
                        "trades": tr[-40:], "mark": self.e.mark(coin), "mid": self.e.feed.mids.get(coin),
                        "ctx": {"oracle": c.get("oracle"), "funding": c.get("funding", mk.funding if mk else 0),
                                "oi": c.get("oi"), "vol": c.get("vol", mk.day_vol if mk else 0),
                                "prev": c.get("prev", mk.prev_day_px if mk else 0), "premium": c.get("premium")}}))
                if tick % 2 == 0:
                    await ws.send_str(_dumps({"type": "acct", "acct": self.e.public_account(st["acct"]),
                                              "feed": self.e.feed.connected,
                                              "auto": bool(self.auto.c.get("enabled"))}))
            except (ConnectionResetError, RuntimeError):
                return
            except Exception:
                log.exception("demo push")

    def _on_bus(self, kind: str, p) -> None:
        if kind == "demo_event":
            msg = _dumps({"type": "event", "event": p})
        elif kind in ("signal_open", "signal_close"):
            msg = _dumps({"type": kind, "signal": p})
        else:
            return
        for ws, st in list(self.clients.items()):
            if kind == "demo_event" and p.get("acct") != st["acct"] and p.get("acct") != "auto":
                continue
            asyncio.get_event_loop().create_task(self._safe_send(ws, msg))

    @staticmethod
    async def _safe_send(ws, msg: str) -> None:
        try:
            await ws.send_str(msg)
        except Exception:
            pass
