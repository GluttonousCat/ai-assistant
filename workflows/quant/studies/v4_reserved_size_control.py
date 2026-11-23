"""Audit the predeclared four-lane all-eligible-day sizing controls."""

import argparse
from collections import Counter, defaultdict
import json
from math import isclose
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from core.paths import project_root
from skills.quant.tranches import Inventory
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_auction_reservation import replay
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_reserved_mix import fresh
from workflows.quant.studies.v4_reserved_sizing import SOURCES, context
from workflows.quant.studies.v4_rule_replay import prefix_fills


ARMS = {"532": "all_full", "442": "all_full_442", "original": "original"}


def risk_audit(report, stocks):
    by_code = {s.code: s for s in stocks}
    events = defaultdict(list)
    pnl = defaultdict(float)
    outcomes = []
    for p in report["trades"] + report["open_positions"]:
        code = p["ts_code"]
        profit = p.get(
            "pnl", p.get("partial_realized_pnl", 0) + p.get("unrealized_pnl", 0)
        )
        pnl[code] += profit
        if "pnl" in p:
            outcomes.append(
                dict(
                    code=code,
                    entry=p["entry_time"][:10],
                    exit=p["exit_time"][:10],
                    decision=p["fills"][0]["decision_time"][:10],
                    profit=profit,
                    return_pct=p["return_pct"],
                )
            )
        for f in p["fills"]:
            events[f["time"][:10]].append((code, f))
    positions, marks = {}, {}
    policies = {r["date"]: r["decision_policy"] for r in report["equity"]}
    cash = prior_nav = report["config"]["base"]["initial_cash"]
    maximum = defaultdict(float)
    worst_day = 0.0
    fills = 0
    for row in report["equity"]:
        day = row["date"]
        when = pd.Timestamp(day) + pd.Timedelta(hours=15)

        def quote(code):
            s = by_code[code]
            i = s.times.get_indexer([when])[0]
            return s.data, i

        for code in positions:
            data, i = quote(code)
            if i >= 0:
                marks[code] = data["adjusted_open"][i]
        group = events[day]
        for code, f in (item for item in group if item[1]["side"] == "sell"):
            data, i = quote(code)
            inv = positions[code]
            net = f["notional"] - f["fee"]
            inv.sell(f["quantity"] / data["scale"][i], net, when.date())
            cash += net
            if inv.units < 1e-8:
                del positions[code]
        open_nav = cash + sum(lots.units * marks[c] for c, lots in positions.items())
        risk_nav = min(prior_nav, open_nav)
        for code, f in (item for item in group if item[1]["side"] == "buy"):
            policy = policies[f["decision_time"][:10]]
            data, i = quote(code)
            scale = data["scale"][i]
            price = f["price"] * scale
            shares = f["quantity"] / scale
            inv = positions.setdefault(code, Inventory())
            inv.buy(shares, f["notional"] + f["fee"], when.date())
            cash -= f["notional"] + f["fee"]
            marks[code] = price
            risk = inv.risk_at(f["stop_adjusted"])
            risk_pct = 100 * risk / risk_nav
            distance = 100 * (1 - f["stop_adjusted"] / price)
            name_pct = 100 * inv.units * price / risk_nav
            if (
                not isclose(risk, f["inventory_risk"], abs_tol=1e-6)
                or risk > f["risk_limit"] + 1e-6
                or risk_pct > 0.35 * policy["risk_multiplier"] + 1e-7
                or name_pct > 10 * policy["risk_multiplier"] + 1e-7
                or not 0 < distance <= policy["max_entry_risk_pct"] + 1e-7
            ):
                raise ValueError(f"Fill on {day} exceeds its plan: {code}")
            for key, value in (
                ("inventory_risk_pct", risk_pct),
                ("inventory_risk_yuan", risk),
                ("name_weight_pct", name_pct),
                ("entry_distance_pct", distance),
            ):
                maximum[key] = max(maximum[key], value)
            fills += 1
        for code in positions:
            data, i = quote(code)
            if i >= 0:
                marks[code] = data["adjusted_close"][i]
        nav = cash + sum(v.units * marks[c] for c, v in positions.items())
        if abs(nav - row["equity"]) > 0.01 or abs(cash - row["cash"]) > 0.01:
            raise ValueError("Risk audit failed to reconcile daily cash or inventory")
        worst_day = min(worst_day, 100 * (nav / prior_nav - 1))
        prior_nav = nav
    equity = {r["date"]: r["equity"] for r in report["equity"]}
    for t in outcomes:
        t["pnl_pct_of_entry_decision_nav"] = 100 * t["profit"] / equity[t["decision"]]
    worst_code = min(pnl, key=pnl.get)
    return dict(
        buy_fills_verified=fills,
        maxima=dict(maximum),
        worst_day_pct=worst_day,
        worst_campaign_yuan=min(outcomes, key=lambda x: x["profit"]),
        worst_campaign_return=min(outcomes, key=lambda x: x["return_pct"]),
        worst_code_total=dict(code=worst_code, pnl=pnl[worst_code]),
    )


