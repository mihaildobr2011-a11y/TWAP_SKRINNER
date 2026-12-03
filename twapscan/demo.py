"""Демо-биржа: реальные цены/стакан Hyperliquid, виртуальные деньги.

Правила максимально как на Hyperliquid:
- рыночный ордер исполняется по НАСТОЯЩЕМУ стакану (проскальзывание как в реальности, лимит 8%);
- лимитный ордер, пересекающий стакан, исполняется сразу как тейкер; остальные стоят в книге и
  исполняются, когда реальные сделки проходят через их цену (комиссия мейкера);
- комиссии уровня 0: тейкер 0.045%, мейкер 0.015%; минимальный ордер $10;
- цена — не более 5 значащих цифр и (6 − szDecimals) знаков; размер — szDecimals;
- кросс/изолированная маржа, поддерживающая маржа = 1 / (2 × макс. плечо), ликвидация по mark;
- фандинг каждый час по реальной ставке, от oracle-цены.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from collections import deque
from dataclasses import asdict, dataclass, field

import aiohttp

from .bus import Bus
from .hl import WS_URL, Info
from .markets import Markets
from .storage import Storage

log = logging.getLogger("demo")

TAKER_FEE = 0.00045
MAKER_FEE = 0.00015
MAX_SLIPPAGE = 0.08
MIN_NOTIONAL = 10.0
DEFAULT_BALANCE = 10_000.0
ACCOUNTS = {"manual": "Ручной счёт", "auto": "Автотрейдер"}

DEMO_SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_state (acct TEXT PRIMARY KEY, data TEXT, updated_ms INTEGER);
CREATE TABLE IF NOT EXISTS demo_fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT, acct TEXT, ts INTEGER, coin TEXT, side TEXT, px REAL, sz REAL,
  fee REAL, closed_pnl REAL, dir TEXT, oid INTEGER, crossed INTEGER, liq INTEGER);
CREATE INDEX IF NOT EXISTS demo_fills_acct ON demo_fills(acct, ts);
CREATE TABLE IF NOT EXISTS demo_orders (
  oid INTEGER PRIMARY KEY, acct TEXT, ts INTEGER, coin TEXT, side TEXT, kind TEXT, px REAL, sz REAL,
  filled REAL, avg_px REAL, trigger_px REAL, reduce_only INTEGER, status TEXT, updated_ms INTEGER, note TEXT);
CREATE INDEX IF NOT EXISTS demo_orders_acct ON demo_orders(acct, ts);
CREATE TABLE IF NOT EXISTS demo_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, acct TEXT, ts INTEGER, kind TEXT, coin TEXT, amount REAL, note TEXT);
CREATE INDEX IF NOT EXISTS demo_ledger_acct ON demo_ledger(acct, ts);
CREATE TABLE IF NOT EXISTS demo_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, acct TEXT, coin TEXT, side TEXT, opened_ms INTEGER, closed_ms INTEGER,
  max_sz REAL, entry REAL, exit REAL, pnl REAL, fees REAL, funding REAL, net REAL, reason TEXT, tag TEXT);
CREATE INDEX IF NOT EXISTS demo_trades_acct ON demo_trades(acct, closed_ms);
CREATE TABLE IF NOT EXISTS demo_equity (acct TEXT, ts INTEGER, equity REAL, PRIMARY KEY (acct, ts));
"""


def now_ms() -> int:
    return int(time.time() * 1000)


class DemoError(Exception):
    pass


def round_sz(sz: float, dec: int) -> float:
    q = 10 ** dec
    return math.floor(abs(sz) * q + 1e-9) / q


def round_px(px: float, sz_dec: int, up: bool | None = None) -> float:
    """Правило Hyperliquid: ≤ 5 значащих цифр и ≤ (6 − szDecimals) знаков после запятой."""
    if px <= 0:
        return px
    max_dec = max(0, 6 - sz_dec)
    if px >= 100_000:
        return float(round(px))
    digits = 5 - int(math.floor(math.log10(px))) - 1
    dec = max(0, min(max_dec, digits))
    q = 10 ** dec
    if up is None:
        return round(px * q) / q
    return (math.ceil(px * q - 1e-9) if up else math.floor(px * q + 1e-9)) / q


