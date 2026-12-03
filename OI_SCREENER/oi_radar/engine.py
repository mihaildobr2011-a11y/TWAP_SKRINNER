"""Аналитика открытого интереса и сигналы.

OI считаем в КОНТРАКТАХ (монетах), а не в долларах — иначе рост цены сам по себе
«раздувал» бы OI. Изменения сравниваем с нормой самой монеты (z-score за 24 часа).

Режимы (окно 15 мин):
  OI↑ цена↑ — открываются лонги;   OI↑ цена↓ — открываются шорты;
  OI↓ цена↑ — закрываются шорты (шорт-сквиз);   OI↓ цена↓ — закрываются лонги (ликвидации).

Сигналы:
  trend   — резкий рост OI + движение цены: новые деньги заходят по тренду → в сторону цены;
  flush   — резкое падение OI + обвал цены: каскад ликвидаций лонгов выдохся → отскок вверх;
  squeeze — резкое падение OI + рывок цены вверх: шорт-сквиз выдохся → откат вниз;
  crowded — OI на суточном максимуме + перегретый фандинг + цена стоит → против толпы.
Каждый сигнал имеет вход/стоп/тейк/срок и проверяется рынком. Не инвестиционная рекомендация.
"""
from __future__ import annotations

import bisect
import math
import time

import numpy as np

from .store import Settings, Store

WINDOWS = (5, 15, 60, 240, 1440)
KEEP_MIN = 2880                      # 2 суток в памяти
KIND_RU = {"trend": "Тренд по OI", "flush": "Ликвидации лонгов", "squeeze": "Шорт-сквиз", "crowded": "Перегрев"}
EXPIRE_MIN = {"trend": 240, "flush": 120, "squeeze": 120, "crowded": 360}


def now_ms() -> int:
    return int(time.time() * 1000)


class Series:
    __slots__ = ("m", "oi", "px", "f", "vol")

    def __init__(self) -> None:
        self.m: list[int] = []
        self.oi: list[float] = []
        self.px: list[float] = []
        self.f: list[float] = []
        self.vol = 0.0

    def put(self, minute: int, oi: float, px: float, f: float) -> None:
        if self.m and self.m[-1] == minute:
            self.oi[-1], self.px[-1], self.f[-1] = oi, px, f
            return
        if self.m and minute < self.m[-1]:
            return
        self.m.append(minute)
        self.oi.append(oi)
        self.px.append(px)
        self.f.append(f)
        if len(self.m) > KEEP_MIN + 120:
            cut = len(self.m) - KEEP_MIN
            del self.m[:cut], self.oi[:cut], self.px[:cut], self.f[:cut]

    def idx_at(self, minute: int, tol: int = 3) -> int | None:
        i = bisect.bisect_right(self.m, minute) - 1
        if i >= 0 and minute - self.m[i] <= tol:
            return i
        return None


