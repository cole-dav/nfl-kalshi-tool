from __future__ import annotations

import pandas as pd
import pytest

import advanced_metrics as am


def test_pass_yards_over_expected_for_offense_and_defense():
    # two NYG attempts vs WAS: a 20-yard completion with cp .5 on a 10-air-yard throw (+5 xYAC)
    # -> expected .5*15 = 7.5, actual 20; an incompletion with cp .8 on 5 air (+3 xYAC) -> expected 6.4, actual 0.
    pbp = pd.DataFrame([
        {"posteam": "NYG", "defteam": "WAS", "pass_attempt": 1, "sack": 0, "cp": 0.5, "air_yards": 10,
         "xyac_mean_yardage": 5, "complete_pass": 1, "yards_gained": 20, "yards_after_catch": 10, "cpoe": 50},
        {"posteam": "NYG", "defteam": "WAS", "pass_attempt": 1, "sack": 0, "cp": 0.8, "air_yards": 5,
         "xyac_mean_yardage": 3, "complete_pass": 0, "yards_gained": 0, "yards_after_catch": None, "cpoe": -80},
        {"posteam": "NYG", "defteam": "WAS", "pass_attempt": 1, "sack": 1, "cp": None, "air_yards": None,
         "xyac_mean_yardage": None, "complete_pass": 0, "yards_gained": -7, "yards_after_catch": None, "cpoe": None},
    ])
    rows = am._pass_rows(pbp)
    assert len(rows) == 2                                   # the sack is not a pass attempt here
    pyoe = (rows["act_yds"].sum() - rows["exp_yds"].sum()) / len(rows)
    assert pyoe == pytest.approx((20 - 7.5 - 6.4) / 2)
    assert rows["yacoe"].dropna().tolist() == [5]           # 10 YAC vs 5 expected, completions only


def test_rank_direction():
    tbl = pd.DataFrame({"team": ["A", "B", "C"], "x": [1.0, 3.0, 2.0]})
    assert am._rank(tbl, "B", "x", True)["rank"] == 1
    assert am._rank(tbl, "B", "x", False)["rank"] == 3
    assert am._rank(tbl, "Z", "x", True) == {"value": None}
