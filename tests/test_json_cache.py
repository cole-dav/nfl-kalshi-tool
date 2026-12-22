"""cache/structured_targets.json must survive bad files and concurrent writers."""

from __future__ import annotations

import threading

import pytest

import kalshi_markets as km


@pytest.fixture(autouse=True)
def _dir(monkeypatch, tmp_path):
    monkeypatch.setattr(km, "CACHE_DIR", str(tmp_path))


@pytest.mark.parametrize("text", ['{"a": {"na', "", "[1]", '{"a": 1}}'])
def test_corrupt_cache_reads_as_empty_and_heals(tmp_path, text):
    (tmp_path / "structured_targets.json").write_text(text)
    assert km.MarketIndex()._structured_target_cache == {}
    km._save_json_cache("structured_targets.json", {"id": {"name": "x"}})
    assert km.MarketIndex()._structured_target_cache == {"id": {"name": "x"}}


def test_readers_never_see_a_partial_write(tmp_path):
    data = {str(i): {"name": "n" * 100} for i in range(500)}
    km._save_json_cache("t.json", data)
    stop = threading.Event()

    def write():
        while not stop.is_set():
            km._save_json_cache("t.json", data)

    writers = [threading.Thread(target=write) for _ in range(2)]
    for w in writers:
        w.start()
    try:
        assert all(len(km._load_json_cache("t.json")) == 500 for _ in range(100))
    finally:
        stop.set()
        for w in writers:
            w.join()
    assert [p.name for p in tmp_path.iterdir()] == ["t.json"]  # no temp files left
