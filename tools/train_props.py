"""
Train and honestly score the player-prop models (prop_ml.py).

  pip install -r requirements-train.txt
  python tools/train_props.py            # walk-forward scores, then refit + write data/models/props_v1.json
  python tools/train_props.py --score    # scores only

Walk-forward: each season is predicted by a model fitted only on earlier
seasons, and the spread is fitted only on earlier seasons' out-of-sample
predictions. Scores are over a ladder of strikes like Kalshi's:
  logloss   lower is better; 'naive' always quotes the league hit rate
  ECE       average gap between the stated probability and how often it hit
Rerun weekly in season (a few minutes); commit the JSON and deploy.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.linear_model import PoissonRegressor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import nflverse_data as nd  # noqa: E402
import prop_ml as ml  # noqa: E402
import prop_model as pm  # noqa: E402

FIRST_SEASON = 2018         # history only; training rows start a season later
FIRST_PRED, FIRST_TEST = 2021, 2023
SEASON_DECAY = 0.85
STRIKES = {
    "PASSYDS": range(150, 351, 25), "RECYDS": range(10, 111, 10), "RSHYDS": range(10, 121, 10),
    "LONGREC": range(10, 41, 5), "LONGRSH": range(5, 31, 5), "REC": range(2, 10), "PASSCOMP": range(14, 31, 2),
    "PASSATT": range(24, 45, 3), "RSHATT": range(4, 25, 3), "PASSTDS": (1, 2, 3), "PASSINT": (1, 2), "TD": (1, 2),
}


def kind_of(fam: str) -> str:
    return "lognormal" if fam in pm.YARDS else "nb" if fam in pm.COUNTS_NB else "poisson"


def fit_mean(d: pd.DataFrame, cols: list[str], y: np.ndarray, season: int) -> dict:
    med = d[cols].median().to_numpy(float)
    X = ml.design(d, cols, med)
    mu, sd = X.mean(axis=0), X.std(axis=0)
    sd[sd < 1e-9] = 1.0
    c = y.mean()
    m = PoissonRegressor(alpha=0.03 if c > 3 else 0.05, max_iter=600)
    m.fit(np.clip((X - mu) / sd, -5, 5), y / c, sample_weight=SEASON_DECAY ** (season - 1 - d["season"]))
    return {"features": cols, "median": med.tolist(), "center": mu.tolist(), "scale": sd.tolist(),
            "coef": m.coef_.tolist(), "intercept": float(m.intercept_ + np.log(c))}


def sf(fam: dict, mu: np.ndarray, x: float) -> np.ndarray:
    return np.array([pm.StatDist(fam["kind"], m, **ml.spread(fam, m)).sf(x) for m in mu])


def _fast_sf(kind: str, th, mu: np.ndarray, x: float) -> np.ndarray:
    """Vectorized twin of sf() for the optimizer."""
    from scipy import stats
    lm = np.log(mu / 10)
    if kind == "nb":
        vr = 1.02 + np.minimum(8, np.exp(th[0] + th[1] * lm))
        return stats.nbinom.sf(np.floor(x), mu / (vr - 1), 1 / vr)
    cv = np.clip(np.exp(th[0] + th[1] * lm), 0.1, 3)
    p0 = 1 / (1 + np.exp(-(th[2] + th[3] * lm)))
    s2 = np.log(1 + cv ** 2)
    return (1 - p0) * stats.norm.sf((np.log(x) - np.log(mu / (1 - p0)) + s2 / 2) / np.sqrt(s2))


def logloss(p, y):
    p = np.clip(p, 0.001, 0.999)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def fit_spread(fam: str, mu: np.ndarray, y: np.ndarray) -> list[float] | None:
    kind = kind_of(fam)
    if kind == "poisson":
        return None
    xs = [k - 0.5 for k in STRIKES[fam]]

    def loss(th):
        return np.mean([logloss(_fast_sf(kind, th, mu, x), y > x).mean() for x in xs]) + 1e-4 * np.sum(np.square(th))
    x0 = [-0.7, -0.2] + ([-3.0, -1.0] if kind == "lognormal" else [])
    return minimize(loss, x0, method="Nelder-Mead", options={"maxiter": 400, "xatol": 0.01, "fatol": 1e-6}).x.tolist()


def ece(p, y) -> float:
    b = np.minimum((p * 10).astype(int), 9)
    return float(sum(abs(p[b == k].sum() - y[b == k].sum()) for k in range(10)) / len(p))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--score", action="store_true", help="walk-forward scores only, don't write weights")
    args = ap.parse_args()
    last = nd.current_season()
    seasons = range(FIRST_SEASON, last + 1)
    hist, tg = ml.history(seasons)
    d = ml.features(hist, tg, ml.schedule_rows(seasons), ml.injury_rows(seasons))
    d = d[(d["season"] > FIRST_SEASON) & d["spread_line"].notna()]
    print(f"{len(d):,} player-games, {FIRST_SEASON + 1}-{last} (through {last} week {d.loc[d.season == last, 'week'].max()})")
    print(f"{'family':9s}{'games':>7s}{'RMSE':>8s}{'naive LL':>10s}{'model LL':>10s}{'ECE':>7s}")

    families, all_p, all_y = {}, [], []
    for name, (ycol, elig, cols) in ml.FAMILIES.items():
        D = d[d[elig]]
        y = D[ycol].clip(lower=0).to_numpy(float)
        pred = np.full(len(D), np.nan)
        season = D["season"].to_numpy()
        for s in range(FIRST_PRED, last + 1):
            tr, te = season < s, season == s
            if te.any():
                pred[te] = ml.predict_mean(fit_mean(D[tr], cols, y[tr], s), D[te])
        P, Y, N = [], [], []
        for s in range(FIRST_TEST, last + 1):
            tr, te = (season < s) & ~np.isnan(pred), season == s
            if not te.any():
                continue
            fam = {"kind": kind_of(name), "spread": fit_spread(name, pred[tr], y[tr])}
            for x in (k - 0.5 for k in STRIKES[name]):
                P.append(sf(fam, pred[te], x)); Y.append((y[te] > x).astype(float))
                N.append(np.full(te.sum(), (y[tr] > x).mean()))
        P, Y, N = map(np.concatenate, (P, Y, N))
        all_p.append(P); all_y.append(Y)
        test = season >= FIRST_TEST
        met = {"games": int(test.sum()), "rmse": round(float(np.sqrt(np.mean((pred[test] - y[test]) ** 2))), 3),
               "naive_logloss": round(float(logloss(N, Y).mean()), 4), "logloss": round(float(logloss(P, Y).mean()), 4),
               "ece": round(ece(P, Y), 4)}
        print(f"{name:9s}{met['games']:7d}{met['rmse']:8.2f}{met['naive_logloss']:10.4f}{met['logloss']:10.4f}{met['ece']:7.3f}")
        if not args.score:
            ok = ~np.isnan(pred)
            fam = {"kind": kind_of(name), "spread": fit_spread(name, pred[ok], y[ok]),
                   **fit_mean(D, cols, y, last + 1), "holdout": met}
            families[name] = json.loads(json.dumps(fam), parse_float=lambda v: float(f"{float(v):.6g}"))
    P, Y = np.concatenate(all_p), np.concatenate(all_y)
    overall = {"logloss": round(float(logloss(P, Y).mean()), 4), "brier": round(float(((P - Y) ** 2).mean()), 4),
               "ece": round(ece(P, Y), 4)}
    print("overall", overall)
    if not args.score:
        with open(ml.MODEL_PATH, "w") as f:
            json.dump({"version": 1, "trained": date.today().isoformat(),
                       "through": f"{last} week {int(d.loc[d.season == last, 'week'].max())}",
                       "test_seasons": f"{FIRST_TEST}-{last}", "overall": overall, "families": families}, f)
        print("wrote", ml.MODEL_PATH)


if __name__ == "__main__":
    main()
