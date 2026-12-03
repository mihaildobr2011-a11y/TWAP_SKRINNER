"""Предсказатель цены: вероятность роста через 1ч / 4ч / 24ч и диапазон, где с вероятностью ~80% окажется цена.

Модель — градиентный бустинг деревьев (LightGBM), обученный на ~7 месяцах часовых свечей и фандинга
ликвидных перпов Hyperliquid (tools/train_predictor.py). Здесь — только применение: деревья читаются из
twapscan/model/predictor.json и считаются на чистом Python, внешние библиотеки не нужны.

Честность:
  * вероятности откалиброваны: «60%» значит, что на проверке такие прогнозы сбывались примерно в 60% случаев;
  * точность на истории посчитана на периоде, которого модель не видела при обучении;
  * каждый прогноз программы записывается и через 1/4/24 часа проверяется — видна живая точность.
Это инструмент анализа, а не инвестиционная рекомендация.
"""
from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import os
import threading
import time

from .bus import Bus
from .config import Config
from .hl import Info, RateLimiter
from .markets import Markets
from .predict_features import (COIN_FEATURES, FEATURES, H_MS, MIN_CANDLES, _IDX, coin_features,
                               context_features, fill_gaps)
from .storage import Storage

log = logging.getLogger("predict")

MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model", "predictor.json")
KEEP_CANDLES = MIN_CANDLES + 60
KEEP_FUNDING_H = 180
UPDATE_DELAY_S = 75          # после закрытия часа: ждём, пока биржа начислит фандинг

SCHEMA = """
CREATE TABLE IF NOT EXISTS pred_candles (coin TEXT, t INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL,
  PRIMARY KEY (coin, t));
CREATE TABLE IF NOT EXISTS pred_funding (coin TEXT, t INTEGER, rate REAL, PRIMARY KEY (coin, t));
CREATE TABLE IF NOT EXISTS pred_log (
  ts INTEGER, coin TEXT, h INTEGER, p_up REAL, px0 REAL, lo REAL, hi REAL,
  px1 REAL, hit INTEGER, in_range INTEGER, resolved INTEGER DEFAULT 0,
  p_rel REAL, hit_rel INTEGER,
  PRIMARY KEY (ts, coin, h));
CREATE INDEX IF NOT EXISTS pred_log_open ON pred_log(resolved, ts);
"""


class ChainLimiter:
    """Свой бюджет предсказателя поверх общего лимитера программы — фоновой очереди TWAP он не мешает."""

    def __init__(self, own: RateLimiter, main: RateLimiter) -> None:
        self.own, self.main = own, main
        self.per_min = own.per_min

    async def acquire(self, w: int) -> None:
        await self.own.acquire(w)
        await self.main.acquire(w)

    def penalize(self) -> None:
        self.own.penalize()
        self.main.penalize()

    def used_last_min(self) -> int:
        return self.own.used_last_min()


class Model:
    """Две модели на горизонт (рост цены / сильнее рынка) + логистическая калибровка без свободного члена."""

    def __init__(self, path: str = MODEL_PATH) -> None:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("features") != FEATURES or d.get("version") != 2:
            raise ValueError("модель обучена на другом наборе признаков — переобучите tools/train_predictor.py")
        self.meta = {k: v for k, v in d.items() if k != "horizons"}
        self.h: dict[int, dict] = {int(k): v for k, v in d["horizons"].items()}

    @staticmethod
    def _raw(trees: list, x: list[float]) -> float:
        s = 0.0
        for nodes in trees:
            k = 0
            while True:
                n = nodes[k]
                if n[0] < 0:
                    s += n[1]
                    break
                k = n[2] if x[n[0]] <= n[1] else n[3]
        return s

    @staticmethod
    def _sig(z: float) -> float:
        return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))

    def predict(self, h: int, x: list[float]) -> tuple[float, float]:
        """(вероятность роста цены, вероятность, что монета будет сильнее рынка)."""
        m = self.h[h]
        sa = self._raw(m["trees_abs"], x) - m["off_abs"]
        sr = self._raw(m["trees_rel"], x) - m["off_rel"]
        cu = m["coef_up"]
        return self._sig(cu[0] * sa + cu[1] * sr), self._sig(m["coef_rel"] * sr)

    def range(self, h: int, px: float, sig: float) -> tuple[float, float]:
        qlo, qhi = self.h[h]["report"]["range_q"]
        s = sig * math.sqrt(h)
        return px * math.exp(qlo * s), px * math.exp(qhi * s)

    def reliability(self, h: int, p: float, key: str = "buckets") -> dict | None:
        """Как часто на проверке сбывались прогнозы с такой же уверенностью."""
        conf = max(p, 1 - p)
        bs = self.h[h]["report"].get(key) or []
        for b in bs:
            if b["lo"] <= conf < b["hi"]:
                return b
        if bs and conf >= bs[-1]["hi"]:
            return bs[-1]
        return None

    def public(self) -> dict:
        return {**self.meta, "horizons": {h: v["report"] for h, v in self.h.items()}}


