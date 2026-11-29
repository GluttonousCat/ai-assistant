"""Rebuild the V4 cash account from execution fills and frozen daily quotes."""

import argparse
from collections import defaultdict
import json
from math import ceil, floor, isclose
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import write_json
from skills.quant.models import BacktestConfig
from skills.quant.swing_exit import BAR_END_MINUTES
from skills.trend import family_risk_limit
from workflows.quant.inputs.v4_limits import load_limits
from workflows.quant.studies.provenance import digest


def audit_ledger(report, prices, boards, resting_bars=None):
    cfg = BacktestConfig(**report["config"]["base"])
    by_date = defaultdict(list)
    policies = {r["date"]: r.get("decision_policy", {}) for r in report["equity"]}
    priced_bids = 0
    attribution = defaultdict(lambda: dict(campaigns=0, pnl=0.0))
    entry_risk = defaultdict(lambda: dict(buy_fills=0, above_four_pct=0, max_distance_pct=0.0))
    for trade in report["trades"] + report["open_positions"]:
        code = trade["ts_code"]
        group = attribution[boards[code]]
        group["campaigns"] += 1
        group["pnl"] += trade.get(
            "pnl", trade.get("partial_realized_pnl", 0) + trade.get("unrealized_pnl", 0)
        )
        for fill in trade["fills"]:
            time = pd.Timestamp(fill["time"])
            entry = trade.get("entry_evidence") or {}
            mode = entry.get("bid_mode")
            if mode and fill["reason"] == "probe":
                decision = pd.Timestamp(fill["decision_time"]).normalize()
                prior = prices[code].loc[decision]
                mult = {
                    "at_close": 0,
                    "small_premium": 0.25,
                    "shallow_retest": -0.25,
                    "deep_retest": -0.5,
                }.get(mode)
                if mode == "market_bid":
                    regime = policies[decision.date().isoformat()]["regime"]
                    mult = {"trend_up": 0.25, "range": -0.25}.get(regime, -0.5)
                elif mode == "declared_curve":
                    from skills.quant.v4_bid_curve import CURVES

                    curve = next(
                        (c for c in CURVES if c.name == entry.get("bid_curve")), None
                    )
                    day = decision.date().isoformat()
                    if curve is None or entry.get("declared_decision_date") != day:
                        raise ValueError("Unknown or misdated closing bid curve")
                    mult = curve.coefficient(policies[day]["regime"])
                    if (
                        mult != entry["bid_coefficient"]
                        or entry["declared_auction_limit"] != entry["prior_close_bid"]
                    ):
                        raise ValueError(
                            "Declared curve disagrees with the frozen order"
                        )
                if mult is None:
                    raise ValueError(f"Unknown opening bid mode: {mode}")
                cap = (
                    floor(
                        (
                            prior.close
                            + mult * (prior.close - trade["initial_stop"] / prior.scale)
                            + 1e-10
                        )
                        * 100
                    )
                    / 100
                )
                if (
                    not isclose(entry["prior_close_bid"], cap, abs_tol=1e-8)
                    or fill["price"] >= cap - 1e-8
                    or prices[code].loc[time.normalize()].scale != prior.scale
                ):
                    raise ValueError(
                        f"Opening fill violates the signal-day price cap: {code}"
                    )
                priced_bids += 1
            resting = fill["reason"] == "resting_profit"
            intraday = fill["reason"] in ("hour_support_exit", "half_volume_trim")
            decision = pd.Timestamp(fill["decision_time"])
            if intraday:
                slot = BAR_END_MINUTES.index(decision.hour * 60 + decision.minute)
                if (not report.get("swing_exit", {}).get("intraday") or fill["side"] != "sell" or slot >= 6
                        or time != decision.normalize() + pd.Timedelta(minutes=BAR_END_MINUTES[slot+2]-30)):
                    raise ValueError("Invalid intraday decision or execution time")
            if (
                (not (resting or intraday) and time.time() != pd.Timestamp("09:30").time())
                or (not intraday and decision.normalize() >= time.normalize())
                or (
                    fill["observed_date"]
                    and fill["observed_date"] > fill["decision_time"][:10]
                )
            ):
                raise ValueError(f"Invalid decision or execution time: {code} {time}")
            by_date[time.normalize()].append((code, fill, trade["family"]))
    cash = cfg.initial_cash
    units, marks = {}, {}
    max_error = 0.0
    count = 0
    nav = cash
    for row in report["equity"]:
        day = pd.Timestamp(row["date"]).normalize()
        overnight = units.copy()
        for code, fill, family in sorted(
            by_date.pop(day, []), key=lambda event: (event[1]["time"], event[1]["side"] != "sell")
        ):
            price = prices[code].loc[day]
            selling = fill["side"] == "sell"
            expected = price.open * (1 - cfg.slippage if selling else 1 + cfg.slippage)
            if fill["reason"] == "resting_profit":
                stamp = pd.Timestamp(fill["time"])
                bar = (resting_bars or {}).get((code, stamp))
                rule = report.get("swing_exit", {})
                expected = ceil(fill["limit_anchor"] * (1 + fill["target_pct"]) / price.scale * 100 - 1e-9) / 100
                if (not selling or not rule.get("resting") or fill["target_pct"] not in rule["targets"]
                        or bar is None or not np.isfinite(bar).all() or bar[0] <= expected / (1 - cfg.slippage)
                        or fill["quantity"] > bar[1] * cfg.participation or not price.down_limit < expected < price.up_limit):
                    raise ValueError(f"Unverified resting order: {code} {stamp}")
            if fill["reason"] in ("hour_support_exit", "half_volume_trim"):
                decision = pd.Timestamp(fill["decision_time"])
                slot = BAR_END_MINUTES.index(decision.hour * 60 + decision.minute)
                next_bar = resting_bars[(code, day + pd.Timedelta(minutes=BAR_END_MINUTES[slot+2]))]
                prior_bar = resting_bars[(code, day + pd.Timedelta(minutes=BAR_END_MINUTES[slot+1]))]
                expected = next_bar[2] * (1 - cfg.slippage)
                if not np.isfinite(prior_bar[1]) or fill["quantity"] > cfg.participation * prior_bar[1] + 1e-7:
                    raise ValueError("Intraday sale exceeds known volume")
            if not isclose(fill["price"], expected, rel_tol=1e-10):
                raise ValueError(
                    f"Fill differs from the slipped opening price: {code} {day.date()}"
                )
            if (
                not np.isfinite([price.down_limit, price.up_limit]).all()
                or not price.down_limit - 1e-8 <= expected <= price.up_limit + 1e-8
            ):
                raise ValueError(
                    f"Fill outside the real price limits: {code} {day.date()}"
                )
            quantity = fill["quantity"]
            gross = quantity * expected
            fee = cfg.fee(gross, selling)
            leg = quantity / price.scale
            if not isclose(gross, fill["notional"], abs_tol=1e-6) or not isclose(
                fee, fill["fee"], abs_tol=1e-7
            ):
                raise ValueError(f"Fill notional or fee discrepancy: {code}")
            if selling:
                if leg > overnight.get(code, 0) + 1e-7:
                    raise ValueError(f"Sale exceeds T+1 inventory: {code}")
                overnight[code] -= leg
                units[code] -= leg
                if abs(units[code]) < 1e-7:
                    del units[code]
                cash += gross - fee
            else:
                planned_distance = 100 * (
                    1 - fill["stop_adjusted"] / (expected * price.scale)
                )
                decision_policy = policies[fill["decision_time"][:10]]
                ceiling = min(cfg.max_entry_risk_pct, decision_policy.get("max_entry_risk_pct", 4))
                if ceiling > 4:
                    ceiling = min(ceiling, family_risk_limit(cfg.max_entry_risk_pct, family))
                if (
                    fill["side"] != "buy"
                    or not 0 < planned_distance <= ceiling + 1e-8
                    or fill["inventory_risk"] > fill["risk_limit"] + 1e-6
                ):
                    raise ValueError(f"Invalid acquisition or risk budget: {code}")
                family_stats = entry_risk[family]
                family_stats["buy_fills"] += 1
                family_stats["above_four_pct"] += int(planned_distance > 4 + 1e-8)
                family_stats["max_distance_pct"] = max(family_stats["max_distance_pct"], planned_distance)
                units[code] = units.get(code, 0) + leg
                cash -= gross + fee
            minimum = (
                200 if code.startswith(("688", "689")) and code.endswith(".SH") else 100
            )
            if quantity < minimum - 1e-7 and (not selling or code in units):
                raise ValueError(f"Invalid order below board minimum: {code}")
            count += 1
        for code in units:
            quotes = prices[code]
            if day in quotes.index:
                quote = quotes.loc[day]
                marks[code] = quote.close * quote.scale
        nav = cash + sum(n * marks[code] for code, n in units.items())
        max_error = max(max_error, abs(nav - row["equity"]), abs(cash - row["cash"]))
        if cash < -1e-6 or max_error > 0.01 or len(units) != row["positions"]:
            raise ValueError(
                f"Portfolio failed cash or valuation reconciliation on {day.date()}"
            )
    if (
        by_date
        or abs(sum(g["pnl"] for g in attribution.values()) - (nav - cfg.initial_cash))
        > 0.01
    ):
        raise ValueError("Campaign outcomes do not reconcile with portfolio profit")
    return dict(
        sessions=len(report["equity"]),
        fills=count,
        verified_opening_bids=priced_bids,
        max_cash_or_nav_error=max_error,
        ending_nav=nav,
        verified_net_pct=100 * (nav / cfg.initial_cash - 1),
        entry_risk_by_family=dict(entry_risk),
        boards=dict(attribution),
    )


