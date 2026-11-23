import numpy as np
import pandas as pd
import pytest

from skills.quant.v4_signal_features import RANK_FIELDS
from tests.skills.trend.test_volume_trend import _frames
from workflows.quant.inputs.v4_features import prepare_stock
from workflows.quant.studies.volume_trend_30f import assemble


def _panel(setup):
    hour, half, market = _frames(setup)
    frames = {}
    for name, bars in (("60F", hour), ("30F", half)):
        older = bars.copy()
        older["bar_end"] -= pd.Timedelta(weeks=4)
        frames[name] = pd.concat([older, bars], ignore_index=True).assign(
            ts_code="sample", amount=40e6
        )
    h = frames["60F"]
    rows = h.groupby(h.bar_end.dt.normalize()).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    frames["1D"] = rows.assign(
        bar_end=rows.index + pd.Timedelta(hours=15),
        ts_code="sample",
        amount=40e6 + np.arange(len(rows)) * 1e6,
        adj_factor=1.0,
        up_limit=150.0,
        down_limit=80.0,
    ).reset_index(drop=True)
    return dict(
        members=[dict(ts_code="sample", name="sample")],
        frames=frames,
        calendar=market.trade_date.tolist(),
        market=market,
    )


@pytest.mark.parametrize("setup", ["pullback", "reversal"])
def test_factor_bank_reproduces_frozen_controls_and_trailing_arrays(setup):
    payload = _panel(setup)
    member = payload["members"][0]
    stock, issue = prepare_stock(
        member, payload["frames"], payload["market"], payload["calendar"]
    )
    reference, excluded = assemble(payload)
    assert not issue and not excluded
    for arm, flag in (("hourly_30f", "native_30f"), ("hourly_30f_market", "baseline")):
        (prior,) = reference[arm]
        assert prior.signals
        actual = [s for s in stock.signals if s["evidence"][flag]]
        for sig in actual:
            assert all(k in sig["evidence"] for k in RANK_FIELDS)
        assert [{k: v for k, v in s.items() if k != "evidence"} for s in actual] == [
            {k: v for k, v in s.items() if k != "evidence"} for s in prior.signals
        ]
        for key in prior.data:
            np.testing.assert_array_equal(stock.data[key], prior.data[key])


def test_end_of_day_factors_ignore_later_prices_and_have_strict_prior_liquidity():
    payload = _panel("reversal")
    member = payload["members"][0]
    stock, _ = prepare_stock(
        member, payload["frames"], payload["market"], payload["calendar"]
    )
    day = stock.times[-1].normalize()
    features = stock.signals[-1]["evidence"]
    daily = payload["frames"]["1D"].set_index("bar_end")
    market = payload["market"].set_index("trade_date").close
    expected_ret = (daily.close.iloc[-1] / daily.close.iloc[-6] - 1) * 100
    expected_market = (
        market.loc[day] / market.iloc[market.index.get_loc(day) - 5] - 1
    ) * 100
    assert features["ret5"] == pytest.approx(expected_ret)
    assert features["rs5"] == pytest.approx(expected_ret - expected_market)
    # Missing exchange days disrupt the 20-day lagged liquidity window.
    assert features["prior_amount20"] is None
    later = pd.DataFrame(dict(trade_date=[day + pd.offsets.BDay()], close=[999.0]))
    market2 = pd.concat([payload["market"], later], ignore_index=True)
    replay, _ = prepare_stock(
        member, payload["frames"], market2, market2.trade_date.tolist()
    )
    assert replay.signals == stock.signals
