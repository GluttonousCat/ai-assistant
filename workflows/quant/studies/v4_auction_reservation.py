"""Sensitivity check of a frozen V4 mix with cash and seats reserved before the auction."""

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from core.paths import project_root
from skills.quant.adaptive_tranches import (
    _Campaign,
    _cap_positions,
    _fill_buy,
    _fill_sell,
    _report_position,
    _review_close,
)
from skills.quant.metrics import summarize
from skills.quant.v4_opening_bids import OpeningBidTape
from skills.quant.v4_opportunity_mix import Mix
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_opportunity_mix import MixAccount
from workflows.quant.studies.v4_universe_search import _audit
from workflows.quant.studies.volume_trend_30f import PLAN


def entry_weights(signal, policy):
    weights = policy.entry_weights
    if signal.get("evidence", {}).get("half_probe"):
        return (weights[0] / 2, *weights[1:])
    return weights


def _requests(next_orders, held, used_signals, cfg, policy, nav):
    slots = max(0, cfg.base.max_positions - len(held))
    for code, p in held.items():
        if p.add and p.sell_to is None and policy.allow_add:
            yield code, None, min(
                p.budget * p.entry_weights[p.buys],
                max(
                    0, nav * cfg.base.position_weight * policy.risk_multiplier - p.value
                ),
            )
    seen = set(held)
    for code, sig in sorted(next_orders, key=lambda pair: (-pair[1]["score"], pair[0])):
        if not slots or policy.risk_multiplier <= 0:
            break
        if held and sig.get("evidence", {}).get("flat_probe_only"):
            continue
        if code in seen or (code, sig["family"], sig["leg"]) in used_signals:
            continue
        yield code, sig, nav * cfg.base.position_weight * policy.risk_multiplier * entry_weights(sig, policy)[0]
        seen.add(code)
        slots -= 1


def planned(next_orders, held, used_signals, cfg, policy, cash, nav, *, share_budget=False):
    funds = min(cash, max(0, nav * policy.exposure_cap - (nav - cash)))
    requests = _requests(next_orders, held, used_signals, cfg, policy, nav)
    if share_budget and funds > 0:
        wanted = list(requests)
        total = sum(budget for _, _, budget in wanted)
        if total > funds:
            ratio = funds / total
            return [(code, sig, budget * ratio) for code, sig, budget in wanted]
        return wanted
    reservations = []
    for code, sig, budget in requests:
        if sig is not None and funds <= 0:
            break
        reserved = min(funds, budget)
        reservations.append((code, sig, reserved))
        funds -= reserved
    return reservations


