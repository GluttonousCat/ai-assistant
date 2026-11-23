"""Replay nominated dual-setup rules from the frozen exit grid on full and subgroup accounts."""

import argparse
from dataclasses import asdict
import gc
import json
from pathlib import Path
from types import SimpleNamespace

from core.local_state import file_lock, read_json, write_json
from core.paths import project_root
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_bid_curve import SOURCES, _curve, _match, run_report
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_exit_windows import MIXES, exit_terms
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_opportunity_mix import MixAccount
from workflows.quant.studies.v4_portfolio_audit import run as audit_reports
from workflows.quant.studies.v4_universe_search import _digest, _prefix
from workflows.quant.studies.volume_trend_30f import PLAN


FIXED = {3: ("dual_setup", "keep_tail"), 0: ("simple_dual", "ride")}


def attribution(report, evidence_key=None):
    groups = {}
    for opened, campaigns in (
        (False, report["trades"]),
        (True, report["open_positions"]),
    ):
        for campaign in campaigns:
            group = (
                campaign["entry_evidence"][evidence_key]
                if evidence_key
                else campaign["family"]
            )
            row = groups.setdefault(
                group,
                dict(
                    closed=0,
                    open=0,
                    wins=0,
                    realized_closed=0.0,
                    realized_open=0.0,
                    unrealized=0.0,
                ),
            )
            if opened:
                row["open"] += 1
                row["realized_open"] += campaign["partial_realized_pnl"]
                row["unrealized"] += campaign["unrealized_pnl"]
            else:
                row["closed"] += 1
                row["wins"] += int(campaign["pnl"] > 0)
                row["realized_closed"] += campaign["pnl"]
    initial = report["config"]["base"]["initial_cash"]
    for row in groups.values():
        row["realized"] = row["realized_closed"] + row["realized_open"]
        row["total_pnl"] = row["realized"] + row["unrealized"]
        row["return_contribution_pct"] = 100 * row["total_pnl"] / initial
    if (
        abs(
            sum(r["total_pnl"] for r in groups.values())
            + initial
            - report["metrics"]["ending_equity"]
        )
        > 1e-5
    ):
        raise ValueError("Opportunity attribution does not reconcile to ending equity")
    if (
        abs(
            sum(r["realized"] for r in groups.values())
            - report["metrics"]["realized_pnl"]
        )
        > 1e-5
    ):
        raise ValueError("Attributed realized P&L differs from the account")
    return groups