def block(panel, previous, out, reference, forward):
    stocks, plans, inputs, manifest = context(panel)
    name = "combined"
    original = read_json(reference.parent / "declaration.json", strict=True)
    if (not forward and original["inputs"] != inputs) or (
        forward
        and manifest["extension"]["base_manifest_sha256"]
        != original["inputs"]["manifest"]
    ):
        raise ValueError("Control input changed")
    result = {}
    for label, mode in ARMS.items():
        account = plans[name, mode]
        for scenario in ("full", "stress", "july"):
            if scenario == "july":
                report = fresh(account, stocks[name], pd.Timestamp("2026-07-01"))
            elif scenario == "stress":
                report = replay(account, stocks[name], _stress())
            else:
                report = replay(account, stocks[name])
            k = f"{label}_{scenario}"
            if not forward and scenario == "full":
                expected = next(
                    t
                    for t in previous["trials"]
                    if t["mix"] == name and t["mode"] == mode
                )
                if report["metrics"] != expected["metrics"]:
                    raise ValueError("Sizing control failed exact frozen trial replay")
            if forward:
                before = read_json(out / (k + ".json"), strict=True)
                cutoff = before["equity"][-1]["date"]
                for field in ("equity", "reservations"):
                    past = [v for v in report[field] if v["date"] <= cutoff]
                    if json.loads(json.dumps(past)) != before[field]:
                        raise ValueError("Extension changed historical NAV or budgets")
                if prefix_fills(before, cutoff) != prefix_fills(report, cutoff):
                    raise ValueError("Extension changed historical fills")
                k += "_extended"
            write_json(out / (k + ".json"), report)
            result[k] = dict(
                metrics=report["metrics"], risk=risk_audit(report, stocks[name])
            )
            if forward:
                result[k]["new_sessions"] = [
                    {a: v[a] for a in ("date", "equity", "positions", "exposure")}
                    for v in report["equity"]
                    if v["date"] > cutoff
                ]
    result["state_days"] = dict(
        Counter(
            f"{p.regime}/{p.state}/{p.exposure_cap:.2f}/{p.risk_multiplier:.2f}/{p.max_entry_risk_pct:.2f}"
            for p in plans[name, ARMS["532"]].ctx.policies.values()
        )
    )
    return result


def run(panel, extension, ref):
    out = ref.parent / "size_controls"
    previous = read_json(ref, strict=True)
    original = read_json(ref.parent / "declaration.json", strict=True)
    if original["code_sha256"] != source_hashes(project_root(), SOURCES):
        raise ValueError("Original study sources changed")
    eligible = [t for t in previous["trials"] if t["prefix"]["closed"] >= 12]
    june = min(
        eligible,
        key=lambda t: (
            -t["prefix"]["return_pct"] + 0.35 * t["prefix"]["drawdown_pct"],
            t["mix"],
            t["mode"],
        ),
    )
    freeze(
        out / "declaration.json",
        dict(
            source=digest(ref),
            arms=ARMS,
            mix="combined",
            code_sha256=source_hashes(
                project_root(), ["workflows/quant/studies/v4_reserved_size_control.py"]
            ),
            june_all_grid=dict(mix=june["mix"], mode=june["mode"]),
            protocol="Predeclared unconditional sizing controls, not evidence for sector or sentiment timing; same late-June scoring criterion when controls are eligible, same shared reservation ledger and risk budget.",
        ),
        source_root=project_root(),
    )
    training = block(panel, previous, out, ref, False)
    write_json(out / "training_summary.json", training)
    extended = block(extension, previous, out, ref, True)
    write_json(
        out / "summary.json",
        dict(
            source=digest(ref),
            base=training,
            extension=extended,
            june_all_grid=dict(mix=june["mix"], mode=june["mode"]),
            matched_prefix=True,
        ),
    )
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("panel", type=Path)
    p.add_argument("extension", type=Path)
    p.add_argument("summary", type=Path)
    a = p.parse_args()
    print(run(a.panel, a.extension, a.summary))
