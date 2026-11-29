from datetime import date, datetime, timezone
import csv
from io import StringIO
from types import SimpleNamespace

from jobs import market_digest_scheduler, send_intraday_digest as midday, send_market_digest as delivery
from tools.notifications.email import SmtpSettings


def test_reconstructed_round_cannot_be_sent_as_an_original_observation(monkeypatch):
    report = {"run_id": "2026-11-19_1130", "as_of": "2026-11-19 11:30:00",
              "daily_as_of": "2026-11-18 15:00:00", "historical_replay": True, "follow_up": []}
    monkeypatch.setattr(midday, "intraday_report", lambda *args: report)
    assert midday._morning_report("2026-11-19") is None
    assert midday._morning_report("2026-11-19", preview=True) is None


def test_midday_starts_1155_shanghai_and_skips_weekends():
    scheduler = market_digest_scheduler.MiddayDigestScheduler()
    before = datetime(2026, 11, 20, 3, 54, tzinfo=timezone.utc)
    after = datetime(2026, 11, 20, 3, 56, tzinfo=timezone.utc)
    assert scheduler.next_slot(before).isoformat() == "2026-11-20T11:55:00+08:00"
    assert scheduler.next_slot(after).isoformat() == "2026-11-23T11:55:00+08:00"
    assert not scheduler.initial_due(before.astimezone(midday.SHANGHAI))
    assert scheduler.initial_due(after.astimezone(midday.SHANGHAI))


def test_midday_waits_for_exact_morning_round_and_only_sends_once(tmp_path, monkeypatch):
    report = {
        "run_id": "2026-11-19_1130", "as_of": "2026-11-19 11:30:00", "daily_as_of": "2026-11-18 15:00:00",
        "config": {}, "source_snapshot_run_id": "close-a", "strategy_version": "v6",
        "follow_up": [{"ts_code": "600001.SH", "name": "甲", "state": "盘中观察", "last_seen": "2026-11-18",
                       "events": ["跌破历史参考位"], "change_pct": -4.2, "support": 8.0}],
        "data": [{"ts_code": "600002.SH", "name": "乙", "state": "盘中观察", "reason": "低位回升",
                  "score": 78, "new_today": True, "trend60": {"origin": "2026-11-19T10:30:00"}}],
    }
    lookup, sent = {}, []
    monkeypatch.setattr(midday, "minimum_score", lambda: 72)
    monkeypatch.setattr(midday, "prepare_charts", lambda *args: ([], {}, ""))
    report["data"].extend([{**report["data"][0], "ts_code": "600003.SH", "name": "边界样本", "score": 77.5},
                           {**report["data"][0], "ts_code": "600004.SH", "name": "低分样本", "score": 77.49}])
    monkeypatch.setattr(midday, "get_config", lambda: SimpleNamespace(env=lambda *args: "reader@example.com"))
    monkeypatch.setattr(midday, "_root", lambda: tmp_path)
    monkeypatch.setattr(midday, "intraday_report", lookup.get)
    monkeypatch.setattr(midday.SmtpSettings, "load",
                        lambda: SmtpSettings("smtp.example.com", 465, "sender@example.com", "", "sender@example.com"))
    monkeypatch.setattr(delivery, "send", lambda msg, settings: sent.append(msg))
    assert midday.deliver_midday_once(datetime(2026, 11, 19, 11, 54))["status"] == "not_due"
    now = datetime(2026, 11, 19, 11, 55)
    lookup[report["run_id"]] = {**report, "as_of": "2026-11-19 10:30:00"}
    assert midday.deliver_midday_once(now)["status"] == "waiting_data" and not sent
    lookup["2026-11-19_1030"] = {**report, "run_id": "2026-11-19_1030", "as_of": "2026-11-19 10:30:00",
                                 "follow_up": [{**report["follow_up"][0], "events": ["结构起点变化"]}]}
    lookup[report["run_id"]] = {**report, "follow_up": None}
    assert midday._morning_report(now.date()) is None
    lookup[report["run_id"]] = report
    lookup["2026-11-19_1030"]["source_snapshot_run_id"] = "close-b"
    assert "opening_follow_up" not in midday._morning_report(now.date())
    lookup["2026-11-19_1030"]["source_snapshot_run_id"] = "close-a"
    assert midday.deliver_midday_once(now)["status"] == "sent"
    lookup.clear()
    assert midday.deliver_midday_once(now)["already_processed"]
    assert midday.deliver_midday_once(datetime(2026, 11, 19, 14, 0))["status"] == "not_due"
    assert len(sent) == 1
    html = sent[0].get_body(preferencelist=("html",)).get_content()
    assert "历史标的跟踪" in html and "跌破历史参考位" in html and "盘中新观察" in html and "低位回升" in html
    assert "10:30 结构起点变化" in html and "11:30 跌破历史参考位" in html
    assert "边界样本" not in html and "低分样本" not in html and "＞ 77.5/80" in html and "≥ 72/100" in html
    assert list(tmp_path.glob("midday/*/*/delivery.json"))
    assert midday._morning_report(date(2026, 11, 20)) is None


