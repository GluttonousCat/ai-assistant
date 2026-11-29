"""Replay native 60F setups with matched 30F and prior-session market controls."""

import argparse
from collections import Counter
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path

import pandas as pd

from core.config import get_config
from core.logger import get_logger
from skills.quant.prepare import MarketSeries, _normalized, prepare_swing
from skills.quant.tranche_engine import simulate
from skills.quant.tranche_prepare import attach_confirmations
from skills.trend.volume_trend import setup_risk_caps
from tools.market.backtest_data import benchmarks, input_dates, quotes
from tools.market.trend_data import scan_universe
from workflows.quant.backtests.mtf import window_series
from workflows.quant.inputs.cache_mainboard_minutes import is_mainboard
from workflows.quant.studies.mainboard_60f import ENTRY_PROFILES, write_json
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.tranches import PLANS

logger = get_logger(__name__)
START = "2026-01-01"
PLAN = PLANS["entry_exit_532"]
ARMS = ("legacy_v8", "hourly", "hourly_30f", "hourly_market", "hourly_30f_market")


def snapshot(folder, end, size):
    """Save ordered inputs once so subsequent runs can replay warehouse revisions."""
    target = folder / "inputs.pkl"
    if target.exists():
        return pd.read_pickle(target)
    calendar, limits, daily = input_dates(START, end)
    if (
        not calendar
        or calendar[-1] != pd.Timestamp(end).date()
        or set(calendar) - (limits & daily)
    ):
        raise ValueError(
            "Requested interval lacks daily prices, price limits, or an end session"
        )
    members = [
        m
        for m in scan_universe(end)
        if is_mainboard(m["ts_code"])
        and "ST" not in m["name"].upper()
        and "退" not in m["name"]
    ]
    members.sort(
        key=lambda m: hashlib.sha256(
            ("volume-trend-30f-v1|" + m["ts_code"]).encode()
        ).digest()
    )
    selected = members[:size]
    if len(selected) != size:
        raise ValueError("Requested sample exceeds the eligible universe")
    frames = {k: [] for k in ("1D", "60F", "30F")}
    for offset in range(0, size, 32):
        codes = [m["ts_code"] for m in selected[offset : offset + 32]]
        for period, batches in frames.items():
            batches.append(quotes(codes, START, end, period))
        logger.info("Volume trend inputs %s/%s", min(offset + 32, size), size)
    index = pd.DataFrame(benchmarks("2025-11-01", end))
    index = index.loc[index.ts_code.eq("000300.SH")].sort_values("trade_date")
    payload = dict(
        frames={k: pd.concat(v, ignore_index=True) for k, v in frames.items()},
        market=index,
        calendar=calendar,
        members=selected,
        universe_size=len(members),
    )
    temp = folder / "inputs.pending.pkl"
    pd.to_pickle(payload, temp)
    temp.replace(target)
    return payload


def daily_orders(frame, stock, *, max_entry_risk_pct=PLAN.base.max_entry_risk_pct):
    evidence = frame.set_index("bar_end").copy()
    day = evidence.index.normalize()
    valid_slots = set(pd.to_timedelta(["10:30:00", "11:30:00", "14:00:00", "15:00:00"]))
    offsets = pd.Series(evidence.index - day, index=day)
    complete = offsets.groupby(level=0).agg(
        lambda slots: len(slots) == 4 and set(slots) == valid_slots
    )
    groups = evidence.groupby(day)
    evidence["eod_close"] = groups.close.transform("last")
    # Only later bars can invalidate a stop first known at the signal close.
    intraday_min = evidence.low.iloc[::-1].groupby(day[::-1]).cummin().iloc[::-1]
    future_low = intraday_min.groupby(day).shift(-1)
    closing_risk = 100 * (1 - evidence.support / evidence.eod_close)
    caps = setup_risk_caps(evidence.setup, max_entry_risk_pct)
    amount = (
        pd.Series(stock.data["amount"], index=stock.times.normalize())
        .rolling(20)
        .mean()
    )
    profile = ENTRY_PROFILES["balanced"]
    possible = (
        evidence.setup.isin(["reversal", "pullback"])
        & evidence.support.gt(0) & evidence.risk_pct.gt(0) & evidence.risk_pct.le(caps)
        & day.map(complete)
        & (day.map(amount) >= profile.min_daily_amount)
        & (future_low.isna() | future_low.gt(evidence.support))
        & evidence.eod_close.ge(groups.ma8.transform("last"))
        & evidence.eod_close.ge(evidence.close - 0.5 * evidence.atr)
        & closing_risk.gt(0)
        & closing_risk.le(caps)
    )
    market_ok = evidence.market_state.isin(["strong", "neutral"])
    masks = dict(
        hourly=possible,
        hourly_30f=possible & evidence.confirmed_30f,
        hourly_market=possible & market_ok,
        hourly_30f_market=possible & evidence.eligible,
    )
    result = {}
    for arm, mask in masks.items():
        selected = evidence.loc[mask].groupby(day[mask]).tail(1)
        orders = []
        for row in selected.itertuples():
            i = stock.times.get_loc(row.Index.normalize() + pd.Timedelta(hours=15))
            orders.append(
                dict(
                    i=int(i),
                    family="base_rebound"
                    if row.setup == "reversal"
                    else "trend_pullback",
                    preferred=True,
                    leg=row.Index.isoformat(),
                    stop=float(row.support),
                    score=-float(row.risk_pct),
                    evidence=dict(
                        trigger=row.Index.isoformat(),
                        market=row.market_state,
                        confirmed_30f=bool(row.confirmed_30f),
                    ),
                )
            )
        result[arm] = replace(stock, signals=orders)
    return result


