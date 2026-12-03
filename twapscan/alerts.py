"""Алерты: новый крупный TWAP, вотчлист, отмена, давление по монете, кластер китов, встречные TWAP.

Каждый алерт уходит в GUI (через шину), в БД и во все подключённые sinks —
сюда же позже подключится Telegram-бот (async def sink(alert: dict)).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from .bus import Bus
from .config import Config
from .markets import Markets
from .storage import Storage
from .tracker import Tracker, Twap, now_ms

log = logging.getLogger("alerts")

Sink = Callable[[dict], Awaitable[None]]


def fmt_usd(v: float) -> str:
    a = abs(v)
    s = "-" if v < 0 else ""
    if a >= 1e9:
        return f"{s}${a / 1e9:.2f}B"
    if a >= 1e6:
        return f"{s}${a / 1e6:.2f}M"
    if a >= 1e3:
        return f"{s}${a / 1e3:.0f}K"
    return f"{s}${a:.0f}"


def fmt_dur(minutes: float) -> str:
    m = int(round(minutes))
    if m < 60:
        return f"{m} мин"
    h, mm = divmod(m, 60)
    return f"{h} ч {mm} мин" if mm else f"{h} ч"


def short(addr: str) -> str:
    return addr[:6] + "…" + addr[-4:]


class Alerts:
    def __init__(self, cfg: Config, tracker: Tracker, markets: Markets, storage: Storage, bus: Bus) -> None:
        self.cfg = cfg
        self.tr = tracker
        self.mk = markets
        self.st = storage
        self.bus = bus
        self.sinks: list[Sink] = []
        self.labels: dict[str, dict] = storage.labels()
        self._group_sent: dict[tuple, float] = {}
        self._pressure: dict[tuple, bool] = {}
        self._cluster: dict[tuple, int] = {}
        self._counter: dict[str, int] = {}
        bus.sub(self._on)

    def reload_labels(self) -> None:
        self.labels = self.st.labels()

    def who(self, user: str) -> str:
        lb = self.labels.get(user)
        return f"{lb['label']} ({short(user)})" if lb and lb.get("label") else short(user)

    def _usd(self, tw: Twap) -> float:
        return tw.sz * (self.mk.mark(tw.coin) or tw.first_px)

    # ------------------------------------------------------------------ события
    def _on(self, kind: str, tw) -> None:
        a = self.cfg.alerts
        if not a.get("enabled", True):
            return
        if kind == "twap_new":
            self._on_new(tw, a)
        elif kind == "twap_end":
            self._on_end(tw, a)

    def _on_new(self, tw: Twap, a: dict) -> None:
        now = now_ms()
        fresh = now - tw.start_ms < 10 * 60_000 and tw.start_ms >= self.tr.started_ms - 60_000
        watch = bool((self.labels.get(tw.user) or {}).get("watch"))
        if not fresh and not a.get("alert_on_startup") and not (watch and self.tr.warm):
            return
        mk = self.mk.get(tw.coin)
        group = [t for t in self.tr.active() if t.user == tw.user and t.coin == tw.coin and t.side == tw.side
                 and abs(t.start_ms - tw.start_ms) <= 10 * 60_000]
        usd = sum(self._usd(t) for t in group) or self._usd(tw)
        pct = usd / mk.day_vol * 100 if mk.day_vol else 0.0
        big = (usd >= a["new_min_usd"] and pct >= a["new_min_pct_vol"]) or usd >= a["new_any_usd"]
        if not big and not (watch and a.get("watchlist_any")):
            return
        key = (tw.user, tw.coin, tw.side, min(t.start_ms for t in group) // 600_000 if group else 0)
        prev = self._group_sent.get(key, 0.0)
        if prev and usd < prev * 1.5:
            return
        self._group_sent[key] = usd
        side = "ПОКУПКА" if tw.side == "B" else "ПРОДАЖА"
        n = len(group)
        mult = f" ×{n}" if n > 1 else ""
        flags = []
        if tw.reduce_only:
            flags.append("только сокращение")
        if tw.stop_px:
            flags.append(f"лимит {tw.stop_px:g}")
        if tw.randomize:
            flags.append("рандом")
        level = "hot" if usd >= a["new_any_usd"] or pct >= a["new_min_pct_vol"] * 3 else "warn"
        partner = self.tr.hedge_partner(tw)
        if partner is not None:
            flags.append(f"вероятно хедж: встречный TWAP на {self.mk.get(partner.coin).display}")
            level = "info"
        title = f"{'Увеличил ' if prev else ''}TWAP {side} {mk.display}{mult}: {fmt_usd(usd)}"
        pace = usd / max(1, tw.minutes)
        text = (f"{self.who(tw.user)} · {fmt_dur(tw.minutes)} · {pct:.2f}% сут. объёма · "
                f"≈{fmt_usd(pace)}/мин" + (f" · {', '.join(flags)}" if flags else ""))
        kind = "watch" if watch and not big else ("grow" if prev else "new")
        self.emit(kind, level, title, text, tw.coin, tw.side, tw.user,
                  {"twap_ids": [t.id for t in group] or [tw.id], "usd": usd, "pct": pct})

    def _on_end(self, tw: Twap, a: dict) -> None:
        mk = self.mk.get(tw.coin)
        avg = tw.avg_px(mk.mark)
        plan = tw.executed_ntl + max(0.0, tw.sz - tw.executed_sz) * (tw.px_end or avg)
        frac = tw.executed_sz / tw.sz if tw.sz else 1
        watch = bool((self.labels.get(tw.user) or {}).get("watch"))
        side = "покупку" if tw.side == "B" else "продажу"
        if tw.status == "cancelled" and plan >= a["cancel_min_usd"] and frac < 0.95:
            self.emit("cancel", "warn", f"Отменён TWAP на {side} {mk.display}: {fmt_usd(plan)}",
                      f"{self.who(tw.user)} · исполнено {frac * 100:.0f}% ({fmt_usd(tw.executed_ntl)})"
                      f" по средней {avg:g}", tw.coin, tw.side, tw.user, {"twap_ids": [tw.id]})
        elif watch:
            st = "завершил" if tw.status == "finished" else "остановил"
            self.emit("watch", "info", f"{self.who(tw.user)} {st} TWAP на {side} {mk.display}",
                      f"исполнено {fmt_usd(tw.executed_ntl)} ({frac * 100:.0f}%) по средней {avg:g}",
                      tw.coin, tw.side, tw.user, {"twap_ids": [tw.id]})

    # ------------------------------------------------------------------ периодика
    async def loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            a = self.cfg.alerts
            if not a.get("enabled", True) or not self.tr.warm:
                continue
            try:
                self._scan(a)
            except Exception:
                log.exception("alert scan")

    def _scan(self, a: dict) -> None:
        now = now_ms()
        per: dict[str, dict] = {}
        for tw in self.tr.active():
            mk = self.mk.get(tw.coin)
            mark = mk.mark or tw.first_px
            rem = max(0.0, tw.sz - tw.exec_sz()) * mark
            c = per.setdefault(tw.coin, {"B": 0.0, "A": 0.0, "users": {"B": {}, "A": {}}})
            c[tw.side] += rem
            if tw.sz * mark >= a["cluster_min_usd"] and now - tw.start_ms <= a["cluster_window_min"] * 60_000:
                u = c["users"][tw.side]
                u[tw.user] = u.get(tw.user, 0) + tw.sz * mark
        for coin, c in per.items():
            mk = self.mk.get(coin)
            net = c["B"] - c["A"]
            pct = net / mk.day_vol * 100 if mk.day_vol else 0
            side = "B" if net > 0 else "A"
            key = (coin, side)
            hit = abs(net) >= a["pressure_min_usd"] and abs(pct) >= a["pressure_min_pct_vol"]
            if hit and not self._pressure.get(key):
                self._pressure[key] = True
                word = "покупок" if side == "B" else "продаж"
                self.emit("pressure", "hot", f"Давление TWAP-{word} по {mk.display}: {fmt_usd(abs(net))}",
                          f"чистый остаток {abs(pct):.1f}% суточного объёма · покупки {fmt_usd(c['B'])}"
                          f" / продажи {fmt_usd(c['A'])}", coin, side, None, {"net": net, "pct": pct})
            elif self._pressure.get(key) and (abs(net) < a["pressure_min_usd"] / 2
                                              or abs(pct) < a["pressure_min_pct_vol"] / 2 or (net > 0) != (side == "B")):
                self._pressure[key] = False
            for s in ("B", "A"):
                users = c["users"][s]
                if len(users) >= a["cluster_traders"]:
                    ck = (coin, s)
                    last = self._cluster.get(ck, 0)
                    if now - last > a["cluster_window_min"] * 60_000:
                        self._cluster[ck] = now
                        word = "покупают" if s == "B" else "продают"
                        tot = sum(users.values())
                        opp = c["users"]["A" if s == "B" else "B"]
                        self.emit("cluster", "hot",
                                  f"Кластер: {len(users)} трейдера(ов) {word} {mk.display} через TWAP",
                                  f"суммарно {fmt_usd(tot)} за {a['cluster_window_min']} мин"
                                  + (f" · встречных: {len(opp)}" if opp else ""),
                                  coin, s, None, {"users": list(users)})

    # ------------------------------------------------------------------ отправка
    def emit(self, kind: str, level: str, title: str, text: str, coin: str | None, side: str | None,
             user: str | None, data: dict | None = None) -> None:
        al = {"ts": now_ms(), "kind": kind, "level": level, "title": title, "text": text, "coin": coin,
              "side": side, "user": user, "data": data or {}}
        try:
            al["id"] = self.st.add_alert(al)
        except Exception:
            al["id"] = int(time.time() * 1000)
        log.info("ALERT %s", title)
        self.bus.pub("alert", al)
        for s in self.sinks:
            asyncio.create_task(self._safe(s, al))

    @staticmethod
    async def _safe(sink: Sink, al: dict) -> None:
        try:
            await sink(al)
        except Exception:
            log.exception("sink failed")
