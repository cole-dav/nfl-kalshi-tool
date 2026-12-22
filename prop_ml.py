"""
Trained player-prop projections (replaces prop_model's hand-set multipliers
for players with a real role; prop_model falls back to the old formula when a
player isn't covered or anything here fails).

One Poisson regression (log link, ridge) per prop family gives the mean; the
spread around it (lognormal CV + chance of zero, or negative-binomial variance)
is a fitted function of that mean. Coefficients live in
data/models/props_v1.json, written by tools/train_props.py; scoring needs only
numpy + pandas.

Training and live scoring build features with the same code (`features`): a live
game is a set of rows with no box score yet, and every rolling value is shifted
one game, so a row never sees its own result.

All team codes here are nflverse codes.
"""

from __future__ import annotations

import json
import math
import os
import threading
from functools import lru_cache

import numpy as np
import pandas as pd

import nflverse_data as nd

MODEL_PATH = os.path.join(os.path.dirname(__file__), "data", "models", "props_v1.json")
HISTORY_SEASONS = 3      # live window: this season + the two before (8-game half-life, so older games don't matter)
POSITIONS = ["QB", "RB", "FB", "WR", "TE"]
OLD_CODES = {"OAK": "LV", "SD": "LAC", "STL": "LA"}

STATS = ["completions", "attempts", "passing_yards", "passing_tds", "passing_interceptions", "carries",
         "rushing_yards", "rushing_tds", "receptions", "targets", "receiving_yards", "receiving_tds",
         "receiving_air_yards"]
ROLL = ["targets", "receptions", "receiving_yards", "longrec", "carries", "rushing_yards", "longrsh", "attempts",
        "completions", "passing_yards", "passing_tds", "passing_interceptions", "tds", "receiving_air_yards",
        "tsh", "csh", "aysh", "osh", "snap"]
OFF = ["plays", "epa", "proe", "epa_p", "epa_r", "tm_tgt", "tm_car", "tm_py", "tm_ry", "tm_td"]
DEF = ["plays", "epa_p", "epa_r", "proe", "tm_tgt", "tm_car", "tm_py", "tm_ry", "tm_td", "tm_int", "tm_cmp"]
DEF_POS = [f"{p}_{s}" for p in ("wr", "te", "rb") for s in ("targets", "receiving_yards")]


def _pf(*cols):
    return [f"p{h}_{c}" for c in cols for h in (2, 8)]


_CTX = ["spr", "imp", "oimp", "total_line", "home", "rest", "dome", "wind", "temp", "week", "n_games", "new_team",
        "wk_gap", "quest", "dnp", "lim", "vac_t", "vac_c", "is_WR", "is_RB", "is_TE", "is_QB",
        "qb_py", "qb_ypa", "qb_att"] + ["o_" + c for c in OFF] + ["d_" + c for c in DEF]
_REC = _pf("targets", "receptions", "receiving_yards", "longrec", "tsh", "aysh", "snap", "receiving_air_yards",
           "tds") + ["l1_tsh", "l1_snap", "e_ypt", "e_cr", "dp_targets", "dp_receiving_yards"]
_RUSH = _pf("carries", "rushing_yards", "longrsh", "csh", "snap", "osh", "tds") + ["l1_csh", "l1_snap", "e_ypc"]
_PASS = _pf("attempts", "completions", "passing_yards", "passing_tds", "passing_interceptions", "carries") + \
    ["l1_attempts", "e_ypa"]

# family -> (box-score column, eligibility column, features)
FAMILIES = {
    **{f: (y, "elig_rec", _REC + _CTX) for f, y in
       (("REC", "receptions"), ("RECYDS", "receiving_yards"), ("LONGREC", "longrec"))},
    **{f: (y, "elig_rush", _RUSH + _CTX) for f, y in
       (("RSHYDS", "rushing_yards"), ("RSHATT", "carries"), ("LONGRSH", "longrsh"))},
    **{f: (y, "elig_pass", _PASS + _CTX) for f, y in
       (("PASSYDS", "passing_yards"), ("PASSATT", "attempts"), ("PASSCOMP", "completions"),
        ("PASSTDS", "passing_tds"), ("PASSINT", "passing_interceptions"))},
    "TD": ("tds", "elig_td", sorted(set(_REC + _RUSH)) + _CTX),
}
LOGGED = ("p2_", "p8_")


# -- history ------------------------------------------------------------------------------

