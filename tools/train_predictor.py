"""Обучение и честная проверка предсказателя цены.

    python tools/fetch_history.py      # скачать/докачать историю
    python tools/train_predictor.py    # обучить, проверить, сохранить twapscan/model/predictor.json

Нужны: numpy, pandas, lightgbm, scikit-learn (только для обучения; самой программе они не нужны).

На каждый горизонт — две модели градиентного бустинга:
    abs — вырастет ли цена монеты;  rel — будет ли монета сильнее рынка (медианы 60 монет).
Их оценки складываются логистической регрессией БЕЗ свободного члена: если знания нет, вероятность
остаётся около 50%, а не повторяет тренд последних недель.

Проверка — walk-forward, без подглядывания в будущее. Последние 60% истории режутся на 5 периодов;
для каждого модель учится только на том, что было ДО него (с зазором), калибровка — по прошлым периодам.
Период 0 идёт только на калибровку, периоды 1–4 — честный тест: все цифры точности в программе — оттуда.
Итоговая модель переобучается на всей истории.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time

import lightgbm as lgb
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from twapscan.predict_features import (FEATURES, H_MS, _IDX, coin_features, context_features,  # noqa: E402
                                       fill_gaps)

CACHE = os.path.join(HERE, "cache")
OUT = os.path.join(ROOT, "twapscan", "model", "predictor.json")
HORIZONS = (1, 4, 24)
RANGE_Q = (0.1, 0.9)       # 80% диапазон


def load_data():
    coins = json.load(open(os.path.join(CACHE, "universe.json")))
    series = {}
    for coin in coins:
        try:
            cs = json.load(open(os.path.join(CACHE, f"candles_{coin}.json")))
            fd = {int(k): v for k, v in json.load(open(os.path.join(CACHE, f"funding_{coin}.json"))).items()}
        except FileNotFoundError:
            continue
        cs = fill_gaps(cs)
        # последняя свеча может быть незакрытой — отбрасываем
        if cs and cs[-1]["t"] + H_MS > time.time() * 1000:
            cs = cs[:-1]
        series[coin] = (cs, fd)
    return series


def build(series):
    feats: dict[str, dict[int, list]] = {}
    closes: dict[str, dict[int, float]] = {}
    for coin, (cs, fd) in series.items():
        rows = coin_features(cs, fd)
        feats[coin] = {cs[i]["t"] + H_MS: r for i, r in enumerate(rows) if r is not None}
        closes[coin] = {c["t"] + H_MS: c["c"] for c in cs}
    times = sorted({t for d in feats.values() for t in d})
    X, meta = [], []
    for t in times:
        snap = {c: d[t] for c, d in feats.items() if t in d}
        ctx = context_features(snap)
        for c, r in snap.items():
            X.append(r + ctx[c])
            meta.append((c, t))
    X = np.asarray(X, dtype=np.float64)
    T = np.array([m[1] for m in meta], dtype=np.int64)
    coins = np.array([m[0] for m in meta])
    fut = {}
    for h in HORIZONS:
        f = np.full(len(meta), np.nan)
        for k, (c, t) in enumerate(meta):
            p0 = closes[c].get(t)
            p1 = closes[c].get(t + h * H_MS)
            if p0 and p1:
                f[k] = math.log(p1 / p0)
        fut[h] = f
    return X, T, coins, fut


PARAMS = dict(objective="binary", learning_rate=0.03, num_leaves=15, min_data_in_leaf=1000,
              feature_fraction=0.6, bagging_fraction=0.7, bagging_freq=1, lambda_l2=10.0,
              max_bin=63, verbose=-1, num_threads=2, seed=7)
ROUNDS = {"abs": 100, "rel": 150}
N_FOLDS = 5
TEST_SHARE = 0.6


def xs_median(T, f):
    """Медиана будущей доходности всех монет в тот же час."""
    out = np.full_like(f, np.nan)
    order = np.argsort(T, kind="stable")
    bounds = np.flatnonzero(np.diff(T[order])) + 1
    for g in np.split(order, bounds):
        v = f[g]
        ok = ~np.isnan(v)
        if ok.sum() >= 5:
            out[g] = np.median(v[ok])
    return out


def bucket_table(p, y, edges=(0.5, 0.52, 0.54, 0.56, 0.58, 0.6, 0.65, 1.01)):
    conf = np.maximum(p, 1 - p)
    hit = (p >= 0.5) == (y == 1)
    out = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        m = (conf >= lo) & (conf < hi)
        if m.sum() >= 30:
            out.append({"lo": lo, "hi": min(hi, 1.0), "n": int(m.sum()), "acc": float(hit[m].mean())})
    return out


def fit_models(X, ya, yr, m):
    ma = lgb.train(PARAMS, lgb.Dataset(X[m["a"]], ya[m["a"]], feature_name=FEATURES), ROUNDS["abs"])
    mr = lgb.train(PARAMS, lgb.Dataset(X[m["r"]], yr[m["r"]], feature_name=FEATURES), ROUNDS["rel"])
    # сдвиг: средняя оценка на обучении — убираем «общий тренд» обучающего периода
    off_a = float(ma.predict(X[m["a"]], raw_score=True).mean())
    off_r = float(mr.predict(X[m["r"]], raw_score=True).mean())
    return ma, mr, off_a, off_r


def scores(ma, mr, off_a, off_r, X):
    return np.column_stack([ma.predict(X, raw_score=True) - off_a, mr.predict(X, raw_score=True) - off_r])


def fit_calib(S, ya, yr):
    lr_up = LogisticRegression(fit_intercept=False, C=1.0).fit(S, ya)
    lr_rel = LogisticRegression(fit_intercept=False, C=1.0).fit(S[:, 1:2], yr)
    return lr_up.coef_[0].tolist(), float(lr_rel.coef_[0][0])


def sigmoid(z):
    return 1 / (1 + np.exp(-z))


def dump_trees(booster) -> list:
    """Деревья LightGBM → компактный список узлов [признак, порог, левый, правый] / [-1, значение]."""
    out = []
    for t in booster.dump_model()["tree_info"]:
        nodes = []

        def walk(n):
            k = len(nodes)
            nodes.append(None)
            if "leaf_value" in n:
                nodes[k] = [-1, n["leaf_value"]]
            else:
                assert n["decision_type"] == "<="
                left = walk(n["left_child"])
                right = walk(n["right_child"])
                nodes[k] = [n["split_feature"], n["threshold"], left, right]
            return k

        walk(t["tree_structure"])
        out.append(nodes)
    return out


def tree_predict(trees, x) -> float:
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


def run(args):
    t0 = time.time()
    series = load_data()
    X, T, coins, fut = build(series)
    print(f"строк {len(X)}, монет {len(series)}, признаков {X.shape[1]}, "
          f"период {time.strftime('%Y-%m-%d', time.gmtime(T.min()/1000))} — "
          f"{time.strftime('%Y-%m-%d', time.gmtime(T.max()/1000))}, {time.time()-t0:.0f}с")
    sig = np.exp(X[:, _IDX["lsig168"]])
    ts = np.unique(T)
    bounds = [ts[min(len(ts) - 1, int(len(ts) * q))] for q in np.linspace(1 - TEST_SHARE, 1.0, N_FOLDS + 1)]
    bounds[-1] = ts[-1] + 1
    model = {"version": 2, "features": FEATURES, "trained_at": int(time.time() * 1000),
             "data_from": int(T.min()), "data_to": int(T.max()), "coins": sorted(series),
             "test_from": int(bounds[1]), "horizons": {}}
    for h in HORIZONS:
        f = fut[h]
        med = xs_median(T, f)
        rel = f - med
        ok_a = ~np.isnan(f) & (f != 0)
        ok_r = ~np.isnan(rel) & (rel != 0)
        ya = (f > 0).astype(int)
        yr = (rel > 0).astype(int)
        z = f / (sig * math.sqrt(h))
        gap = (h + 24) * H_MS
        oof_S, oof_ya, oof_yr, oof_fold, oof_z, oof_q, oof_ok_a, oof_ok_r = [], [], [], [], [], [], [], []
        for k, (a, b) in enumerate(zip(bounds[:-1], bounds[1:])):
            m = {"a": ok_a & (T < a - gap), "r": ok_r & (T < a - gap)}
            ma, mr, oa, orr = fit_models(X, ya, yr, m)
            te = (T >= a) & (T < b) & ~np.isnan(f)
            oof_S.append(scores(ma, mr, oa, orr, X[te]))
            oof_ya.append(ya[te]); oof_yr.append(yr[te]); oof_ok_a.append(ok_a[te]); oof_ok_r.append(ok_r[te])
            oof_fold.append(np.full(te.sum(), k)); oof_z.append(z[te])
            qtr = ok_a & (T < a - gap)
            oof_q.append(np.tile(np.quantile(z[qtr], RANGE_Q), (te.sum(), 1)))
            print(f"  {h}ч период {k}: обучение {m['a'].sum()} строк, тест {te.sum()}")
        S = np.vstack(oof_S); YA = np.concatenate(oof_ya); YR = np.concatenate(oof_yr)
        FO = np.concatenate(oof_fold); Z = np.concatenate(oof_z); Q = np.vstack(oof_q)
        OKA = np.concatenate(oof_ok_a); OKR = np.concatenate(oof_ok_r)
        # калибровка периода k — только по периодам < k
        p_up = np.full(len(S), np.nan)
        p_rel = np.full(len(S), np.nan)
        for k in range(1, N_FOLDS):
            past = (FO < k) & OKA & OKR
            cu, cr = fit_calib(S[past], YA[past], YR[past])
            cur = FO == k
            p_up[cur] = sigmoid(S[cur] @ np.array(cu))
            p_rel[cur] = sigmoid(S[cur, 1] * cr)
        te = FO >= 1
        ta, tr_ = te & OKA, te & OKR
        cover = ((Z[te] >= Q[te, 0]) & (Z[te] <= Q[te, 1])).mean()
        acc_fold = [float(((p_up[(FO == k) & OKA] >= 0.5) == (YA[(FO == k) & OKA] == 1)).mean()) for k in range(1, N_FOLDS)]
        auc_fold = [float(roc_auc_score(YA[(FO == k) & OKA], p_up[(FO == k) & OKA])) for k in range(1, N_FOLDS)]
        conf = np.maximum(p_up[ta], 1 - p_up[ta])
        strong = conf >= 0.55
        hit = (p_up[ta] >= 0.5) == (YA[ta] == 1)
        brier = float(np.mean((p_up[ta] - YA[ta]) ** 2))
        brier0 = float(np.mean((0.5 - YA[ta]) ** 2))
        rep = {
            "n_test": int(ta.sum()), "test_from": int(bounds[1]), "test_to": int(T.max()),
            "auc": float(roc_auc_score(YA[ta], p_up[ta])), "acc": float(hit.mean()),
            "auc_folds": auc_fold, "acc_folds": acc_fold,
            "brier": brier, "brier_base": brier0, "skill_pct": (1 - brier / brier0) * 100,
            "n_strong": int(strong.sum()), "share_strong": float(strong.mean()),
            "acc_strong": float(hit[strong].mean()) if strong.any() else None,
            "buckets": bucket_table(p_up[ta], YA[ta]),
            "rel_auc": float(roc_auc_score(YR[tr_], p_rel[tr_])),
            "rel_acc": float(((p_rel[tr_] >= 0.5) == (YR[tr_] == 1)).mean()),
            "rel_buckets": bucket_table(p_rel[tr_], YR[tr_]),
            "range_level": RANGE_Q[1] - RANGE_Q[0], "range_cover": float(cover),
        }
        print(f"\n=== {h}ч: вероятность роста — AUC {rep['auc']:.4f}, точность {rep['acc']*100:.2f}% "
              f"(по периодам {' '.join(f'{x*100:.1f}' for x in acc_fold)}), Brier skill {rep['skill_pct']:.2f}%")
        print(f"    уверенные ≥55%: {rep['share_strong']*100:.1f}% прогнозов, точность {(rep['acc_strong'] or 0)*100:.1f}%")
        for bk in rep["buckets"]:
            print(f"    уверенность {bk['lo']*100:.0f}–{bk['hi']*100:.0f}%: n={bk['n']:6d}  сбылось {bk['acc']*100:.1f}%")
        print(f"    сильнее рынка — AUC {rep['rel_auc']:.4f}, точность {rep['rel_acc']*100:.2f}%")
        for bk in rep["rel_buckets"]:
            print(f"      уверенность {bk['lo']*100:.0f}–{bk['hi']*100:.0f}%: n={bk['n']:6d}  сбылось {bk['acc']*100:.1f}%")
        print(f"    диапазон 80% покрыл {cover*100:.1f}%")
        # итог: калибровка по всем тестовым периодам, деревья — по всей истории
        allc = OKA & OKR
        cu, cr = fit_calib(S[allc], YA[allc], YR[allc])
        end = T < T.max() - h * H_MS
        ma, mr, oa, orr = fit_models(X, ya, yr, {"a": ok_a & end, "r": ok_r & end})
        trees_a, trees_r = dump_trees(ma), dump_trees(mr)
        k = np.where(ok_a)[0][:: max(1, ok_a.sum() // 300)][:300]
        for mdl, tr_d in ((ma, trees_a), (mr, trees_r)):
            raw = mdl.predict(X[k], raw_score=True)
            mine = np.array([tree_predict(tr_d, X[i]) for i in k])
            assert np.max(np.abs(raw - mine)) < 1e-6, "интерпретатор деревьев расходится с LightGBM"
        rep["range_q"] = [float(x) for x in np.quantile(z[ok_a], RANGE_Q)]
        rep["coef"] = {"up": cu, "rel": cr}
        print(f"    коэффициенты: рост {cu[0]:.3f}·abs + {cu[1]:.3f}·rel; сильнее рынка {cr:.3f}·rel")
        model["horizons"][str(h)] = {"trees_abs": trees_a, "trees_rel": trees_r, "off_abs": oa, "off_rel": orr,
                                     "coef_up": cu, "coef_rel": cr, "report": rep}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as fo:
        json.dump(model, fo, separators=(",", ":"))
    print(f"\nсохранено: {OUT} ({os.path.getsize(OUT)/1e6:.1f} МБ), {time.time()-t0:.0f}с")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    run(ap.parse_args())
