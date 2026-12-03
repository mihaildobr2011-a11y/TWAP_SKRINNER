"""Консоль демо-биржи: текстовые команды на русском (и английские синонимы)."""
from __future__ import annotations

import shlex

from .autotrader import AutoTrader
from .demo import ACCOUNTS, DEFAULT_BALANCE, DemoEngine, DemoError

HELP = """Команды (регистр не важен, можно по-английски):
  помощь                         — эта справка
  счёт ручной | счёт авто         — выбрать счёт для консоли
  баланс                         — состояние счёта
  пополнить 5000                 — зачислить демо-USDC
  вывести 1000                   — снять демо-USDC
  сброс [10000]                  — обнулить счёт (позиции, ордера, история)
  цена BTC                       — mark, oracle, фандинг
  купить BTC 0.01                — рыночная покупка 0.01 BTC
  купить BTC $500                — рыночная покупка на $500
  купить BTC 0.01 74000          — лимитная покупка
  продать ETH $1000 [цена]        — то же для продажи / шорта
  закрыть BTC | закрыть все       — закрыть позицию рынком
  плечо BTC 10 [кросс|изол]       — плечо и тип маржи
  тп BTC 80000 / сл BTC 70000     — тейк-профит / стоп-лосс на позицию
  позиции | ордера               — списки
  отменить 123 | отменить все     — отмена ордеров
  авто вкл | авто выкл | авто     — автотрейдер по TWAP-сигналам
  авто войти                     — войти по уже открытым сигналам
  авто риск 1.5 | авто плечо 5    — настройки автотрейдера"""

ALIASES = {
    "help": "помощь", "?": "помощь", "acct": "счёт", "account": "счёт", "счет": "счёт",
    "balance": "баланс", "bal": "баланс", "deposit": "пополнить", "add": "пополнить", "withdraw": "вывести",
    "reset": "сброс", "price": "цена", "buy": "купить", "long": "купить", "sell": "продать", "short": "продать",
    "close": "закрыть", "lev": "плечо", "leverage": "плечо", "tp": "тп", "sl": "сл", "pos": "позиции",
    "positions": "позиции", "orders": "ордера", "cancel": "отменить", "auto": "авто",
}


def _num(s: str) -> float:
    return float(s.replace(",", ".").replace("_", "").replace("$", ""))


