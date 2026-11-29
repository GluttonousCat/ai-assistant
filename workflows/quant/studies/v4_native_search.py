"""Replay independently detected native patterns with the original V4 cash account."""

import argparse
from pathlib import Path

from skills.quant.v4_native_patterns import native_grid, native_scores
from skills.quant.v4_signal_search import SignalRule
from workflows.quant.inputs.v4_native_events import SOURCES, include_native
from workflows.quant.studies.v4_extension_search import SelectorExtension
from workflows.quant.studies.v4_universe_search import load_study, run_search


def native_extension():
    def prepare(book, destination=None):
        return native_scores(book)

    return SelectorExtension(
        "native_patterns",
        [SignalRule(), *native_grid()],
        (*SOURCES, "workflows/quant/studies/v4_native_search.py"),
        prepare,
    )


def load_native_study(folder, *, max_entry_risk_pct=4.0):
    series, context, provenance = load_study(folder, max_entry_risk_pct=max_entry_risk_pct)
    series, bank = include_native(series, folder, max_entry_risk_pct=max_entry_risk_pct)
    return series, context, {**provenance, "native_events": bank}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    folder = args.folder.resolve()
    series, context, provenance = load_native_study(folder)
    print(
        run_search(
            series, context, folder / "search", provenance, extension=native_extension()
        )
    )


if __name__ == "__main__":
    main()