class Predictor:
    def __init__(self, cfg: Config, info_main: Info, markets: Markets, storage: Storage, bus: Bus,
                 tracker=None) -> None:
        self.cfg = cfg
        self.mk = markets
        self.bus = bus
        self.tr = tracker
        self.db = storage.db
        self.lock: threading.Lock = storage.lock
        with self.lock:
            self.db.executescript(SCHEMA)
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(pred_log)")}
            for col, typ in (("p_rel", "REAL"), ("hit_rel", "INTEGER")):
                if col not in cols:
                    self.db.execute(f"ALTER TABLE pred_log ADD COLUMN {col} {typ}")
        budget = int(self.c.get("api_per_min", 600))
        self.lim = ChainLimiter(RateLimiter(budget), info_main.lim)
        self.info = Info(info_main.s, self.lim)
        self.model: Model | None = None
        self.error = ""
        try:
            self.model = Model()
            log.info("модель прогноза загружена: горизонты %s, деревьев %s", sorted(self.model.h),
                     [len(v["trees_abs"]) + len(v["trees_rel"]) for v in self.model.h.values()])
        except FileNotFoundError:
            self.error = "файл модели не найден (twapscan/model/predictor.json)"
        except Exception as e:
            self.error = f"модель не загрузилась: {e}"
        if self.error:
            log.warning("прогноз выключен: %s", self.error)
        self.candles: dict[str, list[dict]] = {}
        self.funding: dict[str, dict[int, float]] = {}
        self.rows: list[dict] = []
        self.ts = 0                   # закрытие часа, на которое сделан текущий прогноз
        self.updated = 0.0
        self.progress = {"done": 0, "total": 0, "stage": "ожидание рынков"}
        self.live: dict = {}
        self.next_at = 0
        self._load_cache()

    @property
    def c(self) -> dict:
        return self.cfg.get("predictor") or {}

    # ------------------------------------------------------------------ кэш свечей и фандинга
    def _load_cache(self) -> None:
        with self.lock:
            for coin, t, o, h, l, c, v in self.db.execute(
                    "SELECT coin, t, o, h, l, c, v FROM pred_candles ORDER BY coin, t"):
                self.candles.setdefault(coin, []).append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": v})
            for coin, t, rate in self.db.execute("SELECT coin, t, rate FROM pred_funding"):
                self.funding.setdefault(coin, {})[t] = rate

    def _save(self, coin: str, new_candles: list[dict], new_funding: dict[int, float]) -> None:
        cut_c = self.candles[coin][0]["t"] if self.candles.get(coin) else 0
        cut_f = int(time.time() * 1000) - KEEP_FUNDING_H * H_MS
        with self.lock:
            self.db.execute("BEGIN")
            self.db.executemany("INSERT OR REPLACE INTO pred_candles VALUES (?,?,?,?,?,?,?)",
                                [(coin, c["t"], c["o"], c["h"], c["l"], c["c"], c["v"]) for c in new_candles])
            self.db.executemany("INSERT OR REPLACE INTO pred_funding VALUES (?,?,?)",
                                [(coin, t, r) for t, r in new_funding.items()])
            self.db.execute("DELETE FROM pred_candles WHERE coin=? AND t<?", (coin, cut_c))
            self.db.execute("DELETE FROM pred_funding WHERE coin=? AND t<?", (coin, cut_f))
            self.db.execute("COMMIT")

    # ------------------------------------------------------------------ загрузка с биржи
    def universe(self) -> list[str]:
        n = int(self.c.get("coins", 80))
        min_vol = float(self.c.get("min_day_vol", 2_000_000))
        perps = sorted((m for m in self.mk.m.values() if m.kind == "perp" and m.day_vol >= min_vol),
                       key=lambda m: -m.day_vol)
        coins = [m.coin for m in perps[:n]]
        if "BTC" in self.mk.m and "BTC" not in coins:
            coins.insert(0, "BTC")
        return coins

    async def _fetch(self, coin: str, now: int) -> bool:
        have = self.candles.get(coin) or []
        closed_to = now // H_MS * H_MS            # свечи, открытые до этого времени, уже закрыты
        fd0 = self.funding.get(coin) or {}
        if len(have) >= MIN_CANDLES and have[-1]["t"] + H_MS == closed_to and fd0 and max(fd0) >= closed_to:
            return True                            # в кэше уже всё свежее (перезапуск внутри часа)
        start = have[-1]["t"] - 2 * H_MS if have else closed_to - (KEEP_CANDLES + 4) * H_MS
        start = max(start, closed_to - (KEEP_CANDLES + 4) * H_MS)
        n_exp = (closed_to - start) // H_MS + 1
        await self.lim.acquire(n_exp // 60)        # доп. вес candleSnapshot: +1 за каждые 60 свечей
        cs = await self.info.candles(coin, "1h", start, now)
        got = {}
        for c in cs or []:
            if c["t"] + H_MS <= now:
                got[c["t"]] = {"t": c["t"], "o": float(c["o"]), "h": float(c["h"]), "l": float(c["l"]),
                               "c": float(c["c"]), "v": float(c["v"])}
        merged = {c["t"]: c for c in have}
        merged.update(got)
        rows = fill_gaps([merged[t] for t in sorted(merged)])[-KEEP_CANDLES:]
        self.candles[coin] = rows
        fd = self.funding.setdefault(coin, {})
        f_start = max(fd) + 1 if fd else now - KEEP_FUNDING_H * H_MS
        f_start = max(f_start, now - KEEP_FUNDING_H * H_MS)
        new_f: dict[int, float] = {}
        n_f = (now - f_start) // H_MS + 1
        await self.lim.acquire(n_f // 20)          # доп. вес fundingHistory: +1 за каждые 20 записей
        fr = await self.info.post({"type": "fundingHistory", "coin": coin, "startTime": f_start})
        for r in fr or []:
            new_f[int(r["time"])] = float(r["fundingRate"])
        fd.update(new_f)
        cut = now - KEEP_FUNDING_H * H_MS
        for t in [t for t in fd if t < cut]:
            del fd[t]
        self._save(coin, list(got.values()), new_f)
        return len(rows) >= MIN_CANDLES and rows[-1]["t"] + H_MS == closed_to

    # ------------------------------------------------------------------ расчёт
    def compute(self, now: int) -> None:
        closed_to = now // H_MS * H_MS
        base: dict[str, list[float]] = {}
        for coin, cs in self.candles.items():
            if len(cs) < MIN_CANDLES or cs[-1]["t"] + H_MS != closed_to:
                continue
            rows = coin_features(cs, self.funding.get(coin), start=len(cs) - 1)
            if rows[-1] is not None:
                base[coin] = rows[-1]
        uni = set(self.universe())
        if self.model is None or len(base) < max(10, 0.8 * len(uni)):
            # без большинства монет «рынок» для сравнения посчитан неверно — лучше не давать прогноз
            log.info("прогноз отложен: свежие данные есть по %d монетам из %d", len(base), len(uni))
            return
        ctx = context_features(base)
        out = []
        log_rows = []
        for coin, r in base.items():
            if coin not in uni:
                continue
            x = r + ctx[coin]
            px0 = self.candles[coin][-1]["c"]
            sig = math.exp(r[_IDX["lsig168"]])
            mk = self.mk.m.get(coin)
            row = {"coin": coin, "display": mk.display if mk else coin, "px0": px0, "ts": closed_to,
                   "day_vol": mk.day_vol if mk else 0.0, "funding": mk.funding if mk else 0.0,
                   "sig_h": sig * 100, "h": {},
                   "why": self._why(r, ctx[coin])}
            for h in sorted(self.model.h):
                p, p_rel = self.model.predict(h, x)
                lo, hi = self.model.range(h, px0, sig)
                rel = self.model.reliability(h, p)
                rel2 = self.model.reliability(h, p_rel, "rel_buckets")
                row["h"][h] = {"p_up": p, "p_rel": p_rel, "lo": lo, "hi": hi, "target_ts": closed_to + h * H_MS,
                               "rel_acc": rel["acc"] if rel else None, "rel_n": rel["n"] if rel else 0,
                               "rel2_acc": rel2["acc"] if rel2 else None}
                log_rows.append((closed_to, coin, h, p, p_rel, px0, lo, hi))
            out.append(row)
        with self.lock:
            self.db.executemany("INSERT OR IGNORE INTO pred_log (ts, coin, h, p_up, p_rel, px0, lo, hi) VALUES (?,?,?,?,?,?,?,?)",
                                log_rows)
        self.rows = out
        self.ts = closed_to
        self.updated = time.time()
        self._resolve(now)
        self.live = self.live_stats()
        self.bus.pub("predictions", {"ts": closed_to, "n": len(out)})
        log.info("прогноз на %s: %d монет", time.strftime("%H:%M", time.localtime(closed_to / 1000)), len(out))

    @staticmethod
    def _why(r: list[float], ctx: list[float]) -> list[str]:
        """Короткое человеческое описание ситуации (для карточки монеты; не объяснение модели)."""
        g = lambda n: r[_IDX[n]]
        out = []
        if g("r24") > 1.5:
            out.append("сильный рост за сутки")
        elif g("r24") < -1.5:
            out.append("сильное падение за сутки")
        if g("rsi14") > 0.75:
            out.append("перекупленность (RSI)")
        elif g("rsi14") < 0.25:
            out.append("перепроданность (RSI)")
        if g("vz1") > 1.2:
            out.append("всплеск объёма")
        if g("vr24") > 0.4:
            out.append("волатильность выше обычной")
        elif g("vr24") < -0.4:
            out.append("рынок затих")
        if g("f_now") > 0.3:
            out.append("высокий фандинг (лонги платят)")
        elif g("f_now") < -0.3:
            out.append("отрицательный фандинг (шорты платят)")
        if g("pos168") > 0.95:
            out.append("у недельного максимума")
        elif g("pos168") < 0.05:
            out.append("у недельного минимума")
        xs24 = ctx[CTX_FEATURES_IDX["xs_r24"]]
        if xs24 > 0.9:
            out.append("сильнее рынка")
        elif xs24 < 0.1:
            out.append("слабее рынка")
        return out

    def _resolve(self, now: int) -> None:
        """Проверка прошлых прогнозов по цене закрытия часа, на который был прогноз.

        «Сильнее рынка» проверяется так же, как при обучении: доходность монеты против медианы
        доходностей всех монет из того же прогноза."""
        with self.lock:
            rows = self.db.execute("SELECT ts, coin, h, p_up, p_rel, px0, lo, hi FROM pred_log "
                                   "WHERE resolved=0 AND ts+h*3600000<=?", (now // H_MS * H_MS,)).fetchall()
        groups: dict[tuple[int, int], list] = {}
        for r in rows:
            groups.setdefault((r[0], r[2]), []).append(r)
        upd = []
        for (ts, h), grp in groups.items():
            target = ts + h * H_MS
            done = []
            for _, coin, _, p_up, p_rel, px0, lo, hi in grp:
                cs = self.candles.get(coin) or []
                px1 = next((c["c"] for c in reversed(cs) if c["t"] + H_MS == target), None)
                if px1 is None:
                    if now - target > 48 * H_MS:
                        upd.append((None, None, None, None, 2, ts, coin, h))   # проверить нечем — исключаем
                    continue
                done.append((coin, p_up, p_rel, px0, px1, lo, hi))
            rets = sorted(math.log(px1 / px0) for _, _, _, px0, px1, _, _ in done if px0 > 0 and px1 > 0)
            med = None
            if len(rets) >= 5:
                k = len(rets) // 2
                med = rets[k] if len(rets) % 2 else (rets[k - 1] + rets[k]) / 2
            for coin, p_up, p_rel, px0, px1, lo, hi in done:
                hit = None if px1 == px0 else int((px1 > px0) == (p_up >= 0.5))
                hit_rel = None
                if med is not None and p_rel is not None and px0 > 0 and px1 > 0:
                    d = math.log(px1 / px0) - med
                    hit_rel = None if d == 0 else int((d > 0) == (p_rel >= 0.5))
                upd.append((px1, hit, hit_rel, int(lo <= px1 <= hi), 1, ts, coin, h))
        if upd:
            with self.lock:
                self.db.executemany("UPDATE pred_log SET px1=?, hit=?, hit_rel=?, in_range=?, resolved=? "
                                    "WHERE ts=? AND coin=? AND h=?", upd)

    def live_stats(self, days: float = 30) -> dict:
        cut = int(time.time() * 1000) - int(days * 86400_000)
        out = {}
        with self.lock:
            rows = self.db.execute("SELECT h, p_up, hit, in_range, hit_rel FROM pred_log WHERE resolved=1 AND ts>=?",
                                   (cut,)).fetchall()
            pending = self.db.execute("SELECT h, COUNT(*) FROM pred_log WHERE resolved=0 GROUP BY h").fetchall()
        pend = dict(pending)
        for h in (self.model.h if self.model else {}):
            rs = [r for r in rows if r[0] == h]
            dirn = [r for r in rs if r[2] is not None]
            strong = [r for r in dirn if max(r[1], 1 - r[1]) >= 0.55]
            rel = [r[4] for r in rs if r[4] is not None]
            out[h] = {"n": len(dirn), "pending": pend.get(h, 0),
                      "acc": sum(r[2] for r in dirn) / len(dirn) if dirn else None,
                      "n_strong": len(strong),
                      "acc_strong": sum(r[2] for r in strong) / len(strong) if strong else None,
                      "brier": sum((r[1] - r[2]) ** 2 for r in dirn) / len(dirn) if dirn else None,
                      "rel_n": len(rel), "rel_acc": sum(rel) / len(rel) if rel else None,
                      "range_n": len(rs), "range_cover": sum(r[3] or 0 for r in rs) / len(rs) if rs else None}
        return out

    # ------------------------------------------------------------------ цикл
    async def loop(self) -> None:
        if self.model is None or not self.c.get("enabled", True):
            self.progress["stage"] = "выключен" if self.model else self.error
            return
        await self.mk.ready.wait()
        self.compute(int(time.time() * 1000))     # кэш свежий (перезапуск внутри часа) — прогноз сразу
        first = not self.rows
        while True:
            now = int(time.time() * 1000)
            try:
                await self._refresh(now, first)
                self.compute(int(time.time() * 1000))
                first = False
            except Exception:
                log.exception("predictor")
            # следующий час + задержка на начисление фандинга
            nxt = (int(time.time() * 1000) // H_MS + 1) * H_MS + UPDATE_DELAY_S * 1000
            self.next_at = nxt
            self.progress["stage"] = "готово"
            await asyncio.sleep(max(5.0, (nxt - time.time() * 1000) / 1000))

    async def _refresh(self, now: int, first: bool) -> None:
        coins = self.universe()
        # свежие кэши — первыми, чтобы прогноз появился как можно раньше
        coins.sort(key=lambda c: -(self.candles[c][-1]["t"] if self.candles.get(c) else 0))
        self.progress = {"done": 0, "total": len(coins), "stage": "загрузка истории" if first else "обновление"}
        sem = asyncio.Semaphore(3)

        async def one(coin: str) -> None:
            async with sem:
                for attempt in range(3):
                    try:
                        await self._fetch(coin, int(time.time() * 1000))
                        break
                    except Exception as e:
                        log.warning("прогноз: %s не загрузился (%s)", coin, e)
                        await asyncio.sleep(3 + attempt * 5)
                self.progress["done"] += 1

        await asyncio.gather(*(one(c) for c in coins))

    # ------------------------------------------------------------------ для GUI
    def public(self) -> dict:
        now = int(time.time() * 1000)
        rows = []
        flow = {}
        if self.tr is not None:
            try:
                for a in self.tr.coin_summary(now, self.tr.public_list(self.tr.active(), now)):
                    b = self.mk.base_asset(a["coin"])
                    f = flow.setdefault(b, [0.0, 0.0])
                    f[0] += a["buy_rem"]
                    f[1] += a["sell_rem"]
            except Exception:
                log.exception("twap flow for predictor")
        for r in self.rows:
            mk = self.mk.m.get(r["coin"])
            mark = (mk.mark if mk else 0) or r["px0"]
            f = flow.get(r["coin"], [0.0, 0.0])
            rows.append({**r, "mark": mark, "chg_since": (mark / r["px0"] - 1) * 100 if r["px0"] else 0.0,
                         "twap_buy": f[0], "twap_sell": f[1]})
        nxt = self.next_at or ((now // H_MS) + 1) * H_MS + UPDATE_DELAY_S * 1000
        return {"ready": bool(self.rows), "error": self.error, "enabled": bool(self.c.get("enabled", True)),
                "progress": self.progress, "ts": self.ts, "updated": self.updated, "next": nxt,
                "model": self.model.public() if self.model else None, "live": self.live, "rows": rows}

    def coin_history(self, coin: str, limit: int = 200) -> list[dict]:
        with self.lock:
            cur = self.db.execute("SELECT ts, h, p_up, p_rel, px0, lo, hi, px1, hit, hit_rel, in_range, resolved FROM pred_log "
                                  "WHERE coin=? ORDER BY ts DESC, h LIMIT ?", (coin, limit))
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]


CTX_FEATURES_IDX = {n: i for i, n in enumerate(FEATURES[len(COIN_FEATURES):])}
