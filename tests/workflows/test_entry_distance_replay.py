from datetime import date

import pytest

from core.local_state import write_json
from workflows.quant.studies.entry_distance_replay import EXECUTION, VERSION, checked_extension
from workflows.quant.studies.provenance import digest


def test_continuation_must_preserve_every_audited_session(tmp_path):
    end = date(2026, 11, 27)
    folder = tmp_path / f"tail_to_{end}"
    path = folder / "v1_5_full.json"
    prefix = dict(date="2026-11-23", equity=102.0, cash=102.0, benchmarks={"000300.SH": 1.0})
    last = dict(prefix, date=str(end), benchmarks={"000300.SH": 1.01})
    report = dict(strategy_version=VERSION, execution_version=EXECUTION, trades=[], equity=[dict(prefix), last],
                  config={"base": {"initial_cash": 100}}, metrics={"total_return_pct": 2})
    old = dict(trades=[], equity=[prefix])
    receipt = dict(base_report_sha256="original", verified_net_pct=2, benchmark_pct=1, guard_seed={},
                   hourly_drawdown_pct=0)
    write_json(folder / "results.json", receipt)
    write_json(folder / "hourly_drawdown.json", {path.name: {"drawdown_pct": 0}})
    for changed in (False, True):
        if changed:
            report["equity"][0]["cash"] -= 1
        write_json(path, report)
        write_json(folder / "ledger_audit.json", {path.name: dict(
            report_sha256=digest(path), verified_net_pct=2, sessions=2)})
        args = (tmp_path, end, old, {"report_sha256": "original"})
        if changed:
            with pytest.raises(ValueError, match="changed the audited account"):
                checked_extension(*args)
        else:
            assert checked_extension(*args)[2] == pytest.approx(1)