def replay(account, chosen, cfg=PLAN, *, review_swing=None, holding_caps=None, share_budget=False):
    clock, plans, tape = account.ctx.clock, account.ctx.policies, account.tape
    stocks = {s.code: s for s in chosen}
    at = {day: i for i, day in enumerate(clock)}
    proposals = defaultdict(list)
    for stock in chosen:
        for sig in stock.signals:
            if sig["preferred"]:
                proposals[at[stock.times[sig["i"]]] + 1].append((stock.code, sig))
    audit = Counter()
    tape_orders = OpeningBidTape(tape, "per_signal", plans, cfg.base.slippage).orders(
        chosen, clock, audit
    )
    executable = {
        (step, code, sig["family"], sig["leg"]): sig
        for step, items in tape_orders.items()
        for code, sig in items
    }
    positions, consumed, trades, equity, reservations_log = {}, set(), [], [], []
    cash = cfg.base.initial_cash
    for step, end in enumerate(clock):
        previous = plans[clock[max(0, step - 1)].normalize()]
        policy = plans[end.normalize()]
        when = end.normalize() + pd.Timedelta(hours=9, minutes=30)
        prior_cash = cash
        prior_nav = cash + sum(p.value for p in positions.values())
        reserved = planned(
            proposals[step], positions, consumed, cfg, previous, cash, prior_nav, share_budget=share_budget
        )
        prior_seats = len(positions)
        ledger = []
        for code, p in list(positions.items()):
            i = tape.rows[code][step]
            if i >= 0:
                p.mark = stocks[code].data["adjusted_open"][i]
            if p.sell_to is not None:
                cash += _fill_sell(
                    p,
                    stocks[code],
                    i,
                    when,
                    plans[clock[p.sell_step].normalize()],
                    clock[p.sell_step],
                    cfg.base,
                    audit,
                )
                if not p.inventory.units:
                    trades.append(_report_position(p, stocks[code]))
                    del positions[code]
        nav = cash + sum(p.value for p in positions.values())
        room = max(0, nav * previous.exposure_cap - (nav - cash))
        spent = 0.0
        for code, sig, budget in reserved:
            order = dict(
                code=code,
                kind="add" if sig is None else "probe",
                budget=budget,
                debit=0.0,
            )
            ledger.append(order)
            i = tape.rows[code][step]
            if sig is None:
                p = positions[code]
            else:
                sig = executable.get((step, code, sig["family"], sig["leg"]))
                if sig is None:
                    audit["reserved_unfilled_bid_or_suspension"] += 1
                    continue
                p = _Campaign(sig, step, entry_weights(sig, previous), sig["stop"])
            used = _fill_buy(
                p,
                stocks[code],
                i,
                when,
                min(prior_nav, nav),
                min(cash, budget),
                min(room, budget),
                previous,
                clock[step - 1],
                cfg.base,
                audit,
            )
            if used > budget + 1e-7:
                raise ValueError("Buy exceeded its prior-close cash reservation")
            if used:
                order["debit"] = used
                room -= used
                cash -= used
                spent += used
                if sig is not None:
                    positions[code] = p
                    consumed.add((code, sig["family"], sig["leg"]))
                    audit["campaigns_started"] += 1
        if spent > prior_cash + 1e-7 or len(positions) > cfg.base.max_positions:
            raise ValueError("Auction used unreserved funds or seats")
        reservations_log.append(
            dict(
                date=str(end.date()),
                prior_cash=prior_cash,
                prior_positions=prior_seats,
                orders=ledger,
                reserve=sum(b for _, _, b in reserved),
                spent=spent,
                probes=sum(s is not None for _, s, _ in reserved),
            )
        )
        for code, p in list(positions.items()):
            p.add = False
            i = tape.rows[code][step]
            if i >= 0:
                if review_swing is not None and step:
                    cash += review_swing(p, stocks[code], i, step, previous, clock[step - 1], cfg, audit)
                    if not p.inventory.units:
                        trades.append(_report_position(p, stocks[code]))
                        del positions[code]
                        continue
                    review_swing.review_close(p, stocks[code], i, step, policy, cfg)
                else:
                    _review_close(p, stocks[code].data, i, step, policy, cfg)
        invested = sum(p.value for p in positions.values())
        nav = cash + invested
        holding_cap = policy.exposure_cap if holding_caps is None else holding_caps[end.normalize()]
        if not 0 <= holding_cap <= 1:
            raise ValueError("Holding exposure cap must be between zero and one")
        _cap_positions(positions.values(), nav, holding_cap, step, audit)
        equity.append(
            dict(
                date=str(end.date()),
                equity=nav,
                cash=cash,
                positions=len(positions),
                exposure=invested / nav,
                decision_policy=asdict(policy),
            )
        )
        if holding_caps is not None:
            equity[-1]["holding_cap"] = holding_cap
    opened = [_report_position(p, stocks[c]) for c, p in positions.items()]
    metrics = summarize(equity, trades, cfg.base.initial_cash, len(opened))
    metrics.update(
        total_fees=sum(p["fees"] for p in trades + opened),
        realized_pnl=metrics["realized_pnl"]
        + sum(p["partial_realized_pnl"] for p in opened),
        buy_fills=audit["buy_fills"],
        sell_fills=audit["sell_fills"],
    )
    report = dict(
        config=asdict(cfg),
        metrics=metrics,
        trades=trades,
        open_positions=opened,
        equity=equity,
        reservations=reservations_log,
        execution_audit=dict(audit),
    )
    if share_budget:
        report["reservation_policy"] = "proportional"
    if review_swing is not None:
        report["swing_exit"] = asdict(review_swing)
    _audit(report)
    return report


def run(panel, summary):
    ref = read_json(summary, strict=True)
    inputs = read_json(summary.parent / "declaration.json", strict=True)["inputs"]
    series, ctx, actual = load_native_study(panel)
    if actual != inputs:
        raise ValueError("Auction stress requires the frozen selection panel")
    members = read_json(panel / "manifest.json", strict=True)["members"]
    account = MixAccount(series, ctx, members)
    chosen = account.signals(Mix(**ref["best_full"]))
    out = summary.parent / "auction_reservation"
    freeze(
        out / "declaration.json",
        dict(
            inputs=inputs,
            summary=digest(summary),
            rule=ref["best_full"],
            code_sha256=source_hashes(
                project_root(), ("workflows/quant/studies/v4_auction_reservation.py",)
            ),
            conditions="Declare ranked candidates before all auction outcomes. Hold seats and individual budgets from prior-close cash and exposure. No opening-sale proceeds or replacement bids. Probe lots follow the V4 open-price sizing convention.",
        ),
        source_root=project_root(),
    )
    write_json(out / "report.json", replay(account, chosen))
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("summary", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.summary))
