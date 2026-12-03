"""Локальный веб-сервер GUI: REST + WebSocket-пуш состояния."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import time

from aiohttp import WSMsgType, web

from .alerts import Alerts
from .bus import Bus
from .config import ROOT, Config
from .hl import Info, RateLimiter, TradeFeed
from .markets import Markets
from .storage import Storage
from .tracker import Tracker, now_ms

log = logging.getLogger("server")
WEB = os.path.join(ROOT, "web")


def _dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"), default=str)


class Server:
    def __init__(self, cfg: Config, info: Info, limiter: RateLimiter, info_ui: Info, markets: Markets, tracker: Tracker,
                 alerts: Alerts, storage: Storage, bus: Bus, feed_ref: dict, signals=None,
                 auth: tuple[str, str] = ("", "")) -> None:
        self.cfg = cfg
        self.info = info
        self.lim = limiter
        self.info_ui = info_ui
        self.mk = markets
        self.tr = tracker
        self.al = alerts
        self.st = storage
        self.feed_ref = feed_ref
        self.sig = signals
        self.bot = None
        self.predictor = None
        self.auth = auth
        self.clients: set[web.WebSocketResponse] = set()
        self.candle_cache: dict[tuple, tuple[float, list]] = {}
        self.started = time.time()
        bus.sub(self._on_bus)
        self.app = web.Application(middlewares=[self._auth_mw])

        async def _no_cache(req, resp):
            # статика всегда перепроверяется — после обновления не нужен Ctrl+F5
            if req.path.startswith("/static/"):
                resp.headers["Cache-Control"] = "no-cache"

        self.app.on_response_prepare.append(_no_cache)
        r = self.app.router
        r.add_get("/", self.index)
        r.add_get("/ws", self.ws)
        r.add_get("/api/snapshot", self.snapshot)
        r.add_get("/api/twap/{id}", self.twap)
        r.add_get("/api/trader/{user}", self.trader)
        r.add_get("/api/candles", self.candles)
        r.add_get("/api/history", self.history)
        r.add_get("/api/alerts", self.alerts_list)
        r.add_get("/api/outcomes", self.outcomes)
        r.add_get("/api/labels", self.labels)
        r.add_post("/api/label", self.set_label)
        r.add_get("/api/settings", self.get_settings)
        r.add_post("/api/settings", self.set_settings)
        r.add_get("/api/export.csv", self.export)
        r.add_get("/api/signals", self.signals_list)
        r.add_get("/api/predict", self.predict)
        r.add_get("/api/predict/{coin}", self.predict_coin)
        r.add_static("/static", WEB)

    # ------------------------------------------------------------------ состояние
    def _status(self) -> dict:
        feed: TradeFeed | None = self.feed_ref.get("feed")
        return {"feed": feed.status() if feed else {}, "api_used": self.lim.used_last_min(),
                "api_budget": self.lim.per_min, "api_ui": self.info_ui.lim.used_last_min(), "api_calls": self.info.calls, "api_errors": self.info.errors,
                "queue": len(self.tr.jobs), "pending": len(self.tr.pending), "uptime": time.time() - self.started,
                "warm": self.tr.warm, **self.tr.stats, "markets": len(self.mk.m), "now": now_ms()}

    def _state(self, with_finished: bool) -> dict:
        now = now_ms()
        floor = self.cfg["track_min_usd"]
        act_all = self.tr.public_list(self.tr.active(), now)
        coins = self.tr.coin_summary(now, act_all)
        act = [d for d in act_all if d["total_usd"] >= floor]
        out = {"type": "state", "active": act, "coins": coins, "status": self._status(),
               "totals": {"n": len(act), "buy_rem": sum(d["rem_usd"] for d in act if d["side"] == "B"),
                          "sell_rem": sum(d["rem_usd"] for d in act if d["side"] == "A"),
                          "n_all": len(act_all)}}
        if with_finished:
            fin = self.tr.public_list(self.tr.finished(self.cfg["finished_keep_hours"]), now)
            fin = [d for d in fin if d["exec_usd"] >= floor or d["plan_usd"] >= floor]
            fin.sort(key=lambda d: -(d["end_ms"] or 0))
            out["finished"] = fin[:3000]
        return out

    async def push_loop(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(2)
            tick += 1
            if not self.clients:
                continue
            try:
                msg = _dumps(self._state(with_finished=tick % 5 == 0))
            except Exception:
                log.exception("state")
                continue
            await self._broadcast(msg)

    async def _broadcast(self, msg: str) -> None:
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_str(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    def _on_bus(self, kind: str, payload) -> None:
        if kind == "alert" and self.clients:
            asyncio.get_event_loop().create_task(self._broadcast(_dumps({"type": "alert", "alert": payload})))
        elif kind == "predictions" and self.clients:
            asyncio.get_event_loop().create_task(self._broadcast(_dumps({"type": "predictions", **(payload or {})})))
        elif kind in ("signal_open", "signal_close") and self.clients:
            asyncio.get_event_loop().create_task(self._broadcast(_dumps({"type": kind, "signal": payload})))

    @web.middleware
    async def _auth_mw(self, req, handler):
        user, pwd = self.auth
        if pwd:
            import base64
            import hmac
            hdr = req.headers.get("Authorization", "")
            ok = False
            if hdr.startswith("Basic "):
                try:
                    u, _, p = base64.b64decode(hdr[6:]).decode("utf-8").partition(":")
                    ok = hmac.compare_digest(u, user or u) and hmac.compare_digest(p, pwd)
                except Exception:
                    ok = False
            if not ok:
                return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="TWAP Radar"'})
        return await handler(req)

    async def signals_list(self, req):
        if self.sig is None:
            return web.json_response({"open": [], "closed": [], "stats": {}, "board": []})
        days = float(req.query.get("days", 30))
        out = {"open": list(self.sig.open.values()), "closed": self.sig.st.signals("closed", 300),
               "stats": self.sig.stats(days), "board": self.sig.board[:25],
               "min_score": self.cfg["signals"]["min_score"],
               "telegram": {"enabled": self.bot is not None, "ok": bool(self.bot and self.bot.ok),
                            "bot": self.bot.me if self.bot else "", "chats": len(self.bot.chats) if self.bot else 0}}
        for s in out["open"]:
            px = self.mk.mark(s["coin"])
            sgn = 1 if s["side"] == "B" else -1
            s["cur_pct"] = (px / s["entry"] - 1) * 100 * sgn if px else None
            s["mark"] = px
        return web.json_response(out, dumps=_dumps)

    async def predict(self, req):
        if self.predictor is None:
            return web.json_response({"ready": False, "error": "предсказатель не запущен", "rows": []})
        return web.json_response(self.predictor.public(), dumps=_dumps)

    async def predict_coin(self, req):
        if self.predictor is None:
            raise web.HTTPNotFound()
        coin = req.match_info["coin"]
        return web.json_response({"history": self.predictor.coin_history(coin)}, dumps=_dumps)

    # ------------------------------------------------------------------ маршруты
    async def index(self, req):
        return web.FileResponse(os.path.join(WEB, "index.html"), headers={"Cache-Control": "no-cache"})

    async def ws(self, req):
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=0)
        await ws.prepare(req)
        self.clients.add(ws)
        try:
            await ws.send_str(_dumps(self._state(with_finished=True)))
            async for m in ws:
                if m.type == WSMsgType.ERROR:
                    break
        finally:
            self.clients.discard(ws)
        return ws

    async def snapshot(self, req):
        return web.json_response(self._state(True), dumps=_dumps)

    async def twap(self, req):
        tid = int(req.match_info["id"])
        now = now_ms()
        tw = self.tr.twaps.get(tid)
        if tw is None:
            rows = self.st._rows("SELECT * FROM twaps WHERE id=?", (tid,))
            if not rows:
                raise web.HTTPNotFound()
            from .tracker import Twap
            tw = Twap.from_row(rows[0])
        d = tw.public(self.mk.m.get(tw.coin), now, self.tr.traders.t.get(tw.user))
        fills = {m: list(v) for m, v in tw.fills.items()}
        for m, sz, ntl in self.st.load_fills(tid):
            fills.setdefault(m, [sz, ntl])
        d["fills"] = [[m * 60, v[0], v[1] / v[0] if v[0] else 0] for m, v in sorted(fills.items())]
        d["label"] = self.al.labels.get(tw.user)
        return web.json_response(d, dumps=_dumps)

    async def trader(self, req):
        user = req.match_info["user"].lower()
        now = now_ms()
        hist_items = []
        try:
            ti = await self.tr.refresh_trader(user, 20_000, self.info_ui)
            hist = await self.info_ui.twap_history(user)
            latest: dict = {}
            for e in hist or []:
                k = e.get("twapId")
                cur = latest.get(k)
                if cur is None or e.get("time", 0) >= cur.get("time", 0):
                    latest[k] = e
            self.tr.traders.apply_history(user, latest)
            for k, e in sorted(latest.items(), key=lambda kv: -int((kv[1].get("state") or {}).get("timestamp") or 0))[:150]:
                s = e.get("state") or {}
                mk = self.mk.m.get(s.get("coin"))
                hist_items.append({"id": k, "coin": s.get("coin"), "display": mk.display if mk else s.get("coin"),
                                   "side": s.get("side"), "sz": float(s.get("sz") or 0),
                                   "exec_sz": float(s.get("executedSz") or 0),
                                   "exec_ntl": float(s.get("executedNtl") or 0), "minutes": s.get("minutes"),
                                   "start_ms": s.get("timestamp"), "reduce_only": s.get("reduceOnly"),
                                   "status": (e.get("status") or {}).get("status"),
                                   "mark": mk.mark if mk else None})
        except Exception as e:
            log.warning("trader view %s: %s", user, e)
            ti = self.tr.traders.get(user)
        active = self.tr.public_list([t for t in self.tr.active() if t.user == user], now)
        out = {"trader": ti.public(), "history": hist_items, "active": active,
               "label": self.al.labels.get(user), "outcomes": self.st.outcome_stats(now - 90 * 86400_000, user)}
        return web.json_response(out, dumps=_dumps)

    async def candles(self, req):
        coin = req.query["coin"]
        interval = req.query.get("interval", "5m")
        start = int(req.query.get("start", now_ms() - 86400_000))
        end = int(req.query.get("end", now_ms()))
        key = (coin, interval, start // 60000, end // 60000)
        hit = self.candle_cache.get(key)
        if hit and time.time() - hit[0] < 20:
            return web.json_response(hit[1])
        try:
            data = await self.info_ui.candles(coin, interval, start, end)
        except Exception as e:
            return web.json_response({"error": str(e)}, status=502)
        out = [{"time": c["t"] // 1000, "open": float(c["o"]), "high": float(c["h"]), "low": float(c["l"]),
                "close": float(c["c"]), "volume": float(c["v"])} for c in data or []]
        if len(self.candle_cache) > 200:
            self.candle_cache.clear()
        self.candle_cache[key] = (time.time(), out)
        return web.json_response(out)

    def _decorate_rows(self, rows: list[dict]) -> list[dict]:
        for r in rows:
            mk = self.mk.m.get(r["coin"])
            r["display"] = mk.display if mk else r["coin"]
            r["kind"] = mk.kind if mk else ""
            avg = (r["executed_ntl"] / r["executed_sz"]) if r.get("executed_sz") else (r.get("first_px") or 0)
            r["avg_px"] = avg
            r["usd"] = r["sz"] * (avg or (mk.mark if mk else 0))
        return rows

    async def history(self, req):
        q = req.query
        days = float(q.get("days", 7))
        rows = self.st.history(q.get("coin") or None, q.get("user") or None, now_ms() - int(days * 86400_000),
                               float(q.get("min_usd", 0) or 0), int(q.get("limit", 1000)))
        return web.json_response(self._decorate_rows(rows), dumps=_dumps)

    async def alerts_list(self, req):
        return web.json_response(self.st.alerts(int(req.query.get("limit", 300))), dumps=_dumps)

    async def outcomes(self, req):
        days = float(req.query.get("days", 30))
        return web.json_response(self.st.outcome_stats(now_ms() - int(days * 86400_000)), dumps=_dumps)

    async def labels(self, req):
        return web.json_response(self.al.labels, dumps=_dumps)

    async def set_label(self, req):
        b = await req.json()
        user = (b.get("user") or "").lower()
        if not (user.startswith("0x") and len(user) == 42):
            raise web.HTTPBadRequest(text="bad address")
        r = self.st.set_label(user, b.get("label"), b.get("watch"), b.get("note"))
        self.al.reload_labels()
        return web.json_response(r)

    async def get_settings(self, req):
        return web.json_response(self.cfg.public())

    async def set_settings(self, req):
        b = await req.json()
        allowed = {"track_min_usd", "bootstrap_min_usd", "enrich_min_usd", "finished_keep_hours", "alerts", "signals",
                   "predictor", "include_hip3", "include_spot", "open_browser"}
        patch = {k: v for k, v in b.items() if k in allowed}
        self.cfg.update(patch)
        return web.json_response(self.cfg.public())

    async def export(self, req):
        scope = req.query.get("scope", "active")
        now = now_ms()
        if scope == "history":
            rows = self._decorate_rows(self.st.history(since_ms=now - int(float(req.query.get("days", 30)) * 86400_000),
                                                       limit=100_000))
            cols = ["id", "user", "coin", "display", "side", "sz", "usd", "minutes", "start_ms", "end_ms", "status",
                    "executed_sz", "executed_ntl", "avg_px", "reduce_only", "randomize", "stop_px", "intent",
                    "px_end", "px_1h", "px_4h", "px_24h"]
        else:
            tws = self.tr.active() if scope == "active" else self.tr.finished(self.cfg["finished_keep_hours"])
            rows = self.tr.public_list(tws, now)
            cols = ["id", "user", "coin", "display", "side", "total_usd", "exec_usd", "rem_usd", "exec_frac", "minutes",
                    "start_ms", "end_sched", "end_ms", "status", "avg_px", "mark", "pct_vol", "pace", "flow_share",
                    "impact", "intent", "reduce_only", "randomize", "stop_px", "r1h", "r4h", "r24h"]
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(cols)
        for r in rows:
            w.writerow([r.get(c, "") if r.get(c) is not None else "" for c in cols])
        return web.Response(body=("﻿" + buf.getvalue()).encode("utf-8"), content_type="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="twap_{scope}.csv"'})