def _longest(pbp: pd.DataFrame) -> pd.DataFrame:
    idx = ["game_id", "player_id"]
    rec = pbp[(pbp["complete_pass"] == 1) & pbp["receiver_player_id"].notna()]
    rec = rec.rename(columns={"receiver_player_id": "player_id"}).groupby(idx)["yards_gained"].max().rename("longrec")
    rsh = pbp[(pbp["play_type"] == "run") & pbp["rusher_player_id"].notna()]
    rsh = rsh.rename(columns={"rusher_player_id": "player_id"}).groupby(idx)["yards_gained"].max().rename("longrsh")
    return pd.concat([rec, rsh], axis=1).reset_index()


def _efficiency(pbp: pd.DataFrame) -> pd.DataFrame:
    p = pbp[pbp["play_type"].isin(["pass", "run"]) & pbp["posteam"].notna()]
    k = ["game_id", "posteam"]
    out = p.groupby(k).agg(plays=("epa", "size"), epa=("epa", "mean"), proe=("pass_oe", "mean"))
    out["epa_p"] = p[p["qb_dropback"] == 1].groupby(k)["epa"].mean()
    out["epa_r"] = p[p["qb_dropback"] == 0].groupby(k)["epa"].mean()
    return out.reset_index().rename(columns={"posteam": "team"})


