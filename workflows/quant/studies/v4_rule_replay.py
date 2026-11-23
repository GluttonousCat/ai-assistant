"""Replay a saved signal rule on the complete panel and fixed board/index subgroups."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path

from core.local_state import write_json
from skills.quant.adaptive_tranches import simulate_adaptive
from skills.quant.v4_signal_search import SignalBook, SignalRule
from workflows.quant.inputs.v4_context import apply_execution_limits, load_v4_context
from workflows.quant.inputs.v4_features import load_features
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.volume_trend_30f import PLAN


def replay_group(stocks, rule, ctx, extension=None):
    book = SignalBook(stocks, ctx.prior_entries)
    if extension:
        book.scores.update(extension.prepare(book))
    elif rule.ranking.startswith("online_"):
        from skills.quant.v4_online_signal import train_priorities

        scores, _ = train_priorities(book, ctx.clock)
        book.scores.update(scores)
    selection = book.select(rule)
    return simulate_adaptive(book.portfolio([selection]), ctx.clock, ctx.policies, PLAN)


def prefix_fills(report, cutoff):
    return sorted(
        (campaign["ts_code"], f["time"], json.dumps(f, sort_keys=True))
        for campaign in report["trades"] + report["open_positions"]
        for f in campaign["fills"]
        if f["time"][:10] <= cutoff
    )


def run(panel, summary_file):
    saved = json.loads(summary_file.read_text(encoding="utf-8"))
    spec = json.loads((panel / "manifest.json").read_text(encoding="utf-8"))
    ctx = load_v4_context(panel)
    series, excluded = load_features(panel)
    series = apply_execution_limits(series, panel)
    rule = SignalRule(**saved["best_full"])
    study = summary_file.parent.name
    extension = None
    if study in ("native_patterns", "native_gap"):
        from workflows.quant.inputs.v4_native_events import include_native
        from workflows.quant.studies.v4_native_search import native_extension
        from workflows.quant.studies.v4_native_gap import gap_extension

        series, _ = include_native(series, panel)
        extension = (
            native_extension()
            if study == "native_patterns"
            else gap_extension(panel, ctx.clock)
        )
    elif not study.startswith("round_"):
        from workflows.quant.studies.v4_extension_search import make_extension

        extension = make_extension(study, panel, ctx.clock)
    members = {m["ts_code"]: m for m in spec["members"]}
    if set(members) != {s.code for s in series} | set(excluded):
        raise ValueError("Signal replay does not account for the full universe")
    target = json.loads(
        (summary_file.parent / "best_full.json").read_text(encoding="utf-8")
    )
    cutoff = target["equity"][-1]["date"]
    extended = spec["end"] > cutoff
    out = summary_file.parent / (
        f"frozen_to_{spec['end']}" if extended else "subgroups"
    )
    groups = {
        "all": series,
        "mainboard": [s for s in series if members[s.code]["board"] == "主板"],
        "five_indices": [s for s in series if members[s.code]["five_index"]],
    }
    results = {}
    for group, stocks in groups.items():
        report = replay_group(stocks, rule, ctx, extension)
        if group == "all":
            # JSON normalization matches tuple weights in memory with archived arrays.
            actual = json.loads(json.dumps(report, default=str))
            if extended:
                prefix = [v for v in actual["equity"] if v["date"] <= cutoff]
                if prefix != target["equity"] or prefix_fills(
                    actual, cutoff
                ) != prefix_fills(target, cutoff):
                    raise ValueError("Frozen portfolio changed before the extension")
                write_json(out / "all.json", report)
            else:
                for field in ("equity", "trades", "open_positions", "metrics"):
                    if actual[field] != target[field]:
                        raise ValueError(
                            f"Saved full-universe winner did not reproduce: {field}"
                        )
        else:
            write_json(out / f"{group}.json", report)
        results[group] = dict(names=len(stocks), **report["metrics"])
    write_json(
        out / "summary.json",
        dict(
            rule=asdict(rule),
            source_summary=digest(summary_file),
            selection_cutoff=cutoff,
            new_sessions=sum(day > cutoff for day in spec["calendar"]),
            panel=digest(panel / "manifest.json"),
            excluded=excluded,
            full_replay_matches=True,
            description="Each subgroup ranks its own candidates and starts with separate initial cash.",
            results=results,
        ),
    )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("summary", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.summary))