def test_missing_provenance_is_not_a_match():
    assert not midday.same_intraday_source({}, {})


def test_opening_only_event_survives_and_new_rows_are_ranked():
    old = {"ts_code": "X", "name": "甲", "state": "退出盘中观察", "last_seen": "2026-11-18",
           "previous_state": "观察", "events": ["退出盘中观察"], "close": 12, "change_pct": -2, "support": 11}
    new = {"state": "观察", "new_today": True}
    report = {"as_of": "2026-11-19 11:30:00", "daily_as_of": "2026-11-18 15:00:00",
              "opening_follow_up": [old], "follow_up": [], "data": [
                  {**new, "ts_code": "Y", "name": "乙", "score": 77.51},
                  {**new, "ts_code": "Z", "name": "丙", "score": 79}]}
    report["strategy_version"] = "60f-v4-dual-volume-regime-1"
    old["source_version"] = "60f-early-reversal-daily-entry-v6.1"
    html, text, csv, counts = midday.render(report)
    for body in (html, text):
        assert "本轮筛选 v1.0" in body and "入选策略 其他版本" in body
    assert counts == {"tracked": 1, "changes": 1, "new": 2}
    for body in (html, text, csv):
        assert "10:30 退出盘中观察" in body and "待核验" in body
        assert body.index("丙") < body.index("乙")
    assert "11:30 收盘 12" not in text


def test_missing_morning_snapshot_at_deadline_sends_one_status_email(tmp_path, monkeypatch):
    monkeypatch.setattr(midday, "get_config", lambda: SimpleNamespace(env=lambda *args: "reader@example.com"))
    monkeypatch.setattr(midday, "_root", lambda: tmp_path)
    monkeypatch.setattr(midday, "intraday_report", lambda run_id: None)
    monkeypatch.setattr(midday.SmtpSettings, "load",
                        lambda: SmtpSettings("smtp.example.com", 465, "sender@example.com", "", "sender@example.com"))
    sent = []
    monkeypatch.setattr(delivery, "send", lambda msg, settings: sent.append(msg))
    now = datetime(2026, 11, 19, 13, 30, 1)
    result = midday.deliver_midday_once(now, deadline_notice=True)
    assert result["status"] == "sent" and result["delay_notice"]
    assert midday.deliver_midday_once(now, deadline_notice=True)["already_processed"]
    assert len(sent) == 1 and "午间行情更新延迟" in str(sent[0]["Subject"])


def test_busy_midday_keeps_latest_risk_and_new_names_visible_before_the_full_list():
    base = {"state": "盘中观察", "previous_state": "日K入场候选", "last_seen": "2026-11-19",
            "scan_verified": True, "support": 10, "close": 9.8, "change_pct": -2, "events": []}
    older = [{**base, "ts_code": str(i), "name": f"旧股{i}"} for i in range(9)]
    latest = {**base, "name": "乙<集团>", "ts_code": "Z", "events": ["跌破历史参考位"]}
    report = {"as_of": "2026-11-20 11:30:00", "daily_as_of": "2026-11-19 15:00:00",
              "opening_follow_up": [{**r, "events": ["退出盘中观察"]} for r in older],
              "follow_up": [*older, latest], "data": [{"name": "甲股份", "ts_code": "X", "new_today": True,
                                                       "score": 77.51, "state": "盘中观察"}]}
    html, text, attachment, counts = midday.render(report)
    assert counts == {"tracked": 10, "changes": 10, "new": 1}
    assert "乙&lt;集团&gt;" in html and "乙<集团>" not in html
    for part in (html, text):
        assert part.index("盘中新观察") < part.index("盘中高分候选") < part.index("前收盘高分候选")
        assert part.index("前收盘高分候选") < part.index("历史标的跟踪") < part.index("其余历史标的")
        assert all(row["name"] in part for row in older)
    assert "盘中60F观察" in html and "≥ 72/100" in html
    rows = list(csv.DictReader(StringIO(attachment)))
    assert len(rows) == 11 and rows[0]["代码"] == "Z" and rows[0]["较昨收涨跌幅(%)"] == "-2"
    assert all(row["本期变化"] == "有变化" and row["原状态"] and row["备注"] for row in rows[:-1])
