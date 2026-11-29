from dataclasses import asdict

import numpy as np
import pandas as pd
import pytest

from skills.quant.adaptive_policy import SessionPolicy
from skills.quant.prepare import MarketSeries
from skills.quant.tranches import TrancheConfig
from workflows.quant.studies.entry_distance_tail import extend_cash


def cash_case():
    dates = ["2026-11-23", "2026-11-24"]
    stock_code = "000975.SZ"
    policy = SessionPolicy("defensive", .25, 0., False, (.4, .4, .2), (.5, .3, .2), (3., 5.), 2., 3.)
    terms = [dict(asdict(policy), observed_date=day) for day in dates]
    proposals = [dict(ts_code=stock_code, pattern="base_rebound", trend60={"origin": day}, opportunity_rank=0)
                 for day in dates]
    data = {key: np.array([10., 10.1]) for key in ("open", "high", "low", "close",
                                                    "adjusted_open", "adjusted_high", "adjusted_low", "adjusted_close")}
    data["scale"] = np.ones(2)
    signals = [dict(i=i, preferred=True, leg=day, family="base_rebound", evidence={"opening_bid_mode": "uncapped"})
               for i, day in enumerate(dates)]
    series = MarketSeries(stock_code, "", pd.NaT, pd.DatetimeIndex(dates) + pd.Timedelta(hours=15), data, signals)
    screens = {day: (dict(market_policy=terms[i], eligible=0), [proposals[i]], {}) for i, day in enumerate(dates)}
    report = dict(open_positions=[], config=asdict(TrancheConfig()), reservations=[], metrics={}, trades=[],
                  equity=[dict(date=dates[0], cash=1e6, equity=1e6, exposure=0., positions=0, decision_policy=terms[0])],
                  execution_audit=dict(no_next_bar=1, signals=1))
    return dates, screens, report, [series]


def test_cash_extension_rechecks_prior_terminal_auction_and_leaves_final_signal_pending():
    dates, screens, report, stocks = cash_case()
    extend_cash(report, screens, dates, stocks)
    assert report["execution_audit"] == {"signals": 2, "no_next_bar": 1}
    assert report["reservations"][-1]["orders"] == []
    assert report["equity"][-1]["cash"] == report["metrics"]["ending_equity"] == 1e6


def test_cash_extension_rejects_executable_next_open_and_existing_inventory():
    dates, screens, report, stocks = cash_case()
    screens[dates[0]][0]["eligible"] = 1
    with pytest.raises(ValueError, match="actual auction"):
        extend_cash(report, screens, dates, stocks)
    report["open_positions"] = [{"ts_code": "000975.SZ"}]
    with pytest.raises(ValueError, match="flat account"):
        extend_cash(report, screens, dates, stocks)
