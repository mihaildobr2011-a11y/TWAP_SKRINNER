"""Telegram-бот: сигналы ПОКУПКА/ПРОДАЖА по TWAP-закрытиям позиций, алерты, команды. Bot API через aiohttp, long polling."""
from __future__ import annotations

import asyncio
import html
import logging
import socket
import time

import aiohttp

from .alerts import Alerts, fmt_dur, fmt_usd, short
from .bus import Bus
from .config import Config
from .markets import Markets
from .signals import SignalEngine
from .storage import Storage
from .tracker import Tracker, now_ms

log = logging.getLogger("telegram")

MODES = {
    "signals": "только сигналы",
    "signals+hot": "сигналы + важные алерты",
    "all": "сигналы + все алерты",
    "off": "пауза",
}
DISCLAIMER = "Не инвестиционная рекомендация. Результат каждого сигнала отслеживается автоматически — смотрите /stats."


def e(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=False)


def fpx(v: float) -> str:
    if not v:
        return "—"
    a = abs(v)
    dp = 0 if a >= 10000 else 1 if a >= 1000 else 2 if a >= 100 else 4 if a >= 1 else 5 if a >= 0.01 else 8
    s = f"{v:,.{dp}f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s.replace(",", " ")


def fpct(v, dp: int = 2) -> str:
    return "—" if v is None else f"{'+' if v > 0 else ''}{v:.{dp}f}%"


def hhmm(ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(ms / 1000))


