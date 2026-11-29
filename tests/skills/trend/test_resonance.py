import pytest
import pandas as pd

from skills.trend.resonance import score_setup, sector_context, weak_market_sessions


def test_market_guard_requires_both_falling_indices_and_six_weak_sessions():
    days = pd.bdate_range("2026-03-02", periods=27)
    index = pd.DataFrame({"sh": range(127, 100, -1), "sz": range(87, 60, -1)}, index=days)
    advance = pd.Series(.5, index=days)
    advance.iloc[-6:] = .45
    paused = weak_market_sessions(index, advance)
    assert not paused.iloc[-2] and paused.iloc[-1]
    assert not weak_market_sessions(index.assign(sz=100), advance).iloc[-1]


def sample(moves, index=0):
    codes = [f"600{i:03}.SH" for i in range(len(moves))]
    return sector_context([{"ts_code": c} for c in codes], dict(zip(codes, moves)),
                          dict.fromkeys(codes, "软件开发"), {"000001.SH": index})


def test_market_participation_overrides_a_flat_or_positive_index():
    context, audit = sample([(2, .4)] * 9 + [(-2, -.4)], index=0)
    assert len(context) == 10 and audit["day"] == {"advance": .9, "median_pct": 2}
    assert context["600000.SH"]["breadth"] == pytest.approx(8 / 9)
    assert context["600009.SH"]["breadth"] == 1
    assert len(sample([(2, .4)] * 9 + [(-2, -.4)], index=-1.2)[0]) == 10
    assert not sample([(2, 0)] * 9 + [(-2, 0)], index=-1.2)[0]
    context, audit = sample([(-2, -.2)] * 8 + [(4, 1)] * 2, index=1)
    assert not context and audit["stress"]
    context, audit = sample([(2, -.8)] * 8 + [(4, 1)] * 2, index=.5)
    assert not context and audit["stress"]


def test_thin_sector_or_weak_participation_cannot_be_rescued_by_the_index():
    assert not sample([(1, 1)] * 3, index=3)[0]
    context, audit = sample([(-.2, -.1)] * 6 + [(2, .5)] * 4, index=2)
    assert not audit["stress"] and not context
    assert not sample([(1, 0)] * 3 + [(-1, 0)] * 2)[0].get("600000.SH")


def test_hourly_confirmation_excludes_self_and_keeps_daily_sector_scores():
    codes = [f"600{i:03}.SH" for i in range(10)]
    members = [{"ts_code": c} for c in codes]
    industries = {c: "a" if i < 5 else "b" for i, c in enumerate(codes)}
    moves = {c: (1 if i >= 3 else -1, 1 if i >= 2 else -1) for i, c in enumerate(codes)}
    args = members, moves, industries, {"000001.SH": .1}
    old, _ = sector_context(*args)
    new, _ = sector_context(*args, hourly_rotation=True)
    assert codes[0] not in old and new[codes[0]]["breadth"] == .75
    assert new[codes[0]]["daily_peer_breadth"] == .5
    assert codes[3] not in new
    assert old[codes[-1]] == new[codes[-1]]
    weak = {c: (d, -1 if i >= 5 else h) for i, (c, (d, h)) in enumerate(moves.items())}
    assert codes[0] not in sector_context(members, weak, industries, args[-1], hourly_rotation=True)[0]


def test_widespread_small_losses_pause_even_when_index_is_positive():
    codes = [f"600{i:03}.SH" for i in range(30)]
    members = [{"ts_code": c} for c in codes]
    sectors = {c: str(i // 5) for i, c in enumerate(codes)}
    moves = {c: ((.4, .1) if i < 10 else (-.45, -.18)) for i, c in enumerate(codes)}
    context, audit = sector_context(members, moves, sectors, {"000001.SH": .12})
    assert not context and audit["stress_reason"] == "日内与最近60F个股、行业同步走弱"
    assert audit["sectors"] == {"count": 6, "day": 1 / 3, "hour": 1 / 3}
    assert audit["boards"]["000001.SH"]["divergence"]
    # The latest hour has recovered while daily breadth still lags.
    _, recovering = sector_context(members, {c: (d, .1) for c, (d, _) in moves.items()},
                                   sectors, {"000001.SH": .12})
    assert not recovering["stress"] and recovering["boards"]["000001.SH"]["divergence"]


def test_coverage_and_boundary_fail_closed():
    with pytest.raises(ValueError, match="90%"):
        sample([(float("nan"), 0)] * 2 + [(1, .2)] * 8)
    context = dict(breadth=.8, board_advance=1., index_change_pct=.5)
    evidence = dict(closing_risk_pct=2., close_location=.5, effort_60f=.5)
    assert score_setup(evidence, context) is None  # exactly 77.50
    assert score_setup({**evidence, "close_location": .501}, context) == 77.51
    assert score_setup({**evidence, "effort_60f": float("nan")}, context) is None

def test_wider_entry_distance_preserves_existing_scores_and_strict_score_floor():
    context = dict(breadth=.8, board_advance=1., index_change_pct=.5)
    evidence = dict(closing_risk_pct=4, close_location=.9, effort_60f=1.5)
    original = score_setup(evidence, context)
    assert original == score_setup(evidence, context, maximum_risk_pct=8)
    wide = {**evidence, "closing_risk_pct": 8}
    assert score_setup(wide, context) is None
    assert score_setup(wide, context, maximum_risk_pct=8) == original
    assert score_setup({**wide, "closing_risk_pct": 8.001}, context, maximum_risk_pct=8) is None
    assert score_setup({**wide, "close_location": 0, "effort_60f": .5}, context, maximum_risk_pct=8) is None


def test_universe_excludes_risk_names_and_non_mainland_a_shares():
    from tools.market.universe import strategy_member

    for code in ("600001.SH", "688001.SH", "000001.SZ", "301001.SZ"):
        assert strategy_member(dict(ts_code=code, name="正常"))
    for code, name in (("920001.BJ", "正常"), ("600001.SH", "*ST样本"),
                       ("000001.SZ", "s ST样本"), ("688001.SH", "样本退"),
                       ("200001.SZ", "B股"), ("900901.SH", "B股"), (None, "未知")):
        assert not strategy_member(dict(ts_code=code, name=name))
