"""Сигналы LONG/SHORT по потоку TWAP + автоматическая проверка результата каждого сигнала.

Идея: TWAP — это объявленный будущий поток рыночных заявок. Если по активу идёт крупный,
односторонний, свежий поток от нескольких независимых трейдеров, которые ОТКРЫВАЮТ позиции,
а цена ещё не успела уйти, — вероятен сдвиг цены в ту же сторону, пока поток исполняется.

Каждый сигнал имеет вход, стоп (ATR), тейк (RR) и срок; закрывается по стопу/тейку,
угасанию или развороту потока, по времени. Результаты копятся — статистика честно показывает,
работает ли система. Это не инвестиционная рекомендация.
"""
from __future__ import annotations

import asyncio
import logging
import time

from .bus import Bus
from .config import Config
from .hl import Info
from .markets import Market, Markets
from .storage import Storage
from .tracker import Tracker, now_ms

log = logging.getLogger("signals")


def _c(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


class SignalEngine:
    def __init__(self, cfg: Config, tracker: Tracker, markets: Markets, info: Info, storage: Storage,
                 bus: Bus) -> None:
        self.cfg = cfg
        self.tr = tracker
        self.mk = markets
        self.info = info
        self.st = storage
        self.bus = bus
        self.open: dict[str, dict] = {}                 # base -> сигнал
        self.cooldown: dict[str, int] = {}              # base -> ms до которого не сигналим
        self.atr_cache: dict[str, tuple[float, float]] = {}
        self.board: list[dict] = []                     # последние метрики по активам (для GUI/бота)
        for s in storage.signals("open", 200):
            self.open[s["base"]] = s

    @property
    def c(self) -> dict:
        return self.cfg["signals"]

    # ------------------------------------------------------------------ агрегация потока
    def _target(self, base: str) -> Market | None:
        """Где торговать: перп основной биржи, иначе самый ликвидный HIP-3 перп по активу."""
        mk = self.mk.m.get(base)
        if mk is not None and mk.kind == "perp":
            return mk
        best = None
        for m in self.mk.m.values():
            if m.kind == "hip3" and self.mk.base_asset(m.coin) == base and (best is None or m.day_vol > best.day_vol):
                best = m
        return best

    def metrics(self, now: int) -> dict[str, dict]:
        pub = self.tr.public_list(self.tr.active(), now)
        vol_by_base: dict[str, float] = {}
        for m in self.mk.m.values():
            b = self.mk.base_asset(m.coin)
            vol_by_base[b] = vol_by_base.get(b, 0.0) + m.day_vol
        agg: dict[str, dict] = {}
        mode = self.c.get("mode", "closes")
        for d in pub:
            if d.get("hedge") or d["rem_usd"] <= 0:
                continue
            base = self.mk.base_asset(d["coin"])
            closing = d["intent"] in ("reduce", "close") or d["reduce_only"]
            if mode == "closes":
                # только закрытия: продажа, закрывающая лонг, и покупка, закрывающая шорт
                if not closing:
                    continue
                w = 1.0 if (d["intent"] == "close" or d["reduce_only"]) else 0.8
            elif d["intent"] in ("open", "add", "flip"):
                w = 1.0
            elif closing:
                w = 0.4   # фиксация/закрытие — слабее как сигнал направления
            else:
                w = 0.7   # намерение неизвестно (мелкий трейдер / спот)
            a = agg.setdefault(base, {"base": base, "B": self._side(), "A": self._side(), "coins": set()})
            s = a[d["side"]]
            rem = d["rem_usd"]
            s["rem"] += rem * w
            s["raw"] += rem
            s["pace"] += d["pace"] * w
            s["users"].add(d["user"])
            s["tmin_w"] += rem * w * max(0.0, (d["end_sched"] - now) / 60000)
            if d.get("impact") is not None:
                s["imp_w"] += rem * d["impact"]
                s["imp_den"] += rem
            s["twaps"].append(d)
            a["coins"].add(d["display"])
        out = {}
        for base, a in agg.items():
            m = self._score(a, vol_by_base.get(base, 0.0))
            if m:
                out[base] = m
        return out

    @staticmethod
    def _side() -> dict:
        return {"rem": 0.0, "raw": 0.0, "pace": 0.0, "users": set(), "tmin_w": 0.0, "imp_w": 0.0,
                "imp_den": 0.0, "twaps": []}

    def _score(self, a: dict, day_vol: float) -> dict | None:
        b, s_ = a["B"], a["A"]
        side = "B" if b["rem"] >= s_["rem"] else "A"
        dom, opp = (b, s_) if side == "B" else (s_, b)
        gross = dom["rem"] + opp["rem"]
        if gross <= 0:
            return None
        sgn = 1 if side == "B" else -1
        net = dom["rem"] - opp["rem"]
        dominance = dom["rem"] / gross
        net_pct = net / day_vol * 100 if day_vol else 0.0
        vol_min = day_vol / 1440 if day_vol else 0
        pace_share = (dom["pace"] - opp["pace"]) / vol_min * 100 if vol_min else 0.0
        n = len(dom["users"])
        tmin = dom["tmin_w"] / dom["rem"] if dom["rem"] else 0.0
        moved = (dom["imp_w"] / dom["imp_den"] * sgn) if dom["imp_den"] else 0.0   # % в сторону потока
        target = self._target(a["base"])
        funding = target.funding if target else 0.0

        comp = {
            # относительный размер (8% суточного объёма — максимум) + абсолютный ($3M — максимум)
            "размер": _c(net_pct / 8) * 25 + _c(net / 3_000_000) * 10,
            "темп": _c(pace_share / 25) * 15,          # 25% среднего потока — максимум
            "консенсус": _c((n - 1) / 4) * 20,         # 5+ независимых трейдеров
            "перевес": _c((dominance - 0.6) / 0.4) * 15,
            "запас времени": _c(tmin / 240) * 15,      # 4+ часа потока впереди
        }
        pen = {}
        if moved > 1.0:
            pen["цена уже ушла"] = -_c((moved - 1.0) / 3) * 25
        if target is not None and target.kind != "spot":
            if side == "B" and funding > 0.0003:
                pen["перегретый фандинг"] = -5.0
            elif side == "A" and funding < -0.0003:
                pen["перегретый фандинг"] = -5.0
        score = max(0.0, sum(comp.values()) + sum(pen.values()))
        top = sorted(dom["twaps"], key=lambda d: -d["rem_usd"])[:3]
        c = self.c
        eligible = bool(target and target.mark and day_vol >= c["min_day_vol"] and net >= c["min_net_usd"]
                        and dominance >= c["min_dominance"] and n >= c.get("min_traders", 2) and tmin >= 20)
        return {
            "base": a["base"], "side": side, "score": round(score, 1), "eligible": eligible, "net": net, "gross": gross,
            "dominance": dominance, "net_pct": net_pct, "pace_share": pace_share, "traders": n, "tmin": tmin,
            "moved": moved, "day_vol": day_vol, "funding": funding, "comp": comp, "pen": pen,
            "target": target.coin if target else None, "target_display": target.display if target else None,
            "mark": target.mark if target else 0.0, "coins": sorted(a["coins"]),
            "buy_rem": b["raw"], "sell_rem": s_["raw"],
            "top": [{"id": d["id"], "user": d["user"], "display": d["display"], "rem_usd": d["rem_usd"],
                     "total_usd": d["total_usd"], "intent_ru": d["intent_ru"], "exec_frac": d["exec_frac"]}
                    for d in top],
        }

    # ------------------------------------------------------------------ ATR
    async def _atr(self, coin: str, price: float) -> float:
        hit = self.atr_cache.get(coin)
        if hit and time.time() - hit[0] < 1800:
            return hit[1]
        atr = price * 0.01
        try:
            now = now_ms()
            cs = await self.info.candles(coin, "1h", now - 26 * 3600_000, now)
            trs = []
            prev = None
            for c in cs or []:
                h, l, cl = float(c["h"]), float(c["l"]), float(c["c"])
                trs.append(max(h - l, abs(h - prev), abs(l - prev)) if prev is not None else h - l)
                prev = cl
            if len(trs) >= 6:
                atr = sum(trs[-24:]) / len(trs[-24:])
        except Exception as e:
            log.warning("ATR %s: %s", coin, e)
        self.atr_cache[coin] = (time.time(), atr)
        return atr

    # ------------------------------------------------------------------ циклы
    async def loop(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(5)
            tick += 1
            try:
                self._check_prices()
                if tick % 6 == 0:
                    await self._evaluate()
            except Exception:
                log.exception("signals loop")

    def _check_prices(self) -> None:
        now = now_ms()
        for base, s in list(self.open.items()):
            px = self.mk.mark(s["coin"])
            if not px:
                continue
            sgn = 1 if s["side"] == "B" else -1
            move = (px / s["entry"] - 1) * 100 * sgn
            s["mfe_pct"] = max(s.get("mfe_pct") or 0.0, move)
            s["mae_pct"] = min(s.get("mae_pct") or 0.0, move)
            if (sgn > 0 and px <= s["stop"]) or (sgn < 0 and px >= s["stop"]):
                self._close(s, s["stop"], "стоп")
            elif (sgn > 0 and px >= s["tp"]) or (sgn < 0 and px <= s["tp"]):
                self._close(s, s["tp"], "тейк")
            elif now >= s["expire_ms"]:
                self._close(s, px, "время вышло")

    async def _evaluate(self) -> None:
        now = now_ms()
        mets = self.metrics(now)
        self.board = sorted((m for m in mets.values() if m["target"] and m["day_vol"] >= self.c["min_day_vol"]),
                            key=lambda m: -m["score"])[:40]
        c = self.c
        # сопровождение открытых: угасание / разворот потока
        mode = c.get("mode", "closes")
        for base, s in list(self.open.items()):
            m = mets.get(base)
            px = self.mk.mark(s["coin"]) or s["entry"]
            init_net = (s.get("data") or {}).get("net") or 1
            if (s.get("data") or {}).get("mode", "all") != mode:
                self._close(s, px, "смена логики сигналов")
            elif m is None or (m["side"] == s["side"] and m["net"] < 0.3 * init_net):
                self._close(s, px, "поток TWAP иссяк")
            elif m["side"] != s["side"] and m["score"] >= c["min_score"] * 0.8:
                self._close(s, px, "поток развернулся")
            else:
                s["data"]["live_score"] = m["score"] if m["side"] == s["side"] else 0
        if not c.get("enabled", True) or not self.tr.warm:
            return
        for base, m in mets.items():
            if base in self.open or self.cooldown.get(base, 0) > now:
                continue
            if m["score"] < c["min_score"] or not m["eligible"]:
                continue
            await self._open(m)

    async def _open(self, m: dict) -> None:
        c = self.c
        entry = m["mark"]
        atr = await self._atr(m["target"], entry)
        dist = max(atr * c["atr_stop_mult"], entry * c.get("min_stop_pct", 0.8) / 100)
        sgn = 1 if m["side"] == "B" else -1
        horizon_min = min(c["max_hours"] * 60, max(60.0, m["tmin"]))
        score = m["score"]
        s = {
            "id": None, "ts": now_ms(), "base": m["base"], "coin": m["target"], "side": m["side"],
            "score": score, "stars": 3 if score >= 80 else 2 if score >= 70 else 1,
            "entry": entry, "stop": entry - sgn * dist, "tp": entry + sgn * dist * c["rr"],
            "expire_ms": now_ms() + int(horizon_min * 60_000), "status": "open",
            "mfe_pct": 0.0, "mae_pct": 0.0,
            "data": {k: m[k] for k in ("net", "net_pct", "pace_share", "traders", "dominance", "tmin", "moved",
                                       "funding", "comp", "pen", "coins", "top", "target_display", "buy_rem",
                                       "sell_rem", "day_vol")} | {"atr": atr, "risk_pct": dist / entry * 100,
                                                         "mode": c.get("mode", "closes")},
        }
        s["id"] = self.st.save_signal(s)
        self.open[m["base"]] = s
        log.info("SIGNAL %s %s score=%.0f entry=%g", "LONG" if sgn > 0 else "SHORT", m["base"], score, entry)
        self.bus.pub("signal_open", s)

    def _close(self, s: dict, px: float, reason: str) -> None:
        sgn = 1 if s["side"] == "B" else -1
        s["status"] = "closed"
        s["close_ts"] = now_ms()
        s["close_px"] = px
        s["reason"] = reason
        s["pnl_pct"] = (px / s["entry"] - 1) * 100 * sgn
        risk = abs(s["entry"] - s["stop"]) / s["entry"] * 100
        s["r_mult"] = s["pnl_pct"] / risk if risk else 0.0
        self.st.save_signal(s)
        self.open.pop(s["base"], None)
        self.cooldown[s["base"]] = now_ms() + int(self.c["cooldown_min"] * 60_000)
        log.info("SIGNAL CLOSE %s %s %.2f%% (%s)", s["base"], s["side"], s["pnl_pct"], reason)
        self.bus.pub("signal_close", s)

    # ------------------------------------------------------------------ статистика
    def stats(self, days: float = 30) -> dict:
        cut = now_ms() - days * 86400_000
        rows = [r for r in self.st.signals("closed", 5000) if r["ts"] >= cut]
        out = {"n": len(rows), "open": len(self.open), "days": days}
        if not rows:
            return out
        wins = [r for r in rows if (r["pnl_pct"] or 0) > 0]
        out.update({
            "wins": len(wins), "winrate": len(wins) / len(rows) * 100,
            "avg_pnl": sum(r["pnl_pct"] or 0 for r in rows) / len(rows),
            "sum_pnl": sum(r["pnl_pct"] or 0 for r in rows),
            "avg_r": sum(r["r_mult"] or 0 for r in rows) / len(rows),
            "sum_r": sum(r["r_mult"] or 0 for r in rows),
            "best": max(r["pnl_pct"] or 0 for r in rows), "worst": min(r["pnl_pct"] or 0 for r in rows),
            "by_stars": {}, "by_reason": {},
        })
        for st in (1, 2, 3):
            g = [r for r in rows if r["stars"] == st]
            if g:
                out["by_stars"][st] = {"n": len(g), "winrate": sum(1 for r in g if r["pnl_pct"] > 0) / len(g) * 100,
                                       "avg_r": sum(r["r_mult"] or 0 for r in g) / len(g)}
        for r in rows:
            out["by_reason"][r["reason"]] = out["by_reason"].get(r["reason"], 0) + 1
        return out