class TelegramBot:
    def __init__(self, cfg: Config, token: str, allowed: set[int], storage: Storage, tracker: Tracker,
                 markets: Markets, signals: SignalEngine, alerts: Alerts, bus: Bus) -> None:
        self.cfg = cfg
        self.token = token
        self.allowed = allowed
        self.st = storage
        self.tr = tracker
        self.mk = markets
        self.sig = signals
        self.al = alerts
        self.chats: dict[int, dict] = storage.tg_chats()
        self.q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.session: aiohttp.ClientSession | None = None
        self.me = ""
        self.sent = 0
        self.ok = False
        bus.sub(self._on_bus)

    # ------------------------------------------------------------------ API
    async def call(self, method: str, **params):
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        for attempt in range(4):
            try:
                async with self.session.post(url, json=params) as r:
                    data = await r.json(content_type=None)
                    if data.get("ok"):
                        return data["result"]
                    if r.status == 429:
                        await asyncio.sleep(float((data.get("parameters") or {}).get("retry_after", 3)) + 0.5)
                        continue
                    if r.status in (400, 403):
                        log.warning("tg %s: %s", method, data.get("description"))
                        return None
                    raise RuntimeError(data.get("description"))
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as ex:
                if method in ("getUpdates", "getMe"):
                    raise
                log.warning("tg %s failed: %s", method, ex)
                await asyncio.sleep(2 + attempt * 2)
        return None

    def send(self, chat_id: int, text: str, kb: list | None = None) -> None:
        try:
            self.q.put_nowait((chat_id, text, kb))
        except asyncio.QueueFull:
            log.warning("tg queue full, message dropped")

    def broadcast(self, text: str, need: str) -> None:
        """need: signal | hot | alert."""
        for cid, ch in self.chats.items():
            mode = ch.get("mode") or self.cfg["telegram"]["mode_default"]
            if mode == "off":
                continue
            if need == "signal" or mode == "all" or (need == "hot" and mode == "signals+hot"):
                self.send(cid, text)

    async def _sender(self) -> None:
        while True:
            cid, text, kb = await self.q.get()
            p = {"chat_id": cid, "text": text[:4096], "parse_mode": "HTML", "disable_web_page_preview": True}
            if kb:
                p["reply_markup"] = {"inline_keyboard": kb}
            res = await self.call("sendMessage", **p)
            if res is not None:
                self.sent += 1
            await asyncio.sleep(0.07)

    # ------------------------------------------------------------------ запуск
    async def run(self) -> None:
        # IPv4 принудительно: на многих Windows-сетях IPv6 до api.telegram.org не проходит (таймаут семафора)
        self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver(),
                                                                            family=socket.AF_INET),
                                             # Telegram часто доступен только через VPN/прокси —
                                             # берём системный прокси (HTTPS_PROXY / настройки Windows)
                                             trust_env=True,
                                             timeout=aiohttp.ClientTimeout(total=75))
        asyncio.create_task(self._sender())
        while True:
            try:
                me = await self.call("getMe")
                if me:
                    self.me = me.get("username", "")
                    break
                log.error("Telegram: неверный токен в .env (TELEGRAM_BOT_TOKEN)")
                return
            except Exception as ex:
                log.warning("Telegram недоступен: %s — повтор через 15 с", ex)
                await asyncio.sleep(15)
        self.ok = True
        log.info("Telegram-бот @%s запущен, подписчиков: %d", self.me, len(self.chats))
        await self.call("setMyCommands", commands=[
            {"command": "signals", "description": "Открытые сигналы"},
            {"command": "top", "description": "Где сейчас сильнее всего поток TWAP"},
            {"command": "stats", "description": "Статистика сигналов"},
            {"command": "coin", "description": "Поток по монете: /coin HYPE"},
            {"command": "trader", "description": "TWAP трейдера: /trader 0x…"},
            {"command": "mode", "description": "Что присылать"},
            {"command": "help", "description": "Справка"},
        ])
        offset = 0
        while True:
            try:
                ups = await self.call("getUpdates", offset=offset, timeout=50,
                                      allowed_updates=["message", "callback_query"])
            except Exception as ex:
                log.warning("getUpdates: %s", ex)
                await asyncio.sleep(5)
                continue
            for u in ups or []:
                offset = max(offset, u["update_id"] + 1)
                try:
                    if "message" in u:
                        await self._on_message(u["message"])
                    elif "callback_query" in u:
                        await self._on_callback(u["callback_query"])
                except Exception:
                    log.exception("tg update")

    # ------------------------------------------------------------------ доступ
    def _authorized(self, user_id: int, chat_id: int) -> bool:
        return True  # бот открыт для всех

    def _has_owner(self) -> bool:
        return any(c.get("owner") for c in self.chats.values())

    def _mode_kb(self, cur: str) -> list:
        return [[{"text": ("✅ " if k == cur else "") + v, "callback_data": "mode:" + k}] for k, v in MODES.items()]

    # ------------------------------------------------------------------ сообщения
    async def _on_message(self, msg: dict) -> None:
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        chat_id = msg["chat"]["id"]
        user = msg.get("from") or {}
        uid = user.get("id", 0)
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()

        if cmd == "/start":
            first = not self._has_owner()
            ch = self.chats.get(chat_id) or {"chat_id": chat_id, "user_id": uid,
                                             "name": user.get("username") or user.get("first_name") or "",
                                             "mode": self.cfg["telegram"]["mode_default"], "owner": 1 if first else 0,
                                             "added_ms": now_ms()}
            self.chats[chat_id] = ch
            self.st.tg_save(ch)
            self.send(chat_id,
                      "👋 <b>TWAP Radar</b> — сигналы по потоку TWAP-заявок Hyperliquid.\n\n"
                      "Я слежу за TWAP-заявками, которыми трейдеры <b>закрывают позиции</b>:\n"
                      "🔴 <b>ПРОДАЖА</b> — крупные трейдеры закрывают лонги (продают через TWAP)\n"
                      "🟢 <b>ПОКУПКА</b> — крупные трейдеры закрывают шорты (откупают через TWAP)\n\n"
                      "Сигнал приходит, когда такой поток крупный, односторонний и цена ещё не ушла. "
                      "У каждого сигнала есть вход, стоп, тейк и срок; я сам сообщу о закрытии и результате.\n\n"
                      f"Ваш id: <code>{uid}</code>.\n"
                      f"<i>{DISCLAIMER}</i>\n\nЧто присылать?", self._mode_kb(ch["mode"]))
            return
        if cmd == "/stop":
            self.chats.pop(chat_id, None)
            self.st.tg_delete(chat_id)
            self.send(chat_id, "Отписал. Вернуться — /start")
        elif cmd == "/mode":
            if chat_id not in self.chats:
                self.send(chat_id, "Сначала подпишитесь: /start")
                return
            cur = self.chats[chat_id].get("mode") or "signals+hot"
            self.send(chat_id, "Что присылать?", self._mode_kb(cur))
        elif cmd == "/signals":
            self.send(chat_id, self.render_open())
        elif cmd == "/stats":
            days = float(arg) if arg.replace(".", "").isdigit() else 30
            self.send(chat_id, self.render_stats(days))
        elif cmd == "/top":
            self.send(chat_id, self.render_top())
        elif cmd == "/coin":
            self.send(chat_id, self.render_coin(arg) if arg else "Пример: /coin HYPE")
        elif cmd == "/trader":
            self.send(chat_id, self.render_trader(arg.lower()) if arg.startswith("0x") else "Пример: /trader 0xabc…")
        elif cmd in ("/help", "/id"):
            self.send(chat_id, f"Ваш id: <code>{uid}</code>\n\n"
                               "/signals — открытые сигналы\n/top — где сильнее всего поток TWAP\n"
                               "/stats [дней] — винрейт и результат сигналов\n/coin HYPE — поток по монете\n"
                               "/trader 0x… — TWAP трейдера\n/mode — что присылать\n/stop — отписаться\n\n"
                               f"<i>{DISCLAIMER}</i>")

    async def _on_callback(self, cq: dict) -> None:
        data = cq.get("data") or ""
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        uid = (cq.get("from") or {}).get("id", 0)
        if data.startswith("mode:") and chat_id in self.chats:
            mode = data[5:]
            if mode in MODES:
                self.chats[chat_id]["mode"] = mode
                self.st.tg_save(self.chats[chat_id])
                await self.call("editMessageReplyMarkup", chat_id=chat_id, message_id=msg.get("message_id"),
                                reply_markup={"inline_keyboard": self._mode_kb(mode)})
                await self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Режим: " + MODES[mode])
                return
        await self.call("answerCallbackQuery", callback_query_id=cq["id"])

    # ------------------------------------------------------------------ события
    def _on_bus(self, kind: str, p) -> None:
        if not self.ok or not self.chats:
            return
        if kind == "signal_open":
            self.broadcast(self.render_signal(p), "signal")
        elif kind == "signal_close":
            self.broadcast(self.render_close(p), "signal")
        elif kind == "alert":
            icon = {"hot": "🔥", "warn": "⚠️"}.get(p["level"], "ℹ️")
            self.broadcast(f"{icon} <b>{e(p['title'])}</b>\n{e(p['text'])}", "hot" if p["level"] == "hot" else "alert")

    # ------------------------------------------------------------------ тексты
    @staticmethod
    def _side(s: str) -> str:
        return "🟢 ПОКУПКА" if s == "B" else "🔴 ПРОДАЖА"

    @staticmethod
    def _why_side(s: str) -> str:
        return "киты закрывают шорты" if s == "B" else "киты закрывают лонги"

    def render_signal(self, s: dict) -> str:
        d = s.get("data") or {}
        sgn = 1 if s["side"] == "B" else -1
        stop_pct = (s["stop"] / s["entry"] - 1) * 100
        tp_pct = (s["tp"] / s["entry"] - 1) * 100
        hours = (s["expire_ms"] - s["ts"]) / 3600_000
        word = "закрытие шортов (покупки)" if sgn > 0 else "закрытие лонгов (продажи)"
        stars = "★" * s["stars"] + "☆" * (3 - s["stars"])
        why = [
            f"• Чистый поток TWAP на {word}: <b>{fmt_usd(d.get('net', 0))}</b> "
            f"({d.get('net_pct', 0):.1f}% суточного объёма)",
            f"• Темп ≈ {d.get('pace_share', 0):.0f}% среднего потока монеты",
            f"• Трейдеров, закрывающих позиции: {d.get('traders', 0)}, перевес {d.get('dominance', 0) * 100:.0f}%",
            f"• Потока впереди ≈ {fmt_dur(d.get('tmin', 0))}, цена с начала {fpct(d.get('moved'), 1)}",
        ]
        for k, v in (d.get("pen") or {}).items():
            why.append(f"• ⚠️ {e(k)} ({v:.0f})")
        top = "\n".join(f"  {e(self.al.who(t['user']))}: {fmt_usd(t['rem_usd'])} осталось"
                        + (f" · {e(t['intent_ru'])}" if t.get("intent_ru") else "") for t in d.get("top", []))
        return (f"{self._side(s['side'])} <b>{e(d.get('target_display') or s['coin'])}</b>  {stars} "
                f"<i>сила {s['score']:.0f}/100</i>\n<i>{self._why_side(s['side'])}</i>\n\n"
                f"Вход: <b>{fpx(s['entry'])}</b>\n"
                f"Стоп: {fpx(s['stop'])} ({fpct(stop_pct)})\n"
                f"Тейк: {fpx(s['tp'])} ({fpct(tp_pct)})\n"
                f"Срок: до {hhmm(s['expire_ms'])} (≈{hours:.1f} ч) или пока идёт поток\n\n"
                f"<b>Почему:</b>\n" + "\n".join(why) +
                (f"\n\n<b>Крупнейшие:</b>\n{top}" if top else "") +
                f"\nРынки: {e(', '.join(d.get('coins', [])))}\n\n<i>{DISCLAIMER}</i>")

    def render_close(self, s: dict) -> str:
        d = s.get("data") or {}
        pnl = s.get("pnl_pct") or 0
        icon = "✅" if pnl > 0 else "❌" if pnl < 0 else "➖"
        held = fmt_dur((s["close_ts"] - s["ts"]) / 60000)
        return (f"{icon} <b>Сигнал {self._side(s['side'])[2:]} {e(d.get('target_display') or s['coin'])} закрыт: "
                f"{fpct(pnl)} ({s.get('r_mult', 0):+.2f}R)</b> — {e(s['reason'])}\n"
                f"{fpx(s['entry'])} → {fpx(s['close_px'])} · держали {held}\n"
                f"Лучшее {fpct(s.get('mfe_pct'))} / худшее {fpct(s.get('mae_pct'))}")

    def render_open(self) -> str:
        if not self.sig.open:
            return "Открытых сигналов нет. Ближе всего к сигналу — /top"
        lines = ["<b>Открытые сигналы:</b>"]
        for s in sorted(self.sig.open.values(), key=lambda x: -x["ts"]):
            d = s.get("data") or {}
            px = self.mk.mark(s["coin"])
            sgn = 1 if s["side"] == "B" else -1
            cur = (px / s["entry"] - 1) * 100 * sgn if px else None
            lines.append(f"{self._side(s['side'])} <b>{e(d.get('target_display') or s['coin'])}</b> "
                         f"{'★' * s['stars']} · вход {fpx(s['entry'])} · сейчас {fpct(cur)}\n"
                         f"   стоп {fpx(s['stop'])} · тейк {fpx(s['tp'])} · до {hhmm(s['expire_ms'])}")
        return "\n".join(lines)

    def render_stats(self, days: float) -> str:
        st = self.sig.stats(days)
        if not st.get("n"):
            return (f"За {days:g} дн. закрытых сигналов ещё нет (открыто: {st.get('open', 0)}).\n"
                    "Статистика начнёт копиться после первых закрытий.")
        lines = [f"<b>Сигналы за {days:g} дн.</b>",
                 f"Закрыто: {st['n']} · открыто: {st['open']}",
                 f"Винрейт: <b>{st['winrate']:.0f}%</b> ({st['wins']}/{st['n']})",
                 f"Средний результат: {fpct(st['avg_pnl'])} · {st['avg_r']:+.2f}R",
                 f"Сумма: {fpct(st['sum_pnl'])} · {st['sum_r']:+.1f}R",
                 f"Лучший {fpct(st['best'])} · худший {fpct(st['worst'])}"]
        for k, v in sorted(st["by_stars"].items()):
            lines.append(f"{'★' * int(k)}: {v['n']} шт · винрейт {v['winrate']:.0f}% · {v['avg_r']:+.2f}R")
        lines.append("Причины: " + ", ".join(f"{e(k)} {v}" for k, v in st["by_reason"].items()))
        lines.append("<i>Без учёта комиссий и проскальзывания.</i>")
        return "\n".join(lines)

    def render_top(self) -> str:
        board = self.sig.board[:10]
        if not board:
            return "Данные ещё собираются (первые минуты после запуска)…"
        th = self.cfg["signals"]["min_score"]
        lines = [f"<b>Сила потока TWAP-закрытий</b> (сигнал от {th}):\n🟢 закрывают шорты · 🔴 закрывают лонги"]
        for m in board:
            lines.append(f"{'🟢' if m['side'] == 'B' else '🔴'} <b>{e(m['base'])}</b> {m['score']:.0f} — "
                         f"нетто {fmt_usd(m['net'])} ({m['net_pct']:.1f}%), {m['traders']} тр., "
                         f"перевес {m['dominance'] * 100:.0f}%")
        return "\n".join(lines)

    def render_coin(self, q: str) -> str:
        q = q.strip().upper()
        m = next((x for x in self.sig.board if x["base"].upper() == q), None)
        if m is None:
            mets = self.sig.metrics(now_ms())
            m = next((x for k, x in mets.items() if k.upper() == q), None)
        if m is None:
            return f"По {e(q)} активных TWAP нет."
        comp = ", ".join(f"{k} {v:.0f}" for k, v in m["comp"].items())
        top = "\n".join(f"  {e(self.al.who(t['user']))} · {e(t['display'])}: {fmt_usd(t['rem_usd'])}"
                        + (f" · {e(t['intent_ru'])}" if t.get("intent_ru") else "") for t in m["top"])
        return (f"<b>{e(m['base'])}</b> · сила {m['score']:.0f}/100 → {'ПОКУПКА' if m['side'] == 'B' else 'ПРОДАЖА'} ({self._why_side(m['side'])})\n"
                f"Осталось купить {fmt_usd(m['buy_rem'])} / продать {fmt_usd(m['sell_rem'])}\n"
                f"Нетто {fmt_usd(m['net'])} = {m['net_pct']:.2f}% сут. объёма, темп {m['pace_share']:.0f}% потока\n"
                f"Трейдеров: {m['traders']}, перевес {m['dominance'] * 100:.0f}%, впереди {fmt_dur(m['tmin'])}\n"
                f"Цена с начала потока {fpct(m['moved'], 1)} · фандинг {m['funding'] * 100:.4f}%/ч\n"
                f"Оценка: {comp}\n<b>Крупнейшие:</b>\n{top}")

    def render_trader(self, user: str) -> str:
        now = now_ms()
        act = self.tr.public_list([t for t in self.tr.active() if t.user == user], now)
        if not act:
            return f"У {short(user)} нет активных TWAP."
        act.sort(key=lambda d: -d["total_usd"])
        lines = [f"<b>{e(self.al.who(user))}</b> — активных TWAP: {len(act)}"]
        for d in act[:15]:
            lines.append(f"{'🟢' if d['side'] == 'B' else '🔴'} {e(d['display'])} {fmt_usd(d['total_usd'])} · "
                         f"{d['exec_frac'] * 100:.0f}% · осталось {fmt_usd(d['rem_usd'])}"
                         + (f" · {e(d['intent_ru'])}" if d.get("intent_ru") else "")
                         + (f" · хедж ⇄ {e(d['hedge'])}" if d.get("hedge") else ""))
        return "\n".join(lines)
