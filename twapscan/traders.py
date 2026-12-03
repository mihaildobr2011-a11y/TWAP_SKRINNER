"""Профили трейдеров: позиции и счёт (clearinghouseState), статистика TWAP из twapHistory."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from .hl import Info

log = logging.getLogger("traders")


@dataclass
class TraderInfo:
    user: str
    fetched_ms: int = 0
    account_value: float = 0.0
    margin_used: float = 0.0
    ntl_pos: float = 0.0
    withdrawable: float = 0.0
    positions: dict = field(default_factory=dict)   # coin -> dict
    # статистика по истории TWAP
    twap_count: int = 0
    twap_ntl_30d: float = 0.0
    twap_first_ms: int = 0
    twap_coins: dict = field(default_factory=dict)  # coin -> count
    cancelled_30d: int = 0

    def public(self) -> dict:
        return {"user": self.user, "fetched_ms": self.fetched_ms, "account_value": self.account_value,
                "margin_used": self.margin_used, "ntl_pos": self.ntl_pos, "withdrawable": self.withdrawable,
                "positions": self.positions, "twap_count": self.twap_count, "twap_ntl_30d": self.twap_ntl_30d,
                "twap_first_ms": self.twap_first_ms, "cancelled_30d": self.cancelled_30d,
                "twap_coins": dict(sorted(self.twap_coins.items(), key=lambda kv: -kv[1])[:8])}


def _parse_positions(cs: dict, out: dict) -> tuple[float, float, float, float]:
    ms = cs.get("marginSummary") or {}
    for ap in cs.get("assetPositions") or []:
        p = ap.get("position") or {}
        coin = p.get("coin")
        if not coin:
            continue
        lev = p.get("leverage") or {}
        out[coin] = {
            "szi": float(p.get("szi") or 0),
            "entry": float(p.get("entryPx") or 0),
            "value": float(p.get("positionValue") or 0),
            "upnl": float(p.get("unrealizedPnl") or 0),
            "roe": float(p.get("returnOnEquity") or 0) * 100,
            "lev": lev.get("value"),
            "lev_type": lev.get("type"),
            "liq": float(p["liquidationPx"]) if p.get("liquidationPx") else None,
            "funding": float(((p.get("cumFunding") or {}).get("sinceOpen")) or 0),
        }
    return (float(ms.get("accountValue") or 0), float(ms.get("totalMarginUsed") or 0),
            float(ms.get("totalNtlPos") or 0), float(cs.get("withdrawable") or 0))


class Traders:
    def __init__(self, info: Info) -> None:
        self.info = info
        self.t: dict[str, TraderInfo] = {}
        self._inflight: dict[str, asyncio.Task] = {}

    def get(self, user: str) -> TraderInfo:
        ti = self.t.get(user)
        if ti is None:
            ti = TraderInfo(user=user)
            self.t[user] = ti
        return ti

    def apply_history(self, user: str, latest: dict) -> None:
        """latest: twapId -> последняя запись twapHistory."""
        ti = self.get(user)
        now = time.time() * 1000
        cut = now - 30 * 86400_000
        ti.twap_count = len(latest)
        ti.twap_ntl_30d = 0.0
        ti.cancelled_30d = 0
        ti.twap_coins = {}
        first = 0
        for e in latest.values():
            s = e.get("state") or {}
            ts = int(s.get("timestamp") or 0)
            if ts and (not first or ts < first):
                first = ts
            c = s.get("coin")
            if c:
                ti.twap_coins[c] = ti.twap_coins.get(c, 0) + 1
            if ts >= cut:
                ti.twap_ntl_30d += float(s.get("executedNtl") or 0)
                if (e.get("status") or {}).get("status") == "terminated":
                    ti.cancelled_30d += 1
        ti.twap_first_ms = first

    async def refresh(self, user: str, dexes: set[str] | None = None, max_age_ms: int = 60_000,
                      info: Info | None = None) -> TraderInfo:
        ti = self.get(user)
        if time.time() * 1000 - ti.fetched_ms < max_age_ms:
            return ti
        task = self._inflight.get(user)
        if task is None or task.done():
            task = asyncio.create_task(self._fetch(user, dexes or set(), info or self.info))
            self._inflight[user] = task
        try:
            await task
        except Exception as e:
            log.warning("trader %s: %s", user, e)
        return ti

    async def _fetch(self, user: str, dexes: set[str], info: Info) -> None:
        ti = self.get(user)
        positions: dict = {}
        av, mu, ntl, wd = _parse_positions(await info.clearinghouse(user), positions)
        for d in sorted(dexes):
            if not d:
                continue
            try:
                a2, m2, n2, _ = _parse_positions(await info.clearinghouse(user, d), positions)
                av += a2
                mu += m2
                ntl += n2
            except Exception:
                pass
        ti.account_value, ti.margin_used, ti.ntl_pos, ti.withdrawable = av, mu, ntl, wd
        ti.positions = positions
        ti.fetched_ms = int(time.time() * 1000)
