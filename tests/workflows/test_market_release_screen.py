from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pandas as pd

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.v4_opportunity_mix import Mix
from skills.trend.digest import select_stocks
from skills.trend.release_screen import chart, chart_config
from workflows.market import release_screen
from workflows.quant.inputs.v4_context import V4Context


def test_release_selects_the_frozen_dual_setup_in_round_robin_order():
    assert release_screen.MIXES[3] == Mix(("sector", "gap", "peer", "steps"), "trend_bids")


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


def test_release_snapshot_keeps_blocked_setup_for_digest_and_chart(monkeypatch):
    day = pd.Timestamp("2026-11-20")
    clock = pd.DatetimeIndex([day + pd.Timedelta(hours=15)])
    stock = SimpleNamespace(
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
                evidence={"opportunity_lane": "steps"},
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
    monkeypatch.setattr(release_screen, "scan_universe", lambda *a, **kw: [member])
    monkeypatch.setattr(release_screen, "inputs", lambda *args: ([stock], {}, ctx))
    monkeypatch.setattr(
        release_screen,
        "MixAccount",
        lambda *args: SimpleNamespace(signals=lambda mix: [stock]),
    )
    monkeypatch.setattr(release_screen, "declare_limits", lambda stocks, *args: stocks)
    _, meta, rows = release_screen.scan(day.date())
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
