"""
Production-based matchup numbers for the week-feed writer: the "over expected"
family and team efficiency, offense vs the opposing defense, with league ranks.

  * Passing yards over expected per attempt (PYOE/att), from nflverse
    play-by-play: actual passing yards minus cp * (air yards + expected YAC)
    on every attempt with a completion probability -- computed both for an
    offense and allowed by a defense. Also CPOE and YAC over expected.
  * Rush yards over expected (RYOE/att) per offense and per back, from Next
    Gen Stats (NGS only tracks it for ball carriers, so there's no defensive
    RYOE; defenses get EPA/rush and YPC allowed instead).
  * Per-player NGS for each team's QB, top backs and top targets.

All team codes are nflverse codes.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

import nflverse_data as nd
import team_tendencies as tt

MIN_ATT_QB = 40
MIN_ATT_RB = 15
MIN_TGT = 12


def _pass_rows(pbp: pd.DataFrame) -> pd.DataFrame:
    p = pbp[(pbp["pass_attempt"] == 1) & (pbp["sack"] != 1) & pbp["posteam"].notna()].copy()
    p = p[p["cp"].notna() & p["air_yards"].notna()]
    xyac = p["xyac_mean_yardage"].fillna(0)
    p["exp_yds"] = p["cp"] * (p["air_yards"] + xyac)
    p["act_yds"] = np.where(p["complete_pass"] == 1, p["yards_gained"], 0.0)
    p["yacoe"] = np.where((p["complete_pass"] == 1) & p["xyac_mean_yardage"].notna(),
                          p["yards_after_catch"] - p["xyac_mean_yardage"], np.nan)
    return p


@nd.memo_on_data("pbp")
def passing_oe_table(season: int | None = None) -> pd.DataFrame:
    """One row per team: offense (off_*) and allowed by its defense (def_*)."""
    p = _pass_rows(nd.load_pbp(season))
    out = []
    for key, pre in (("posteam", "off"), ("defteam", "def")):
        g = p.groupby(key)
        t = pd.DataFrame({
            f"{pre}_att": g.size(),
            f"{pre}_pyoe": g["act_yds"].sum().sub(g["exp_yds"].sum()).div(g.size()),
            f"{pre}_cpoe": g["cpoe"].mean(),
            f"{pre}_yacoe": g["yacoe"].mean(),
        })
        t.index.name = "team"
        out.append(t)
    return out[0].join(out[1], how="outer").reset_index()


def _ngs(stat: str, season: int) -> pd.DataFrame:
    d = nd.load_nextgen(stat, season)
    if (d["week"] == 0).any():
        d = d[(d["week"] == 0) & (d["season_type"] == "REG")]
    return d


@nd.memo_on_data("ngs_rushing")
def rushing_oe_table(season: int | None = None) -> pd.DataFrame:
    """Team RYOE/att, attempts-weighted over every NGS ball carrier."""
    r = _ngs("rushing", season or nd.current_season())
    g = r.groupby("team_abbr")
    return pd.DataFrame({"off_ryoe": g["rush_yards_over_expected"].sum() / g["rush_attempts"].sum(),
                         "off_rush_att_ngs": g["rush_attempts"].sum()}).rename_axis("team").reset_index()


def _rank(tbl: pd.DataFrame, team: str, key: str, high_good: bool) -> dict:
    valid = tbl.dropna(subset=[key])
    row = valid[valid["team"] == team]
    if row.empty:
        return {"value": None}
    rank = valid[key].rank(ascending=not high_good, method="min")[row.index[0]]
    return {"value": round(float(row[key].iloc[0]), 3), "rank": int(rank), "lg": round(float(valid[key].mean()), 3)}


# Tendency metrics handed to the writer: (key, high is good for the offense).
# None = a style tendency, not good/bad.
TENDENCY_KEYS = [
    ("epa_play", True), ("success", True), ("explosive", True), ("epa_rush", True), ("ypc", True),
    ("sack_rate", False), ("three_out", False), ("third_conv", True), ("td_drive", True), ("rz_td", True),
    ("rz_trips_pg", True), ("pts_1h", True), ("pts_2h", True), ("giveaway_drive", False),
    ("neutral_pass", None), ("proe", None), ("pass_script15", None), ("pass_leading", None),
    ("pass_trailing", None), ("plays_per_game", None), ("sec_per_play", None), ("drives_per_game", None),
    ("tgt_wr", None), ("tgt_te", None), ("tgt_rb", None), ("adot", None), ("deep_rate", None),
]
DEFENSE_KEYS = ["epa_play", "success", "explosive", "epa_rush", "ypc", "sack_rate", "three_out", "third_conv",
                "td_drive", "rz_td", "pts_1h", "pts_2h", "giveaway_drive", "proe",
                "tgt_wr", "tgt_te", "tgt_rb", "epa_tgt_wr", "epa_tgt_te", "epa_tgt_rb"]


def _tend(side: dict, key: str) -> dict | None:
    m = side.get(key)
    if not m or m.get("value") is None:
        return None
    v = m.get("blend", m["value"])
    out = {"value": round(v, 3), "lg": round(m["lg"], 3) if m.get("lg") is not None else None}
    if m.get("rank") is not None:
        out["rank"] = m["rank"]
    return out


def team_profile(team: str, tend: dict, season: int | None = None) -> dict:
    """Offense and defense numbers for one team. `tend` is
    team_tendencies.team_tendencies(team). Rates are season values regressed
    toward last season early in the year; rank 1 = best (or highest, for
    pure tendencies) of 32."""
    season = season or nd.current_season()
    po, ro = passing_oe_table(season), rushing_oe_table(season)
    off = {k: _tend(tend["off"], k) for k, _ in TENDENCY_KEYS}
    off.update(pass_yds_oe_per_att=_rank(po, team, "off_pyoe", True), cpoe=_rank(po, team, "off_cpoe", True),
               yac_oe=_rank(po, team, "off_yacoe", True), rush_yds_oe_per_att=_rank(ro, team, "off_ryoe", True))
    dfn = {k: _tend(tend["def"], k) for k in DEFENSE_KEYS}
    # for a defense, allowing less is better
    dfn.update(pass_yds_oe_allowed_per_att=_rank(po, team, "def_pyoe", False),
               cpoe_allowed=_rank(po, team, "def_cpoe", False), yac_oe_allowed=_rank(po, team, "def_yacoe", False))
    return {"games": tend.get("games"), "offense": {k: v for k, v in off.items() if v},
            "defense": {k: v for k, v in dfn.items() if v}}


def key_players(team: str, season: int | None = None) -> dict:
    """NGS season numbers for a team's QB(s), top backs and top targets."""
    season = season or nd.current_season()
    p, r, c = _ngs("passing", season), _ngs("rushing", season), _ngs("receiving", season)
    p, r, c = p[p["team_abbr"] == team], r[r["team_abbr"] == team], c[c["team_abbr"] == team]

    def rnd(v, d=2):
        return None if v is None or pd.isna(v) else round(float(v), d)

    qbs = [{"name": x.player_display_name, "att": int(x.attempts), "cpoe": rnd(x.completion_percentage_above_expectation, 1),
            "time_to_throw": rnd(x.avg_time_to_throw), "air_yds_diff": rnd(x.avg_air_yards_differential, 1),
            "aggressiveness": rnd(x.aggressiveness, 1), "ypa": rnd(x.pass_yards / x.attempts if x.attempts else None, 1)}
           for x in p[p["attempts"] >= MIN_ATT_QB].sort_values("attempts", ascending=False).head(2).itertuples()]
    backs = [{"name": x.player_display_name, "att": int(x.rush_attempts), "ryoe_per_att": rnd(x.rush_yards_over_expected_per_att),
              "ypc": rnd(x.avg_rush_yards, 1), "stacked_box_pct": rnd(x.percent_attempts_gte_eight_defenders, 0),
              "efficiency": rnd(x.efficiency)}
             for x in r[r["rush_attempts"] >= MIN_ATT_RB].sort_values("rush_attempts", ascending=False).head(3).itertuples()]
    targets = [{"name": x.player_display_name, "pos": x.player_position, "tgt": int(x.targets),
                "separation": rnd(x.avg_separation), "yac_oe": rnd(x.avg_yac_above_expectation),
                "catch_pct": rnd(x.catch_percentage, 0), "air_yds_share": rnd(x.percent_share_of_intended_air_yards, 0)}
               for x in c[c["targets"] >= MIN_TGT].sort_values("targets", ascending=False).head(4).itertuples()]
    return {"qb": qbs, "backs": backs, "targets": targets}


def matchup_profile(away: str, home: str, season: int | None = None) -> dict:
    """Both teams' profiles plus key players, ready for the writer."""
    season = season or nd.current_season()
    out = {}
    for team in (away, home):
        prof = team_profile(team, tt.team_tendencies(team, season), season)
        prof["key_players_ngs"] = key_players(team, season)
        out[nd.nflverse_to_kalshi_team(team)] = prof
    return out
