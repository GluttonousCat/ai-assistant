from dataclasses import replace
from skills.quant.prepare import MarketSeries

import numpy as np
import pandas as pd

from skills.quant.adaptive_policy import fixed_policy
from skills.trend.digest import select_stocks
from skills.trend.release_screen import chart, chart_config
from workflows.market import release_screen
from workflows.quant.inputs.v4_context import V4Context
from skills.quant.resonance_allocation import allocation, prioritize_near_support, sector_strength


def test_reservations_prioritize_near_support_without_changing_eligibility_or_watch_scores():
    def signal(score, distance):
        return dict(score=score, evidence=dict(closing_risk_pct=distance, screen_score=82))

    orders = {"d": signal(0, 4.001), "b": signal(-2, 3), "c": signal(-1, 4), "a": signal(-2, 3)}
    ranked = prioritize_near_support(orders)
    assert list(ranked) == ["c", "a", "b", "d"]
    assert [sig["score"] for sig in ranked.values()] == [0, -1, -2, -3]
    assert all(ranked[code]["evidence"] == orig["evidence"] for code, orig in orders.items())
    assert orders["d"]["score"] == 0


def test_entry_floor_uses_rounded_screen_score_before_ranking_and_keeps_watch_floor():
    context = dict(breadth=.8, board_advance=1., index_change_pct=.5)
    proof = dict(closing_risk_pct=4., close_location=.45, effort_60f=.5, staircase=True)
    signal = dict(preferred=True, evidence=proof)
    assert release_screen.rated_signal(signal, context, minimum=72) is None
    signal = dict(signal, evidence=dict(proof, close_location=.451))
    assert release_screen.rated_signal(signal, context, minimum=72)["score"] == 72.01
    assert release_screen.rated_signal(signal, context) is None
    assert release_screen.rated_signal(dict(signal, preferred=False), context, minimum=72) is None


def test_closing_allocation_interleaves_lanes_without_changing_watch_scores():
    from types import SimpleNamespace

    stats = sector_strength(pd.DataFrame([[100] * 4, [110] * 4, [120] * 4],
                                        columns=list("abcd")), dict.fromkeys("abcd", "电子"))
    assert stats.loc["电子", "b20"] == 1
    def setup(code, pattern, market, prices, high, low, opening):
        evidence = dict(native_pattern=pattern, resonance={"sector": "电子"}, market=market,
                        effort_60f=1, close_location=.9)
        stock = SimpleNamespace(code=code, data=dict(adjusted_close=np.array(prices), adjusted_high=np.array(high),
                                adjusted_low=np.array(low), adjusted_open=np.array(opening)))
        return stock, [dict(i=20, score=81, leg="a", evidence=evidence)]

    leader = setup("600001.SH", None, "strong", [10]*21, [10]*21, [10]*21, [10]*21)
    gap = setup("000001.SZ", "gap_recovery", "weak", [10]*20+[11], [12]*20+[11], [10]*20+[10.5], [10]*20+[11])
    orders = allocation([leader, gap], stats, True)
    assert [orders[s.code]["evidence"]["opportunity_lane"] for s, _ in (leader, gap)] == ["sector", "gap"]
    assert orders[leader[0].code]["score"] > orders[gap[0].code]["score"]
    assert orders[leader[0].code]["evidence"]["screen_score"] == leader[1][0]["score"] == 81
    assert set(allocation([leader, gap], stats, False)) == {"000001.SZ"}
    assert allocation([leader, gap], stats, False, sentiment_context=True) == orders
    assert not allocation([leader], stats.assign(b20=.25), False, sentiment_context=True)
    assert allocation([leader, gap], stats, False, flat_probe=True) == allocation([leader, gap], stats, False)
    assert allocation([leader], stats, True, flat_probe=True) == allocation([leader], stats, True)
    second = setup("600002.SH", None, "strong", [10]*21, [10]*21, [10]*21, [10]*21)
    backup = allocation([second, leader], stats, False, flat_probe=True)
    assert list(backup) == [leader[0].code]
    assert backup[leader[0].code]["evidence"]["flat_probe_only"]
    assert not allocation([leader], stats.assign(b20=.25), False, flat_probe=True)
    weak = setup("600003.SH", None, "weak", [10]*21, [10]*21, [10]*21, [10]*21)
    assert not allocation([weak], stats, False, sentiment_context=True)
    trial = allocation([weak, gap], stats, True, weak_index_probe=True)
    assert trial[weak[0].code]["evidence"]["half_probe"]
    assert trial[gap[0].code]["evidence"] == orders[gap[0].code]["evidence"]
    assert not allocation([weak], stats, True)
    assert not allocation([weak], stats, False, weak_index_probe=True)
    assert not allocation([weak], stats.assign(b20=.25), True, weak_index_probe=True)
    gap[0].data["adjusted_low"][-1] = 10
    assert not allocation([gap], stats, False)


