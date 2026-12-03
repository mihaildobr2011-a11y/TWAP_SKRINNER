"""Ядро: обнаружение TWAP по ленте сделок, точное исполнение, завершение, намерение трейдера."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field

from .bus import Bus
from .config import Config
from .hl import ZERO_HASH, Info
from .markets import Market, Markets
from .storage import Storage
from .traders import TraderInfo, Traders

log = logging.getLogger("tracker")

SLICE_FILLS_CAP = 2000          # userTwapSliceFills отдаёт не больше
STATUS_MAP = {"finished": "finished", "terminated": "cancelled", "error": "error"}
INTENT_RU = {  # (покупка, продажа)
    "open": ("Открывает лонг", "Открывает шорт"),
    "add": ("Наращивает лонг", "Наращивает шорт"),
    "reduce": ("Сокращает шорт", "Сокращает лонг"),
    "close": ("Закрывает шорт", "Закрывает лонг"),
    "flip": ("Разворот в лонг", "Разворот в шорт"),
}


def now_ms() -> int:
    return int(time.time() * 1000)


def _clamp(x: float, a: float = 0.0, b: float = 1.0) -> float:
    return a if x < a else b if x > b else x


@dataclass
class Twap:
    id: int
    user: str
    coin: str
    side: str
    sz: float
    minutes: int
    start_ms: int
    reduce_only: bool = False
    randomize: bool = False
    stop_px: float = 0.0
    status: str = "active"
    executed_sz: float = 0.0     # наблюдаемое / точное
    executed_ntl: float = 0.0
    est_sz: float = 0.0          # оценка исполненного до начала наблюдения
    first_px: float = 0.0
    end_ms: int = 0
    px_end: float = 0.0
    px_1h: float = 0.0
    px_4h: float = 0.0
    px_24h: float = 0.0
    intent: str = ""
    discovered_ms: int = 0
    last_fill_ms: int = 0
    next_check_ms: int = 0
    check_n: int = 0
    paused: bool = False
    exact: bool = False
    fills: dict = field(default_factory=dict)          # minute -> [sz, ntl]
    recent: deque = field(default_factory=lambda: deque(maxlen=800))   # (tid, ms, px, sz)
    tids: set = field(default_factory=set)
    dirty: bool = True
    dirty_minutes: set = field(default_factory=set)

    @property
    def dur_ms(self) -> int:
        return max(1, self.minutes) * 60_000

    @property
    def end_sched(self) -> int:
        return self.start_ms + self.dur_ms

    def exec_sz(self) -> float:
        return min(self.sz, self.executed_sz + self.est_sz)

    def avg_px(self, fallback: float = 0.0) -> float:
        if self.executed_sz > 0 and self.executed_ntl > 0:
            return self.executed_ntl / self.executed_sz
        return self.first_px or fallback

    def add_fill(self, tid: int, ms: int, px: float, sz: float) -> bool:
        if tid in self.tids:
            return False
        if len(self.recent) == self.recent.maxlen:
            self.tids.discard(self.recent[0][0])
        self.recent.append((tid, ms, px, sz))
        self.tids.add(tid)
        self.executed_sz += sz
        self.executed_ntl += px * sz
        if ms > self.last_fill_ms:
            self.last_fill_ms = ms
        if not self.first_px:
            self.first_px = px
        m = ms // 60000
        b = self.fills.get(m)
        if b is None:
            self.fills[m] = [sz, px * sz]
        else:
            b[0] += sz
            b[1] += px * sz
        self.dirty_minutes.add(m)
        self.dirty = True
        self.paused = False
        self.check_n = 0
        return True

    # --- представления
    def row(self) -> dict:
        return {"id": self.id, "user": self.user, "coin": self.coin, "side": self.side, "sz": self.sz,
                "minutes": self.minutes, "start_ms": self.start_ms, "reduce_only": int(self.reduce_only),
                "randomize": int(self.randomize), "stop_px": self.stop_px or None, "status": self.status,
                "executed_sz": self.exec_sz(), "executed_ntl": self.executed_ntl + self.est_sz * self.avg_px(),
                "est": int(self.est_sz > 0), "first_px": self.first_px, "end_ms": self.end_ms or None,
                "px_end": self.px_end or None, "px_1h": self.px_1h or None, "px_4h": self.px_4h or None,
                "px_24h": self.px_24h or None, "intent": self.intent, "extra": None, "updated_ms": now_ms()}

    @classmethod
    def from_row(cls, r: dict) -> "Twap":
        tw = cls(id=r["id"], user=r["user"], coin=r["coin"], side=r["side"], sz=r["sz"], minutes=r["minutes"],
                 start_ms=r["start_ms"], reduce_only=bool(r["reduce_only"]), randomize=bool(r["randomize"]),
                 stop_px=r["stop_px"] or 0.0, status=r["status"], first_px=r["first_px"] or 0.0,
                 end_ms=r["end_ms"] or 0, px_end=r["px_end"] or 0.0, px_1h=r["px_1h"] or 0.0,
                 px_4h=r["px_4h"] or 0.0, px_24h=r["px_24h"] or 0.0, intent=r["intent"] or "")
        tw.executed_sz = r["executed_sz"] or 0.0
        tw.executed_ntl = r["executed_ntl"] or 0.0
        tw.dirty = False
        return tw

    def public(self, mk: Market | None, now: int, ti: TraderInfo | None = None) -> dict:
        mark = (mk.mark if mk else 0) or self.avg_px()
        avg = self.avg_px(mark)
        ex = self.exec_sz()
        active = self.status == "active"
        rem_sz = max(0.0, self.sz - ex) if active else 0.0
        ex_usd = self.executed_ntl + self.est_sz * avg
        rem_usd = rem_sz * mark
        total_usd = ex_usd + rem_usd if active else ex_usd
        plan_usd = ex_usd + max(0.0, self.sz - ex) * (self.px_end or mark)
        day_vol = mk.day_vol if mk else 0
        rem_min = max(0.0, (self.end_sched - now) / 60000) if active else 0.0
        pace = rem_usd / max(rem_min, 0.5) if active else 0.0
        vol_min = day_vol / 1440 if day_vol else 0
        sgn = 1 if self.side == "B" else -1
        paused_px = False
        if active and self.stop_px and mark:
            paused_px = (self.side == "B" and mark > self.stop_px) or (self.side == "A" and mark < self.stop_px)
        ref_end = self.px_end or mark

        def ret(p):
            return ((p / self.px_end - 1) * 100) if (p and self.px_end) else None

        d = {
            "id": self.id, "user": self.user, "coin": self.coin, "display": mk.display if mk else self.coin,
            "kind": mk.kind if mk else "perp", "side": self.side, "sz": self.sz, "minutes": self.minutes,
            "start_ms": self.start_ms, "end_sched": self.end_sched, "end_ms": self.end_ms,
            "reduce_only": self.reduce_only, "randomize": self.randomize, "stop_px": self.stop_px or None,
            "status": self.status, "exec_sz": ex, "exec_frac": ex / self.sz if self.sz else 0,
            "sched_frac": _clamp((now - self.start_ms) / self.dur_ms), "est": self.est_sz > 0 and not self.exact,
            "avg_px": avg, "mark": mark, "first_px": self.first_px or avg,
            "total_usd": total_usd, "plan_usd": plan_usd, "exec_usd": ex_usd, "rem_usd": rem_usd,
            "pct_vol": total_usd / day_vol * 100 if day_vol else None,
            "rem_pct_vol": rem_usd / day_vol * 100 if day_vol else None,
            "pace": pace, "flow_share": pace / vol_min * 100 if vol_min and active else None,
            "impact": ((mark / (self.first_px or avg) - 1) * 100) if (self.first_px or avg) and mark else None,
            "paused": active and (self.paused or paused_px), "paused_px": paused_px,
            "last_fill_ms": self.last_fill_ms, "intent": self.intent, "intent_ru": INTENT_RU[self.intent][0 if self.side == "B" else 1] if self.intent in INTENT_RU else "",
            "px_end": self.px_end or None, "r_now": ret(mark) if not active else None,
            "r1h": ret(self.px_1h), "r4h": ret(self.px_4h), "r24h": ret(self.px_24h),
            "sgn": sgn,
        }
        if ti is not None and ti.fetched_ms:
            p = ti.positions.get(self.coin)
            d["acct"] = ti.account_value
            d["pos"] = p
        return d


@dataclass
class Pending:
    user: str
    coin: str
    first_ms: int
    last_ms: int = 0
    usd: float = 0.0
    max_slice: float = 0.0
    fills: list = field(default_factory=list)   # (tid, ms, px, sz, side)

    def add(self, side: str, tid: int, ms: int, px: float, sz: float) -> None:
        if len(self.fills) < 5000:
            self.fills.append((tid, ms, px, sz, side))
        usd = px * sz
        self.usd += usd
        self.max_slice = max(self.max_slice, usd)
        self.last_ms = max(self.last_ms, ms)


class Tracker:
    def __init__(self, cfg: Config, info: Info, markets: Markets, traders: Traders, storage: Storage,
                 bus: Bus) -> None:
        self.cfg = cfg
        self.info = info
        self.markets = markets
        self.traders = traders
        self.st = storage
        self.bus = bus
        self.started_ms = now_ms()
        self.twaps: dict[int, Twap] = {}
        self.by_uc: dict[tuple[str, str], list[int]] = {}
        self.pending: dict[tuple[str, str], Pending] = {}
        self.neg: dict[tuple[str, str], tuple[int, int]] = {}   # -> (until_ms, backoff_s)
        self.jobs: dict[str, list] = {}                          # user -> [prio, reasons:set, enq_ms]
        self.need_bs: set[int] = set()
        self.wake = asyncio.Event()
        self.stats = {"slices": 0, "syncs": 0, "discovered": 0, "finished": 0, "sync_errors": 0}
        self.warm = False   # первые минуты после старта — алерты по уже идущим TWAP не шлём

    # ------------------------------------------------------------------ лента сделок
    def on_trades(self, trades: list) -> None:
        now = now_ms()
        mk_on = self.markets.on_trade
        for t in trades:
            try:
                coin = t["coin"]
                px = float(t["px"])
                sz = float(t["sz"])
                ms = int(t["time"])
            except (KeyError, ValueError):
                continue
            mk_on(coin, px, sz, ms)
            if t.get("hash") != ZERO_HASH:
                continue
            users = t.get("users") or []
            if len(users) < 2:
                continue
            side = t.get("side")
            user = (users[0] if side == "B" else users[1]).lower()
            self.stats["slices"] += 1
            self._attribute(user, coin, side, int(t.get("tid") or 0), ms, px, sz, now)

    def _attribute(self, user: str, coin: str, side: str, tid: int, ms: int, px: float, sz: float, now: int) -> None:
        key = (user, coin)
        ids = self.by_uc.get(key)
        if ids:
            cands = [self.twaps[i] for i in ids if self.twaps[i].side == side and self.twaps[i].start_ms <= ms + 2000]
            if cands:
                self._apply(cands, tid, ms, px, sz)
                return
        p = self.pending.get(key)
        if p is None:
            p = Pending(user, coin, ms)
            self.pending[key] = p
        p.add(side, tid, ms, px, sz)
        neg = self.neg.get(key)
        if neg and neg[0] > now:
            return
        self._enqueue(user, p.max_slice * 60 + p.usd, "discover")

    def _apply(self, cands: list[Twap], tid: int, ms: int, px: float, sz: float) -> None:
        mk = self.markets.get(cands[0].coin)
        if len(cands) == 1:
            if cands[0].add_fill(tid, ms, px, sz):
                mk.add_twap(ms, px * sz, cands[0].side)
            return
        # несколько одинаковых TWAP по одной монете — делим пропорционально остатку
        rems = [max(1e-12, c.sz - c.exec_sz()) for c in cands]
        tot = sum(rems)
        added = False
        for c, r in zip(cands, rems):
            added |= c.add_fill(tid, ms, px, sz * r / tot)
        if added:
            mk.add_twap(ms, px * sz, cands[0].side)

    # ------------------------------------------------------------------ очередь синхронизации
    def _enqueue(self, user: str, prio: float, reason: str) -> None:
        j = self.jobs.get(user)
        if j is None:
            self.jobs[user] = [prio, {reason}, now_ms()]
        else:
            j[0] = max(j[0], prio)
            j[1].add(reason)
        self.wake.set()

    async def worker(self, n: int) -> None:
        while True:
            if not self.jobs:
                self.wake.clear()
                await self.wake.wait()
                continue
            now = now_ms()
            user = max(self.jobs, key=lambda u: self.jobs[u][0] * (1 + (now - self.jobs[u][2]) / 60000))
            prio, reasons, _ = self.jobs.pop(user)
            try:
                await self.sync_user(user, reasons)
                self.stats["syncs"] += 1
            except Exception as e:
                self.stats["sync_errors"] += 1
                log.warning("sync %s failed: %s", user, e)
                for key in [k for k in self.pending if k[0] == user]:
                    self._neg(key)

    def _neg(self, key) -> None:
        prev = self.neg.get(key)
        back = 60 if prev is None else min(prev[1] * 4, 3600)
        self.neg[key] = (now_ms() + back * 1000, back)

    # ------------------------------------------------------------------ синхронизация пользователя
    async def sync_user(self, user: str, reasons: set) -> None:
        hist = await self.info.twap_history(user)
        now = now_ms()
        latest: dict[int, dict] = {}
        for e in hist or []:
            tid = e.get("twapId")
            if tid is None:
                continue
            cur = latest.get(tid)
            term = (e.get("status") or {}).get("status") != "activated"
            if cur is None or e.get("time", 0) > cur.get("time", 0) or (
                    e.get("time", 0) == cur.get("time", 0) and term):
                latest[tid] = e
        self.traders.apply_history(user, latest)

        new: list[Twap] = []
        for tid, e in latest.items():
            st = (e.get("status") or {}).get("status")
            s = e.get("state") or {}
            tw = self.twaps.get(tid)
            if st == "activated":
                if tw is None:
                    try:
                        start = int(s["timestamp"])
                        minutes = int(s["minutes"])
                    except (KeyError, ValueError, TypeError):
                        continue
                    if now > start + minutes * 60_000 + 15 * 60_000:
                        continue  # давно должен был закончиться — мусор истории
                    tw = Twap(id=tid, user=user, coin=s["coin"], side=s["side"], sz=float(s["sz"]),
                              minutes=minutes, start_ms=start, reduce_only=bool(s.get("reduceOnly")),
                              randomize=bool(s.get("randomize")),
                              stop_px=float(s["stopPx"]) if s.get("stopPx") else 0.0, discovered_ms=now)
                    self.twaps[tid] = tw
                    self.by_uc.setdefault((user, tw.coin), []).append(tid)
                    new.append(tw)
                elif tw.status == "active":
                    if tw.last_fill_ms < now - 120_000 and now < tw.end_sched:
                        tw.paused = True
            elif st in STATUS_MAP and tw is not None and tw.status == "active":
                self._finalize(tw, STATUS_MAP[st], s, int(e.get("time") or now / 1000) * 1000)

        # слить ожидающие кусочки в новые TWAP
        for key in [k for k in self.pending if k[0] == user]:
            p = self.pending[key]
            ids = self.by_uc.get(key) or []
            tws = [self.twaps[i] for i in ids]
            left = []
            for f in p.fills:
                tid_, ms, px, sz, side = f
                c = [t for t in tws if t.side == side and t.start_ms <= ms + 2000]
                if c:
                    self._apply(c, tid_, ms, px, sz)
                else:
                    left.append(f)
            if left:
                p.fills = left
                p.usd = sum(f[2] * f[3] for f in left)
                self._neg(key)
            else:
                del self.pending[key]
                self.neg.pop(key, None)

        bs_min = self.cfg["bootstrap_min_usd"]
        need_bs = []
        for tw in new:
            self.stats["discovered"] += 1
            mark = self.markets.mark(tw.coin) or tw.first_px
            usd = tw.sz * mark
            if not tw.first_px:
                tw.first_px = mark
            # стартовал до начала наблюдения — часть исполнения не видели
            missed = tw.start_ms < self.started_ms - 45_000
            if missed:
                # сразу — оценка по расписанию (TWAP догоняет график), бутстрап уточнит
                first_obs = min((f[1] for f in tw.recent), default=now)
                tw.est_sz = tw.sz * _clamp((first_obs - tw.start_ms) / tw.dur_ms)
                if usd >= bs_min:
                    need_bs.append(tw)
            else:
                tw.exact = True
        for tid in list(self.need_bs):
            tw = self.twaps.get(tid)
            if tw is None or tw.status != "active":
                self.need_bs.discard(tid)
            elif tw.user == user and tw not in need_bs:
                need_bs.append(tw)
        if need_bs:
            try:
                await self._bootstrap(user, need_bs)
            except Exception as e:
                log.warning("bootstrap %s: %s", user, e)
                for tw in need_bs:
                    if not tw.exact:
                        tw.est_sz = max(0.0, tw.sz * _clamp((now - tw.start_ms) / tw.dur_ms) - tw.executed_sz)

        # позиции трейдера — для крупных
        en_min = self.cfg["enrich_min_usd"]
        act = [t for t in self.twaps.values() if t.user == user and t.status == "active"]
        if any(t.sz * (self.markets.mark(t.coin) or t.first_px) >= en_min for t in act):
            await self.refresh_trader(user)

        for tw in new:
            self.bus.pub("twap_new", tw)

    async def _bootstrap(self, user: str, tws: list[Twap]) -> None:
        data = await self.info.twap_slice_fills(user)
        by: dict[int, list] = {}
        for it in data or []:
            f = it.get("fill") or {}
            tid = it.get("twapId")
            if tid is None:
                continue
            by.setdefault(tid, []).append(f)
        capped = len(data or []) >= SLICE_FILLS_CAP
        for tw in tws:
            fl = by.get(tw.id, [])
            bs_tids = {int(f.get("tid") or 0) for f in fl}
            extra = [r for r in tw.recent if r[0] not in bs_tids]
            tw.executed_sz = tw.executed_ntl = 0.0
            tw.fills.clear()
            tw.recent.clear()
            tw.tids.clear()
            rows = sorted(((int(f.get("tid") or 0), int(f["time"]), float(f["px"]), float(f["sz"])) for f in fl),
                          key=lambda r: r[1])
            first_bs = rows[0][1] if rows else 0
            for r in rows + extra:
                tw.add_fill(*r)
            if rows:
                tw.first_px = rows[0][2]
            if capped and (not rows or first_bs > tw.start_ms + 90_000):
                tw.est_sz = tw.sz * _clamp(((first_bs or now_ms()) - tw.start_ms) / tw.dur_ms)
                tw.exact = False
            else:
                tw.est_sz = 0.0
                tw.exact = True
            tw.dirty_minutes.update(tw.fills.keys())
            self.need_bs.discard(tw.id)

    # ------------------------------------------------------------------ намерение
    @staticmethod
    def _intent_forward(tw: Twap, pos: float) -> str:
        """Что сделает ОСТАВШАЯСЯ часть TWAP с текущей позицией трейдера.
        Опирается на факт (позицию сейчас), а не на реконструкцию прошлого —
        трейдер мог параллельно торговать другими способами."""
        sgn = 1 if tw.side == "B" else -1
        rem = max(0.0, tw.sz - tw.exec_sz())
        eps = max(1e-12, 0.02 * tw.sz)
        if abs(pos) <= eps:
            return "close" if tw.reduce_only else "open"
        if pos * sgn > 0:
            return "add"
        if tw.reduce_only or abs(rem - abs(pos)) <= max(eps, 0.05 * abs(pos)):
            return "close" if rem >= abs(pos) - eps else "reduce"
        if rem < abs(pos):
            return "reduce"
        return "flip"

    async def refresh_trader(self, user: str, max_age_ms: int = 60_000, info: Info | None = None) -> TraderInfo:
        act = [t for t in self.twaps.values() if t.user == user and t.status == "active"]
        dexes = {self.markets.get(t.coin).dex for t in act if self.markets.get(t.coin).kind == "hip3"}
        ti = await self.traders.refresh(user, dexes, max_age_ms, info)
        if ti.fetched_ms:
            for tw in act:
                if self.markets.get(tw.coin).kind == "spot":
                    continue
                pos = (ti.positions.get(tw.coin) or {}).get("szi", 0.0)
                new_int = self._intent_forward(tw, pos)
                if new_int != tw.intent:
                    tw.intent = new_int
                    tw.dirty = True
        return ti

    # ------------------------------------------------------------------ завершение
    def _finalize(self, tw: Twap, status: str, state: dict, end_ms: int) -> None:
        tw.status = status
        try:
            ex_sz = float(state.get("executedSz") or 0)
            ex_ntl = float(state.get("executedNtl") or 0)
            if ex_sz > 0 or status != "finished":
                tw.executed_sz, tw.executed_ntl = ex_sz, ex_ntl
        except (TypeError, ValueError):
            pass
        tw.est_sz = 0.0
        tw.exact = True
        tw.end_ms = min(end_ms, now_ms())
        tw.px_end = self.markets.mark(tw.coin) or tw.avg_px()
        tw.dirty = True
        tw.paused = False
        key = (tw.user, tw.coin)
        ids = self.by_uc.get(key)
        if ids and tw.id in ids:
            ids.remove(tw.id)
            if not ids:
                del self.by_uc[key]
        self.stats["finished"] += 1
        self.bus.pub("twap_end", tw)

    # ------------------------------------------------------------------ сторож
    async def watchdog(self) -> None:
        while True:
            await asyncio.sleep(10)
            now = now_ms()
            if not self.warm and now - self.started_ms > 150_000:
                self.warm = True
            for tw in list(self.twaps.values()):
                if tw.status != "active":
                    continue
                last = max(tw.last_fill_ms, tw.discovered_ms)
                silent = now - last
                overdue = now > tw.end_sched + 45_000
                quiet = silent > (300_000 if tw.randomize else 150_000)
                if (overdue or quiet) and now >= tw.next_check_ms:
                    usd = tw.sz * (self.markets.mark(tw.coin) or tw.first_px)
                    self._enqueue(tw.user, usd * (3 if overdue else 1) + 1e5, "check")
                    tw.check_n += 1
                    tw.next_check_ms = now + min(60_000 * (2 ** min(tw.check_n, 4)), 900_000)
                if now > tw.end_sched + 6 * 3600_000:
                    self._finalize(tw, "finished", {}, tw.end_sched)
            # цены после завершения: 1ч / 4ч / 24ч
            for tw in self.twaps.values():
                if tw.status == "active" or not tw.end_ms:
                    continue
                age = now - tw.end_ms
                if not tw.px_1h and age >= 3600_000:
                    tw.px_1h = self.markets.mark(tw.coin)
                    tw.dirty = True
                if not tw.px_4h and age >= 4 * 3600_000:
                    tw.px_4h = self.markets.mark(tw.coin)
                    tw.dirty = True
                if not tw.px_24h and age >= 24 * 3600_000:
                    tw.px_24h = self.markets.mark(tw.coin)
                    tw.dirty = True
            # чистка
            keep = max(self.cfg["finished_keep_hours"], 25) * 3600_000
            for tid in [i for i, t in self.twaps.items() if t.status != "active" and now - t.end_ms > keep]:
                del self.twaps[tid]
            for key in [k for k, p in self.pending.items() if now - p.last_ms > 3600_000]:
                del self.pending[key]
            for key in [k for k, v in self.neg.items() if v[0] < now - 3 * 3600_000]:
                del self.neg[key]

    async def trader_loop(self) -> None:
        """Периодически освежаем позиции трейдеров крупных активных TWAP."""
        while True:
            await asyncio.sleep(30)
            en_min = self.cfg["enrich_min_usd"]
            users: dict[str, float] = {}
            for tw in self.twaps.values():
                if tw.status == "active":
                    usd = tw.sz * (self.markets.mark(tw.coin) or tw.first_px)
                    if usd >= en_min:
                        users[tw.user] = users.get(tw.user, 0) + usd
            for u in sorted(users, key=lambda x: -users[x])[:12]:
                ti = self.traders.get(u)
                if now_ms() - ti.fetched_ms > 180_000:
                    try:
                        await self.refresh_trader(u, 170_000)
                    except Exception:
                        pass

    async def on_gap(self) -> None:
        """Переподключение WS — возможно пропустили кусочки: перепроверим крупные."""
        bs_min = self.cfg["bootstrap_min_usd"]
        for tw in self.twaps.values():
            if tw.status == "active" and tw.sz * (self.markets.mark(tw.coin) or tw.first_px) >= bs_min:
                self.need_bs.add(tw.id)
                self._enqueue(tw.user, 5e4, "bootstrap")

    # ------------------------------------------------------------------ хранение
    def restore(self) -> None:
        now = now_ms()
        for r in self.st.load_active():
            tw = Twap.from_row(r)
            if now > tw.end_sched + 6 * 3600_000:
                continue
            tw.discovered_ms = now
            for minute, sz, ntl in self.st.load_fills(tw.id):
                tw.fills[minute] = [sz, ntl]
            tw.est_sz = max(0.0, tw.sz * _clamp((now - tw.start_ms) / tw.dur_ms) - tw.executed_sz)
            self.twaps[tw.id] = tw
            self.by_uc.setdefault((tw.user, tw.coin), []).append(tw.id)
            self.need_bs.add(tw.id)
            self._enqueue(tw.user, tw.sz * (tw.first_px or 1), "restore")
        since = now - max(self.cfg["finished_keep_hours"], 25) * 3600_000
        for r in self.st.load_finished_since(since):
            if r["id"] not in self.twaps:
                tw = Twap.from_row(r)
                self.twaps[tw.id] = tw
        log.info("restored %d twaps", len(self.twaps))

    async def persist_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            self.flush()

    def flush(self) -> None:
        rows, fills = [], []
        for tw in self.twaps.values():
            if tw.dirty:
                rows.append(tw.row())
                tw.dirty = False
            if tw.dirty_minutes:
                for m in tw.dirty_minutes:
                    b = tw.fills.get(m)
                    if b:
                        fills.append((tw.id, m, b[0], b[1]))
                tw.dirty_minutes.clear()
        try:
            self.st.upsert_twaps(rows)
            self.st.upsert_fills(fills)
        except Exception:
            log.exception("persist")

    # ------------------------------------------------------------------ выдача
    def active(self) -> list[Twap]:
        return [t for t in self.twaps.values() if t.status == "active"]

    def finished(self, hours: float) -> list[Twap]:
        cut = now_ms() - hours * 3600_000
        return [t for t in self.twaps.values() if t.status != "active" and t.end_ms >= cut]

    def hedge_partner(self, tw: Twap) -> Twap | None:
        """Встречный активный TWAP того же трейдера по тому же активу на другом рынке
        (спот vs перп, перп vs HIP-3) — признак дельта-нейтральной / базисной сделки."""
        base = self.markets.base_asset(tw.coin)
        best = None
        for (u, c), ids in self.by_uc.items():
            if u != tw.user or c == tw.coin or self.markets.base_asset(c) != base:
                continue
            for i in ids:
                o = self.twaps.get(i)
                if o and o.status == "active" and o.side != tw.side:
                    if best is None or abs(o.sz - tw.sz) < abs(best.sz - tw.sz):
                        best = o
        return best

    def public_list(self, tws: list[Twap], now: int) -> list[dict]:
        out = []
        for tw in tws:
            d = tw.public(self.markets.m.get(tw.coin), now, self.traders.t.get(tw.user))
            if tw.status == "active":
                p = self.hedge_partner(tw)
                if p is not None:
                    d["hedge"] = self.markets.get(p.coin).display
            out.append(d)
        # группировка ×N: один трейдер, монета, сторона, размер, длительность, старт в пределах 10 мин
        groups: dict[tuple, list[dict]] = {}
        for d in out:
            k = (d["user"], d["coin"], d["side"], round(d["sz"], 8), d["minutes"], d["status"] == "active")
            groups.setdefault(k, []).append(d)
        for lst in groups.values():
            lst.sort(key=lambda d: d["start_ms"])
            cluster: list[dict] = []
            for d in lst + [None]:
                if d is not None and cluster and d["start_ms"] - cluster[0]["start_ms"] <= 600_000:
                    cluster.append(d)
                    continue
                if cluster:
                    gid = cluster[0]["id"]
                    for c in cluster:
                        c["group"] = gid
                        c["group_n"] = len(cluster)
                cluster = [d] if d is not None else []
        return out

    def coin_summary(self, now: int, active_pub: list[dict]) -> list[dict]:
        agg: dict[str, dict] = {}
        for d in active_pub:
            a = agg.get(d["coin"])
            if a is None:
                mk = self.markets.m.get(d["coin"])
                a = {"coin": d["coin"], "display": d["display"], "kind": d["kind"], "buy_rem": 0.0, "sell_rem": 0.0,
                     "buy_pace": 0.0, "sell_pace": 0.0, "n_buy": 0, "n_sell": 0, "buyers": set(), "sellers": set(),
                     "biggest": 0.0}
                if mk:
                    a.update(mk.public(now))
                agg[d["coin"]] = a
            if d["side"] == "B":
                a["buy_rem"] += d["rem_usd"]
                a["buy_pace"] += d["pace"]
                a["n_buy"] += 1
                a["buyers"].add(d["user"])
            else:
                a["sell_rem"] += d["rem_usd"]
                a["sell_pace"] += d["pace"]
                a["n_sell"] += 1
                a["sellers"].add(d["user"])
            a["biggest"] = max(a["biggest"], d["total_usd"])
        out = []
        for a in agg.values():
            a["net_rem"] = a["buy_rem"] - a["sell_rem"]
            a["net_pace"] = a["buy_pace"] - a["sell_pace"]
            dv = a.get("day_vol") or 0
            a["net_pct_vol"] = a["net_rem"] / dv * 100 if dv else None
            a["gross_pct_vol"] = (a["buy_rem"] + a["sell_rem"]) / dv * 100 if dv else None
            vm = dv / 1440 if dv else 0
            a["net_flow_share"] = a["net_pace"] / vm * 100 if vm else None
            v1h = a.get("vol_1h") or 0
            a["twap_share_1h"] = (a.get("twap_buy_1h", 0) + a.get("twap_sell_1h", 0)) / v1h * 100 if v1h else None
            a["n_buyers"] = len(a.pop("buyers"))
            a["n_sellers"] = len(a.pop("sellers"))
            out.append(a)
        out.sort(key=lambda a: -abs(a["net_rem"]))
        return out