def season_panel(season: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(player-games, team-games) for one season. Player-games include games
    where a player was on the field but recorded nothing: the box score omits
    those, which flatters low-volume players."""
    ps = nd.load_player_stats(season)
    ps = ps[ps["position"].isin(POSITIONS)]
    d = ps[["player_id", "position", "season", "week", "game_id", "team", "opponent_team"] + STATS]
    ids = nd.load_rosters(season)[["gsis_id", "pfr_id"]].dropna().drop_duplicates("pfr_id", keep="last")
    sn = nd.load_snap_counts(season)
    sn = sn[sn["position"].isin(POSITIONS) & (sn["offense_snaps"] > 0)]
    sn = sn.merge(ids, left_on="pfr_player_id", right_on="pfr_id")
    sn = sn.rename(columns={"gsis_id": "player_id", "opponent": "opponent_team", "offense_pct": "snap"})
    keys = ["position", "season", "week", "team", "opponent_team"]
    sn = sn[["player_id", "game_id", "snap"] + keys].drop_duplicates(["game_id", "player_id"])
    d = d.merge(sn, on=["game_id", "player_id"], how="outer", suffixes=("", "_s"))
    for c in keys:
        d[c] = d[c].fillna(d.pop(c + "_s"))
    pbp = nd.load_pbp(season)
    d = d.merge(_longest(pbp), on=["game_id", "player_id"], how="left")
    d[STATS + ["snap", "longrec", "longrsh"]] = d[STATS + ["snap", "longrec", "longrsh"]].fillna(0.0)
    eff = _efficiency(pbp)
    for f, cols in ((d, ("team", "opponent_team")), (eff, ("team",))):
        for c in cols:
            f[c] = f[c].replace(OLD_CODES)
    d["position"] = d["position"].replace({"FB": "RB"})
    d["tds"] = d["rushing_tds"] + d["receiving_tds"]
    d[["season", "week"]] = d[["season", "week"]].astype(int)
    d["t"] = d["season"] * 100 + d["week"]

    tk = ["game_id", "team", "opponent_team", "t"]
    tg = d.groupby(tk).agg(tm_tgt=("targets", "sum"), tm_car=("carries", "sum"), tm_ay=("receiving_air_yards", "sum"),
                           tm_py=("passing_yards", "sum"), tm_ry=("rushing_yards", "sum"),
                           tm_cmp=("completions", "sum"), tm_td=("tds", "sum"),
                           tm_int=("passing_interceptions", "sum")).reset_index()
    for p in ("WR", "TE", "RB"):
        x = d[d["position"] == p].groupby(["game_id", "team"])[["targets", "receiving_yards"]].sum()
        tg = tg.merge(x.add_prefix(p.lower() + "_").reset_index(), on=["game_id", "team"], how="left")
    tg[DEF_POS] = tg[DEF_POS].fillna(0.0)
    d = d.merge(tg[["game_id", "team", "tm_tgt", "tm_car", "tm_ay"]], on=["game_id", "team"])
    d["tsh"] = d["targets"] / d["tm_tgt"].clip(lower=1)
    d["csh"] = d["carries"] / d["tm_car"].clip(lower=1)
    d["aysh"] = d["receiving_air_yards"] / d["tm_ay"].clip(lower=30)
    d["osh"] = (d["targets"] + d["carries"]) / (d["tm_tgt"] + d["tm_car"]).clip(lower=1)
    return d.drop(columns=["tm_tgt", "tm_car", "tm_ay"]), tg.merge(eff, on=["game_id", "team"], how="left")


@nd.memo_on_data("player_stats", "snap_counts", "pbp")
def _season_panel(season: int | None = None):
    return season_panel(season)


@lru_cache(maxsize=None)
def _old_season_panel(season: int):
    """Two or more seasons back: never changes, and nothing else in the app
    reads its play-by-play, so don't keep ~180 MB of it in memory."""
    out = season_panel(season)
    nd._frames.pop(("pbp", season), None)
    return out


def history(seasons) -> tuple[pd.DataFrame, pd.DataFrame]:
    parts = []
    for s in seasons:
        try:
            parts.append(_season_panel(s) if s >= nd.current_season() - 1 else _old_season_panel(s))
        except Exception as e:
            if s != max(seasons):       # the new season has no box scores before Week 1
                raise
            print(f"prop_ml: no {s} box scores yet: {e}")
    return (pd.concat([p[0] for p in parts], ignore_index=True), pd.concat([p[1] for p in parts], ignore_index=True))


def schedule_rows(seasons) -> pd.DataFrame:
    s = pd.concat([nd.load_schedules(x) for x in seasons], ignore_index=True)
    for c in ("home_team", "away_team"):
        s[c] = s[c].replace(OLD_CODES)
    return s[["game_id", "home_team", "away_team", "spread_line", "total_line", "roof", "temp", "wind",
              "home_qb_id", "away_qb_id", "home_rest", "away_rest"]]


def injury_rows(seasons) -> pd.DataFrame:
    out = []
    for s in seasons:
        try:
            out.append(nd.load_injuries_df(s)[["season", "week", "team", "gsis_id", "report_status", "practice_status"]])
        except Exception as e:
            print(f"prop_ml: injuries {s} unavailable: {e}")
    i = pd.concat(out, ignore_index=True).rename(columns={"gsis_id": "player_id"}).dropna(subset=["player_id", "week"])
    i["team"] = i["team"].replace(OLD_CODES)
    i["t"] = (i["season"] * 100 + i["week"]).astype("int64")
    return i.drop_duplicates(["t", "player_id"], keep="last")


# -- features -----------------------------------------------------------------------------

def _shifted(df: pd.DataFrame, key: str, cols: list[str], halflife: float, prefix: str) -> pd.DataFrame:
    """Exponentially weighted mean of each column over the key's previous games
    (df must be sorted by key, t)."""
    prev = df.groupby(key)[cols].shift()
    r = prev.groupby(df[key]).ewm(halflife=halflife, min_periods=1).mean().droplevel(0)
    return r.reindex(df.index).add_prefix(prefix)


def features(d: pd.DataFrame, tg: pd.DataFrame, games: pd.DataFrame, inj: pd.DataFrame) -> pd.DataFrame:
    """Add every model feature to the player-game rows `d`. Rows for games not
    played yet carry NaN stats; `tg` needs a row per team for them too."""
    tg = tg.sort_values(["team", "t"]).reset_index(drop=True)
    off = pd.concat([tg[["game_id", "team"]], _shifted(tg, "team", OFF, 6, "o_")], axis=1)
    tg = tg.sort_values(["opponent_team", "t"]).reset_index(drop=True)
    dfn = pd.concat([tg[["game_id", "opponent_team"]], _shifted(tg, "opponent_team", DEF + DEF_POS, 8, "d_")], axis=1)

    d = d.sort_values(["player_id", "t"]).reset_index(drop=True)
    g = d.groupby("player_id")
    feats = [d, _shifted(d, "player_id", ROLL, 2, "p2_"), _shifted(d, "player_id", ROLL, 8, "p8_"),
             _shifted(d, "player_id", ["targets", "carries", "attempts"], 3, "u_"),
             g[["tsh", "csh", "snap", "attempts"]].shift().add_prefix("l1_")]
    prev = g[["season", "week", "team"]].shift()
    n_games, new_team = g.cumcount().clip(upper=20), (d["team"] != prev["team"]).astype(int)
    gap = ((d["season"] - prev["season"]) * 22 + d["week"] - prev["week"]).clip(0, 30)
    last_share = d[["player_id", "t"]].assign(
        ts=g["tsh"].transform(lambda x: x.ewm(halflife=4).mean()),
        cs=g["csh"].transform(lambda x: x.ewm(halflife=4).mean()), last_t=d["t"])[d["targets"].notna()]
    d = pd.concat(feats, axis=1).assign(n_games=n_games, new_team=new_team, wk_gap=gap)
    for a, b, n in (("receiving_yards", "targets", "ypt"), ("receptions", "targets", "cr"),
                    ("rushing_yards", "carries", "ypc"), ("passing_yards", "attempts", "ypa")):
        d["e_" + n] = d["p8_" + a] / d["p8_" + b].clip(lower=0.5)

    d = d.merge(off, on=["game_id", "team"], how="left").merge(dfn, on=["game_id", "opponent_team"], how="left")
    d = d.merge(games, on="game_id", how="inner")
    d["home"] = (d["team"] == d["home_team"]).astype(int)
    d["spr"] = d["spread_line"] * np.where(d["home"] == 1, 1, -1)
    d["imp"], d["oimp"] = (d["total_line"] + d["spr"]) / 2, (d["total_line"] - d["spr"]) / 2
    d["rest"] = np.where(d["home"] == 1, d["home_rest"], d["away_rest"]).astype(float)
    d["dome"] = (~d["roof"].isin(["outdoors", "open"])).astype(int)
    d["wind"] = d["wind"].astype(float).where(d["dome"] == 0, 0.0).fillna(7.0)
    d["temp"] = d["temp"].astype(float).where(d["dome"] == 0, 68.0).fillna(60.0)
    d["starter_qb"] = (d["player_id"] == d["home_qb_id"]) | (d["player_id"] == d["away_qb_id"])

    # own injury status, and the usage left behind by teammates ruled out this week
    d = d.merge(inj[["t", "player_id", "report_status", "practice_status"]], on=["t", "player_id"], how="left")
    practice = d["practice_status"].astype("string").fillna("")
    d["quest"] = d["report_status"].isin(["Questionable", "Doubtful"]).astype(int)
    d["dnp"], d["lim"] = (practice.str.startswith(s).astype(int) for s in ("Did Not", "Limited"))
    out = inj[inj["report_status"] == "Out"][["t", "team", "player_id"]].sort_values("t")
    out = pd.merge_asof(out, last_share.astype({"t": "int64"}).sort_values("t"), on="t", by="player_id",
                        allow_exact_matches=False)
    out = out[(out["t"] - out["last_t"]) <= 8]
    vac = out.groupby(["t", "team"]).agg(vac_t=("ts", "sum"), vac_c=("cs", "sum")).reset_index()
    d = d.merge(vac, on=["t", "team"], how="left")
    d[["vac_t", "vac_c"]] = d[["vac_t", "vac_c"]].fillna(0.0)

    for p in ("WR", "RB", "TE", "QB"):
        d["is_" + p] = (d["position"] == p).astype(int)
    pos = d["position"].str.lower()
    for s in ("targets", "receiving_yards"):    # what this defense allows to this position
        d["dp_" + s] = np.select([pos == p for p in ("wr", "te", "rb")],
                                 [d[f"d_{p}_{s}"] for p in ("wr", "te", "rb")], np.nan)
    qb = d[d["starter_qb"]][["game_id", "team", "p8_passing_yards", "e_ypa", "p8_attempts"]]
    qb = qb.drop_duplicates(["game_id", "team"]).set_axis(["game_id", "team", "qb_py", "qb_ypa", "qb_att"], axis=1)
    d = d.merge(qb, on=["game_id", "team"], how="left")

    # who each model covers, decided only from what was known before the game
    d["elig_rec"] = d["u_targets"] >= 3
    d["elig_rush"] = d["u_carries"] >= 5
    d["elig_pass"] = d["starter_qb"] & (d["u_attempts"] >= 10)
    d["elig_td"] = (d["u_targets"] + d["u_carries"] >= 5) & (d["position"] != "QB")
    return d


# -- scoring ------------------------------------------------------------------------------

def design(d: pd.DataFrame, cols: list[str], med: np.ndarray) -> np.ndarray:
    X = d[cols].to_numpy(dtype=float)
    X = np.where(np.isnan(X), med, X)
    logged = np.array([c.startswith(LOGGED) or c in ("imp", "oimp") for c in cols])
    X[:, logged] = np.log1p(np.maximum(X[:, logged], 0))
    return X


def predict_mean(fam: dict, d: pd.DataFrame) -> np.ndarray:
    Z = (design(d, fam["features"], np.array(fam["median"])) - np.array(fam["center"])) / np.array(fam["scale"])
    eta = fam["intercept"] + np.clip(Z, -5, 5) @ np.array(fam["coef"])
    return np.maximum(np.exp(eta), 0.02)


def spread(fam: dict, mean: float) -> dict:
    """StatDist keyword args for this mean: {cv, p0}, {var_ratio}, or {} (Poisson)."""
    th, lm = fam.get("spread"), math.log(mean / 10)
    if fam["kind"] == "nb":
        return {"var_ratio": 1.02 + min(8.0, math.exp(th[0] + th[1] * lm))}
    if fam["kind"] == "lognormal":
        return {"cv": min(3.0, max(0.1, math.exp(th[0] + th[1] * lm))),
                "p0": 1 / (1 + math.exp(-(th[2] + th[3] * lm)))}
    return {}


_model: tuple[float, dict] | None = None
_lock = threading.Lock()


def load_model() -> dict | None:
    """The trained weights (reloaded if the file changes); None if missing."""
    global _model
    try:
        mtime = os.path.getmtime(MODEL_PATH)
        with _lock:
            if _model is None or _model[0] != mtime:
                with open(MODEL_PATH) as f:
                    _model = (mtime, json.load(f))
            return _model[1]
    except (OSError, ValueError):
        return None


def project_game(game_id: str, players: dict[str, tuple[str, str]], starters: dict[str, str], spread_line: float,
                 total_line: float, wind: float | None = None, temp: float | None = None,
                 season: int | None = None) -> dict[tuple[str, str], dict]:
    """{(gsis_id, family): {mean, kind, cv|p0|var_ratio}} for one upcoming game.

    players: gsis_id -> (nflverse team, position); starters: team -> QB gsis_id
    (falls back to the schedule, then to the team's previous starter).
    spread_line is the home margin."""
    model = load_model()
    if not model or not players:
        return {}
    season = season or nd.current_season()
    seasons = range(season - HISTORY_SEASONS + 1, season + 1)
    hist, tg = history(seasons)
    games = schedule_rows(seasons)
    sched = nd.load_schedules(season)
    gm = sched[sched["game_id"] == game_id].iloc[0]
    t, home, away = int(season * 100 + gm["week"]), gm["home_team"], gm["away_team"]
    hist, tg = hist[hist["t"] < t], tg[tg["t"] < t]

    qbs = {}
    for team, col in ((home, "home_qb_id"), (away, "away_qb_id")):
        listed = gm[col] if isinstance(gm[col], str) else None
        prev = hist[(hist["team"] == team) & (hist["attempts"] >= 10)].sort_values(["t", "attempts"])
        qbs[team] = starters.get(team) or listed or (prev["player_id"].iloc[-1] if len(prev) else None)
    row = games["game_id"] == game_id
    for c, v in (("spread_line", spread_line), ("total_line", total_line), ("home_qb_id", qbs[home]),
                 ("away_qb_id", qbs[away]), ("wind", wind), ("temp", temp)):
        if v is not None:
            games.loc[row, c] = v

    inj = injury_rows([season])
    inj = inj[(inj["t"] == t) & inj["team"].isin([home, away])]
    everyone = {**{q: (tm, "QB") for tm, q in qbs.items() if q}, **players}
    todo = pd.DataFrame([{"player_id": p, "team": tm, "opponent_team": away if tm == home else home, "position": pos,
                          "game_id": game_id, "season": season, "week": int(gm["week"]), "t": t}
                         for p, (tm, pos) in everyone.items() if tm in (home, away)])
    todo["position"] = todo["position"].replace({"FB": "RB"})
    keep = set(everyone) | set(inj["player_id"])
    d = pd.concat([hist[hist["player_id"].isin(keep)], todo], ignore_index=True)
    tg = pd.concat([tg, pd.DataFrame([{"game_id": game_id, "team": a, "opponent_team": b, "t": t}
                                      for a, b in ((home, away), (away, home))])], ignore_index=True)
    f = features(d, tg, games, inj)
    f = f[f["game_id"] == game_id]
    out = {}
    for name, fam in model["families"].items():
        rows = f[f[FAMILIES[name][1]].astype(bool)]
        if rows.empty:
            continue
        for pid, mean in zip(rows["player_id"], predict_mean(fam, rows)):
            out[(pid, name)] = {"mean": float(mean), "kind": fam["kind"], **spread(fam, float(mean))}
    return out
