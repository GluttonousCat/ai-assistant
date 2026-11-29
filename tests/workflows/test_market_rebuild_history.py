import pytest

from workflows.market.rebuild_history import VERSION, frozen_config, save_day, staged_screens


@pytest.mark.parametrize(("family", "risk", "accepted"), [
    ("trend_pullback", 5., True), ("trend_pullback", 5.01, False),
    ("base_rebound", 8., True), ("base_rebound", 8.01, False),
])
def test_rebuilt_candidates_keep_their_shape_ceiling(tmp_path, family, risk, accepted):
    day = "2026-06-01"
    end = day + " 15:00:00"
    meta = dict(strategy_version=VERSION, config=frozen_config(),
                opportunity_watch=1, eligible=0, universe=12)
    row = dict(ts_code="000001.SZ", eligible=False, setup_watch=True, bar_end=end, pattern=family,
               risk_pct=risk, score=80)
    save_day(tmp_path, end, meta, [row, {"setup_watch": False}])
    read = staged_screens(tmp_path, [day])
    if accepted:
        run_id, stamp, stored, rows = next(read)
        assert stored["reconstructed"] and stored["config"]["reconstructed"] and rows == [row]
        assert stamp == end and next(staged_screens(tmp_path, [day]))[0] == run_id
    else:
        with pytest.raises(ValueError, match="Invalid candidate"):
            next(read)
