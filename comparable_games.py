"""
Comparable-game splits for the week-feed writer and reviewer.

Season averages mix games that look nothing like the one coming up: a
different starting QB, rain, an opponent of a different class. Teams also
change plans per opponent and adjust at halftime. So for a matchup this module
compares like with like:

  * a per-team game log from play-by-play: opponent (and its defensive /
    offensive EPA rank), each side's starting QB (most dropbacks), weather
    (rain/snow/wind 15+ mph outdoors = adverse), EPA and success for and
    against, neutral pass rate, first- vs second-half EPA, final score;
  * for team A's offense against team B's defense: A's games against defenses
    ranked within RANK_WINDOW of B's in normal weather (plus a tagged
    with-weather version when that leaves under 2 games), and, after a QB
    change, A's games with the current starter (weather games kept but tagged:
    the sample is too small to drop them), vs A's full-season numbers -- including
    how A's neutral pass rate shifted in those games (its plan against that
    kind of defense) -- and the mirror image for B's defense against offenses
    like A's;
  * halftime adjustment: each unit's first- vs second-half EPA per play.

Ranks are season ranks (1 = best of 32). Every split carries its game count
so small samples are visible. All team codes are nflverse codes.
"""

from __future__ import annotations

import re

import numpy as np
import pandas as pd

import nflverse_data as nd

RANK_WINDOW = 6
WIND_MPH = 15
NEUTRAL_WP = (0.20, 0.80)


def _adverse(weather, roof) -> str | None:
    """'rain', 'snow' or 'wind' for an outdoor game in bad conditions, else None."""
    if roof in ("dome", "closed") or not isinstance(weather, str):
        return None
    w = weather.lower()
    if "snow" in w or "sleet" in w or "flurr" in w:
        return "snow"
    if "rain" in w or "shower" in w or "drizzle" in w or "storm" in w:
        return "rain"
    m = re.search(r"wind:\s*\w*\s*(\d+)\s*mph", w)
    if m and int(m.group(1)) >= WIND_MPH:
        return "wind"
    return None


@nd.memo_on_data("pbp")
def game_log(season: int | None = None) -> pd.DataFrame:
    """One row per team per game (that team's offense and its defense)."""
    pbp = nd.load_pbp(season)
    plays = pbp[pbp["play_type"].isin(["pass", "run"]) & pbp["posteam"].notna()].copy()
    plays["neutral"] = plays["wp"].between(*NEUTRAL_WP) & (plays["half_seconds_remaining"] > 120)
    plays["is_pass"] = (plays["qb_dropback"] == 1).astype(float)
    db = plays[plays["qb_dropback"] == 1]
    qb = db.groupby(["game_id", "posteam"])["passer_player_name"].agg(
        lambda s: s.dropna().value_counts().index[0] if s.notna().any() else None)

    def side(df: pd.DataFrame) -> pd.Series:
        h1, h2 = df[df["game_half"] == "Half1"], df[df["game_half"] == "Half2"]
        n = df[df["neutral"]]
        return pd.Series({
            "plays": len(df), "epa": df["epa"].mean(), "success": df["success"].mean(),
            "epa_db": df.loc[df["qb_dropback"] == 1, "epa"].mean(),
            "epa_rush": df.loc[df["qb_dropback"] != 1, "epa"].mean(),
            "ypc": df.loc[(df["qb_dropback"] != 1) & (df["play_type"] == "run"), "yards_gained"].mean(),
            "neutral_pass": n["is_pass"].mean() if len(n) else np.nan,
            "epa_1h": h1["epa"].mean(), "epa_2h": h2["epa"].mean(),
        })

    off = plays.groupby(["game_id", "posteam"]).apply(side)
    meta = pbp.groupby("game_id").agg(week=("week", "first"), home=("home_team", "first"), away=("away_team", "first"),
                                      home_score=("home_score", "max"), away_score=("away_score", "max"),
                                      weather=("weather", "first"), roof=("roof", "first"))
    rows = []
    for (gid, team), o in off.iterrows():
        m = meta.loc[gid]
        opp = m["away"] if team == m["home"] else m["home"]
        if (gid, opp) not in off.index:
            continue
        d = off.loc[(gid, opp)]
        home = team == m["home"]
        rows.append({
            "game_id": gid, "week": int(m["week"]), "team": team, "opp": opp, "home": home,
            "qb": qb.get((gid, team)), "opp_qb": qb.get((gid, opp)),
            "pf": m["home_score"] if home else m["away_score"], "pa": m["away_score"] if home else m["home_score"],
            "weather": _adverse(m["weather"], m["roof"]),
            **{f"off_{k}": v for k, v in o.items()}, **{f"def_{k}": v for k, v in d.items()},
        })
    log = pd.DataFrame(rows).sort_values(["team", "week"]).reset_index(drop=True)
    # season unit ranks (1 = best): offense by EPA/play, defense by EPA/play allowed
    off_rank = log.groupby("team")["off_epa"].mean().rank(ascending=False, method="min")
    def_rank = log.groupby("team")["def_epa"].mean().rank(ascending=True, method="min")
    log["opp_def_rank"] = log["opp"].map(def_rank).astype("Int64")
    log["opp_off_rank"] = log["opp"].map(off_rank).astype("Int64")
    log.attrs["off_rank"], log.attrs["def_rank"] = off_rank.to_dict(), def_rank.to_dict()
    return log


