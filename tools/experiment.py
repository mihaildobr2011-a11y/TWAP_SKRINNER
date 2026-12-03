"""Эксперименты: какие цели/настройки реально предсказуемы. Walk-forward по нескольким периодам.

    python tools/experiment.py
"""
from __future__ import annotations

import os
import sys

import lightgbm as lgb
import numpy as np
from sklearn.metrics import roc_auc_score

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
from train_predictor import HORIZONS, build, load_data  # noqa: E402
from twapscan.predict_features import FEATURES, H_MS, _IDX  # noqa: E402

CACHE_NPZ = os.path.join(HERE, "cache", "dataset.npz")


def dataset():
    if os.path.exists(CACHE_NPZ) and "--rebuild" not in sys.argv:
        d = np.load(CACHE_NPZ, allow_pickle=True)
        return d["X"], d["T"], d["coins"], {h: d[f"f{h}"] for h in HORIZONS}
    X, T, coins, fut = build(load_data())
    np.savez(CACHE_NPZ, X=X, T=T, coins=coins, **{f"f{h}": fut[h] for h in HORIZONS})
    return X, T, coins, fut


def xs_median(T, f):
    """Медиана будущей доходности по всем монетам в тот же час."""
    out = np.full_like(f, np.nan)
    order = np.argsort(T, kind="stable")
    Ts = T[order]
    bounds = np.flatnonzero(np.diff(Ts)) + 1
    for g in np.split(order, bounds):
        v = f[g]
        ok = ~np.isnan(v)
        if ok.sum() >= 5:
            out[g] = np.median(v[ok])
    return out


P = dict(objective="binary", learning_rate=0.03, num_leaves=15, min_data_in_leaf=1000,
         feature_fraction=0.6, bagging_fraction=0.7, bagging_freq=1, lambda_l2=10.0,
         max_bin=63, verbose=-1, num_threads=2, seed=7)


def walk(X, T, y, ok, h, n_folds=4, feats=None, rounds=400, label=""):
    ts = np.unique(T)
    gap = (h + 24) * H_MS
    starts = [ts[min(len(ts) - 1, int(len(ts) * q))] for q in np.linspace(0.5, 1.0, n_folds + 1)]
    starts[-1] = ts[-1] + 1
    cols = [FEATURES.index(f) for f in feats] if feats else list(range(X.shape[1]))
    aucs, accs, strong = [], [], []
    for a, b in zip(starts[:-1], starts[1:]):
        tr = ok & (T < a - gap)
        te = ok & (T >= a) & (T < b)
        m = lgb.train(P, lgb.Dataset(X[tr][:, cols], y[tr]), num_boost_round=rounds)
        p = m.predict(X[te][:, cols])
        aucs.append(roc_auc_score(y[te], p))
        # ранжирование внутри часа: доля попаданий у 20% самых уверенных
        c = np.abs(p - np.median(p))
        k = c >= np.quantile(c, 0.8)
        accs.append(((p >= np.median(p)) == (y[te] == 1))[k].mean())
    print(f"  {label:38s} AUC по периодам {' '.join(f'{x:.3f}' for x in aucs)} | ср {np.mean(aucs):.4f}"
          f" | топ-20% уверенных: {np.mean(accs)*100:.1f}%")
    return np.mean(aucs)


def main():
    X, T, coins, fut = dataset()
    print(f"строк {len(X)}, монет {len(set(coins))}")
    coin_feats = [f for f in FEATURES if not f.startswith(("btc_", "mkt_"))]
    for h in HORIZONS:
        f = fut[h]
        med = xs_median(T, f)
        ok_abs = ~np.isnan(f) & (f != 0)
        y_abs = (f > 0).astype(int)
        rel = f - med
        ok_rel = ~np.isnan(rel) & (rel != 0)
        y_rel = (rel > 0).astype(int)
        print(f"\n=== {h}ч")
        for r in (100, 400):
            walk(X, T, y_abs, ok_abs, h, rounds=r, label=f"абсолютное направление, {r} дер.")
        for r in (100, 400, 1000):
            walk(X, T, y_rel, ok_rel, h, rounds=r, label=f"сильнее рынка, {r} дер.")
        walk(X, T, y_rel, ok_rel, h, rounds=400, feats=coin_feats, label="сильнее рынка, без рыночных призн.")