class Engine:
    def __init__(self, settings: Settings, store: Store) -> None:
        self.cfg = settings
        self.st = store
        self.s: dict[str, Series] = {}
        self.info: dict[str, dict] = {}            # последние «живые» значения по монете
        self.stats_cache: dict[str, tuple] = {}    # coin -> (minute, std15, mean15, sigma_h, n)
        self.open: dict[str, dict] = {}
        self.cooldown: dict[tuple, int] = {}
        self.first_minute = None
        self._dirty_minutes: dict[str, int] = {}
        for s in store.signals(300, "open"):
            self.open[s["coin"]] = s
        since = int(time.time() // 60) - KEEP_MIN
        for coin, minute, oi, px, f, vol in store.load_since(since):
            ser = self.s.get(coin)
            if ser is None:
                ser = self.s[coin] = Series()
            ser.put(minute, oi, px, f)
            ser.vol = vol or 0.0

    # ------------------------------------------------------------------ данные
    def ingest(self, snap: list[dict]) -> dict:
        """snap — список рынков с текущими значениями. Возвращает строки таблицы, новые/закрытые сигналы."""
        t = time.time()
        minute = int(t // 60)
        save = []
        for r in snap:
            c = r["coin"]
            ser = self.s.get(c)
            if ser is None:
                ser = self.s[c] = Series()
            ser.put(minute, r["oi"], r["px"], r["funding"])
            ser.vol = r["vol"]
            self.info[c] = r
            save.append((c, minute, r["oi"], r["px"], r["funding"], r["vol"]))
        self.st.save_minutes(save)
        rows = [m for m in (self._metrics(r, minute) for r in snap) if m]
        new = self._signals(rows)
        closed = self._track(rows)
        return {"rows": rows, "new": new, "closed": closed, "totals": self._totals(rows), "minute": minute}

    def _stats(self, coin: str, ser: Series, minute: int) -> tuple:
        """σ 15-минутных изменений OI за сутки и часовая волатильность цены (кэш 5 мин)."""
        hit = self.stats_cache.get(coin)
        if hit and minute - hit[0] < 5:
            return hit
        m = np.asarray(ser.m[-1500:], dtype=np.int64)
        oi = np.asarray(ser.oi[-1500:], dtype=float)
        px = np.asarray(ser.px[-1500:], dtype=float)
        std15 = mean15 = sigma_h = None
        n = 0
        if len(m) >= 40:
            j = np.searchsorted(m, m - 15, side="right") - 1
            ok = (j >= 0) & ((m - 15) - m[np.clip(j, 0, None)] <= 2) & (oi[np.clip(j, 0, None)] > 0)
            ch = oi[ok] / oi[j[ok]] - 1
            n = int(ch.size)
            if n >= 30:
                std15 = float(np.std(ch))
                mean15 = float(np.mean(ch))
            cons = (np.diff(m) == 1) & (px[:-1] > 0)
            if cons.sum() >= 30:
                r = np.diff(np.log(px))[cons]
                sigma_h = float(np.std(r) * math.sqrt(60))
        res = (minute, std15, mean15, sigma_h, n)
        self.stats_cache[coin] = res
        return res

    def _metrics(self, r: dict, minute: int) -> dict | None:
        c = r["coin"]
        ser = self.s[c]
        d = {"coin": c, "display": (c.split(":", 1)[1] + " · " + r["dex"]) if r["dex"] else c, "dex": r["dex"],
             "px": r["px"], "oi": r["oi"], "oi_usd": r["oi"] * r["px"], "vol": r["vol"], "funding": r["funding"],
             "apr": r["funding"] * 24 * 365 * 100, "max_lev": r["max_lev"],
             "chg24": (r["px"] / r["prev"] - 1) * 100 if r["prev"] else None}
        d["oi_vol"] = d["oi_usd"] / r["vol"] if r["vol"] else None
        for w in WINDOWS:
            i = ser.idx_at(minute - w)
            if i is not None and ser.oi[i] > 0 and ser.px[i] > 0:
                d[f"doi{w}"] = (r["oi"] / ser.oi[i] - 1) * 100
                d[f"dpx{w}"] = (r["px"] / ser.px[i] - 1) * 100
                d[f"doiusd{w}"] = r["oi"] * r["px"] - ser.oi[i] * ser.px[i]
            else:
                d[f"doi{w}"] = d[f"dpx{w}"] = d[f"doiusd{w}"] = None
        _, std15, mean15, sigma_h, n = self._stats(c, ser, minute)
        d["std15"] = std15 * 100 if std15 else None
        d["z15"] = ((d["doi15"] / 100 - (mean15 or 0)) / std15) if (std15 and d["doi15"] is not None) else None
        d["sigma_h"] = sigma_h
        # суточный максимум OI
        k = bisect.bisect_left(ser.m, minute - 1440)
        hi = max(ser.oi[k:]) if ser.oi[k:] else r["oi"]
        lo = min(ser.oi[k:]) if ser.oi[k:] else r["oi"]
        d["oi_hi24"] = hi
        d["oi_pos24"] = (r["oi"] - lo) / (hi - lo) * 100 if hi > lo else None   # где OI в суточном диапазоне
        # непрерывная история от текущей минуты назад (разрывы > 3 мин, когда программа не работала, обрывают её)
        cont = 0
        for i in range(len(ser.m) - 1, 0, -1):
            if ser.m[i] - ser.m[i - 1] > 3:
                break
            cont = minute - ser.m[i - 1]
        d["hist_min"] = cont
        d["regime"], d["regime_ru"] = self._regime(d)
        return d

    @staticmethod
    def _regime(d: dict) -> tuple[str, str]:
        doi, dpx = d.get("doi15"), d.get("dpx15")
        if doi is None or dpx is None:
            return "na", "копим историю"
        th_oi = max(0.3, (d.get("std15") or 0.3) * 1.0)
        if abs(doi) < th_oi or abs(dpx) < 0.15:
            return "flat", "нейтрально"
        if doi > 0 and dpx > 0:
            return "long_in", "лонги заходят"
        if doi > 0 and dpx < 0:
            return "short_in", "шорты заходят"
        if doi < 0 and dpx > 0:
            return "short_out", "шорты закрываются"
        return "long_out", "лонги закрываются"

    def _totals(self, rows: list[dict]) -> dict:
        tot = sum(r["oi_usd"] for r in rows)
        d1h = sum(r["doiusd60"] for r in rows if r.get("doiusd60") is not None)
        d15 = sum(r["doiusd15"] for r in rows if r.get("doiusd15") is not None)
        have = sum(1 for r in rows if r.get("doi15") is not None)
        return {"oi_usd": tot, "d1h": d1h, "d15": d15, "markets": len(rows), "with_hist": have,
                "regimes": {k: sum(1 for r in rows if r["regime"] == k)
                            for k in ("long_in", "short_in", "short_out", "long_out")}}

    # ------------------------------------------------------------------ сигналы
    def _signals(self, rows: list[dict]) -> list[dict]:
        cfg = self.cfg["signals"]
        out = []
        now = now_ms()
        for d in rows:
            if d["vol"] < self.cfg["min_vol"] or d["doi15"] is None or d["coin"] in self.open:
                continue
            cand = self._candidate(d, cfg)
            if not cand:
                continue
            kind, side, score, why = cand
            if self.cooldown.get((d["coin"], kind), 0) > now:
                continue
            s = self._open(d, kind, side, score, why, cfg)
            self.cooldown[(d["coin"], kind)] = now + int(cfg["cooldown_min"] * 60_000)
            out.append(s)
        return out

    def _candidate(self, d: dict, cfg: dict):
        doi, dpx, z = d["doi15"], d["dpx15"], d["z15"]
        std = d["std15"]
        oi_th = max(cfg["oi_min_pct"], cfg["z_min"] * std) if std else cfg["oi_min_pct"] * 1.5
        z_txt = f" ({z:.1f}σ)" if z is not None else ""
        d60 = d.get("doi60")
        crowd_long = d["funding"] >= cfg["crowded_funding"]
        crowd_short = d["funding"] <= -cfg["crowded_funding"]
        # 1) тренд: новые деньги по направлению цены
        if cfg.get("trend", True) and doi >= oi_th and abs(dpx) >= cfg["px_trend_pct"]:
            side = "B" if dpx > 0 else "A"
            score = 50 + min(25, (doi / oi_th - 1) * 25) + min(15, (abs(dpx) / cfg["px_trend_pct"] - 1) * 5)
            if d60 is not None and d60 > 0:
                score += 10
            if (side == "B" and crowd_long) or (side == "A" and crowd_short):
                score -= 15
            who = "лонги" if side == "B" else "шорты"
            why = (f"OI +{doi:.2f}% за 15 мин{z_txt} при цене {dpx:+.2f}% — открываются новые {who}"
                   + (f"; за час OI {d60:+.2f}%" if d60 is not None else ""))
            return "trend", side, min(100.0, score), why
        flush_oi, flush_px = cfg["flush_oi_pct"], cfg["flush_px_pct"]
        oi_drop_th = max(flush_oi, cfg["z_min"] * std) if std else flush_oi
        # 2) каскад ликвидаций лонгов → отскок
        if cfg.get("flush", True) and doi <= -oi_drop_th and dpx <= -flush_px:
            score = 50 + min(25, (-doi / oi_drop_th - 1) * 25) + min(20, (-dpx / flush_px - 1) * 10)
            why = (f"OI {doi:.2f}% за 15 мин{z_txt} при обвале цены {dpx:.2f}% — лонги ликвидированы, "
                   f"давление продаж выдыхается")
            return "flush", "B", min(100.0, score), why
        # 3) шорт-сквиз → откат
        if cfg.get("squeeze", True) and doi <= -oi_drop_th and dpx >= flush_px:
            score = 45 + min(25, (-doi / oi_drop_th - 1) * 25) + min(20, (dpx / flush_px - 1) * 10)
            why = (f"OI {doi:.2f}% за 15 мин{z_txt} при рывке цены +{dpx:.2f}% — шорты выбиты, "
                   f"топливо для роста закончилось")
            return "squeeze", "A", min(100.0, score), why
        # 4) перегрев: толпа на максимуме OI, цена стоит
        dpx60 = d.get("dpx60")
        if (cfg.get("crowded", True) and d["oi_pos24"] is not None and d["oi_pos24"] >= 97 and d["hist_min"] >= 360
                and dpx60 is not None and abs(dpx60) < 0.7 and (crowd_long or crowd_short)):
            side = "A" if crowd_long else "B"
            score = 45 + min(30, (abs(d["funding"]) / cfg["crowded_funding"] - 1) * 15)
            who = "лонги" if crowd_long else "шорты"
            why = (f"OI на суточном максимуме, фандинг {d['funding'] * 100:.4f}%/ч ({d['apr']:.0f}% годовых) — "
                   f"перегретые {who} при стоящей цене ({dpx60:+.2f}% за час)")
            return "crowded", side, min(100.0, score), why
        return None

    def _open(self, d: dict, kind: str, side: str, score: float, why: str, cfg: dict) -> dict:
        px = d["px"]
        sig_h = d["sigma_h"] or 0.01
        dist = max(cfg["stop_sigma"] * sig_h * px, px * cfg["min_stop_pct"] / 100)
        sgn = 1 if side == "B" else -1
        s = {"id": None, "ts": now_ms(), "coin": d["coin"], "kind": kind, "side": side, "score": round(score, 1),
             "entry": px, "stop": px - sgn * dist, "tp": px + sgn * dist * cfg["rr"],
             "expire_ms": now_ms() + EXPIRE_MIN[kind] * 60_000, "status": "open", "mfe": 0.0, "mae": 0.0,
             "info": {"why": why, "display": d["display"], "doi15": d["doi15"], "dpx15": d["dpx15"], "z15": d["z15"],
                      "funding": d["funding"], "oi_usd": d["oi_usd"], "risk_pct": dist / px * 100}}
        s["id"] = self.st.save_signal(s)
        self.open[d["coin"]] = s
        return s

    def _track(self, rows: list[dict]) -> list[dict]:
        px_by = {r["coin"]: r["px"] for r in rows}
        now = now_ms()
        closed = []
        for coin, s in list(self.open.items()):
            px = px_by.get(coin)
            if not px:
                continue
            sgn = 1 if s["side"] == "B" else -1
            move = (px / s["entry"] - 1) * 100 * sgn
            s["mfe"] = max(s.get("mfe") or 0, move)
            s["mae"] = min(s.get("mae") or 0, move)
            reason = None
            if (sgn > 0 and px <= s["stop"]) or (sgn < 0 and px >= s["stop"]):
                reason, px = "стоп", s["stop"]
            elif (sgn > 0 and px >= s["tp"]) or (sgn < 0 and px <= s["tp"]):
                reason, px = "тейк", s["tp"]
            elif now >= s["expire_ms"]:
                reason = "время вышло"
            if reason:
                s["status"] = "closed"
                s["close_ts"] = now
                s["close_px"] = px
                s["reason"] = reason
                s["pnl_pct"] = (px / s["entry"] - 1) * 100 * sgn
                risk = abs(s["entry"] - s["stop"]) / s["entry"] * 100
                s["r_mult"] = s["pnl_pct"] / risk if risk else 0
                self.st.save_signal(s)
                self.open.pop(coin, None)
                closed.append(s)
            else:
                s["cur_pct"] = move
        return closed

    def stats(self, days: float = 30) -> dict:
        cut = now_ms() - days * 86400_000
        rows = [r for r in self.st.signals(5000, "closed") if r["ts"] >= cut]
        out = {"all": self._agg(rows)}
        for k in KIND_RU:
            out[k] = self._agg([r for r in rows if r["kind"] == k])
        return out

    @staticmethod
    def _agg(rows: list[dict]) -> dict:
        if not rows:
            return {"n": 0}
        wins = sum(1 for r in rows if (r["pnl_pct"] or 0) > 0)
        return {"n": len(rows), "wins": wins, "winrate": wins / len(rows) * 100,
                "avg_r": sum(r["r_mult"] or 0 for r in rows) / len(rows),
                "sum_r": sum(r["r_mult"] or 0 for r in rows),
                "avg_pct": sum(r["pnl_pct"] or 0 for r in rows) / len(rows)}

    def coin_history(self, coin: str, minutes: int) -> tuple:
        ser = self.s.get(coin)
        if ser is None:
            return [], [], [], []
        k = bisect.bisect_left(ser.m, int(time.time() // 60) - minutes)
        return ser.m[k:], ser.oi[k:], ser.px[k:], ser.f[k:]

    def prune(self) -> None:
        self.st.prune(int(time.time() // 60) - 7 * 1440)
