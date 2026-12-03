"""Проверка: признаки в программе (≈400 последних свечей, 180 ч фандинга) == признаки при обучении (вся история).

    python tools/check_parity.py
"""
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from twapscan.predict_features import COIN_FEATURES, H_MS, coin_features, fill_gaps  # noqa: E402
from twapscan.predictor import KEEP_CANDLES, KEEP_FUNDING_H  # noqa: E402

CACHE = os.path.join(HERE, "cache")
coins = json.load(open(os.path.join(CACHE, "universe.json")))
random.seed(1)
worst = 0.0
checked = 0
for coin in coins:
    cs = fill_gaps(json.load(open(os.path.join(CACHE, f"candles_{coin}.json"))))
    fd = {int(k): v for k, v in json.load(open(os.path.join(CACHE, f"funding_{coin}.json"))).items()}
    full = coin_features(cs, fd)
    for _ in range(5):
        i = random.randrange(KEEP_CANDLES, len(cs) - 1)
        window = cs[i + 1 - KEEP_CANDLES: i + 1]
        now = cs[i]["t"] + H_MS
        fwin = {t: r for t, r in fd.items() if now - KEEP_FUNDING_H * H_MS <= t <= now + 60_000}
        app = coin_features(window, fwin, start=len(window) - 1)[-1]
        ref = full[i]
        for n, a, b in zip(COIN_FEATURES, app, ref):
            d = abs(a - b) / max(1.0, abs(b))
            if d > worst:
                worst = d
            if d > 1e-6:
                print(f"РАСХОЖДЕНИЕ {coin} {n}: программа {a} обучение {b}")
        checked += 1
print(f"проверено срезов: {checked}, макс. относительное расхождение: {worst:.2e}")
sys.exit(0 if worst < 1e-6 else 1)