def _tag(r) -> str:
    return f"W{r.week} {r.opp}" + (f" ({r.weather})" if isinstance(r.weather, str) else "")


def _r(v, d=3):
    return None if v is None or pd.isna(v) else round(float(v), d)


def _summary(g: pd.DataFrame, unit: str) -> dict:
    """Mean of one unit's per-game numbers over a set of games."""
    if g.empty:
        return {"games": 0}
    keys = ["epa", "success", "epa_db", "epa_rush", "ypc", "epa_1h", "epa_2h"] + (["neutral_pass"] if unit == "off" else [])
    out = {"games": int(len(g)), "points": _r(g["pf" if unit == "off" else "pa"].mean(), 1)}
    out.update({k: _r(g[f"{unit}_{k}"].mean()) for k in keys})
    return out


def _current_qb(team_games: pd.DataFrame) -> tuple[str | None, int]:
    """The latest starter and how many straight games he has started."""
    if team_games.empty:
        return None, 0
    qbs = team_games.sort_values("week")["qb"].tolist()
    cur, n = qbs[-1], 0
    for q in reversed(qbs):
        if q != cur:
            break
        n += 1
    return cur, n


def unit_vs_similar(team: str, opp: str, unit: str, season: int | None = None) -> dict:
    """`team`'s offense (unit='off') against defenses ranked like `opp`'s, or
    its defense (unit='def') against offenses ranked like `opp`'s."""
    log = game_log(season)
    tg = log[log["team"] == team]
    if tg.empty:
        return {"error": f"no games for {team}"}
    ranks = log.attrs["def_rank" if unit == "off" else "off_rank"]
    target = ranks.get(opp)
    rank_col = "opp_def_rank" if unit == "off" else "opp_off_rank"
    normal = tg[tg["weather"].isna()]
    out = {"vs": f"{'defenses' if unit == 'off' else 'offenses'} ranked {target:.0f} +/- {RANK_WINDOW} (like {opp}'s)"
           if target is not None else None, "season": _summary(tg, unit),
           "weather_games_excluded": [f"W{r.week} vs {r.opp} ({r.weather})" for r in tg.itertuples()
                                      if isinstance(r.weather, str)]}
    if target is not None:
        sim = normal[(normal[rank_col] - target).abs() <= RANK_WINDOW]
        out["similar"] = {**_summary(sim, unit), "opponents": [f"W{r.week} {r.opp}" for r in sim.itertuples()]}
        if len(sim) < 2:  # too thin: show it with weather games too, tagged
            simw = tg[(tg[rank_col] - target).abs() <= RANK_WINDOW]
            out["similar_incl_weather"] = {**_summary(simw, unit), "opponents": [_tag(r) for r in simw.itertuples()]}
    if unit == "off":
        qb, streak = _current_qb(tg)
        if streak < len(tg):
            # A new starter's sample is small: keep his weather games, tagged.
            cur = tg[tg["qb"] == qb]
            out["current_qb"] = {"qb": qb, "starts_in_a_row": streak, **_summary(cur, unit)}
            if target is not None:
                cs = cur[(cur[rank_col] - target).abs() <= RANK_WINDOW]
                out["current_qb"]["vs_similar"] = {**_summary(cs, unit), "opponents": [_tag(r) for r in cs.itertuples()]}
            out["current_qb"]["games_list"] = [_tag(r) for r in cur.itertuples()]
        if "similar" in out and out["similar"].get("neutral_pass") is not None and out["season"].get("neutral_pass") is not None:
            out["plan_shift_neutral_pass"] = _r(out["similar"]["neutral_pass"] - out["season"]["neutral_pass"])
    recent = normal.sort_values("week").tail(4)
    out["last4_normal_weather"] = _summary(recent, unit)
    return out


