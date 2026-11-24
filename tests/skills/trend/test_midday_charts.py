from skills.trend import midday_charts as charts
from skills.trend.intraday_digest import render


def test_rankings_share_one_pinned_chart_per_code_and_keep_both_scores(monkeypatch):
    end = "2026-11-20 11:30:00"
    day_end = "2026-11-19 15:00:00"
    def candidate(code, score, **extra):
        return {"ts_code": code, "name": f"股票{code}", "score": score, "state": "观察", **extra}

    report = {"run_id": "2026-11-20_1130", "source_snapshot_run_id": "old", "as_of": end,
              "daily_as_of": day_end, "data": [candidate("C", 77.5), candidate("A", 77.51, new_today=True),
                                               candidate("B", 79)], "follow_up": []}
    previous = {"run_id": "old", "as_of": day_end, "metadata": {"config": {"risk_setups": True}},
                "data": [candidate("A", 72, eligible=True), candidate("D", 93, setup_watch=True)]}
    monkeypatch.setattr(charts, "load_dashboard", {"old": previous}.__getitem__)
    calls = []
    def detail(code, pinned, timeframe, origin):
        calls.append(code)
        assert pinned is report and timeframe == "60F"
        return {"data": [{"bar_end": end if code != "D" else "2026-11-20 14:00:00", "close": 9, "open": 10}]}
    monkeypatch.setattr(charts, "chart_at_snapshot", detail)
    monkeypatch.setattr(charts, "render_digest_chart", lambda *args: b"png")
    prior, images, issue = charts.prepare_charts(report, 72)
    assert not issue and [r["ts_code"] for r in prior] == ["D", "A"]
    assert sorted(calls) == ["A", "B", "D"] and "cid" not in images["D"]
    html, text, csv, _ = render(report, previous_minimum=72, previous=prior, charts=images)
    assert html.count("src=\"cid:") == 2 and html.count("src=\"cid:" + images["A"]["cid"]) == 1
    assert text.index("1. 股票A") < text.index("1. 股票B") < text.index("1. 股票D")
    assert "77.51/80" in text and "93/100" in text and "待核验" in text
    assert "盘中延续观察,B" in csv and "前收盘候选,D" in csv
    previous["as_of"] = "2026-11-18 15:00:00"
    stale, _, issue = charts.prepare_charts(report, 72)
    assert not stale and issue

    monkeypatch.setattr(charts, "INLINE_CHART_BUDGET", 1)
    previous["as_of"] = day_end
    report["score_scale"] = 100
    prior, images, issue = charts.prepare_charts(report, 72)
    html, text, csv, _ = render(report, previous=prior, charts=images)
    assert not issue and html.count('src="cid:') == 1
    assert "77.51/100" in text and "前收盘候选,D" in csv and "盘中延续观察,B" in csv