if __name__ == "__main__" and "--exp2" not in sys.argv:
    main()


def market_rows(X, T, f):
    """Одна строка на час: рыночные признаки (BTC + медианы) и знак медианной будущей доходности."""
    ctx = [FEATURES.index(n) for n in FEATURES if n.startswith(("btc_", "mkt_"))]
    med = xs_median(T, f)
    ts, idx = np.unique(T, return_index=True)
    Xm = X[idx][:, ctx]
    ym = med[idx]
    return ts, Xm, ym


def exp2():
    from scipy.stats import norm
    X, T, coins, fut = dataset()
    print(f"строк {len(X)}, монет {len(set(coins))}")
    for h in HORIZONS:
        f = fut[h]
        med = xs_median(T, f)
        rel = f - med
        ok = ~np.isnan(f) & (f != 0) & ~np.isnan(rel) & (rel != 0)
        y_abs = (f > 0).astype(int)
        y_rel = (rel > 0).astype(int)
        ts = np.unique(T)
        gap = (h + 24) * H_MS
        starts = [ts[min(len(ts) - 1, int(len(ts) * q))] for q in np.linspace(0.5, 1.0, 5)]
        starts[-1] = ts[-1] + 1
        # доля дисперсии, объяснённая рынком
        print(f"\n=== {h}ч")
        mts, Xm, ym = market_rows(X, T, f)
        res = {k: [] for k in ("abs", "rel→abs", "mkt", "rel+mkt→abs", "abs+rel")}
        for a, b in zip(starts[:-1], starts[1:]):
            tr = ok & (T < a - gap)
            te = ok & (T >= a) & (T < b)
            m_abs = lgb.train(P, lgb.Dataset(X[tr], y_abs[tr]), num_boost_round=100)
            m_rel = lgb.train(P, lgb.Dataset(X[tr], y_rel[tr]), num_boost_round=200)
            pa = m_abs.predict(X[te])
            pr = m_rel.predict(X[te])
            res["abs"].append(roc_auc_score(y_abs[te], pa))
            res["rel→abs"].append(roc_auc_score(y_abs[te], pr))
            # рынок
            mtr = (mts < a - gap) & ~np.isnan(ym) & (ym != 0)
            mte = (mts >= a) & (mts < b) & ~np.isnan(ym) & (ym != 0)
            pm_par = dict(P, min_data_in_leaf=200, num_leaves=7)
            m_m = lgb.train(pm_par, lgb.Dataset(Xm[mtr], (ym[mtr] > 0).astype(int)), num_boost_round=100)
            pmk = m_m.predict(Xm[mte])
            res["mkt"].append(roc_auc_score((ym[mte] > 0).astype(int), pmk))
            # комбинация: z = z_rel*sin + z_mkt*cos
            pm_row = m_m.predict(X[te][:, [FEATURES.index(n) for n in FEATURES if n.startswith(("btc_", "mkt_"))]])
            zr = norm.ppf(np.clip(pr, 1e-4, 1 - 1e-4))
            zm = norm.ppf(np.clip(pm_row, 1e-4, 1 - 1e-4))
            res["rel+mkt→abs"].append(roc_auc_score(y_abs[te], zr * 0.7 + zm * 0.7))
            res["abs+rel"].append(roc_auc_score(y_abs[te], norm.ppf(np.clip(pa, 1e-4, 1-1e-4)) + zr))
        for k, v in res.items():
            print(f"  {k:14s} AUC {' '.join(f'{x:.3f}' for x in v)} | ср {np.mean(v):.4f}")


if __name__ == "__main__" and "--exp2" in sys.argv:
    exp2()
