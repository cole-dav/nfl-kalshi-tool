from __future__ import annotations

import pytest

import server


@pytest.mark.parametrize("raw,want", [("1", 1), ("22", 22), ("0", None), ("23", None), ("999", None), ("-1", None),
                                      ("x", None), ("", None), ("²", None)])
def test_week_param(raw, want):
    assert server._week_param({"week": [raw]}) == want
    assert server._week_param({}) is None
