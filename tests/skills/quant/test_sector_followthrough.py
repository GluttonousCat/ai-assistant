import pandas as pd

from skills.quant.sector_followthrough import HOUR_ENDS, measure, prior_evidence


def test_completed_closes_and_split_adjustment_define_confirmation():
    dates = pd.bdate_range("2026-01-05", periods=6)
    stamps = [d + h for d in dates for h in HOUR_ENDS]
    hours = pd.DataFrame(dict(open=10., high=11., close=10., adj_factor=1., volume=100), index=stamps)
    trigger = stamps[2]
    hours.loc[stamps[4], "high"] = 12.
    hours.loc[stamps[5]:, ["open", "high", "close"]] /= 2
    hours.loc[stamps[5]:, "adj_factor"] = 2.
    hours.loc[stamps[7], ["high", "close"]] = [6.1, 6.]
    assert measure(hours, trigger, dates[1:], 10.) == dict(held=True, higher=False, confirmed=False)
    hours.loc[stamps[7], "close"] = 6.1
    assert measure(hours, trigger, dates[1:], 10.)["confirmed"]
    hours.loc[stamps[-1], "close"] = 4.9
    assert measure(hours, trigger, dates[1:], 10.) == dict(held=False, higher=True, confirmed=False)
    assert measure(hours.drop(stamps[7]), trigger, dates[1:], 10.) is None
    assert measure(hours, trigger, dates[1:4], 10.) is None


def test_peer_history_excludes_self_immature_stale_and_repeated_names():
    c = dict(code="self", sector="S", family="F", step=30, key="k")
    def row(code, entry, success):
        return dict(c, code=code, entry_step=entry, mature_step=entry+4, confirmed=success)
    data = [row("self", 21, False), row("old", 9, False), row("future", 26, False),
            row("a", 20, False), row("a", 23, True), row("b", 23, False), row("c", 21, True)]
    assert prior_evidence(data, [c]) == {"k": (3, 2/3)}
    assert prior_evidence(data[:-1], [c]) == {"k": (2, None)}


def test_fifth_peer_tie_does_not_depend_on_stock_order():
    c = dict(code="self", sector="S", family="F", step=30, key="k")
    rows = [dict(c, code=str(i), entry_step=day, mature_step=day+4, confirmed=i % 2 == 0)
            for i, day in enumerate([23, 22, 21, 20, 19, 19, 18])]
    assert prior_evidence(rows, [c]) == prior_evidence(rows[::-1], [c]) == {"k": (6, .5)}