def halftime(team: str, season: int | None = None) -> dict:
    """First- vs second-half EPA per play for a team's offense and defense,
    with league rank of the second-half change (1 = improves most)."""
    log = game_log(season)
    t = log.groupby("team")[["off_epa_1h", "off_epa_2h", "def_epa_1h", "def_epa_2h"]].mean()
    t["off_delta"] = t["off_epa_2h"] - t["off_epa_1h"]
    t["def_delta"] = t["def_epa_1h"] - t["def_epa_2h"]  # allowing less after half = improvement
    if team not in t.index:
        return {}
    r = t.loc[team]
    return {"off_1h": _r(r.off_epa_1h), "off_2h": _r(r.off_epa_2h), "off_2h_change": _r(r.off_delta),
            "off_2h_change_rank": int(t["off_delta"].rank(ascending=False, method="min")[team]),
            "def_1h_allowed": _r(r.def_epa_1h), "def_2h_allowed": _r(r.def_epa_2h), "def_2h_improvement": _r(r.def_delta),
            "def_2h_improvement_rank": int(t["def_delta"].rank(ascending=False, method="min")[team])}


def team_games(team: str, season: int | None = None) -> list[str]:
    """Compact game log lines for the writer to judge similarity itself."""
    log = game_log(season)
    out = []
    for r in log[log["team"] == team].sort_values("week").itertuples():
        out.append(f"W{r.week} {'vs' if r.home else '@'} {r.opp} (D#{r.opp_def_rank}, O#{r.opp_off_rank}) "
                   f"{int(r.pf)}-{int(r.pa)} QB {r.qb} vs {r.opp_qb}{' · ' + r.weather.upper() if isinstance(r.weather, str) else ''} | "
                   f"off EPA {r.off_epa:+.2f} (1H {r.off_epa_1h:+.2f} / 2H {r.off_epa_2h:+.2f}), "
                   f"def EPA {r.def_epa:+.2f}, neutral pass {r.off_neutral_pass:.0%}")
    return out


def matchup(away: str, home: str, season: int | None = None) -> dict:
    """Everything above for one game, keyed by Kalshi team code."""
    out = {}
    for team, opp in ((away, home), (home, away)):
        out[nd.nflverse_to_kalshi_team(team)] = {
            "offense_vs_similar_defenses": unit_vs_similar(team, opp, "off", season),
            "defense_vs_similar_offenses": unit_vs_similar(team, opp, "def", season),
            "halftime": halftime(team, season),
            "game_log": team_games(team, season),
        }
    return out
