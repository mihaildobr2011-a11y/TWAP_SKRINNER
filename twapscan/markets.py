"""Реестр рынков: перпы (основная биржа + HIP-3), спот; суточный объём, цены, потоки за час."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field

from .hl import Info

log = logging.getLogger("markets")


@dataclass
class Market:
    coin: str            # имя в API (BTC, xyz:NVDA, @107, PURR/USDC)
    display: str         # что показывать
    kind: str            # perp | hip3 | spot
    dex: str = ""
    day_vol: float = 0.0
    mark: float = 0.0
    prev_day_px: float = 0.0
    oi_usd: float = 0.0
    funding: float = 0.0
    max_lev: int = 0
    sz_dec: int = 4
    only_isolated: bool = False
    last_trade_ms: int = 0
    # минутные корзины за час: [minute, volume_usd, twap_buy_usd, twap_sell_usd]
    buckets: deque = field(default_factory=lambda: deque(maxlen=61))
    started_min: int = field(default_factory=lambda: int(time.time() // 60))

    def chg24(self) -> float:
        return (self.mark / self.prev_day_px - 1) * 100 if self.prev_day_px and self.mark else 0.0

    def _bucket(self, ms: int) -> list | None:
        minute = ms // 60000
        if self.buckets and self.buckets[-1][0] == minute:
            return self.buckets[-1]
        if not self.buckets or self.buckets[-1][0] < minute:
            b = [minute, 0.0, 0.0, 0.0]
            self.buckets.append(b)
            return b
        for b in reversed(self.buckets):  # опоздавшее событие
            if b[0] == minute:
                return b
            if b[0] < minute:
                break
        return None

    def add_trade(self, ms: int, usd: float) -> None:
        b = self._bucket(ms)
        if b is not None:
            b[1] += usd

    def add_twap(self, ms: int, usd: float, side: str) -> None:
        b = self._bucket(ms)
        if b is not None:
            b[2 if side == "B" else 3] += usd

    def hour_stats(self, now_ms: int) -> tuple[float, float, float]:
        cut = now_ms // 60000 - 60
        v = tb = ts = 0.0
        for m, a, b, c in self.buckets:
            if m > cut:
                v += a
                tb += b
                ts += c
        return v, tb, ts

    def public(self, now_ms: int) -> dict:
        v, tb, ts = self.hour_stats(now_ms)
        win = 0
        if self.buckets:
            win = min(60, now_ms // 60000 - max(self.buckets[0][0], self.started_min) + 1)
        return {"coin": self.coin, "display": self.display, "kind": self.kind, "dex": self.dex, "win_min": win,
                "day_vol": self.day_vol, "mark": self.mark, "chg24": self.chg24(), "oi_usd": self.oi_usd,
                "funding": self.funding, "vol_1h": v, "twap_buy_1h": tb, "twap_sell_1h": ts}


class Markets:
    def __init__(self, info: Info, include_hip3: bool, include_spot: bool) -> None:
        self.info = info
        self.include_hip3 = include_hip3
        self.include_spot = include_spot
        self.m: dict[str, Market] = {}
        self.dexes: list[str] = []
        self._base: dict[str, str] = {}
        self.ready = asyncio.Event()
        self.on_new_coins = None  # callback(list[str])

    def get(self, coin: str) -> Market:
        mk = self.m.get(coin)
        if mk is None:
            kind = "hip3" if ":" in coin else ("spot" if coin.startswith("@") or "/" in coin else "perp")
            mk = Market(coin=coin, display=coin, kind=kind, dex=coin.split(":")[0] if ":" in coin else "")
            self.m[coin] = mk
        return mk

    def base_asset(self, coin: str) -> str:
        """Базовый актив для сопоставления рынков: BTC, xyz:BTC, UBTC/USDC → BTC."""
        hit = self._base.get(coin)
        if hit is not None:
            return hit
        mk = self.m.get(coin)
        if mk is None:
            return coin
        base = coin
        if mk.kind == "spot":
            base = mk.display.split("/")[0]
            if base.startswith("U") and len(base) > 2 and base[1:] in self.m:
                base = base[1:]
        elif mk.kind == "hip3":
            base = coin.split(":", 1)[1]
        self._base[coin] = base
        return base

    def mark(self, coin: str) -> float:
        mk = self.m.get(coin)
        return mk.mark if mk else 0.0

    def on_trade(self, coin: str, px: float, sz: float, ms: int) -> None:
        mk = self.m.get(coin) or self.get(coin)
        if ms >= mk.last_trade_ms:
            mk.mark = px
            mk.last_trade_ms = ms
        mk.add_trade(ms, px * sz)

    def _apply_ctx(self, mk: Market, ctx: dict) -> None:
        mk.day_vol = float(ctx.get("dayNtlVlm") or 0)
        mk.prev_day_px = float(ctx.get("prevDayPx") or 0)
        px = float(ctx.get("markPx") or ctx.get("midPx") or 0)
        # цена из ленты сделок свежее, но если сделок давно не было — берём mark
        if px and (not mk.mark or time.time() * 1000 - mk.last_trade_ms > 60_000):
            mk.mark = px
        if "openInterest" in ctx:
            mk.oi_usd = float(ctx.get("openInterest") or 0) * (mk.mark or px)
        if "funding" in ctx:
            mk.funding = float(ctx.get("funding") or 0)

    async def refresh_perps(self, dex: str = "") -> list[str]:
        p = {"type": "metaAndAssetCtxs"}
        if dex:
            p["dex"] = dex
        meta, ctxs = await self.info.post(p)
        new = []
        for u, c in zip(meta["universe"], ctxs):
            if u.get("isDelisted"):
                continue
            coin = u["name"]
            mk = self.m.get(coin)
            if mk is None:
                disp = f"{coin.split(':', 1)[1]} · {dex}" if dex else coin
                mk = Market(coin=coin, display=disp, kind="hip3" if dex else "perp", dex=dex,
                            max_lev=int(u.get("maxLeverage") or 0))
                self.m[coin] = mk
                new.append(coin)
            elif mk.display == coin and dex:
                mk.display = f"{coin.split(':', 1)[1]} · {dex}"
                mk.kind = "hip3"
            mk.max_lev = int(u.get("maxLeverage") or mk.max_lev or 1)
            mk.sz_dec = int(u.get("szDecimals") or 0)
            mk.only_isolated = bool(u.get("onlyIsolated") or u.get("marginMode") in ("strictIsolated", "noCross"))
            self._apply_ctx(mk, c)
        return new

    async def refresh_spot(self) -> list[str]:
        meta, ctxs = await self.info.post({"type": "spotMetaAndAssetCtxs"})
        tokens = {t["index"]: t["name"] for t in meta["tokens"]}
        by_name = {c.get("coin"): c for c in ctxs}
        new = []
        for u in meta["universe"]:
            coin = u["name"]
            b, q = u["tokens"]
            disp = f"{tokens.get(b, '?')}/{tokens.get(q, '?')}"
            mk = self.m.get(coin)
            if mk is None or mk.kind != "spot":
                mk = Market(coin=coin, display=disp, kind="spot")
                self.m[coin] = mk
                new.append(coin)
            mk.display = disp
            ctx = by_name.get(coin)
            if ctx:
                self._apply_ctx(mk, ctx)
        return new

    async def bootstrap(self) -> list[str]:
        coins = await self.refresh_perps("")
        if self.include_hip3:
            try:
                dexs = await self.info.post({"type": "perpDexs"})
                self.dexes = [d["name"] for d in dexs if d and d.get("name")]
            except Exception:
                log.exception("perpDexs")
            for d in self.dexes:
                try:
                    coins += await self.refresh_perps(d)
                except Exception:
                    log.warning("dex %s meta failed", d)
        if self.include_spot:
            try:
                coins += await self.refresh_spot()
            except Exception:
                log.exception("spot meta")
        self.ready.set()
        return coins

    def subscribable(self) -> list[str]:
        """Все перпы; спот — только с хоть каким-то оборотом (лимит подписок 1000)."""
        out = []
        for mk in self.m.values():
            if mk.kind == "spot" and mk.day_vol < 1000:
                continue
            if mk.kind == "hip3" and mk.day_vol <= 0:
                continue
            out.append(mk.coin)
        return out

    async def loop(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(60)
            tick += 1
            try:
                new = await self.refresh_perps("")
                if self.include_hip3 and tick % 3 == 0:
                    for d in self.dexes:
                        try:
                            new += await self.refresh_perps(d)
                        except Exception:
                            pass
                if self.include_spot and tick % 2 == 0:
                    new += await self.refresh_spot()
                if new and self.on_new_coins:
                    self.on_new_coins(new)
            except Exception as e:
                log.warning("markets refresh: %s", e)
