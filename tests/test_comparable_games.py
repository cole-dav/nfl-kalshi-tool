from __future__ import annotations

import pandas as pd
import pytest

import comparable_games as cg


@pytest.mark.parametrize("weather,roof,tag", [
    ("Rain Temp: 50° F, Humidity: 97%, Wind: NE 9 mph", "outdoors", "rain"),
    ("Light Snow Temp: 28° F, Wind: W 6 mph", "outdoors", "snow"),
    ("Sunny Temp: 50° F, Humidity: 39%, Wind: NE 18 mph", "outdoors", "wind"),
    ("Sunny Temp: 50° F, Wind: NE 4 mph", "outdoors", None),
    ("Rain Temp: 50° F", "dome", None),
    (None, "outdoors", None),
])
def test_adverse_weather(weather, roof, tag):
    assert cg._adverse(weather, roof) == tag


def _log():
    rows = []
    # PIT: Rodgers W1-W4 vs defenses ranked 2, 5, 20, 30; Rudolph W5 (rain) and W6 vs ranks 4 and 25
    for wk, opp, rank, qb, wx, epa in [(1, "A", 2, "Rodgers", None, -0.2), (2, "B", 5, "Rodgers", "rain", -0.4),
                                       (3, "C", 20, "Rodgers", None, 0.1), (4, "D", 30, "Rodgers", None, 0.3),
                                       (5, "E", 4, "Rudolph", "rain", 0.0), (6, "F", 25, "Rudolph", None, 0.2)]:
        rows.append({"team": "PIT", "week": wk, "opp": opp, "home": True, "qb": qb, "opp_qb": "x", "pf": 20, "pa": 17,
                     "weather": wx, "opp_def_rank": rank, "opp_off_rank": 10,
                     **{f"off_{k}": epa for k in ("epa", "success", "epa_db", "epa_rush", "ypc", "epa_1h", "epa_2h")},
                     "off_neutral_pass": 0.5 + (0.1 if rank <= 8 else 0.0),
                     **{f"def_{k}": 0.0 for k in ("epa", "success", "epa_db", "epa_rush", "ypc", "epa_1h", "epa_2h", "neutral_pass")}})
    log = pd.DataFrame(rows)
    log.attrs["def_rank"] = {"JAX": 3}
    log.attrs["off_rank"] = {"JAX": 7}
    return log


def test_offense_vs_similar_defenses_filters_weather_and_tracks_qb_change(monkeypatch):
    monkeypatch.setattr(cg, "game_log", lambda season=None: _log())
    out = cg.unit_vs_similar("PIT", "JAX", "off")
    # defenses ranked 3 +/- 6 in normal weather: only W1 (W2 rain, W5 rain)
    assert out["similar"]["games"] == 1 and out["similar"]["opponents"] == ["W1 A"]
    assert out["similar_incl_weather"]["games"] == 3                              # thin sample: weather games added, tagged
    assert "W2 B (rain)" in out["similar_incl_weather"]["opponents"]
    assert out["weather_games_excluded"] == ["W2 vs B (rain)", "W5 vs E (rain)"]
    cq = out["current_qb"]
    assert cq["qb"] == "Rudolph" and cq["starts_in_a_row"] == 2 and cq["games"] == 2   # weather game kept for the new QB
    assert cq["games_list"] == ["W5 E (rain)", "W6 F"]
    assert out["plan_shift_neutral_pass"] == pytest.approx(0.6 - 0.55, abs=1e-3)  # passes more vs strong defenses
    assert out["last4_normal_weather"]["games"] == 4                              # W1, W3, W4, W6
