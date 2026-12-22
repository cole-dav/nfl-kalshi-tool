from __future__ import annotations

import pandas as pd
import pytest

import nflverse_data as nd


def _roster(*rows):
    return pd.DataFrame(rows, columns=["full_name", "status", "sportradar_id", "team"])


@pytest.fixture
def roster(monkeypatch):
    box = {"df": _roster(("Cut Guy", "CUT", "sr-0", "X"), ("Josh Allen", "ACT", "sr-1", "BUF"),
                         ("Josh Allen", "ACT", "sr-2", "JAX"), ("Marvin Harrison Jr.", "RES", "sr-3", "ARI"),
                         ("Amon-Ra St. Brown", "ACT", None, "DET"), (None, "ACT", None, "NYG"))}
    monkeypatch.setattr(nd, "load_rosters", lambda season=None: box["df"])
    monkeypatch.setattr(nd, "_roster_indexes", {})
    return box


@pytest.mark.parametrize("name,team", [
    ("josh allen", "BUF"), ("Marvin Harrison", "ARI"), ("AMONRA ST BROWN", "DET"),
    ("M. Harrison", "ARI"),   # unique last name
    ("J. Allen", None),       # two Allens
    ("Cut Guy", None), ("Nobody Here", None), ("...", None),
])
def test_lookup(roster, name, team):
    row = nd.find_player_in_roster(name=name)
    assert (row["team"] if row is not None else None) == team


def test_sportradar_then_name(roster):
    assert nd.find_player_in_roster(sportradar_id="sr-2")["team"] == "JAX"
    assert nd.find_player_in_roster(name="Marvin Harrison", sportradar_id="nope")["team"] == "ARI"


def test_refetched_roster_rebuilds_the_index(roster):
    assert nd.find_player_in_roster(name="New Guy") is None
    roster["df"] = _roster(("New Guy", "ACT", "sr-9", "DAL"))
    assert nd.find_player_in_roster(name="New Guy")["team"] == "DAL"
    assert nd.find_player_in_roster(name="Josh Allen") is None