# ====================================================================== поток данных
class DemoFeed:
    """Отдельное WS-соединение: стакан (l2Book), mark/фандинг (activeAssetCtx), mid всех рынков (allMids)."""

    def __init__(self, session: aiohttp.ClientSession, markets: Markets) -> None:
        self.s = session
        self.mk = markets
        self.mids: dict[str, float] = {}
        self.books: dict[str, dict] = {}
        self.ctx: dict[str, dict] = {}
        self.watch: dict[str, int] = {}          # coin -> счётчик (книга + ctx)
        self.ctx_only: set[str] = set()          # монеты с позициями — только mark
        self.ws = None
        self.connected = False

    async def run(self) -> None:
        backoff = 1.0
        while True:
            try:
                async with self.s.ws_connect(WS_URL, max_msg_size=0) as ws:
                    self.ws = ws
                    self.connected = True
                    backoff = 1.0
                    await self._send({"type": "allMids"})
                    for d in self.mk.dexes:
                        if any(m.dex == d and m.day_vol > 0 for m in self.mk.m.values()):
                            await self._send({"type": "allMids", "dex": d})
                    for c in list(self.watch):
                        await self._sub_coin(c, True)
                    for c in list(self.ctx_only):
                        await self._send({"type": "activeAssetCtx", "coin": c})
                    pinger = asyncio.create_task(self._ping(ws))
                    try:
                        async for m in ws:
                            if m.type != aiohttp.WSMsgType.TEXT:
                                if m.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    break
                                continue
                            self._on(json.loads(m.data))
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                log.warning("demo feed: %s", ex)
            self.connected = False
            self.ws = None
            await asyncio.sleep(backoff + random.random())
            backoff = min(backoff * 2, 20)

    @staticmethod
    async def _ping(ws) -> None:
        while True:
            await asyncio.sleep(20)
            try:
                await ws.send_json({"method": "ping"})
            except Exception:
                return

    async def _send(self, sub: dict, unsub: bool = False) -> None:
        if self.ws is not None:
            try:
                await self.ws.send_json({"method": "unsubscribe" if unsub else "subscribe", "subscription": sub})
            except Exception:
                pass

    async def _sub_coin(self, coin: str, on: bool) -> None:
        await self._send({"type": "l2Book", "coin": coin}, not on)
        if coin not in self.ctx_only:
            await self._send({"type": "activeAssetCtx", "coin": coin}, not on)

    def _on(self, d: dict) -> None:
        ch = d.get("channel")
        data = d.get("data")
        if ch == "allMids":
            for k, v in (data.get("mids") or {}).items():
                try:
                    self.mids[k] = float(v)
                except ValueError:
                    pass
        elif ch == "l2Book":
            lv = data.get("levels") or [[], []]
            self.books[data["coin"]] = {
                "t": time.time(), "time": data.get("time"),
                "bids": [(float(x["px"]), float(x["sz"]), x.get("n", 0)) for x in lv[0]],
                "asks": [(float(x["px"]), float(x["sz"]), x.get("n", 0)) for x in lv[1]],
            }
        elif ch == "activeAssetCtx":
            c = data.get("ctx") or {}
            self.ctx[data["coin"]] = {
                "t": time.time(), "mark": float(c.get("markPx") or 0), "oracle": float(c.get("oraclePx") or 0),
                "funding": float(c.get("funding") or 0), "oi": float(c.get("openInterest") or 0),
                "prev": float(c.get("prevDayPx") or 0), "vol": float(c.get("dayNtlVlm") or 0),
                "mid": float(c.get("midPx") or 0), "premium": float(c.get("premium") or 0),
            }

    def watch_coin(self, coin: str) -> None:
        n = self.watch.get(coin, 0)
        self.watch[coin] = n + 1
        if n == 0:
            asyncio.create_task(self._sub_coin(coin, True))

    def unwatch_coin(self, coin: str) -> None:
        n = self.watch.get(coin, 0) - 1
        if n <= 0:
            self.watch.pop(coin, None)
            asyncio.create_task(self._sub_coin(coin, False))
        else:
            self.watch[coin] = n

    def need_ctx(self, coins: set[str]) -> None:
        for c in coins - self.ctx_only:
            self.ctx_only.add(c)
            if c not in self.watch:
                asyncio.create_task(self._send({"type": "activeAssetCtx", "coin": c}))


# ====================================================================== модель счёта
@dataclass
class Position:
    coin: str
    szi: float
    entry: float
    lev: int
    cross: bool = True
    margin: float = 0.0          # изолированная маржа
    opened_ms: int = 0
    max_sz: float = 0.0
    realized: float = 0.0        # за жизнь позиции (до комиссий)
    fees: float = 0.0
    funding: float = 0.0         # + получено / − уплачено
    exit_ntl: float = 0.0
    exit_sz: float = 0.0
    tag: str = ""
    side: str = ""               # B — лонг, A — шорт


@dataclass
class Order:
    oid: int
    coin: str
    side: str                    # B / A
    sz: float
    px: float                    # лимит (для триггеров — цена исполнения-ограничитель, 0 = рынок)
    kind: str                    # limit | tp | sl
    tif: str = "Gtc"
    reduce_only: bool = False
    trigger_px: float = 0.0
    ts: int = 0
    filled: float = 0.0
    tag: str = ""
    whole: bool = False          # TP/SL на всю позицию
    tp: float = 0.0              # TP/SL, которые ставятся при исполнении лимитного ордера
    sl: float = 0.0


@dataclass
class Account:
    id: str
    name: str
    balance: float = DEFAULT_BALANCE
    positions: dict = field(default_factory=dict)     # coin -> Position
    orders: dict = field(default_factory=dict)        # oid -> Order
    lev: dict = field(default_factory=dict)           # coin -> [lev, cross]
    created_ms: int = 0
    deposits: float = DEFAULT_BALANCE                  # чистые внесения (для расчёта доходности)
    dirty: bool = True

    def to_json(self) -> str:
        return json.dumps({"id": self.id, "name": self.name, "balance": self.balance, "created_ms": self.created_ms,
                           "deposits": self.deposits, "lev": self.lev,
                           "positions": {k: asdict(v) for k, v in self.positions.items()},
                           "orders": {str(k): asdict(v) for k, v in self.orders.items()}}, ensure_ascii=False)

    @classmethod
    def from_json(cls, s: str) -> "Account":
        d = json.loads(s)
        a = cls(id=d["id"], name=d["name"], balance=d["balance"], created_ms=d.get("created_ms", 0),
                deposits=d.get("deposits", DEFAULT_BALANCE), lev=d.get("lev", {}))
        a.positions = {k: Position(**v) for k, v in d.get("positions", {}).items()}
        a.orders = {int(k): Order(**v) for k, v in d.get("orders", {}).items()}
        a.dirty = False
        return a


