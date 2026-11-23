import pandas as pd
import pytest

from workflows.quant.studies.adaptive_holdout_30f import holdout_panel


def test_next_hash_ranks_share_only_the_market_tape():
    codes = [str(i) for i in range(288)]
    days = pd.date_range("2026-01-05", periods=2)
    market = pd.DataFrame({"trade_date": days, "close": [100, 101]})
    panel = dict(
        members=[{"ts_code": c} for c in codes],
        universe_size=2000,
        calendar=days,
        frames={
            k: pd.DataFrame({"ts_code": list(reversed(codes))})
            for k in ("1D", "60F", "30F")
        },
    )
    clock = days + pd.Timedelta(hours=15)
    result = holdout_panel(panel, codes[:192], market, clock)
    assert [m["ts_code"] for m in result["members"]] == codes[192:]
    assert result["market"] is market
    assert all(set(f.ts_code) == set(codes[192:]) for f in result["frames"].values())
    with pytest.raises(ValueError, match="frozen 192"):
        holdout_panel(panel, codes[1:193], market, clock)
    with pytest.raises(ValueError, match="exchange sessions"):
        holdout_panel(panel, codes[:192], market, clock[1:])