def run(panel, summary, nominations, audit=False):
    base = summary.parent
    ref = read_json(summary, strict=True)
    decl = read_json(base / "declaration.json", strict=True)
    if (
        ref["trials"] != 64
        or len(decl["grid"]) != 64
        or base.name != _digest(decl)[:16]
    ):
        raise ValueError("Expected the original frozen 64-rule exit study")
    sources = (*SOURCES, "workflows/quant/studies/v4_exit_windows.py")
    if source_hashes(project_root(), sources) != decl["code_sha256"]:
        raise ValueError("A frozen execution or selection source changed")
    series, ctx, inputs = load_native_study(panel)
    spec = read_json(panel / "manifest.json", strict=True)
    extended = inputs != decl["inputs"]
    if (
        extended
        and spec.get("extension", {}).get("base_manifest_sha256")
        != decl["inputs"]["manifest"]
    ):
        raise ValueError("Panel is not the frozen study or its declared extension")
    members = {m["ts_code"]: m for m in spec["members"]}
    if len(series) != ref["names_scored"] or set(members) != {s.code for s in series}:
        raise ValueError("Incomplete frozen stock universe")
    rules = {}
    folders = {}
    references = {}
    results = {}
    audit_paths = []
    for idx in nominations:
        alias, window = FIXED[idx]
        rule = dict(mix=idx, curve="moderate_discount", window=window)
        if (
            rule not in decl["grid"]
            or json.loads(json.dumps(asdict(MIXES[idx]))) != decl["mixes"][idx]
        ):
            raise ValueError(
                "Nominated rule or signal combination is absent from the frozen grid"
            )
        trial = base / "trials" / (_digest(rule)[:16] + ".json")
        record = read_json(trial, strict=True)
        if record["rule"] != rule:
            raise ValueError("Selected trial digest key does not match its stored rule")
        root = base / alias
        freeze(
            root / "schema_v2" / "fixed_rule.json",
            dict(
                rule=rule,
                original_declaration_sha256=digest(base / "declaration.json"),
                original_summary_sha256=digest(summary),
                trial_sha256=digest(trial),
                code_sha256=source_hashes(
                    project_root(), ("workflows/quant/studies/v4_exit_replay.py",)
                ),
            ),
            source_root=project_root(),
        )
        rules[idx], references[idx] = rule, record
        folders[idx] = root / ("frozen_to_" + spec["end"]) if extended else root
        results[idx] = {}
    groups = {"all": series}
    if 3 in nominations:
        groups["mainboard"] = [s for s in series if members[s.code]["board"] == "主板"]
        groups["five_indices"] = [s for s in series if members[s.code]["five_index"]]
    label_members = list(members.values())
    for group, stocks in groups.items():
        account = MixAccount(stocks, ctx, label_members)
        for idx in nominations:
            if group != "all" and idx != 3:
                continue
            rule = rules[idx]
            dest = folders[idx]
            selection = account.signals(MIXES[idx])
            summary_group = {"stocks": len(stocks)}
            for label, plan, start in (
                ("full", PLAN, None),
                ("stress", _stress(), None),
                ("july", PLAN, "2026-07-01"),
            ):
                modified, configured = exit_terms(ctx, rule["window"], plan)
                report = run_report(
                    SimpleNamespace(ctx=modified, tape=account.tape),
                    selection,
                    _curve(rule["curve"]),
                    False,
                    configured,
                    start,
                )
                name = (group if label == "full" else group + "_" + label) + ".json"
                if extended:
                    old = read_json(dest.parent / name, strict=True)
                    end = old["equity"][-1]["date"]
                    _match(report, old, end)
                    if [v for v in report["reservations"] if v["date"] <= end] != old[
                        "reservations"
                    ]:
                        raise ValueError(
                            "Extending the panel changed prior reservation rows"
                        )
                elif group == "all" and label == "full":
                    if (
                        report["metrics"] != references[idx]["metrics"]
                        or _prefix(report, decl["cutoff"], PLAN.base.initial_cash)
                        != references[idx]["prefix"]
                    ):
                        raise ValueError("Fixed replay differs from the original trial")
                write_json(dest / name, report)
                if idx == 3:
                    audit_paths.append(dest / name)
                summary_group[label] = dict(
                    metrics=report["metrics"],
                    by_family=attribution(report),
                    by_lane=attribution(report, "opportunity_lane"),
                    sessions=len(report["equity"]),
                    report_sha256=digest(dest / name),
                )
            results[idx][group] = summary_group
        del account, selection, report
        gc.collect()
    for idx in nominations:
        write_json(
            folders[idx] / "summary_v2.json",
            dict(
                rule=rules[idx],
                panel=inputs,
                trial=references[idx],
                original_trial_exact=True,
                extension_prefix_verified=extended,
                accounts=results[idx],
            ),
        )
    if audit and audit_paths:
        del series, groups, stocks
        gc.collect()
        audit_reports(panel, audit_paths)
    return folders


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("summary", type=Path)
    parser.add_argument("--mix", type=int, choices=tuple(FIXED), action="append")
    parser.add_argument("--audit", action="store_true")
    args = parser.parse_args()
    requested = list(dict.fromkeys(args.mix or FIXED))
    # A shared study lock prevents parallel writes to the same account reports.
    with file_lock(args.summary.parent / "dual_replay.lock") as acquired:
        if not acquired:
            raise RuntimeError("A dual-setup replay is already active")
        for v in run(
            args.panel.resolve(), args.summary.resolve(), requested, args.audit
        ).values():
            print(v)