class Console:
    def __init__(self, engine: DemoEngine, auto: AutoTrader) -> None:
        self.e = engine
        self.auto = auto

    async def run(self, acct: str, line: str) -> dict:
        try:
            parts = shlex.split(line.strip())
        except ValueError:
            parts = line.strip().split()
        if not parts:
            return {"out": "", "acct": acct}
        cmd = parts[0].lower()
        cmd = ALIASES.get(cmd, cmd)
        args = parts[1:]
        try:
            out, acct = await self._dispatch(acct, cmd, args)
            return {"out": out, "acct": acct}
        except DemoError as ex:
            return {"out": f"Ошибка: {ex}", "acct": acct, "error": True}
        except (ValueError, IndexError):
            return {"out": "Не понял аргументы. Наберите «помощь».", "acct": acct, "error": True}

    async def _dispatch(self, acct: str, cmd: str, a: list[str]) -> tuple[str, str]:
        e = self.e
        if cmd == "помощь":
            return HELP, acct
        if cmd == "счёт":
            if not a:
                return f"Текущий счёт: {ACCOUNTS.get(acct, acct)}", acct
            k = a[0].lower()
            new = "auto" if k.startswith(("авто", "auto")) else "manual"
            return f"Консоль работает со счётом «{ACCOUNTS[new]}»", new
        if cmd == "баланс":
            s = e.summary(e.account(acct))
            return (f"Счёт «{ACCOUNTS.get(acct, acct)}»\n"
                    f"  Стоимость счёта: {s['account_value']:,.2f} USDC\n"
                    f"  Баланс (кэш):   {s['balance']:,.2f}\n"
                    f"  Нереализ. PnL:  {s['upnl']:+,.2f}\n"
                    f"  Маржа занята:   {s['margin_used']:,.2f}   доступно: {s['withdrawable']:,.2f}\n"
                    f"  Плечо счёта:    {s['leverage']:.2f}x\n"
                    f"  Внесено всего:  {s['deposits']:,.2f}   итог: {s['pnl_total']:+,.2f} ({s['ret_pct']:+.2f}%)"), acct
        if cmd == "пополнить":
            return e.deposit(acct, _num(a[0])), acct
        if cmd == "вывести":
            return e.withdraw(acct, _num(a[0])), acct
        if cmd == "сброс":
            msg = e.reset(acct, _num(a[0]) if a else DEFAULT_BALANCE)
            if acct == "auto":
                self.auto.journal.clear()
            return msg, acct
        if cmd == "цена":
            coin = e.resolve_coin(a[0])
            mk = e.mk.m[coin]
            c = e.feed.ctx.get(coin) or {}
            return (f"{mk.display}: mark {e.mark(coin):g} · oracle {e.oracle(coin):g} · "
                    f"фандинг {e.funding_rate(coin) * 100:.4f}%/ч · макс. плечо {mk.max_lev}x"
                    + (f" · OI ${c.get('oi', 0) * e.mark(coin):,.0f}" if c else "")), acct
        if cmd in ("купить", "продать"):
            side = "B" if cmd == "купить" else "A"
            coin = e.resolve_coin(a[0])
            mark = e.mark(coin)
            if not mark:
                raise DemoError("нет цены")
            raw = a[1]
            px = _num(a[2]) if len(a) > 2 else None
            sz = _num(raw) / (px or mark) if raw.startswith("$") else _num(raw)
            if px:
                r = await e.limit_order(acct, coin, side, sz, px)
                msg = f"Лимитный ордер #{r['oid']}: "
                if r.get("filled"):
                    msg += f"сразу исполнено {r['filled']:g} по {r['avg_px']:g}; "
                msg += f"в стакане {r['resting']:g}" if r.get("resting") else "исполнен полностью"
                return msg, acct
            r = await e.market_order(acct, coin, side, sz)
            return (f"{'Куплено' if side == 'B' else 'Продано'} {r['filled']:g} {e.mk.m[coin].display} по средней "
                    f"{r['avg_px']:g} (${r['filled'] * r['avg_px']:,.2f}), комиссия {r['fee']:.2f} · {r['dir']}"), acct
        if cmd == "закрыть":
            if a and a[0].lower() in ("все", "всё", "all"):
                acc = e.account(acct)
                out = []
                for coin in list(acc.positions):
                    r = await e.close_position(acct, coin)
                    out.append(f"{e.mk.m[coin].display}: закрыто по {r['avg_px']:g}, PnL {r['closed_pnl']:+,.2f}")
                return "\n".join(out) or "Позиций нет", acct
            coin = e.resolve_coin(a[0])
            frac = _num(a[1].rstrip("%")) / 100 if len(a) > 1 else 1.0
            r = await e.close_position(acct, coin, frac)
            return f"Закрыто {r['filled']:g} по {r['avg_px']:g}, PnL {r['closed_pnl']:+,.2f} (до комиссии {r['fee']:.2f})", acct
        if cmd == "плечо":
            coin = e.resolve_coin(a[0])
            lev = int(_num(a[1].rstrip("xх")))
            cross = None
            if len(a) > 2:
                cross = not a[2].lower().startswith(("изол", "iso"))
            return e.set_leverage(acct, coin, lev, cross), acct
        if cmd in ("тп", "сл"):
            coin = e.resolve_coin(a[0])
            r = e.trigger_order(acct, coin, "tp" if cmd == "тп" else "sl", _num(a[1]))
            return f"{'Тейк-профит' if cmd == 'тп' else 'Стоп-лосс'} #{r['oid']} на {r['trigger_px']:g}", acct
        if cmd == "позиции":
            st = e.public_account(acct)
            if not st["positions"]:
                return "Позиций нет", acct
            return "\n".join(
                f"{p['display']:<14} {'LONG ' if p['szi'] > 0 else 'SHORT'} {abs(p['szi']):g} · вход {p['entry']:g} · "
                f"mark {p['mark']:g} · PnL {p['upnl']:+,.2f} ({p['roe']:+.1f}%) · {p['lev']}x "
                f"{'кросс' if p['cross'] else 'изол'} · ликв. {p['liq']:g}" if p['liq'] else
                f"{p['display']:<14} {'LONG ' if p['szi'] > 0 else 'SHORT'} {abs(p['szi']):g} · вход {p['entry']:g} · "
                f"mark {p['mark']:g} · PnL {p['upnl']:+,.2f} ({p['roe']:+.1f}%) · {p['lev']}x"
                for p in st["positions"]), acct
        if cmd == "ордера":
            st = e.public_account(acct)
            if not st["orders"]:
                return "Открытых ордеров нет", acct
            return "\n".join(
                f"#{o['oid']} {o['display']} {'покупка' if o['side'] == 'B' else 'продажа'} "
                + (f"{o['kind'].upper()} по mark {o['trigger_px']:g}" if o["kind"] in ("tp", "sl")
                   else f"лимит {o['sz'] - o['filled']:g} по {o['px']:g}")
                + (" (reduce-only)" if o["reduce_only"] and o["kind"] == "limit" else "")
                for o in st["orders"]), acct
        if cmd == "отменить":
            if a and a[0].lower() in ("все", "всё", "all"):
                return f"Отменено ордеров: {e.cancel_all(acct)}", acct
            return e.cancel(acct, int(_num(a[0].lstrip("#")))), acct
        if cmd == "авто":
            if not a:
                st = self.auto.status()
                p = st["perf"]
                s = st["settings"]
                return (f"Автотрейдер: {'ВКЛЮЧЁН' if st['enabled'] else 'выключен'} · риск {s.get('risk_pct')}% · "
                        f"плечо до {s.get('max_leverage')}x · позиций до {s.get('max_positions')}\n"
                        f"Счёт: {p['equity']:,.2f} USDC ({p['ret_pct']:+.2f}%) · сделок {p['trades']}"
                        + (f" · винрейт {p['winrate']:.0f}%" if p["winrate"] is not None else "")), acct
            k = a[0].lower()
            if k in ("вкл", "on", "старт", "start"):
                return self.auto.set_enabled(True), acct
            if k in ("выкл", "off", "стоп", "stop"):
                return self.auto.set_enabled(False), acct
            if k in ("войти", "enter"):
                return await self.auto.enter_open_signals(), acct
            keymap = {"риск": "risk_pct", "risk": "risk_pct", "плечо": "max_leverage", "lev": "max_leverage",
                      "позиций": "max_positions", "звёзд": "min_stars", "звезд": "min_stars"}
            if k in keymap and len(a) > 1:
                v = _num(a[1])
                self.auto.cfg.update({"autotrader": {keymap[k]: v}})
                return f"Автотрейдер: {keymap[k]} = {v:g}", acct
            raise DemoError("авто вкл | авто выкл | авто войти | авто риск 1 | авто плечо 5 | авто позиций 5")
        raise DemoError(f"Неизвестная команда «{cmd}». Наберите «помощь».")