def assemble(payload):
    from skills.quant.volume_trend import evaluate_volume_trend

    frames = {
        k: dict(tuple(frame.groupby("ts_code")))
        for k, frame in payload["frames"].items()
    }
    series = {a: [] for a in ARMS}
    excluded = {}
    for n, member in enumerate(payload["members"], 1):
        code = member["ts_code"]
        if any(code not in group for group in frames.values()):
            excluded[code] = "Missing input series"
            continue
        daily, data, issue = _normalized(frames["1D"][code])
        if issue:
            excluded[code] = issue
            continue
        stock = MarketSeries(
            code,
            member["name"],
            pd.NaT,  # Fixed-universe replay does not assert a historical observation date.
            pd.DatetimeIndex(daily.bar_end),
            data,
            [],
        )
        hourly, half = frames["60F"][code], frames["30F"][code]
        evidence, issue = evaluate_volume_trend(hourly, half, payload["market"], stock)
        if issue:
            excluded[code] = issue
            continue
        legacy, issue = prepare_swing(hourly, stock, ENTRY_PROFILES["balanced"])
        if issue:
            excluded[code] = issue
            continue
        legacy = attach_confirmations(hourly, legacy)
        prepared = daily_orders(evidence, legacy)
        prepared["legacy_v8"] = legacy
        for name, prepared_stock in prepared.items():
            series[name].append(prepared_stock)
        if n % 32 == 0:
            logger.info("Volume trend stocks %s/%s", n, len(payload["members"]))
    return series, excluded


def replay(folder, payload, end, version):
    stocks, excluded = assemble(payload)
    write_json(folder / "excluded.json", excluded)
    if not stocks["hourly"] or len(excluded) > len(payload["members"]) * 0.05:
        raise ValueError(
            "Over 5% of the prespecified sample lacks usable data; inspect excluded.json"
        )
    windows = {
        "first_half": (START, "2026-06-30"),
        "later": ("2026-07-01", end),
        "full": (START, end),
    }
    calendar = pd.DatetimeIndex(payload["calendar"]) + pd.Timedelta(hours=15)
    summary = {}
    for window, (start, stop) in windows.items():
        path = folder / window
        path.mkdir(exist_ok=True)
        clock = calendar[
            (calendar >= start) & (calendar < pd.Timestamp(stop) + pd.Timedelta(days=1))
        ]
        summary[window] = {}
        for variant, group in stocks.items():
            batch = window_series(group, start, stop)
            report = simulate(batch, clock, "swing_60f_v8", PLAN)
            family = Counter(s["family"] for stock in batch for s in stock.signals)
            report.update(
                strategy_version=version,
                variant=variant,
                start=start,
                end=stop,
                signal_counts=dict(family),
                research_only=True,
            )
            write_json(path / f"{variant}.json", report)
            trades = report["trades"]
            outcomes = [t["return_pct"] for t in trades]
            by_setup = {}
            for setup in ("base_rebound", "trend_pullback"):
                sample = [t for t in trades if t["family"] == setup]
                by_setup[setup] = dict(
                    closed=len(sample),
                    pnl=sum(t["pnl"] for t in sample),
                    winners=sum(1 for t in sample if t["pnl"] > 0),
                )
            summary[window][variant] = dict(
                signals=sum(family.values()),
                **report["metrics"],
                worst_trade_pct=min(outcomes, default=None),
                gained_5pct=sum(1 for r in outcomes if r >= 5),
                families=by_setup,
            )
    write_json(folder / "comparison.json", summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end", default="2026-11-18")
    parser.add_argument("--sample", type=int, default=192)
    parser.add_argument("--capture-only", action="store_true")
    args = parser.parse_args()
    end = pd.Timestamp(args.end).date().isoformat()
    if not 1 <= args.sample or not "2026-07-01" <= end <= "2026-12-31":
        parser.error("Use a positive sample size and a 2026 second-half end date")
    root = Path(get_config().root_dir)
    inputs = root / f"output/quant/volume_trend_30f_{end}_n{args.sample}"
    inputs.mkdir(parents=True, exist_ok=True)
    payload = snapshot(inputs, end, args.sample)
    if args.capture_only:
        return
    code = [
        "skills/trend/volume_trend.py",
        "skills/trend/wyckoff.py",
        "skills/quant/volume_trend.py",
        "skills/quant/prepare.py",
        "skills/quant/models.py",
        "skills/quant/tranches.py",
        "skills/trend/swing.py",
        "skills/trend/mtf.py",
        "skills/quant/tranche_engine.py",
        "skills/quant/tranche_prepare.py",
        "skills/quant/metrics.py",
        "workflows/quant/studies/tranches.py",
        "workflows/quant/studies/mainboard_60f.py",
        "workflows/quant/studies/volume_trend_30f.py",
    ]
    hashes = source_hashes(root, code)
    input_hash = digest(inputs / "inputs.pkl")
    version = hashlib.sha256(
        json.dumps([hashes, input_hash], sort_keys=True).encode()
    ).hexdigest()[:12]
    folder = inputs / "replays" / version
    freeze(
        folder / "declaration.json",
        dict(
            start=START,
            end=end,
            sample=args.sample,
            universe_size=payload["universe_size"],
            codes=[m["ts_code"] for m in payload["members"]],
            input_sha256=input_hash,
            code_sha256=hashes,
            plan=asdict(PLAN),
            arms=ARMS,
            index="000300.SH",
            split="2026-07-01",
            limitations=[
                "Fixed current non-ST index members; survivorship and membership bias.",
                "Retrospective time splits in a known year; no independent holdout.",
            ],
        ),
        source_root=root,
    )
    replay(folder, payload, end, f"volume-trend-30f-{version}")


if __name__ == "__main__":
    main()
