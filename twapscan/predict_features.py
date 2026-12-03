"""Признаки для предсказателя цены. Чистый Python, без numpy.

Один и тот же код считает признаки и при обучении (tools/train_predictor.py), и в приложении,
поэтому прогноз в программе считается ровно так же, как проверялся на истории.

Все признаки оконные (без рекурсивных EMA), т.е. зависят только от последних LOOKBACK часовых свечей:
в программе достаточно хранить ~400 свечей на монету, и значения совпадут с обучением до бита.
"""
from __future__ import annotations

import math
from collections import deque

H_MS = 3600_000
LOOKBACK = 336          # самое длинное окно (2 недели часовых свечей)
MIN_CANDLES = LOOKBACK + 2

RET_K = (1, 2, 4, 8, 12, 24, 48, 72, 168, 336)
SMA_K = (24, 72, 168, 336)

COIN_FEATURES = (
    [f"r{k}" for k in RET_K]                      # доходность за k часов в единицах волатильности
    + ["lsig168", "vr6", "vr24",                  # уровень волатильности и её режим
       "pos24", "pos168",                         # где цена в диапазоне 24ч / 7д
       ] + [f"sma{k}" for k in SMA_K]             # отклонение от средней
    + ["rsi14", "vz1", "vz24", "liq",             # RSI, всплеск объёма, ликвидность
       "body", "uwick", "lwick", "tr_rel",        # форма последней свечи
       "hsin", "hcos",                            # час суток (UTC)
       "f_now", "f_mean24", "f_mean168"]          # фандинг, б.п./ч
)
CTX_FEATURES = ["btc_r1", "btc_r4", "btc_r24", "btc_vr24",
                "mkt_r1", "mkt_r4", "mkt_r24",
                "xs_r1", "xs_r4", "xs_r24", "xs_r168", "rel_r24"]
FEATURES = COIN_FEATURES + CTX_FEATURES
_IDX = {n: i for i, n in enumerate(COIN_FEATURES)}


def _rolling_extreme(vals: list[float], w: int, is_max: bool) -> list[float]:
    out = [0.0] * len(vals)
    dq: deque[int] = deque()
    for i, v in enumerate(vals):
        while dq and (vals[dq[-1]] <= v if is_max else vals[dq[-1]] >= v):
            dq.pop()
        dq.append(i)
        if dq[0] <= i - w:
            dq.popleft()
        out[i] = vals[dq[0]]
    return out


def _prefix(vals: list[float]) -> list[float]:
    p = [0.0] * (len(vals) + 1)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        p[i + 1] = s
    return p


def _win(p: list[float], i: int, w: int) -> float:
    """Сумма значений с индексами (i-w, i]."""
    return p[i + 1] - p[i + 1 - w]


