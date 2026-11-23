from dataclasses import replace

import pytest

from tests.skills.quant.test_tranches import fixture
from workflows.quant.studies.v4_confirmation_validation import _tail


def test_only_unfinished_windows_are_extended_and_confirmations_must_match(monkeypatch):
    stock, clock = fixture([10.0] * 7)
    early = {**stock.signals[0], "i": 0, "leg": "early"}
    late = {**early, "i": 3, "leg": "late"}
    stocks = {"seed": [replace(stock, signals=[early, late])]}
    family = early["family"]
    support = {(stock.code, family, s["leg"]): s["stop"] for s in (early, late)}
    first = {"decision": clock[4].isoformat()}
    next_day = {"decision": clock[5].isoformat()}
    previous = {stock.code: {(family, "early"): [], (family, "late"): [first]}}

    def read_tail(_, sessions, chosen):
        [selected] = chosen["seed"]
        assert selected.signals == [late]
        return {stock.code: {(family, "late"): [first, next_day]}}, []

    monkeypatch.setattr(
        "workflows.quant.studies.v4_confirmation_validation._events", read_tail
    )
    cutoff = str(clock[4].date())
    assert _tail(None, clock, stocks, previous, support, cutoff)[stock.code][
        family, "late"
    ] == [first, next_day]
    previous[stock.code][family, "late"] = []
    with pytest.raises(ValueError, match="changed before"):
        _tail(None, clock, stocks, previous, support, cutoff)
