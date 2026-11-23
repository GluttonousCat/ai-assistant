from types import SimpleNamespace

import numpy as np
import pandas as pd

from skills.quant.v4_price_path import price_path_priorities, price_path_rules


def test_rank_uses_decision_day_peers_and_accepts_unequal_stock_histories():
    clock = pd.bdate_range("2026-01-01", periods=80) + pd.Timedelta(hours=15)
    owners = [0, 1, 2, 0, 0]
    dates = [62, 62, 62, 10, 70]
    rows = pd.DataFrame(
        dict(stock=owners, day=clock[dates].normalize(), close_location=0.75)
    )

    def compute(end):
        stocks = []
        for i in range(3):
            start = 59 if i == 2 else 0
            x = np.arange(start, end)
            close = 10 + i + 0.1 * x + np.sin(x / (2 + i)) / 5
            data = dict(
                adjusted_close=close,
                adjusted_open=close - 0.1,
                adjusted_high=close + 0.4 - 0.1 * i,
                adjusted_low=close - 0.3,
                amount=(1 + (x % (i + 2))) * 1e8,
            )
            stocks.append(SimpleNamespace(times=clock[start:end], data=data))
        kept = rows.loc[rows.day <= clock[end - 1].normalize()]
        return price_path_priorities(
            SimpleNamespace(series=stocks, rows=kept), clock[:end]
        )

    short, extended = compute(65), compute(80)
    for key, scores in short.items():
        np.testing.assert_allclose(scores, extended[key][:4], equal_nan=True)
        assert np.isfinite(scores[:2]).all()
        assert np.isnan(scores[2])
    rules = price_path_rules()
    assert {r.ranking for r in rules[1:]} == set(short)
    assert len(rules) == len({r.key for r in rules})