def coin_features(candles: list[dict], funding: dict[int, float] | None = None,
                  start: int = MIN_CANDLES - 1) -> list[list[float] | None]:
    """Признаки монеты на закрытии каждой свечи.

    candles — часовые свечи по возрастанию времени: {"t": открытие мс, "o","h","l","c","v"} без пропусков
    (пропуски заполняет fill_gaps). funding — {время мс: ставка за час}. Возвращает список той же длины,
    где для свечей с недостаточной историей — None.
    """
    n = len(candles)
    out: list[list[float] | None] = [None] * n
    if n < MIN_CANDLES:
        return out
    C = [max(1e-12, c["c"]) for c in candles]
    O = [max(1e-12, c["o"]) for c in candles]
    Hh = [max(1e-12, c["h"]) for c in candles]
    L = [max(1e-12, c["l"]) for c in candles]
    lc = [math.log(x) for x in C]
    ret = [0.0] + [lc[i] - lc[i - 1] for i in range(1, n)]
    qv = [max(0.0, c["v"]) * c["c"] for c in candles]
    tr = [Hh[0] - L[0]] + [max(Hh[i] - L[i], abs(Hh[i] - C[i - 1]), abs(L[i] - C[i - 1])) for i in range(1, n)]
    gain = [max(0.0, r) for r in ret]
    loss = [max(0.0, -r) for r in ret]
    P_r, P_r2 = _prefix(ret), _prefix([r * r for r in ret])
    P_c, P_qv, P_tr = _prefix(C), _prefix(qv), _prefix(tr)
    P_g, P_l = _prefix(gain), _prefix(loss)
    hi24, lo24 = _rolling_extreme(Hh, 24, True), _rolling_extreme(L, 24, False)
    hi168, lo168 = _rolling_extreme(Hh, 168, True), _rolling_extreme(L, 168, False)

    # фандинг: ставка, начисленная на границе часа T (= закрытию свечи, открытой в T-1ч)
    fund_by_hour: dict[int, float] = {}
    for ts, rate in (funding or {}).items():
        fund_by_hour[int(ts) // H_MS * H_MS] = rate
    f_series = []
    last = 0.0
    for c in candles:
        close = c["t"] + H_MS
        if close in fund_by_hour:
            last = fund_by_hour[close]
        f_series.append(last)
    P_f = _prefix(f_series)

    def std(i: int, w: int) -> float:
        s, s2 = _win(P_r, i, w), _win(P_r2, i, w)
        var = max(0.0, s2 / w - (s / w) ** 2)
        return math.sqrt(var) if var > 0 else 1e-6

    for i in range(max(start, MIN_CANDLES - 1), n):
        sig168 = max(std(i, 168), 1e-5)
        row = [0.0] * len(COIN_FEATURES)
        for j, k in enumerate(RET_K):
            row[j] = (lc[i] - lc[i - k]) / (sig168 * math.sqrt(k))
        row[_IDX["lsig168"]] = math.log(sig168)
        row[_IDX["vr6"]] = math.log(max(std(i, 6), 1e-6) / sig168)
        row[_IDX["vr24"]] = math.log(max(std(i, 24), 1e-6) / sig168)
        rng24 = hi24[i] - lo24[i]
        rng168 = hi168[i] - lo168[i]
        row[_IDX["pos24"]] = (C[i] - lo24[i]) / rng24 if rng24 > 0 else 0.5
        row[_IDX["pos168"]] = (C[i] - lo168[i]) / rng168 if rng168 > 0 else 0.5
        for k in SMA_K:
            sma = _win(P_c, i, k) / k
            row[_IDX[f"sma{k}"]] = math.log(C[i] / sma) / (sig168 * math.sqrt(k))
        g, l_ = _win(P_g, i, 14), _win(P_l, i, 14)
        row[_IDX["rsi14"]] = g / (g + l_) if g + l_ > 0 else 0.5
        qv168 = _win(P_qv, i, 168) / 168
        qv24 = _win(P_qv, i, 24) / 24
        row[_IDX["vz1"]] = math.log((qv[i] + 1.0) / (qv168 + 1.0))
        row[_IDX["vz24"]] = math.log((qv24 + 1.0) / (qv168 + 1.0))
        row[_IDX["liq"]] = math.log(qv168 + 1.0)
        rng = Hh[i] - L[i]
        if rng > 0:
            row[_IDX["body"]] = (C[i] - O[i]) / rng
            row[_IDX["uwick"]] = (Hh[i] - max(O[i], C[i])) / rng
            row[_IDX["lwick"]] = (min(O[i], C[i]) - L[i]) / rng
        atr168 = _win(P_tr, i, 168) / 168
        row[_IDX["tr_rel"]] = tr[i] / atr168 if atr168 > 0 else 1.0
        hour = ((candles[i]["t"] + H_MS) // H_MS) % 24
        row[_IDX["hsin"]] = math.sin(2 * math.pi * hour / 24)
        row[_IDX["hcos"]] = math.cos(2 * math.pi * hour / 24)
        row[_IDX["f_now"]] = f_series[i] * 1e4
        row[_IDX["f_mean24"]] = _win(P_f, i, 24) / 24 * 1e4
        row[_IDX["f_mean168"]] = _win(P_f, i, 168) / 168 * 1e4
        out[i] = row
    return out


def _median(v: list[float]) -> float:
    s = sorted(v)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def _ranks(vals: dict[str, float]) -> dict[str, float]:
    """Перцентиль 0..1 внутри среза (одинаковые значения — средний ранг)."""
    items = sorted(vals.items(), key=lambda kv: kv[1])
    n = len(items)
    out: dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and items[j + 1][1] == items[i][1]:
            j += 1
        r = ((i + j) / 2) / (n - 1) if n > 1 else 0.5
        for k in range(i, j + 1):
            out[items[k][0]] = r
        i = j + 1
    return out


def context_features(snapshot: dict[str, list[float]], btc: str = "BTC") -> dict[str, list[float]]:
    """Рыночный контекст на одном срезе времени: BTC, медиана рынка, место монеты среди остальных."""
    if not snapshot:
        return {}
    ir1, ir4, ir24, ir168 = _IDX["r1"], _IDX["r4"], _IDX["r24"], _IDX["r168"]
    b = snapshot.get(btc)
    btc_part = [b[ir1], b[ir4], b[ir24], b[_IDX["vr24"]]] if b else [0.0, 0.0, 0.0, 0.0]
    m1 = _median([r[ir1] for r in snapshot.values()])
    m4 = _median([r[ir4] for r in snapshot.values()])
    m24 = _median([r[ir24] for r in snapshot.values()])
    x1 = _ranks({c: r[ir1] for c, r in snapshot.items()})
    x4 = _ranks({c: r[ir4] for c, r in snapshot.items()})
    x24 = _ranks({c: r[ir24] for c, r in snapshot.items()})
    x168 = _ranks({c: r[ir168] for c, r in snapshot.items()})
    out = {}
    for c, r in snapshot.items():
        out[c] = btc_part + [m1, m4, m24, x1[c], x4[c], x24[c], x168[c], r[ir24] - m24]
    return out


def fill_gaps(candles: list[dict]) -> list[dict]:
    """Часы без сделок API не отдаёт — заполняем плоской свечой по прошлому закрытию с нулевым объёмом."""
    if not candles:
        return []
    out = [candles[0]]
    for c in candles[1:]:
        prev = out[-1]
        t = prev["t"] + H_MS
        while t < c["t"]:
            p = prev["c"]
            out.append({"t": t, "o": p, "h": p, "l": p, "c": p, "v": 0.0})
            t += H_MS
        if c["t"] > prev["t"]:
            out.append(c)
    return out
