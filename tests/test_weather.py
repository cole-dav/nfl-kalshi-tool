from __future__ import annotations

import pytest
import requests

import weather as wx


class _Resp:
    def __init__(self, status: int):
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return {"hourly": {"time": ["2026-12-20T13:00"], "temperature_2m": [40], "precipitation_probability": [10],
                           "wind_speed_10m": [8], "wind_gusts_10m": [15]}}


@pytest.fixture
def calls(monkeypatch):
    """Record Open-Meteo requests; tests set the status each returns."""
    log = {"n": 0, "status": 200}

    def fake_get(url, params=None, timeout=None):
        log["n"] += 1
        return _Resp(log["status"])

    monkeypatch.setattr(wx.requests, "get", fake_get)
    monkeypatch.setattr(wx.time, "sleep", lambda s: None)
    wx._cache.clear()
    return log


def test_same_game_is_fetched_once(calls):
    for _ in range(5):
        res = wx.get_game_weather(42.7, -73.8, "2026-12-20", "13:00", "outdoor")
    assert res["forecast_available"] and res["wind_speed_mph"] == 8
    assert calls["n"] == 1


def test_rate_limit_is_not_retried(calls):
    calls["status"] = 429
    res = wx.get_game_weather(42.7, -73.8, "2026-12-20", "13:00", "outdoor")
    assert not res["forecast_available"]
    assert calls["n"] == 1
    # and the failure is cached too, so the warmer doesn't hammer a limited API
    wx.get_game_weather(42.7, -73.8, "2026-12-20", "13:00", "outdoor")
    assert calls["n"] == 1


def test_other_errors_still_retry(calls):
    calls["status"] = 503
    wx.get_game_weather(42.7, -73.8, "2026-12-20", "13:00", "outdoor")
    assert calls["n"] == 3
