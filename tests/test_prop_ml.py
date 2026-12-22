"""Trained prop model: weights file sanity, and the wiring into prop_model."""

import re
import types

import numpy as np
import pytest

import prop_ml as ml
import prop_model as pm
import team_tendencies as tt


def test_every_tendency_prop_model_reads_exists():
    """A key missing from METRICS silently turns its adjustment off."""
    used = set(re.findall(r'_bv\(\w+, "(\w+)"\)', open(pm.__file__).read()))
    assert used and used <= {m[1] for m in tt.METRICS}


def test_weights_match_code():
    model = ml.load_model()
    assert set(model["families"]) == set(ml.FAMILIES)
    for name, fam in model["families"].items():
        assert fam["features"] == ml.FAMILIES[name][2]
        assert len(fam["coef"]) == len(fam["features"]) == len(fam["median"]) == len(fam["scale"])
        assert fam["holdout"]["logloss"] < fam["holdout"]["naive_logloss"]


@pytest.mark.parametrize("name", list(ml.FAMILIES))
def test_spread_gives_valid_distribution(name):
    fam = ml.load_model()["families"][name]
    for mean in (0.3, 5.0, 40.0, 250.0):
        dist = pm.StatDist(fam["kind"], mean, **ml.spread(fam, mean))
        sf = [dist.sf(x) for x in (0.5, 5.5, 50.5, 300.5)]
        assert all(0 <= p <= 1 for p in sf) and sf == sorted(sf, reverse=True)


def test_shifted_never_sees_own_or_future_games():
    import pandas as pd
    d = pd.DataFrame({"k": ["a"] * 3 + ["b"] * 2, "t": [1, 2, 3, 1, 2], "x": [10.0, 20.0, np.nan, 5.0, 7.0]})
    r = ml._shifted(d, "k", ["x"], 1, "p_")["p_x"]
    assert np.isnan(r[0]) and r[1] == 10 and np.isnan(r[3]) and r[4] == 5
    assert r[2] == pytest.approx((20 + 10 * 0.5) / 1.5)


def test_project_uses_trained_mean_and_spread(monkeypatch):
    monkeypatch.setattr(pm, "resolve_gsis", lambda *a: ("00-1", "WR"))
    monkeypatch.setattr(pm, "player_history", lambda g: None)
    ctx = pm.GameContext(injuries={"joe smith": "Questionable"})
    trained = {("00-1", "RECYDS"): {"mean": 62.0, "kind": "lognormal", "cv": 0.7, "p0": 0.04}}
    p = pm.project("x", "Joe Smith", "SEA", "RECYDS", ctx, [], trained)
    assert p.dist.mean == 62.0 and p.dist.cv == 0.7 and p.dist.p0 == 0.04


def test_trained_projections_failure_falls_back(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("nflverse down")
    monkeypatch.setattr(ml, "project_game", boom)
    monkeypatch.setattr(pm, "_weather", lambda ev: None)
    ev = types.SimpleNamespace(home="ARI", away="SEA", nflverse={"game_id": "g"},
                               model=types.SimpleNamespace(mu_m=0.0, mu_t=44.0))
    assert pm.trained_projections(ev, {}, pm.GameContext()) == {}