# ====================================================================== движок
class DemoEngine:
    def __init__(self, markets: Markets, feed: DemoFeed, info_ui: Info, storage: Storage, bus: Bus) -> None:
        self.mk = markets
        self.feed = feed
        self.info = info_ui
        self.st = storage
        self.bus = bus
        self.db = storage.db
        with storage.lock:
            self.db.executescript(DEMO_SCHEMA)
        self.accounts: dict[str, Account] = {}
        rows = storage._rows("SELECT * FROM demo_state")
        for r in rows:
            try:
                a = Account.from_json(r["data"])
                self.accounts[a.id] = a
            except Exception:
                log.exception("bad demo state %s", r["acct"])
        for aid, name in ACCOUNTS.items():
            if aid not in self.accounts:
                self.accounts[aid] = Account(id=aid, name=name, created_ms=now_ms())
                self._ledger(aid, "deposit", None, DEFAULT_BALANCE, "стартовый демо-баланс")
        mx = storage._rows("SELECT MAX(oid) m FROM demo_orders")[0]["m"] or 0
        mx2 = max((o for a in self.accounts.values() for o in a.orders), default=0)
        self._oid = max(mx, mx2, int(time.time()) * 10)
        self.trades: dict[str, deque] = {}           # coin -> последние сделки рынка (для ленты)
        self.events: deque = deque(maxlen=200)        # события для GUI (исполнения, ликвидации)
        self._last_funding_hour = int(time.time() // 3600)

    # ------------------------------------------------------------------ цены
    def mark(self, coin: str) -> float:
        c = self.feed.ctx.get(coin)
        if c and time.time() - c["t"] < 15 and c["mark"]:
            return c["mark"]
        m = self.feed.mids.get(coin)
        if m:
            return m
        return self.mk.mark(coin)

    def oracle(self, coin: str) -> float:
        c = self.feed.ctx.get(coin)
        if c and c.get("oracle") and time.time() - c["t"] < 120:
            return c["oracle"]
        return self.mark(coin)

    def funding_rate(self, coin: str) -> float:
        c = self.feed.ctx.get(coin)
        if c and time.time() - c["t"] < 120:
            return c["funding"]
        mk = self.mk.m.get(coin)
        return mk.funding if mk else 0.0

    async def book(self, coin: str) -> dict:
        b = self.feed.books.get(coin)
        if b and time.time() - b["t"] < 5:
            return b
        data = await self.info.post({"type": "l2Book", "coin": coin})
        lv = (data or {}).get("levels") or [[], []]
        b = {"t": time.time(), "bids": [(float(x["px"]), float(x["sz"]), x.get("n", 0)) for x in lv[0]],
             "asks": [(float(x["px"]), float(x["sz"]), x.get("n", 0)) for x in lv[1]]}
        self.feed.books[coin] = b
        return b

    def market(self, coin: str):
        mk = self.mk.m.get(coin)
        if mk is None or mk.kind not in ("perp", "hip3"):
            raise DemoError(f"Рынок {coin} не найден (демо поддерживает перпетуалы)")
        return mk

    def resolve_coin(self, q: str) -> str:
        q = q.strip()
        if q in self.mk.m and self.mk.m[q].kind in ("perp", "hip3"):
            return q
        up = q.upper()
        for c, m in self.mk.m.items():
            if m.kind == "perp" and c.upper() == up:
                return c
        best = None
        for c, m in self.mk.m.items():
            if m.kind == "hip3" and c.split(":", 1)[1].upper() == up and (best is None or m.day_vol > best[1]):
                best = (c, m.day_vol)
        if best:
            return best[0]
        raise DemoError(f"Монета «{q}» не найдена")

    # ------------------------------------------------------------------ расчёты счёта
    @staticmethod
    def mm_rate(max_lev: int) -> float:
        return 1.0 / (2 * max(1, max_lev))

    def lev_of(self, a: Account, coin: str) -> tuple[int, bool]:
        mk = self.market(coin)
        v = a.lev.get(coin)
        if v:
            return min(int(v[0]), mk.max_lev), bool(v[1]) and not mk.only_isolated
        return min(20, mk.max_lev), not mk.only_isolated

    def summary(self, a: Account) -> dict:
        upnl = cross_upnl = cross_used = cross_mm = iso_margin = ntl = 0.0
        for p in a.positions.values():
            m = self.mark(p.coin) or p.entry
            u = p.szi * (m - p.entry)
            upnl += u
            ntl += abs(p.szi) * m
            mk = self.mk.m.get(p.coin)
            mmr = self.mm_rate(mk.max_lev if mk else 20)
            if p.cross:
                cross_upnl += u
                cross_used += abs(p.szi) * m / p.lev
                cross_mm += abs(p.szi) * m * mmr
            else:
                iso_margin += p.margin
        order_margin = self._order_margin(a)
        account_value = a.balance + iso_margin + upnl
        cross_value = a.balance + cross_upnl
        withdrawable = max(0.0, cross_value - cross_used - order_margin)
        return {"account_value": account_value, "balance": a.balance, "upnl": upnl, "cross_value": cross_value,
                "margin_used": cross_used + iso_margin, "cross_used": cross_used, "cross_mm": cross_mm,
                "iso_margin": iso_margin, "order_margin": order_margin, "withdrawable": withdrawable,
                "ntl": ntl, "leverage": ntl / account_value if account_value > 0 else 0.0,
                "deposits": a.deposits, "pnl_total": account_value - a.deposits,
                "ret_pct": (account_value / a.deposits - 1) * 100 if a.deposits else 0.0}

    def _order_margin(self, a: Account) -> float:
        tot = 0.0
        for o in a.orders.values():
            if o.kind != "limit" or o.reduce_only:
                continue
            lev, _ = self.lev_of(a, o.coin) if o.coin in self.mk.m else (1, True)
            p = a.positions.get(o.coin)
            rem = o.sz - o.filled
            if p and (p.szi > 0) != (o.side == "B"):
                rem = max(0.0, rem - abs(p.szi))
            tot += rem * o.px / max(1, lev)
        return tot

    def liq_px(self, a: Account, p: Position, s: dict | None = None) -> float | None:
        mk = self.mk.m.get(p.coin)
        mmr = self.mm_rate(mk.max_lev if mk else 20)
        if p.szi == 0:
            return None
        if not p.cross:
            den = p.szi - mmr * abs(p.szi)
            px = (p.szi * p.entry - p.margin) / den if den else None
        else:
            s = s or self.summary(a)
            m = self.mark(p.coin) or p.entry
            own_mm = abs(p.szi) * m * mmr
            others_mm = s["cross_mm"] - own_mm
            den = mmr * abs(p.szi) - p.szi
            px = (s["cross_value"] - p.szi * m - others_mm) / den if den else None
        return px if px and px > 0 else None

    # ------------------------------------------------------------------ сервис
    def _next_oid(self) -> int:
        self._oid += 1
        return self._oid

    def _ledger(self, acct: str, kind: str, coin: str | None, amount: float, note: str = "") -> None:
        with self.st.lock:
            self.db.execute("INSERT INTO demo_ledger (acct, ts, kind, coin, amount, note) VALUES (?,?,?,?,?,?)",
                            (acct, now_ms(), kind, coin, amount, note))

    def _order_hist(self, a: Account, o: Order, status: str, avg_px: float = 0.0, note: str = "") -> None:
        with self.st.lock:
            self.db.execute("INSERT OR REPLACE INTO demo_orders (oid, acct, ts, coin, side, kind, px, sz, filled, avg_px,"
                            " trigger_px, reduce_only, status, updated_ms, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (o.oid, a.id, o.ts, o.coin, o.side, o.kind, o.px, o.sz, o.filled, avg_px, o.trigger_px,
                             int(o.reduce_only), status, now_ms(), note))

    def _event(self, a: Account, kind: str, text: str, level: str = "info", data: dict | None = None) -> None:
        ev = {"ts": now_ms(), "acct": a.id, "kind": kind, "text": text, "level": level, "data": data or {}}
        self.events.append(ev)
        self.bus.pub("demo_event", ev)

    def account(self, aid: str) -> Account:
        a = self.accounts.get(aid)
        if a is None:
            raise DemoError(f"Нет счёта {aid}")
        return a

    # ------------------------------------------------------------------ деньги
    def deposit(self, aid: str, amount: float) -> str:
        if amount <= 0 or amount > 1e9:
            raise DemoError("Сумма должна быть от 0 до 1 000 000 000")
        a = self.account(aid)
        a.balance += amount
        a.deposits += amount
        a.dirty = True
        self._ledger(aid, "deposit", None, amount, "пополнение через консоль")
        return f"Зачислено {amount:,.2f} USDC. Баланс: {a.balance:,.2f}"

    def withdraw(self, aid: str, amount: float) -> str:
        a = self.account(aid)
        s = self.summary(a)
        if amount <= 0 or amount > s["withdrawable"] + 1e-9:
            raise DemoError(f"Можно вывести не больше {s['withdrawable']:,.2f} USDC")
        a.balance -= amount
        a.deposits -= amount
        a.dirty = True
        self._ledger(aid, "withdraw", None, -amount, "вывод через консоль")
        return f"Выведено {amount:,.2f} USDC. Баланс: {a.balance:,.2f}"

    def reset(self, aid: str, amount: float = DEFAULT_BALANCE) -> str:
        a = self.account(aid)
        for o in list(a.orders.values()):
            self._order_hist(a, o, "canceled", note="сброс счёта")
        self.accounts[aid] = Account(id=aid, name=a.name, balance=amount, deposits=amount, created_ms=now_ms())
        with self.st.lock:
            for t in ("demo_fills", "demo_ledger", "demo_trades", "demo_equity", "demo_orders"):
                self.db.execute(f"DELETE FROM {t} WHERE acct=?", (aid,))
        self._ledger(aid, "deposit", None, amount, "сброс счёта")
        self._save(self.accounts[aid])
        return f"Счёт «{a.name}» сброшен. Баланс: {amount:,.2f} USDC"

    def set_leverage(self, aid: str, coin: str, lev: int, cross: bool | None = None) -> str:
        a = self.account(aid)
        mk = self.market(coin)
        lev = int(lev)
        if lev < 1 or lev > mk.max_lev:
            raise DemoError(f"Плечо для {mk.display}: от 1 до {mk.max_lev}x")
        cur_lev, cur_cross = self.lev_of(a, coin)
        if cross is None:
            cross = cur_cross
        if mk.only_isolated:
            cross = False
        p = a.positions.get(coin)
        if p:
            if p.cross != cross:
                raise DemoError("Нельзя сменить тип маржи при открытой позиции")
            if lev < p.lev:
                need = abs(p.szi) * (self.mark(coin) or p.entry) / lev
                if p.cross:
                    s = self.summary(a)
                    if s["cross_value"] - s["cross_used"] + abs(p.szi) * self.mark(coin) / p.lev - need < 0:
                        raise DemoError("Недостаточно маржи для снижения плеча")
                else:
                    add = max(0.0, need - p.margin)
                    if add > a.balance:
                        raise DemoError("Недостаточно средств для снижения плеча")
                    a.balance -= add
                    p.margin += add
            p.lev = lev
        a.lev[coin] = [lev, cross]
        a.dirty = True
        return f"{mk.display}: плечо {lev}x, {'кросс' if cross else 'изолированная'}"

    def adjust_margin(self, aid: str, coin: str, delta: float) -> str:
        a = self.account(aid)
        p = a.positions.get(coin)
        if not p or p.cross:
            raise DemoError("Маржу можно менять только у изолированной позиции")
        if delta > 0:
            if delta > a.balance:
                raise DemoError("Недостаточно средств")
        else:
            m = self.mark(coin) or p.entry
            min_margin = abs(p.szi) * m / p.lev
            if p.margin + p.szi * (m - p.entry) + delta < min_margin:
                raise DemoError("Нельзя вывести столько маржи")
        a.balance -= delta
        p.margin += delta
        a.dirty = True
        return f"Маржа {coin}: {p.margin:,.2f}"

    # ------------------------------------------------------------------ исполнение
    def _apply_fill(self, a: Account, coin: str, side: str, px: float, sz: float, fee_rate: float, oid: int,
                    crossed: bool, liq: bool = False, reason: str = "", tag: str = "") -> dict:
        """Единая точка изменения позиции. Возвращает данные исполнения."""
        sgn = 1 if side == "B" else -1
        p = a.positions.get(coin)
        fee = px * sz * fee_rate
        closed_pnl = 0.0
        lev, cross = self.lev_of(a, coin)
        if p is None or p.szi == 0:
            dir_ = "Open Long" if sgn > 0 else "Open Short"
            p = Position(coin=coin, szi=0.0, entry=px, lev=lev, cross=cross, opened_ms=now_ms(), tag=tag, side=side)
            a.positions[coin] = p
        before = p.szi
        if before == 0 or (before > 0) == (sgn > 0):
            # увеличение
            new = before + sgn * sz
            p.entry = (abs(before) * p.entry + sz * px) / abs(new)
            p.szi = new
            if not p.cross:
                im = sz * px / p.lev
                a.balance -= im
                p.margin += im
            dir_ = ("Open Long" if sgn > 0 else "Open Short")
        else:
            close_sz = min(sz, abs(before))
            closed_pnl = (px - p.entry) * close_sz * (1 if before > 0 else -1)
            p.realized += closed_pnl
            p.exit_ntl += px * close_sz
            p.exit_sz += close_sz
            if not p.cross:
                rel = p.margin * close_sz / abs(before)
                p.margin -= rel
                a.balance += rel
            a.balance += closed_pnl
            p.szi = before + sgn * close_sz
            dir_ = "Close Long" if before > 0 else "Close Short"
            rest = sz - close_sz
            if abs(p.szi) < 1e-12:
                p.szi = 0.0
                p.fees += fee * close_sz / sz
                self._finish_position(a, p, reason or ("Ликвидация" if liq else ""))
                fee_rest = fee * rest / sz
                if rest > 1e-12:
                    # разворот: остаток открывает новую позицию
                    np_ = Position(coin=coin, szi=sgn * rest, entry=px, lev=lev, cross=cross, opened_ms=now_ms(),
                                   max_sz=rest, fees=fee_rest, tag=tag, side=side)
                    if not cross:
                        im = rest * px / lev
                        a.balance -= im
                        np_.margin = im
                    a.positions[coin] = np_
                    dir_ = "Long > Short" if before > 0 else "Short > Long"
                a.balance -= fee
                self._log_fill(a, coin, side, px, sz, fee, closed_pnl, dir_, oid, crossed, liq)
                a.dirty = True
                return {"dir": dir_, "fee": fee, "closed_pnl": closed_pnl}
        p.max_sz = max(p.max_sz, abs(p.szi))
        p.fees += fee
        a.balance -= fee
        self._log_fill(a, coin, side, px, sz, fee, closed_pnl, dir_, oid, crossed, liq)
        a.dirty = True
        return {"dir": dir_, "fee": fee, "closed_pnl": closed_pnl}

    def _log_fill(self, a, coin, side, px, sz, fee, closed_pnl, dir_, oid, crossed, liq) -> None:
        with self.st.lock:
            self.db.execute("INSERT INTO demo_fills (acct, ts, coin, side, px, sz, fee, closed_pnl, dir, oid, crossed, liq)"
                            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (a.id, now_ms(), coin, side, px, sz, fee, closed_pnl, dir_, oid, int(crossed), int(liq)))

    def _finish_position(self, a: Account, p: Position, reason: str) -> None:
        exit_px = p.exit_ntl / p.exit_sz if p.exit_sz else p.entry
        net = p.realized - p.fees + p.funding
        side = p.side or ("B" if (exit_px - p.entry) * p.realized >= 0 else "A")
        with self.st.lock:
            self.db.execute("INSERT INTO demo_trades (acct, coin, side, opened_ms, closed_ms, max_sz, entry, exit, pnl,"
                            " fees, funding, net, reason, tag) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (a.id, p.coin, side, p.opened_ms, now_ms(),
                             p.max_sz, p.entry, exit_px, p.realized, p.fees, p.funding, net, reason, p.tag))
        a.positions.pop(p.coin, None)
        # TP/SL на всю позицию больше не нужны
        for oid, o in list(a.orders.items()):
            if o.coin == p.coin and o.kind in ("tp", "sl"):
                a.orders.pop(oid)
                self._order_hist(a, o, "canceled", note="позиция закрыта")
        self.bus.pub("demo_position_closed", {"acct": a.id, "coin": p.coin, "net": net, "reason": reason,
                                              "tag": p.tag})

    async def market_order(self, aid: str, coin: str, side: str, sz: float, reduce_only: bool = False,
                           slippage: float = MAX_SLIPPAGE, reason: str = "", tag: str = "", oid: int | None = None,
                           liq: bool = False) -> dict:
        a = self.account(aid)
        mk = self.market(coin)
        sz = round_sz(sz, mk.sz_dec)
        p = a.positions.get(coin)
        if reduce_only:
            if not p or (p.szi > 0) == (side == "B"):
                raise DemoError("Reduce-only: нет позиции, которую можно сократить")
            sz = min(sz, abs(p.szi))
        if sz <= 0:
            raise DemoError("Размер слишком мал")
        book = await self.book(coin)
        levels = book["asks"] if side == "B" else book["bids"]
        if not levels:
            raise DemoError("Стакан пуст")
        ref = self.mark(coin) or levels[0][0]
        lim = ref * (1 + slippage) if side == "B" else ref * (1 - slippage)
        if not liq and ref * sz < MIN_NOTIONAL and not reduce_only:
            raise DemoError(f"Минимальный ордер ${MIN_NOTIONAL:.0f}")
        filled = ntl = 0.0
        for px, lsz, _ in levels:
            if (side == "B" and px > lim) or (side == "A" and px < lim):
                break
            take = min(lsz, sz - filled)
            filled += take
            ntl += take * px
            if filled >= sz - 1e-12:
                break
        filled = round_sz(filled, mk.sz_dec)
        if filled <= 0:
            raise DemoError("Нет ликвидности в пределах 8% от цены")
        avg = ntl / filled if filled else 0
        if not reduce_only and not liq:
            self._check_margin(a, coin, side, filled, avg)
        oid = oid or self._next_oid()
        res = self._apply_fill(a, coin, side, avg, filled, TAKER_FEE, oid, True, liq, reason, tag)
        o = Order(oid=oid, coin=coin, side=side, sz=sz, px=0, kind="market", reduce_only=reduce_only, ts=now_ms(),
                  filled=filled, tag=tag)
        self._order_hist(a, o, "filled" if filled >= sz - 1e-12 else "partial", avg, reason)
        word = "Покупка" if side == "B" else "Продажа"
        self._event(a, "fill", f"{word} {filled:g} {mk.display} по {avg:g} (рынок)", "fill",
                    {"coin": coin, "side": side, "px": avg, "sz": filled, "dir": res["dir"]})
        return {"oid": oid, "filled": filled, "avg_px": avg, "requested": sz, **res}

    def _check_margin(self, a: Account, coin: str, side: str, sz: float, px: float) -> None:
        p = a.positions.get(coin)
        inc = sz
        if p and p.szi and (p.szi > 0) != (side == "B"):
            inc = max(0.0, sz - abs(p.szi))
        if inc <= 0:
            return
        lev, cross = self.lev_of(a, coin)
        need = inc * px / lev + inc * px * TAKER_FEE
        s = self.summary(a)
        avail = s["withdrawable"] if cross else a.balance - s["order_margin"]
        if need > avail + 1e-9:
            raise DemoError(f"Недостаточно маржи: нужно {need:,.2f}, доступно {avail:,.2f} USDC")

    async def limit_order(self, aid: str, coin: str, side: str, sz: float, px: float, tif: str = "Gtc",
                          reduce_only: bool = False, tag: str = "", tp: float = 0.0, sl: float = 0.0) -> dict:
        a = self.account(aid)
        mk = self.market(coin)
        sz = round_sz(sz, mk.sz_dec)
        px = round_px(px, mk.sz_dec)
        if sz <= 0 or px <= 0:
            raise DemoError("Неверный размер или цена")
        if sz * px < MIN_NOTIONAL and not reduce_only:
            raise DemoError(f"Минимальный ордер ${MIN_NOTIONAL:.0f}")
        ref = self.mark(coin)
        if ref and abs(px / ref - 1) > 0.8:
            raise DemoError("Цена слишком далеко от рыночной (больше 80%)")
        book = await self.book(coin)
        best_opp = (book["asks"][0][0] if book["asks"] else None) if side == "B" else (book["bids"][0][0] if book["bids"] else None)
        crosses = best_opp is not None and ((side == "B" and px >= best_opp) or (side == "A" and px <= best_opp))
        if crosses and tif == "Alo":
            raise DemoError("Post-only ордер отклонён: он исполнился бы сразу")
        if reduce_only:
            p = a.positions.get(coin)
            if not p or (p.szi > 0) == (side == "B"):
                raise DemoError("Reduce-only: нет позиции, которую можно сократить")
        if not reduce_only:
            self._check_margin(a, coin, side, sz, px)
        oid = self._next_oid()
        filled = 0.0
        out = {"oid": oid, "filled": 0.0, "resting": 0.0}
        if crosses:
            levels = book["asks"] if side == "B" else book["bids"]
            ntl = 0.0
            for lpx, lsz, _ in levels:
                if (side == "B" and lpx > px) or (side == "A" and lpx < px):
                    break
                take = min(lsz, sz - filled)
                filled += take
                ntl += take * lpx
                if filled >= sz - 1e-12:
                    break
            filled = round_sz(filled, mk.sz_dec)
            if filled > 0:
                avg = ntl / filled
                res = self._apply_fill(a, coin, side, avg, filled, TAKER_FEE, oid, True, tag=tag)
                out.update(filled=filled, avg_px=avg, **res)
                self._event(a, "fill", f"{'Покупка' if side == 'B' else 'Продажа'} {filled:g} {mk.display} по {avg:g}",
                            "fill", {"coin": coin, "side": side, "px": avg, "sz": filled})
        rest = round_sz(sz - filled, mk.sz_dec)
        o = Order(oid=oid, coin=coin, side=side, sz=sz, px=px, kind="limit", tif=tif, reduce_only=reduce_only,
                  ts=now_ms(), filled=filled, tag=tag, tp=tp, sl=sl)
        if filled > 0:
            self._attach_tpsl(a, o)
        if rest > 0 and tif != "Ioc":
            a.orders[oid] = o
            out["resting"] = rest
            self._order_hist(a, o, "open")
        else:
            self._order_hist(a, o, "filled" if rest <= 0 else "canceled", out.get("avg_px", 0),
                             "IOC: остаток отменён" if rest > 0 else "")
        a.dirty = True
        return out

    def _attach_tpsl(self, a: Account, o: Order) -> None:
        for kind, px in (("tp", o.tp), ("sl", o.sl)):
            if px:
                try:
                    self.trigger_order(a.id, o.coin, kind, px, tag=o.tag)
                except DemoError as ex:
                    self._event(a, "error", f"{kind.upper()} не поставлен: {ex}", "warn")

    def trigger_order(self, aid: str, coin: str, kind: str, trigger_px: float, sz: float = 0.0,
                      tag: str = "") -> dict:
        """TP/SL на позицию (рыночный, reduce-only, срабатывает по mark-цене). sz=0 — на всю позицию."""
        a = self.account(aid)
        mk = self.market(coin)
        p = a.positions.get(coin)
        if not p or not p.szi:
            raise DemoError("TP/SL ставится на открытую позицию")
        side = "A" if p.szi > 0 else "B"
        m = self.mark(coin)
        trigger_px = round_px(trigger_px, mk.sz_dec)
        long_ = p.szi > 0
        if kind == "tp" and m and ((long_ and trigger_px <= m) or (not long_ and trigger_px >= m)):
            raise DemoError("Тейк-профит должен быть " + ("выше" if long_ else "ниже") + " текущей цены")
        if kind == "sl" and m and ((long_ and trigger_px >= m) or (not long_ and trigger_px <= m)):
            raise DemoError("Стоп-лосс должен быть " + ("ниже" if long_ else "выше") + " текущей цены")
        # одна TP и одна SL на всю позицию — заменяем
        for oid, o in list(a.orders.items()):
            if o.coin == coin and o.kind == kind and o.whole and not sz:
                a.orders.pop(oid)
                self._order_hist(a, o, "canceled", note="заменён")
        oid = self._next_oid()
        o = Order(oid=oid, coin=coin, side=side, sz=round_sz(sz, mk.sz_dec) if sz else 0.0, px=0.0, kind=kind,
                  reduce_only=True, trigger_px=trigger_px, ts=now_ms(), whole=not sz, tag=tag)
        a.orders[oid] = o
        self._order_hist(a, o, "open")
        a.dirty = True
        return {"oid": oid, "trigger_px": trigger_px}

    def cancel(self, aid: str, oid: int) -> str:
        a = self.account(aid)
        o = a.orders.pop(oid, None)
        if o is None:
            raise DemoError(f"Ордер {oid} не найден")
        self._order_hist(a, o, "canceled", note="отменён пользователем")
        a.dirty = True
        return f"Ордер {oid} отменён"

    def cancel_all(self, aid: str, coin: str | None = None) -> int:
        a = self.account(aid)
        n = 0
        for oid, o in list(a.orders.items()):
            if coin is None or o.coin == coin:
                a.orders.pop(oid)
                self._order_hist(a, o, "canceled", note="отменён пользователем")
                n += 1
        a.dirty = True
        return n

    async def close_position(self, aid: str, coin: str, frac: float = 1.0, reason: str = "закрыта вручную") -> dict:
        a = self.account(aid)
        p = a.positions.get(coin)
        if not p or not p.szi:
            raise DemoError(f"Нет позиции по {coin}")
        mk = self.market(coin)
        sz = abs(p.szi) if frac >= 1 else round_sz(abs(p.szi) * frac, mk.sz_dec)
        return await self.market_order(aid, coin, "A" if p.szi > 0 else "B", sz, reduce_only=True, reason=reason)

    # ------------------------------------------------------------------ события рынка
    def on_trades(self, trades: list) -> None:
        """Лента реальных сделок: лента в GUI + исполнение стоящих лимитных ордеров."""
        resting: dict[str, list] = {}
        for a in self.accounts.values():
            for o in a.orders.values():
                if o.kind == "limit":
                    resting.setdefault(o.coin, []).append((a, o))
        for t in trades:
            coin = t.get("coin")
            if coin in self.feed.watch:
                dq = self.trades.get(coin)
                if dq is None:
                    dq = self.trades[coin] = deque(maxlen=60)
                dq.append((int(t["time"]), float(t["px"]), float(t["sz"]), t["side"]))
            lst = resting.get(coin)
            if not lst:
                continue
            px = float(t["px"])
            for a, o in lst:
                if o.oid not in a.orders:
                    continue
                hit = (o.side == "B" and (px < o.px or (px == o.px and t["side"] == "A"))) or \
                      (o.side == "A" and (px > o.px or (px == o.px and t["side"] == "B")))
                if hit:
                    self._fill_resting(a, o)

    def _fill_resting(self, a: Account, o: Order) -> None:
        rest = o.sz - o.filled
        if o.reduce_only:
            p = a.positions.get(o.coin)
            if not p or (p.szi > 0) == (o.side == "B"):
                a.orders.pop(o.oid, None)
                self._order_hist(a, o, "canceled", note="reduce-only: позиции нет")
                return
            rest = min(rest, abs(p.szi))
        if rest <= 0:
            return
        res = self._apply_fill(a, o.coin, o.side, o.px, rest, MAKER_FEE, o.oid, False, tag=o.tag)
        o.filled += rest
        a.orders.pop(o.oid, None)
        self._order_hist(a, o, "filled", o.px)
        self._attach_tpsl(a, o)
        mk = self.mk.m.get(o.coin)
        self._event(a, "fill", f"Исполнен лимит: {'покупка' if o.side == 'B' else 'продажа'} {rest:g} "
                               f"{mk.display if mk else o.coin} по {o.px:g}", "fill",
                    {"coin": o.coin, "side": o.side, "px": o.px, "sz": rest, "dir": res["dir"]})

    # ------------------------------------------------------------------ тик: триггеры, ликвидации, фандинг
    async def tick_loop(self) -> None:
        last_eq = 0
        last_save = 0.0
        while True:
            await asyncio.sleep(1)
            try:
                coins = {c for a in self.accounts.values() for c in a.positions} | \
                        {o.coin for a in self.accounts.values() for o in a.orders.values()}
                self.feed.need_ctx(coins)
                await self._triggers()
                await self._liquidations()
                self._funding()
                t = time.time()
                if t - last_save > 3:
                    last_save = t
                    for a in self.accounts.values():
                        if a.dirty:
                            self._save(a)
                if t - last_eq >= 60:
                    last_eq = t
                    with self.st.lock:
                        for a in self.accounts.values():
                            self.db.execute("INSERT OR REPLACE INTO demo_equity (acct, ts, equity) VALUES (?,?,?)",
                                            (a.id, int(t // 60) * 60_000, self.summary(a)["account_value"]))
            except Exception:
                log.exception("demo tick")

    def _save(self, a: Account) -> None:
        with self.st.lock:
            self.db.execute("INSERT OR REPLACE INTO demo_state (acct, data, updated_ms) VALUES (?,?,?)",
                            (a.id, a.to_json(), now_ms()))
        a.dirty = False

    async def _triggers(self) -> None:
        for a in list(self.accounts.values()):
            for o in list(a.orders.values()):
                if o.kind not in ("tp", "sl"):
                    continue
                m = self.mark(o.coin)
                if not m:
                    continue
                p = a.positions.get(o.coin)
                if not p or not p.szi:
                    a.orders.pop(o.oid, None)
                    self._order_hist(a, o, "canceled", note="позиции нет")
                    continue
                long_ = p.szi > 0
                fire = (o.kind == "tp" and ((long_ and m >= o.trigger_px) or (not long_ and m <= o.trigger_px))) or \
                       (o.kind == "sl" and ((long_ and m <= o.trigger_px) or (not long_ and m >= o.trigger_px)))
                if not fire:
                    continue
                a.orders.pop(o.oid, None)
                sz = abs(p.szi) if o.whole or not o.sz else min(o.sz, abs(p.szi))
                label = "Тейк-профит" if o.kind == "tp" else "Стоп-лосс"
                try:
                    r = await self.market_order(a.id, o.coin, o.side, sz, reduce_only=True, oid=o.oid,
                                                reason=label, tag=o.tag)
                    self._event(a, o.kind, f"{label} сработал: {self.mk.m[o.coin].display} по {r['avg_px']:g}",
                                "warn" if o.kind == "sl" else "fill")
                except DemoError as ex:
                    self._event(a, "error", f"{label} не исполнен: {ex}", "warn")

    async def _liquidations(self) -> None:
        for a in list(self.accounts.values()):
            if not a.positions:
                continue
            s = self.summary(a)
            cross = [p for p in a.positions.values() if p.cross]
            if cross and s["cross_value"] < s["cross_mm"]:
                for p in cross:
                    await self._liquidate(a, p)
            for p in [p for p in a.positions.values() if not p.cross]:
                m = self.mark(p.coin) or p.entry
                mk = self.mk.m.get(p.coin)
                mm = abs(p.szi) * m * self.mm_rate(mk.max_lev if mk else 20)
                if p.margin + p.szi * (m - p.entry) < mm:
                    await self._liquidate(a, p)

    async def _liquidate(self, a: Account, p: Position) -> None:
        mk = self.mk.m.get(p.coin)
        try:
            await self.market_order(a.id, p.coin, "A" if p.szi > 0 else "B", abs(p.szi), reduce_only=True,
                                    reason="Ликвидация", liq=True, slippage=0.5)
        except DemoError as ex:
            log.warning("liquidation failed %s: %s", p.coin, ex)
            return
        self._event(a, "liq", f"ЛИКВИДАЦИЯ: {mk.display if mk else p.coin}", "liq")

    def _funding(self) -> None:
        hour = int(time.time() // 3600)
        if hour == self._last_funding_hour:
            return
        self._last_funding_hour = hour
        for a in self.accounts.values():
            for p in a.positions.values():
                rate = self.funding_rate(p.coin)
                pay = -p.szi * self.oracle(p.coin) * rate    # лонг платит при положительной ставке
                if p.cross:
                    a.balance += pay
                else:
                    p.margin += pay
                p.funding += pay
                a.dirty = True
                self._ledger(a.id, "funding", p.coin, pay, f"ставка {rate * 100:.4f}%")

    # ------------------------------------------------------------------ представления
    def public_account(self, aid: str) -> dict:
        a = self.account(aid)
        s = self.summary(a)
        pos = []
        for p in a.positions.values():
            m = self.mark(p.coin) or p.entry
            mk = self.mk.m.get(p.coin)
            u = p.szi * (m - p.entry)
            margin = p.margin if not p.cross else abs(p.szi) * m / p.lev
            pos.append({"coin": p.coin, "display": mk.display if mk else p.coin, "szi": p.szi, "entry": p.entry,
                        "mark": m, "value": abs(p.szi) * m, "upnl": u, "roe": u / margin * 100 if margin else 0,
                        "lev": p.lev, "cross": p.cross, "margin": margin, "liq": self.liq_px(a, p, s),
                        "funding": p.funding, "fees": p.fees, "opened_ms": p.opened_ms, "tag": p.tag,
                        "tp": next((o.trigger_px for o in a.orders.values() if o.coin == p.coin and o.kind == "tp"), None),
                        "sl": next((o.trigger_px for o in a.orders.values() if o.coin == p.coin and o.kind == "sl"), None),
                        "sz_dec": mk.sz_dec if mk else 4})
        orders = []
        for o in sorted(a.orders.values(), key=lambda x: -x.ts):
            mk = self.mk.m.get(o.coin)
            orders.append({"oid": o.oid, "coin": o.coin, "display": mk.display if mk else o.coin, "side": o.side,
                           "kind": o.kind, "px": o.px, "sz": o.sz, "filled": o.filled, "trigger_px": o.trigger_px,
                           "reduce_only": o.reduce_only, "tif": o.tif, "ts": o.ts, "whole": o.whole,
                           "value": (o.sz - o.filled) * (o.px or self.mark(o.coin))})
        return {"id": a.id, "name": a.name, "summary": s, "positions": pos, "orders": orders,
                "lev": a.lev, "created_ms": a.created_ms}

    def history(self, aid: str, what: str, limit: int = 300) -> list[dict]:
        tbl = {"fills": "demo_fills", "orders": "demo_orders", "ledger": "demo_ledger", "trades": "demo_trades"}[what]
        col = "closed_ms" if what == "trades" else "ts"
        rows = self.st._rows(f"SELECT * FROM {tbl} WHERE acct=? ORDER BY {col} DESC LIMIT ?", (aid, limit))
        for r in rows:
            mk = self.mk.m.get(r.get("coin") or "")
            r["display"] = mk.display if mk else r.get("coin")
        return rows

    def performance(self, aid: str) -> dict:
        a = self.account(aid)
        s = self.summary(a)
        trades = self.st._rows("SELECT * FROM demo_trades WHERE acct=? ORDER BY closed_ms", (aid,))
        eq = self.st._rows("SELECT ts, equity FROM demo_equity WHERE acct=? ORDER BY ts", (aid,))
        fees = self.st._rows("SELECT COALESCE(SUM(fee),0) f FROM demo_fills WHERE acct=?", (aid,))[0]["f"]
        fund = self.st._rows("SELECT COALESCE(SUM(amount),0) f FROM demo_ledger WHERE acct=? AND kind='funding'",
                             (aid,))[0]["f"]
        wins = [t for t in trades if t["net"] > 0]
        peak, mdd = 0.0, 0.0
        for r in eq:
            peak = max(peak, r["equity"])
            if peak:
                mdd = max(mdd, (peak - r["equity"]) / peak * 100)
        gross_win = sum(t["net"] for t in wins)
        gross_loss = -sum(t["net"] for t in trades if t["net"] <= 0)
        return {"equity": s["account_value"], "deposits": a.deposits, "pnl": s["pnl_total"], "ret_pct": s["ret_pct"],
                "trades": len(trades), "wins": len(wins),
                "winrate": len(wins) / len(trades) * 100 if trades else None,
                "avg_net": sum(t["net"] for t in trades) / len(trades) if trades else None,
                "profit_factor": gross_win / gross_loss if gross_loss > 0 else None,
                "best": max((t["net"] for t in trades), default=None),
                "worst": min((t["net"] for t in trades), default=None),
                "fees": fees, "funding": fund, "max_dd": mdd,
                "curve": [[r["ts"], r["equity"]] for r in eq[-2000:]], "since": a.created_ms}
