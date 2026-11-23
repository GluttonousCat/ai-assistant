from types import SimpleNamespace

import numpy as np
import pandas as pd

from skills.quant.v4_order_flow import flow_evidence


def test_current_night_flow_cannot_change_an_earlier_evening_decision():
    dates = pd.bdate_range("2026-01-02", periods=20)
    codes = ["A", "B"]
    records = pd.DataFrame(
        index=pd.MultiIndex.from_product([dates, codes], names=["day", "code"])
    )
    for field in (
        "buy_lg_amount",
        "buy_elg_amount",
        "sell_lg_amount",
        "sell_elg_amount",
        "net_mf_amount",
        "turnover_rate_f",
        "turnover_rate",
        "circ_mv",
    ):
        records[field] = np.arange(len(records), dtype=float) + 1
    stocks = [
        SimpleNamespace(code=c, times=dates, data={"amount": np.full(len(dates), 2e7)})
        for c in codes
    ]
    rows = pd.DataFrame(dict(stock=[0, 0], day=dates[-2:]))
    book = SimpleNamespace(series=stocks, rows=rows)
    before = flow_evidence(book, dates, records)
    records.loc[(dates[-2], "A"), "buy_elg_amount"] += 1e5
    after = flow_evidence(book, dates, records)
    pd.testing.assert_series_equal(before.iloc[0], after.iloc[0])
    assert after.flow.iloc[1] > before.flow.iloc[1]
