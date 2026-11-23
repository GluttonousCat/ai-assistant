"""Evaluate an additional stock selector under the identical V4 portfolio assumptions."""

import argparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from core.local_state import read_json, write_json
from skills.quant.v4_signal_search import SignalRule
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.v4_universe_search import load_study, run_search


@dataclass(frozen=True)
class SelectorExtension:
    name: str
    rules: list[SignalRule]
    sources: tuple[str, ...]
    prepare: Callable
    inputs: dict[str, str] = field(default_factory=dict)


def make_extension(name, folder, clock):
    """prepare(book, output_directory=None) reconstructs the declared score arrays."""
    folder = Path(folder)
    module = "workflows/quant/studies/v4_extension_search.py"
    inputs = {}
    if name == "path":
        from skills.quant.v4_price_path import price_path_priorities, price_path_rules

        def prepare(book, destination=None):
            return price_path_priorities(book, clock)

        rules = price_path_rules()
        sources = (module, "skills/quant/v4_price_path.py")
    elif name == "sequence":
        from skills.quant.v4_setup_sequence import sequence_priorities, sequence_rules

        def prepare(book, destination=None):
            return sequence_priorities(book, clock)

        rules = sequence_rules()
        sources = (module, "skills/quant/v4_setup_sequence.py")
    elif name == "impulse":
        from skills.quant.v4_impulse import impulse_priorities, impulse_rules

        def prepare(book, destination=None):
            return impulse_priorities(book, clock)

        rules = impulse_rules()
        sources = (module, "skills/quant/v4_impulse.py")
    elif name in ("sector", "sector_focus"):
        from skills.quant.v4_sector_signal import sector_grid, sector_research

        members = read_json(Path(folder) / "manifest.json", strict=True)["members"]

        def prepare(book, destination=None):
            scores, evidence = sector_research(book, members, clock.normalize())
            if destination is not None:
                evidence.to_pickle(Path(destination) / "sector_evidence.pkl")
            if name == "sector_focus":
                return sector_focus_priorities(book.rows, evidence)
            return scores

        sources = (module, "skills/quant/v4_sector_signal.py")
        if name == "sector_focus":
            from skills.quant.v4_sector_focus import (
                sector_focus_priorities,
                sector_focus_rules,
            )

            rules = sector_focus_rules()
            sources += ("skills/quant/v4_sector_focus.py",)
        else:
            rules = [SignalRule(**r) for r in sector_grid()]
    elif name == "nonlinear":
        from skills.quant.v4_conditional_signal import (
            conditional_rules,
            conditional_priorities,
        )

        def prepare(book, destination=None):
            scores, audit = conditional_priorities(book, clock)
            if destination is not None:
                write_json(Path(destination) / "conditional_training.json", audit)
            return scores

        rules = conditional_rules()
        sources = (
            module,
            "skills/quant/v4_conditional_signal.py",
            "skills/quant/online_priority.py",
        )
    elif name == "flow":
        from skills.quant.v4_order_flow import flow_priorities, flow_rules
        from workflows.quant.inputs.v4_order_flow import load

        inputs = {"order_flow": digest(Path(folder) / "order_flow.json")}

        def prepare(book, destination=None):
            return flow_priorities(book, clock, load(folder))

        rules = flow_rules()
        sources = (
            module,
            "skills/quant/v4_order_flow.py",
            "workflows/quant/inputs/v4_order_flow.py",
        )
    elif name == "cluster":
        from skills.quant.v4_peer_breadth import (
            breadth_rules,
            cluster_evidence,
            cluster_priorities,
        )

        members = read_json(Path(folder) / "manifest.json", strict=True)["members"]

        def prepare(book, destination=None):
            evidence = cluster_evidence(book, clock, members)
            if destination is not None:
                evidence.to_pickle(Path(destination) / "cluster_evidence.pkl")
            return cluster_priorities(book, evidence)

        rules = breadth_rules()
        sources = (module, "skills/quant/v4_peer_breadth.py")
    elif name == "confluence":
        from skills.quant.v4_sector_signal import sector_research
        from skills.quant.v4_sector_focus import (
            sector_focus_priorities,
            confluence_priorities,
            confluence_rules,
        )
        from skills.quant.v4_peer_follow import peer_priorities

        members = read_json(Path(folder) / "manifest.json", strict=True)["members"]

        def prepare(book, destination=None):
            price, evidence = sector_research(book, members, clock.normalize())
            price.update(sector_focus_priorities(book.rows, evidence))
            history, audit = peer_priorities(book, clock, members)
            if destination is not None:
                write_json(Path(destination) / "peer_training.json", audit)
            return confluence_priorities(book, price, history)

        rules = confluence_rules()
        sources = (
            module,
            "skills/quant/v4_sector_signal.py",
            "skills/quant/v4_sector_focus.py",
            "skills/quant/v4_peer_follow.py",
            "skills/quant/online_priority.py",
        )
    elif name == "peer":
        from skills.quant.v4_peer_follow import peer_rules, peer_priorities

        members = read_json(Path(folder) / "manifest.json", strict=True)["members"]

        def prepare(book, destination=None):
            scores, audit = peer_priorities(book, clock, members)
            if destination is not None:
                write_json(Path(destination) / "peer_training.json", audit)
            return scores

        rules = peer_rules()
        sources = (
            module,
            "skills/quant/v4_peer_follow.py",
            "skills/quant/online_priority.py",
        )
    else:
        raise ValueError("Unknown V4 stock selection profile")
    return SelectorExtension(
        name, list(dict.fromkeys([SignalRule(), *rules])), sources, prepare, inputs
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument(
        "--profile",
        choices=(
            "path",
            "sequence",
            "sector",
            "sector_focus",
            "impulse",
            "nonlinear",
            "peer",
            "flow",
            "cluster",
            "confluence",
        ),
        required=True,
    )
    opts = parser.parse_args()
    folder = opts.folder.resolve()
    series, context, provenance = load_study(folder)
    extension = make_extension(opts.profile, folder, context.clock)
    print(
        run_search(series, context, folder / "search", provenance, extension=extension)
    )


if __name__ == "__main__":
    main()
