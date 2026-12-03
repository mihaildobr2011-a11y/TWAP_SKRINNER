"""Hyperliquid Info API (синхронно, для рабочего потока)."""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger("hl")
INFO_URL = "https://api.hyperliquid.xyz/info"


class HL:
    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers["Content-Type"] = "application/json"
        # системный прокси/VPN подхватывается requests автоматически (trust_env)
        self.calls = 0
        self.errors = 0

    def post(self, payload: dict, timeout: float = 20.0):
        last = None
        for attempt in range(3):
            try:
                r = self.s.post(INFO_URL, json=payload, timeout=timeout)
                self.calls += 1
                if r.status_code == 429:
                    time.sleep(3 + attempt * 3)
                    continue
                r.raise_for_status()
                return r.json()
            except requests.RequestException as e:
                last = e
                self.errors += 1
                time.sleep(1 + attempt * 2)
        raise RuntimeError(f"Hyperliquid недоступен: {last}")

    def perp_dexs(self) -> list[str]:
        try:
            return [d["name"] for d in self.post({"type": "perpDexs"}) if d and d.get("name")]
        except Exception:
            return []

    def meta_ctxs(self, dex: str = "") -> list[dict]:
        p = {"type": "metaAndAssetCtxs"}
        if dex:
            p["dex"] = dex
        meta, ctxs = self.post(p)
        out = []
        for u, c in zip(meta["universe"], ctxs):
            if u.get("isDelisted"):
                continue
            try:
                px = float(c.get("markPx") or c.get("midPx") or 0)
                if px <= 0:
                    continue
                out.append({
                    "coin": u["name"], "dex": dex, "max_lev": int(u.get("maxLeverage") or 0),
                    "px": px, "oi": float(c.get("openInterest") or 0), "funding": float(c.get("funding") or 0),
                    "vol": float(c.get("dayNtlVlm") or 0), "prev": float(c.get("prevDayPx") or 0),
                    "oracle": float(c.get("oraclePx") or 0), "premium": float(c.get("premium") or 0),
                })
            except (TypeError, ValueError):
                continue
        return out

    def funding_history(self, coin: str, start_ms: int) -> list:
        return self.post({"type": "fundingHistory", "coin": coin, "startTime": start_ms})

    def candles(self, coin: str, interval: str, start_ms: int, end_ms: int) -> list:
        return self.post({"type": "candleSnapshot",
                          "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}})
