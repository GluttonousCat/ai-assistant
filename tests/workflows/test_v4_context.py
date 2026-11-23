from datetime import date

import numpy as np
import pandas as pd
import pytest

from tests.skills.quant.test_tranches import fixture
from workflows.quant.inputs.v4_context import stock_limits
from workflows.quant.inputs.v4_limits import fetch_session


def test_limits_join_by_code_session_keeps_original_and_detects_conflict():
    stock, clock = fixture([10, 10, 10])
    stock.data["up_limit"][:] = [11, np.nan, np.nan]
    stock.data["down_limit"][:] = [9, np.nan, np.nan]
    official = pd.DataFrame(
        {"up_limit": [12.0, 11.0], "down_limit": [8.0, 9.0]},
        index=clock[[1, 0]].normalize(),
    )
    fixed, stats = stock_limits(stock, official)
    assert stats == {"rows": 3, "added": 1, "missing": 1}
    assert fixed.data["up_limit"][:2].tolist() == [11, 12]
    assert np.isnan(fixed.data["up_limit"][2]) and np.isnan(stock.data["up_limit"][1])
    official.loc[clock[0].normalize(), "up_limit"] = 22.0
    with pytest.raises(ValueError, match="disagree"):
        stock_limits(stock, official)


def test_official_limit_pages_are_scoped_to_requested_session():
    class Provider:
        def stk_limit(self, **kwargs):
            return pd.DataFrame(
                [
                    dict(
                        ts_code="600000.SH",
                        trade_date="20261117",
                        up_limit=11,
                        down_limit=9,
                    )
                ]
            )

    with pytest.raises(ValueError, match="misaligned"):
        fetch_session(Provider(), date(2026, 11, 18))
