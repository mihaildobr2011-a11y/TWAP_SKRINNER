"""Автотрейдер: исполняет TWAP-сигналы на демо-счёте «Автотрейдер».

Вход — рыночным ордером по реальному стакану; размер — по риску (процент капитала на стоп);
сразу ставятся стоп-лосс и тейк-профит сигнала; при закрытии сигнала (поток иссяк / развернулся /
время вышло) позиция закрывается. Результат с комиссиями, проскальзыванием и фандингом — во вкладке
«Автотрейдер» терминала.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque

from .bus import Bus
from .config import Config
from .demo import DemoEngine, DemoError, now_ms
from .signals import SignalEngine

log = logging.getLogger("autotrader")
ACCT = "auto"


class AutoTrader:
    def __init__(self, cfg: Config, engine: DemoEngine, signals: SignalEngine, bus: Bus) -> None:
        self.cfg = cfg
        self.eng = engine
        self.sig = signals
        self.journal: deque = deque(maxlen=300)
        for r in reversed(engine.st._rows("SELECT ts, note FROM demo_ledger WHERE acct=? AND kind='auto' "
                                          "ORDER BY id DESC LIMIT 300", (ACCT,))):
            self.journal.append({"ts": r["ts"], "text": r["note"]})
        bus.sub(self._on)

    @property
    def c(self) -> dict:
        return self.cfg["autotrader"]

    def log(self, text: str) -> None:
        self.journal.append({"ts": now_ms(), "text": text})
        self.eng._ledger(ACCT, "auto", None, 0.0, text)
        log.info("AUTO %s", text)

    def set_enabled(self, on: bool) -> str:
        self.cfg.update({"autotrader": {"enabled": bool(on)}})
        self.log("Автотрейдер включён" if on else "Автотрейдер выключен")
        return "Автотрейдер " + ("включён: будет входить по новым сигналам" if on else "выключен")

    def _on(self, kind: str, s) -> None:
        if kind == "signal_open" and self.c.get("enabled"):
            asyncio.create_task(self._enter(s))
        elif kind == "signal_close":
            asyncio.create_task(self._exit(s))

    async def enter_open_signals(self) -> str:
        n = 0
        for s in list(self.sig.open.values()):
            if await self._enter(s, late=True):
                n += 1
        return f"Вошёл по {n} открытым сигналам" if n else "Подходящих открытых сигналов нет"

    async def _enter(self, s: dict, late: bool = False) -> bool:
        c = self.c
        a = self.eng.account(ACCT)
        coin = s["coin"]
        name = (s.get("data") or {}).get("target_display") or coin
        side_word = "LONG" if s["side"] == "B" else "SHORT"
        if s.get("stars", 1) < c.get("min_stars", 1):
            self.log(f"Пропуск {side_word} {name}: сила {s.get('stars')}★ ниже порога")
            return False
        if coin in a.positions:
            self.log(f"Пропуск {side_word} {name}: позиция уже есть")
            return False
        if len(a.positions) >= c.get("max_positions", 5):
            self.log(f"Пропуск {side_word} {name}: достигнут лимит позиций")
            return False
        try:
            mk = self.eng.market(coin)
            mark = self.eng.mark(coin)
            if not mark:
                raise DemoError("нет цены")
            sgn = 1 if s["side"] == "B" else -1
            # цена уже за стопом/тейком — сигнал устарел
            if (sgn > 0 and (mark <= s["stop"] or mark >= s["tp"])) or (sgn < 0 and (mark >= s["stop"] or mark <= s["tp"])):
                self.log(f"Пропуск {side_word} {name}: цена уже за стопом или тейком")
                return False
            stop_pct = abs(mark - s["stop"]) / mark
            summ = self.eng.summary(a)
            eq = summ["account_value"]
            lev = max(1, min(int(c.get("max_leverage", 5)), mk.max_lev))
            self.eng.set_leverage(ACCT, coin, lev, cross=not mk.only_isolated)
            risk_usd = eq * c.get("risk_pct", 1.0) / 100
            notional = risk_usd / max(stop_pct, 0.002)
            notional = min(notional, summ["withdrawable"] * lev * 0.9, eq * c.get("max_position_pct", 50) / 100 * lev)
            if notional < 11:
                self.log(f"Пропуск {side_word} {name}: слишком маленький размер (${notional:.2f})")
                return False
            r = await self.eng.market_order(ACCT, coin, s["side"], notional / mark, reason="вход по сигналу",
                                            tag=f"sig:{s['id']}")
            try:
                self.eng.trigger_order(ACCT, coin, "sl", s["stop"], tag=f"sig:{s['id']}")
            except DemoError as ex:
                self.log(f"Стоп не поставлен: {ex}")
            try:
                self.eng.trigger_order(ACCT, coin, "tp", s["tp"], tag=f"sig:{s['id']}")
            except DemoError as ex:
                self.log(f"Тейк не поставлен: {ex}")
            slip = (r["avg_px"] / mark - 1) * 100 * sgn
            self.log(f"{'Поздний вход' if late else 'Вход'} {side_word} {name}: {r['filled']:g} по {r['avg_px']:g} "
                     f"(${r['filled'] * r['avg_px']:,.0f}, {lev}x, риск {c.get('risk_pct', 1.0)}%, "
                     f"проскальзывание {slip:+.3f}%) · стоп {s['stop']:g} · тейк {s['tp']:g}")
            return True
        except DemoError as ex:
            self.log(f"Ошибка входа {side_word} {name}: {ex}")
        except Exception as ex:
            log.exception("auto enter")
            self.log(f"Ошибка входа {side_word} {name}: {ex}")
        return False

    async def _exit(self, s: dict) -> None:
        a = self.eng.account(ACCT)
        tag = f"sig:{s['id']}"
        p = next((p for p in a.positions.values() if p.tag == tag), None)
        if p is None:
            return
        name = self.eng.mk.m[p.coin].display if p.coin in self.eng.mk.m else p.coin
        try:
            r = await self.eng.close_position(ACCT, p.coin, reason=f"сигнал закрыт: {s.get('reason')}")
            self.log(f"Выход {name}: сигнал закрыт ({s.get('reason')}), по {r['avg_px']:g}, "
                     f"PnL сделки {r['closed_pnl']:+,.2f} до комиссий")
        except DemoError as ex:
            self.log(f"Ошибка выхода {name}: {ex}")

    def status(self) -> dict:
        perf = self.eng.performance(ACCT)
        return {"enabled": bool(self.c.get("enabled")), "settings": self.c, "journal": list(self.journal)[-150:][::-1],
                "perf": perf, "open_signals": len(self.sig.open)}
