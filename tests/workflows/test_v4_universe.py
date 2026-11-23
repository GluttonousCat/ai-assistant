import pandas as pd
import pytest

from workflows.quant.inputs.v4_extend import append_tail
from workflows.quant.inputs.v4_universe import (
    audit_frames,
    capture_chunk,
    summarize_capture,
)


def _frames():
    day = pd.Timestamp("2026-01-05")
    daily = pd.DataFrame(
        dict(
            ts_code=["A", "B"],
            bar_end=[day, day],
            up_limit=[11, None],
            down_limit=[9, None],
            adj_factor=[1.0, 1.0],
        )
    )

    def native(times):
        return pd.DataFrame(
            {
                "ts_code": ["A"] * len(times),
                "bar_end": [pd.Timestamp(f"2026-01-05 {t}") for t in times],
            }
        )

    return {
        "1D": daily,
        "60F": native(["10:30", "11:30", "14:00", "15:00"]),
        "30F": native(["10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30"]),
    }


def test_incomplete_sessions_and_missing_limits_are_counted_separately():
    members = [{"ts_code": code} for code in "ABC"]
    stats = audit_frames(members, _frames())
    assert stats["1D"]["empty_codes"] == ["C"]
    assert stats["1D"]["missing_limits"] == 1
    assert stats["60F"]["daily_sessions_without_complete_bars"] == 1
    assert stats["30F"]["complete_days"] == 0
    assert stats["30F"]["daily_sessions_without_complete_bars"] == 2


def test_verified_chunk_replays_without_database_and_rejects_corruption(
    tmp_path, monkeypatch
):
    members = {code: {"ts_code": code} for code in "ABC"}
    chunk = {"id": "0000", "file": "chunks/0000.pkl", "codes": list(members)}
    frames = _frames()
    monkeypatch.setattr(
        "workflows.quant.inputs.v4_universe.quotes",
        lambda _, __, ___, period: frames[period],
    )
    receipt = capture_chunk(tmp_path, chunk, members, "2026-01-05")
    monkeypatch.setattr(
        "workflows.quant.inputs.v4_universe.quotes",
        lambda *_: pytest.fail("unexpected query"),
    )
    assert capture_chunk(tmp_path, chunk, members, "2026-01-05") == receipt
    (tmp_path / chunk["file"]).write_bytes(b"damaged")
    with pytest.raises(ValueError, match="verification"):
        capture_chunk(tmp_path, chunk, members, "2026-01-05")


def test_capture_summary_verifies_chunk_coverage_and_both_native_cutoffs(tmp_path):
    spec = {
        "end": "2026-01-05",
        "chunks": [{"id": "0000"}],
        "members": [{"ts_code": code} for code in "ABC"],
    }
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")
    receipt = {
        "id": "0000",
        "sha256": "frozen",
        "periods": audit_frames(spec["members"], _frames()),
    }
    report = summarize_capture(tmp_path, spec, [receipt])
    assert report["stocks"] == 3
    assert report["rows"] == {"1D": 2, "60F": 4, "30F": 7}
    assert report["periods"]["30F"]["partial_days"] == 1
    with pytest.raises(ValueError, match="Incomplete"):
        summarize_capture(tmp_path, spec, [])
    receipt["periods"]["30F"]["last_date"] = None
    with pytest.raises(ValueError, match="30F ends"):
        summarize_capture(tmp_path, spec, [receipt])


def test_forward_rows_preserve_history_and_reject_overlaps():
    source = {"members": [{"ts_code": c} for c in "AB"], "frames": _frames()}
    tail = {tf: rows.copy() for tf, rows in source["frames"].items()}
    cutoff = pd.Timestamp("2026-01-05").date()
    with pytest.raises(ValueError, match="previously frozen"):
        append_tail(source, tail, ["A", "B"], cutoff)
    for frame in tail.values():
        frame["bar_end"] += pd.Timedelta(days=1)
    tail["1D"]["up_limit"] = None
    tail["1D"]["down_limit"] = None
    assert audit_frames(source["members"], tail)["1D"]["missing_limits"] == 2
    complete = append_tail(source, tail, ["A", "B"], cutoff)
    for tf, frame in complete["frames"].items():
        original = frame.loc[frame.bar_end.dt.date <= cutoff].reset_index(drop=True)
        pd.testing.assert_frame_equal(original, source["frames"][tf])
        assert len(frame) == 2 * len(original)