def test_flat_probe_uses_preauction_inventory_even_when_an_exit_is_pending():
    from types import SimpleNamespace
    from workflows.quant.studies.v4_auction_reservation import planned
    from workflows.quant.studies.volume_trend_30f import PLAN

    order = [("600001.SH", dict(leg="hour", family="trend_pullback", score=1,
                                 evidence={"flat_probe_only": True}))]
    policy = fixed_policy()
    assert len(planned(order, {}, set(), PLAN, policy, 1e6, 1e6)) == 1
    assert not planned(order, {"600002.SH": SimpleNamespace(add=False, sell_to=0)}, set(), PLAN, policy, 1e6, 1e6)
    assert not planned(order, {}, set(), PLAN, replace(policy, risk_multiplier=0.), 1e6, 1e6)


def test_frozen_panel_can_include_stocks_outside_the_release_scope(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from core.local_state import write_json

    end = "2026-11-23"
    rows = [dict(ts_code=code, name=name, industry="软件", board=board) for code, name, board in (
        ("600001.SH", "正常", "主板"), ("920001.BJ", "样本", "北交所"), ("300001.SZ", "*ST样本", "创业板"),
    )]
    write_json(tmp_path / "manifest.json", {"end": end, "members": rows})
    stocks = [SimpleNamespace(code=m["ts_code"]) for m in rows[:2]]
    caps = []

    def frozen_stocks(path, *, max_entry_risk_pct):
        caps.append(max_entry_risk_pct)
        return stocks, {"300001.SZ": "缺少行情"}

    def frozen_native(series, path, *, max_entry_risk_pct):
        caps.append(max_entry_risk_pct)
        return series, None

    monkeypatch.setattr(release_screen, "load_features", frozen_stocks)
    monkeypatch.setattr(release_screen, "include_native", frozen_native)
    monkeypatch.setattr(release_screen, "load_v4_context", lambda path: None)
    series, exclusions, _ = release_screen.inputs(end, rows[:1], None, tmp_path)
    assert [s.code for s in series] == ["600001.SH"] and exclusions == {}
    assert caps == [8., 8.]


def test_resonance_keeps_every_qualifying_stock_without_a_daily_quota():
    stamp = pd.Timestamp("2026-11-23 15:00")
    ev = dict(native_30f=True, closing_risk_pct=2, close_location=.9, effort_60f=1.25)
    signal = dict(i=0, family="trend_pullback", preferred=True, evidence=ev)
    stocks = [MarketSeries(str(i), "样本", stamp, pd.DatetimeIndex([stamp]), {}, [signal]) for i in range(8)]
    context = {s.code: dict(breadth=.75, board_advance=.8, index_change_pct=.2) for s in stocks}
    result = release_screen.selected_signals(stocks, stamp.normalize(), context)
    assert len(result) == len(stocks)
    assert {s.signals[0]["score"] for s in result} == {87.85}
    assert all(s.signals[0] == signal for s in stocks)


def test_switching_after_first_bar_does_not_backdate_its_strategy(monkeypatch):
    from workflows.market import scan_intraday

    new = {"run_id": "new", "created_at": "2026-11-23T10:31:00+08:00"}
    old = {"run_id": "old"}
    monkeypatch.setattr(scan_intraday, "load_dashboard", lambda *args: new)
    calls = []

    def available(day, deadline):
        calls.append((day, deadline.isoformat()))
        return old

    monkeypatch.setattr(scan_intraday, "visible_close_snapshot", available)
    assert scan_intraday.snapshot_for_round("new", "2026-11-23 10:30:00") is old
    assert scan_intraday.snapshot_for_round("new", "2026-11-23 11:30:00") is new
    assert calls == [("2026-11-23", "2026-11-23T10:30:00+08:00")]
    new["metadata"] = {"reconstructed": True}
    assert scan_intraday.snapshot_for_round("new", "2026-11-23 11:30:00") is old


def test_release_snapshot_keeps_blocked_setup_for_digest_and_chart(monkeypatch):
    day = pd.Timestamp("2026-11-20")
    clock = pd.DatetimeIndex([day + pd.Timedelta(hours=15)])
    stock = MarketSeries(
        name="样本", observed_at=day,
        code="600001.SH",
        times=clock,
        signals=[
            dict(
                i=0,
                leg="2026-11-20T11:30:00",
                preferred=True,
                family="trend_pullback",
                stop=18.0,
                score=-1.2,
                evidence=dict(staircase=True, closing_risk_pct=2, close_location=.85, effort_60f=1.3),
            )
        ],
        data={"adjusted_close": np.array([19.0]), "scale": np.array([2.0])},
    )
    member = dict(
        ts_code=stock.code,
        name="样本",
        board="主板",
        industry="制造",
        membership_date=day.date(),
        observed_at=day.date(),
    )
    policy = replace(fixed_policy(), state="protect", risk_multiplier=0.0)
    ctx = V4Context(clock, {day: policy}, frozenset())
    universe_queries = []

    def universe(cutoff, *, listed, exact_listed=False):
        universe_queries.append((cutoff, listed, exact_listed))
        return [member]

    monkeypatch.setattr(release_screen, "scan_universe", universe)
    monkeypatch.setattr(release_screen, "inputs", lambda *args: ([stock], {}, ctx))
    monkeypatch.setattr(
        release_screen,
        "market_context",
        lambda *args, **kw: ({stock.code: dict(breadth=.8, board_advance=.7, index_change_pct=.1,
                                         benchmark="000001.SH", sector="制造", peers=10)}, {}),
    )
    monkeypatch.setattr(release_screen, "declare_limits", lambda stocks, *args: stocks)
    _, meta, rows = release_screen.scan(day.date())
    assert universe_queries == [(day.date().isoformat(), True, True)]
    assert meta["strategy_version"] == release_screen.VERSION
    assert meta["eligible"] == 0 and meta["opportunity_watch"] == 1
    signals = select_stocks(dict(metadata=meta, data=rows))
    assert (
        len(signals) == 1
        and not signals[0]["eligible"]
        and signals[0]["stop_price"] == 9
    )
    cfg = chart_config(meta["config"], signals[0])
    frame = pd.DataFrame(
        {
            "bar_end": pd.to_datetime(["2026-11-20 11:30", "2026-11-20 15:00"]),
            **{
                f: [10.0, 10.0]
                for f in ("open", "high", "low", "close", "volume", "amount")
            },
        }
    )
    hourly = chart(frame, stock.code, str(clock[0]), "60F", cfg, None)
    assert [r["reversal_ignition"] for r in hourly["data"]] == [True, False]
    assert not any(
        r["eligible"] or r["reversal_ignition"]
        for r in chart(frame, stock.code, str(clock[0]), "1D", cfg, None)["data"]
    )


def test_observation_entry_and_simulated_fill_keep_their_own_bar():
    times = pd.to_datetime(["2026-11-19 11:30", "2026-11-19 15:00", "2026-11-20 10:30"])
    frame = pd.DataFrame({"bar_end": times, **{k: [10.] * 3 for k in ("open", "high", "low", "close", "volume", "amount")}})
    family = "trend_pullback"
    settings = {
        "screen_events": [{"at": str(times[1]), "origin": str(times[0]), "family": family, "entry": True}],
        "fills": [{"at": "2026-11-20 09:30", "side": "buy", "family": family}],
    }
    bars = chart(frame, "600001.SH", str(times[-1]), "60F", settings, None)["data"]
    assert [[(m["stage"], m["replay"]) for m in bar["screen_marks"]] for bar in bars] == [
        [("形态观察", True)], [("入场候选", True)], [("回测买入", False)]
    ]
    rebuilt = dict(settings, selection_mode="resonance", release_label="v1.5", reconstructed=True,
                   origin=str(times[0]), decision=str(times[1]), pattern=family)
    rebuilt_bars = chart(frame, "600001.SH", str(times[-1]), "60F", rebuilt, None)["data"]
    assert all(mark["replay"] for bar in rebuilt_bars[:2] for mark in bar["screen_marks"])
