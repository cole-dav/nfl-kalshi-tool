"""Leg lists come from anonymous visitors: cap them, and never let one steer a Kalshi URL."""

from __future__ import annotations

import pytest

import combo
import fair_value as fv
import kalshi_book as kb
import scenario_sim as ss

BAD_TICKERS = ["?limit=1000&status=open", "../portfolio/balance", "A/B", "A%2FB", "A B", "A\n", "", None, 7, "A" * 200]


@pytest.fixture
def kalshi(monkeypatch):
    calls = []

    def fake(path, params=None):
        calls.append(path)
        return {}
    monkeypatch.setattr(combo, "public_get", fake)
    monkeypatch.setattr(kb, "public_get", fake)
    return calls


def test_valid_ticker():
    assert kb.valid_ticker("KXNFLPASSYDS-26SEP27CARCLE-CARBYOUNG9-150")
    assert kb.valid_ticker("KXNFLTOTAL-26OCT04SEAARI-44.5")
    assert not any(kb.valid_ticker(t) for t in BAD_TICKERS)


@pytest.mark.parametrize("ticker", [t for t in BAD_TICKERS if t])
def test_bad_tickers_never_reach_kalshi(kalshi, ticker):
    with pytest.raises(combo.ComboError):
        combo.validate([{"market_ticker": ticker}])
    with pytest.raises(ss.ScenarioError):
        ss.price_legs([{"market_ticker": ticker}])
    assert kalshi == []


@pytest.mark.parametrize("legs", [[1], {"a": 1}, "x"])
def test_malformed_legs(kalshi, legs):
    with pytest.raises(combo.ComboError):
        combo.validate(legs)


def test_combo_leg_cap(kalshi):
    legs = [{"market_ticker": f"T{i}"} for i in range(combo.MAX_LEGS + 1)]
    with pytest.raises(combo.ComboError):
        combo.validate(legs)
    assert kalshi == []
    assert len(combo.validate(legs[:-1])["legs"]) == combo.MAX_LEGS


def test_price_legs_caps_fetches_outside_the_model(kalshi, monkeypatch):
    def closed(*a, **k):
        raise ValueError("closed")
    monkeypatch.setattr(fv, "load_event", closed)
    out = ss.price_legs([{"market_ticker": f"X-{i}"} for i in range(40)])
    assert len(kalshi) == ss.MAX_UNMODELLED and len(out["legs"]) == 40
    assert "more than" in out["legs"][-1]["error"] and "not found" in out["legs"][0]["error"]
    with pytest.raises(ss.ScenarioError):
        ss.price_legs([{"market_ticker": f"X-{i}"} for i in range(ss.MAX_LEGS + 1)])
