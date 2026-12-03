"""Загрузка истории для обучения предсказателя: часовые свечи + фандинг по ликвидным перпам Hyperliquid.

Запуск (из корня проекта):  python tools/fetch_history.py [--top 80] [--min-vol 2000000]
Кэш складывается в tools/cache/*.json (в git не попадает). Повторный запуск докачивает только новое.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.request

URL = "https://api.hyperliquid.xyz/info"
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
H = 3600_000


def post(payload: dict, tries: int = 6):
    data = json.dumps(payload).encode()
    for a in range(tries):
        try:
            req = urllib.request.Request(URL, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:  # 429 / сеть
            wait = 5 * (a + 1)
            print(f"  {payload.get('type')} ошибка {e}; жду {wait}с")
            time.sleep(wait)
    raise RuntimeError("API недоступен")


def universe(top: int, min_vol: float) -> list[str]:
    meta, ctxs = post({"type": "metaAndAssetCtxs"})
    rows = []
    for u, c in zip(meta["universe"], ctxs):
        if u.get("isDelisted"):
            continue
        v = float(c.get("dayNtlVlm") or 0)
        if v >= min_vol:
            rows.append((v, u["name"]))
    rows.sort(reverse=True)
    return [n for _, n in rows[:top]]


def load(path: str, default):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return default


def save(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


def fetch_candles(coin: str) -> int:
    path = os.path.join(CACHE, f"candles_{coin}.json")
    have = {c["t"]: c for c in load(path, [])}
    now = int(time.time() * 1000)
    start = (max(have) - 2 * H) if have else now - 5000 * H
    cs = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": start, "endTime": now}})
    for c in cs or []:
        have[c["t"]] = {"t": c["t"], "o": float(c["o"]), "h": float(c["h"]), "l": float(c["l"]),
                        "c": float(c["c"]), "v": float(c["v"])}
    rows = [have[t] for t in sorted(have)]
    save(path, rows)
    time.sleep(0.6)
    return len(rows)


def fetch_funding(coin: str, since: int) -> int:
    path = os.path.join(CACHE, f"funding_{coin}.json")
    have = {int(k): v for k, v in load(path, {}).items()}
    start = (max(have) + 1) if have else since
    now = int(time.time() * 1000)
    while start < now:
        rows = post({"type": "fundingHistory", "coin": coin, "startTime": start})
        if not rows:
            break
        for r in rows:
            have[int(r["time"])] = float(r["fundingRate"])
        last = max(int(r["time"]) for r in rows)
        time.sleep(1.2)
        if len(rows) < 500 or last <= start:
            break
        start = last + 1
    save(path, {str(k): have[k] for k in sorted(have)})
    return len(have)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=80)
    ap.add_argument("--min-vol", type=float, default=2_000_000)
    a = ap.parse_args()
    os.makedirs(CACHE, exist_ok=True)
    coins = universe(a.top, a.min_vol)
    if "BTC" not in coins:
        coins.insert(0, "BTC")
    save(os.path.join(CACHE, "universe.json"), coins)
    print(f"монет: {len(coins)}")
    for i, coin in enumerate(coins, 1):
        n = fetch_candles(coin)
        first = load(os.path.join(CACHE, f"candles_{coin}.json"), [{"t": 0}])[0]["t"]
        nf = fetch_funding(coin, first - 48 * H)
        print(f"[{i}/{len(coins)}] {coin}: свечей {n}, фандинг {nf}")


if __name__ == "__main__":
    main()
