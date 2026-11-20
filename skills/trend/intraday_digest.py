"""Text-first midday brief shared by previews and scheduled delivery."""
import csv
from html import escape
from io import StringIO

from skills.trend import MIN_CANDIDATE_SCORE
from skills.trend.digest import opportunity
from skills.trend.intraday_followup import build_followup, new_observations, visible_followup


def _tracking_line(row):
    events = "、".join(row["events"]) or row["state"]
    parts = [f"{row['name']} {row['ts_code']}", events, f"上次入选 {row['last_seen']}"]
    if row.get("previous_state"):
        parts[-1] += f" {row['previous_state']}"
    if row.get("close") is not None:
        parts.append(f"11:30 收盘 {row['close']:.2f}")
    if row["change_pct"] is not None:
        parts.append(f"较昨收 {row['change_pct']:+.2f}%")
    if row["support"] is not None:
        level = f"{row['support']:.4f}".rstrip("0").rstrip(".")
        parts.append(f"历史参考位 {level}")
    if not row.get("scan_verified"):
        parts.append("11:30 扫描待核验")
    return " · ".join(parts)


def _observation_line(row):
    label, _ = opportunity(row)
    origin = (row.get("trend60") or {}).get("origin")
    parts = [f"{row['name']} {row['ts_code']}", label, f"{row['score']:g}/80 分"]
    if row.get("watch_since"):
        parts.append(f"本轮达标 {str(row['watch_since']).replace('T', ' ')[:16]}")
    if origin:
        parts.append(f"结构起点 {str(origin).replace('T', ' ')[:16]}")
    if row.get("reason"):
        parts.append(row["reason"])
    return " · ".join(parts)


def report_followup(report):
    tracked = report.get("follow_up")
    if tracked is None:
        tracked = visible_followup(build_followup(report), report["as_of"])
    return tracked


def _timed_events(row, clock):
    retired = row.get("retired_at")
    if retired:
        return [f"{retired[11:16]} 连续两根60F收破参考位，移出本轮"]
    notes = []
    for event in row["events"]:
        note = f"{clock} {event}"
        if clock == "10:30" and "跌破" in event and row.get("close") is not None:
            note += f"（收盘 {row['close']:.2f}）"
        notes.append(note)
    return notes


def render(report, *, minimum=MIN_CANDIDATE_SCORE):
    rows = {r["ts_code"]: r for r in report_followup(report)}
    opening = {r["ts_code"]: r for r in report.get("opening_follow_up", []) if r["events"] or r.get("retired_at")}
    tracked = []
    for code in dict.fromkeys([*rows, *opening]):
        prior = opening.get(code)
        current = rows.get(code)
        events = _timed_events(prior, "10:30") if prior else []
        if current is not None:
            events.extend(_timed_events(current, "11:30"))
        else:
            current = {**prior, "state": "11:30 待核验", "scan_verified": False, "close": None, "change_pct": None}
        tracked.append({**current, "events": list(dict.fromkeys(events))})
    observations = sorted((row for row in new_observations(report) if row["score"] >= minimum),
                          key=lambda row: (-row["score"], row["ts_code"]))
    retired = [row for row in tracked if row.get("retired_at")]
    active = [row for row in tracked if not row.get("retired_at")]
    changes = retired + [row for row in active if row["events"]]
    unknown = sum(not row.get("scan_verified") for row in active)
    headline = "午间 60F 简报"
    cutoff = f"60F 截至 {report['as_of']} · 日 K 背景截至 {report['daily_as_of']}"
    summary = f"仍在跟踪 {len(active)} 只（扫描待核验 {unknown} 只），早盘移出 {len(retired)} 只，记录变化 {len(changes)} 只。"
    prior_lines = [_tracking_line(row) for row in changes] or ["本轮暂无已记录的信号变化。"]
    new_lines = [_observation_line(row) for row in observations] or ["本轮暂无符合条件的当日新观察。"]
    footnote = "观察信号等待完整日 K 确认。附件含所有跟踪标的和新观察清单。"
    if "follow_up" not in report:
        footnote += "本期为旧归档，历史变化按当轮截止行情复核；缺少逐股扫描记录的状态列为待核验。"
    sections = (("历史标的跟踪", summary, prior_lines), ("盘中新观察", f"今日新达标 {len(observations)} 只 · 盘中评分 ≥ {minimum:g}/80", new_lines))
    text = "\n".join([headline, cutoff, *[part for title, line, items in sections for part in (title, line, *items)], footnote])
    body = "".join(
        f'<h2 style="font-size:19px;margin:22px 0 6px">{title}</h2><p>{escape(summary)}</p>'
        + "".join(f'<p style="border-top:1px solid #e0e7ef;padding:10px 0;margin:0">{escape(line)}</p>' for line in lines)
        for title, summary, lines in sections
    )
    html = f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<body style="margin:0;background:#edf2f7;color:#19344e;font-family:'Microsoft YaHei',Arial,sans-serif;font-size:16px;line-height:1.65">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:12px">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:860px;background:#fff;border-top:4px solid #1c5680">
<tr><td style="padding:16px"><h1 style="margin:0;font-size:26px">{headline}</h1><p>{escape(cutoff)}</p>
{body}<p style="color:#415a70">{footnote}</p></td></tr></table></td></tr></table></body></html>'''
    csv_file = StringIO(newline="")
    writer = csv.writer(csv_file)
    writer.writerow(["分组", "代码", "名称", "信号状态", "备注", "上次入选", "原状态", "11:30扫描核验", "本轮达标", "盘中评分/80"])
    for group, rows in (("历史跟踪", active), ("早盘移出", retired), ("盘中新观察", observations)):
        for row in rows:
            new = group == "盘中新观察"
            fields = [group, row["ts_code"], row["name"], row["state"],
                      row.get("reason", "") if new else "、".join(row["events"]),
                      row.get("last_seen", ""), row.get("previous_state", ""),
                      "已核验" if new or row.get("scan_verified") else "待核验",
                      row.get("watch_since", ""), row.get("score", "") if new else ""]
            writer.writerow([f"'{value}" if str(value).startswith(("=", "+", "-", "@")) else value
                             for value in fields])
    return html, text, csv_file.getvalue(), {"tracked": len(tracked), "changes": len(changes), "new": len(observations)}