def run(panel, reports):
    manifest = json.loads((panel / "manifest.json").read_text(encoding="utf-8"))
    holdings = {path: json.loads(path.read_text(encoding="utf-8")) for path in reports}
    needed = {
        t["ts_code"]
        for r in holdings.values()
        for t in r["trades"] + r["open_positions"]
    }
    boards = {m["ts_code"]: m["board"] for m in manifest["members"]}
    limits = load_limits(panel)
    limit_codes = set(limits.index.get_level_values(0).unique())
    prices, resting_bars = {}, {}
    resting_stamps = {(t["ts_code"], pd.Timestamp(f["time"])) for r in holdings.values()
                      for t in r["trades"] + r["open_positions"] for f in t["fills"] if f["reason"] == "resting_profit"}
    for report in holdings.values():
        for pos in report["trades"] + report["open_positions"]:
            for fill in pos["fills"]:
                if fill["reason"] in ("hour_support_exit", "half_volume_trim"):
                    decision = pd.Timestamp(fill["decision_time"])
                    slot = BAR_END_MINUTES.index(decision.hour * 60 + decision.minute)
                    resting_stamps.update((pos["ts_code"], decision.normalize() + pd.Timedelta(minutes=minute))
                                          for minute in BAR_END_MINUTES[slot+1:slot+3])
    for batch in manifest["chunks"]:
        codes = needed.intersection(batch["codes"])
        if not codes:
            continue
        path = panel / batch["file"]
        receipt = json.loads(path.with_suffix(".json").read_text(encoding="utf8"))
        if digest(path) != receipt["sha256"]:
            raise ValueError(f"Frozen bar shard changed: {path.name}")
        frames = pd.read_pickle(path)["frames"]
        wanted = [(c, t) for c, t in resting_stamps if c in codes]
        if wanted:
            quotes = frames["30F"].set_index(["ts_code", "bar_end"])[["high", "volume", "open"]].reindex(wanted)
            resting_bars.update(zip(quotes.index, quotes.astype(float).itertuples(index=False, name=None), strict=True))
        raw = frames["1D"]
        for code, frame in raw.loc[raw.ts_code.isin(codes)].groupby("ts_code"):
            frame = frame.sort_values("bar_end")
            frame = frame.set_index(pd.to_datetime(frame.bar_end).dt.normalize())
            frame = frame[
                ["open", "close", "adj_factor", "up_limit", "down_limit"]
            ].astype(float)
            frame["scale"] = frame.adj_factor / frame.adj_factor.iloc[0]
            if code in limit_codes:
                actual = limits.loc[code].reindex(frame.index)
                for key in ("up_limit", "down_limit"):
                    frame[key] = actual[key].combine_first(frame[key])
            prices[code] = frame
    if set(prices) != needed:
        raise ValueError("Missing raw daily bars for a traded stock")
    result = {
        path.name: dict(report_sha256=digest(path), **audit_ledger(r, prices, boards, resting_bars))
        for path, r in holdings.items()
    }
    out = reports[0].parent / "ledger_audit.json"
    write_json(out, result)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reports", nargs="+", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.reports))
