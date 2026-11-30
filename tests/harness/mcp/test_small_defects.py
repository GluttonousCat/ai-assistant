"""Small tool defects that only show on particular inputs."""
import pandas as pd

from harness.mcp.tools import financial, risk


def test_intraday_limit_reaches_the_payload(monkeypatch):
    from tools.market import queries

    frame = pd.DataFrame({
        "bar_end": pd.date_range("2026-11-01", periods=100, freq="h"), "close": range(100)
    })
    monkeypatch.setattr(financial, "resolve_one", lambda name: {"ts_code": "600000.SH", "name": "浦发银行"})
    monkeypatch.setattr(queries, "query_intraday", lambda *args: frame)

    whole = financial.query_intraday("浦发银行")
    assert (whole["rows"], len(whole["data"]), whole["truncated"]) == (100, 100, False)
    head = financial.query_intraday("浦发银行", limit=10)
    assert (len(head["data"]), head["truncated"]) == (10, True)


def test_three_margin_values_do_not_run_off_the_list(monkeypatch):
    keys = ("end_date", "or_yoy", "netprofit_yoy", "n_income_attr_p",
            "total_hldr_eqy_exc_min_int", "n_cashflow_act", "goodwill", "debt_to_assets")
    newest_first = [
        {**dict.fromkeys(keys), "end_date": date, "grossprofit_margin": margin}
        for date, margin in (("2026-09-30", 40.0), ("2026-06-30", 45.0), ("2026-03-31", 50.0))
    ]
    monkeypatch.setattr(risk, "resolve_one", lambda name: {"ts_code": "600000.SH", "name": "浦发银行"})
    monkeypatch.setattr(risk.finance_data, "risk_inputs", lambda code: (newest_first, []))

    result = risk.detect_financial_risk("浦发银行")
    assert "毛利率连续下滑" not in [alert["rule"] for alert in result["alerts"]]
