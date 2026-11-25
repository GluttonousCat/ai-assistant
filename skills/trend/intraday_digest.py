"""Text-first midday brief shared by previews and scheduled delivery."""
import csv
from html import escape
from io import StringIO

from skills.trend import RESONANCE_MIN_SCORE, MIN_CANDIDATE_SCORE
from skills.trend.digest import score_threshold
from skills.trend.intraday_mail_view import board, ranked_section, section
from skills.trend.midday_charts import intraday_candidates
from skills.trend.screen_version import screen_version_label
from skills.trend.intraday_followup import build_followup, visible_followup


_FEATURED = 3


def _tracking_item(row):
    prices = []
    close = row.get("close")
    if close is not None:
        prices.append(f"11:30 收盘 {close:.2f} 元")
    if row["support"] is not None:
        level = f"{row['support']:.4f}".rstrip("0").rstrip(".")
        relation = ""
        if close is not None:
            relation = "低于" if close < row["support"] else "高于" if close > row["support"] else "持平于"
        prices.append(f"{relation}历史参考位 {level} 元")
    pct = row["change_pct"]
    if pct is not None:
        direction = "上涨" if pct > 0 else "下跌"
        prices.append(f"较昨收{direction} {abs(pct):.2f}%" if pct else "与昨收持平")
    version = screen_version_label(row.get("source_version"))
    previous = f"入选策略 {version} · 上次入选 {row['last_seen']}　{row.get('previous_state') or '原状态待核验'}"
    if not row.get("scan_verified"):
        previous += " · 11:30 扫描待核验"
    return (row["name"], row["ts_code"], "；".join(row["events"]), "，".join(prices), previous)


def _priority(row):
    events = row["events"]
    return (not bool(row.get("retired_at")), not any(e.startswith("11:30 ") for e in events),
            not any("跌破" in e for e in events), row["ts_code"])


def _round_summary(changes):
    latest = [r for r in changes if any(e.startswith("11:30 ") for e in r["events"])]
    if not latest:
        return "11:30 未记录新的跟踪变化。"
    groups = {}
    for row in latest[:_FEATURED]:
        events = [e.removeprefix("11:30 ") for e in row["events"] if e.startswith("11:30 ")]
        groups.setdefault("、".join(events), []).append(row["name"])
    lead = "；".join("、".join(names) + event for event, names in groups.items())
    more = f"；另有 {len(latest) - _FEATURED} 只变化" if len(latest) > _FEATURED else ""
    return f"11:30　{lead}{more}。"


def _remaining_groups(rows):
    groups = {}
    for row in rows:
        events = "；".join(e.partition("（收盘 ")[0] for e in row["events"])
        if not row.get("scan_verified"):
            events += " · 11:30 扫描待核验"
        version = screen_version_label(row.get("source_version"))
        groups.setdefault(f"{events} · 入选策略 {version}", []).append(row["name"])
    return [(event, "、".join(names)) for event, names in groups.items()]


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


def render(report, *, previous_minimum=MIN_CANDIDATE_SCORE, previous=(), charts=None, previous_issue=""):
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
    current = intraday_candidates(report, RESONANCE_MIN_SCORE)
    observations = [r for r in current if r.get("new_today")]
    charts = charts or {}
    retired = [row for row in tracked if row.get("retired_at")]
    active = [row for row in tracked if not row.get("retired_at")]
    changes = sorted(retired + [row for row in active if row["events"]], key=_priority)
    unknown = sum(not row.get("scan_verified") for row in active)
    headline = "午间 60F 简报"
    version = screen_version_label(report.get("strategy_version"))
    observation = report.get("observation_version")
    revision = f"盘中观察 {screen_version_label(observation)}　·　来源策略 {version}" if observation else f"本轮筛选 {version}"
    cutoff = f"{revision}　·　60F 截至 {report['as_of'][:16]}　·　日 K 截至 {report['daily_as_of'][:16]}"
    summary = f"上午 {len(changes)} 只发生变化。"
    summary += f"历史跟踪名单早盘移出 {len(retired)} 只。" if retired else "没有标的移出历史跟踪名单。"
    lead = _round_summary(changes)
    featured = [_tracking_item(row) for row in changes[:_FEATURED]]
    remaining = _remaining_groups(changes[_FEATURED:])
    new_names = "、".join(row["name"] for row in observations[:_FEATURED])
    if len(observations) > _FEATURED:
        new_names += f"等 {len(observations)} 只"
    new_lead = f"新增观察　{new_names}。" if observations else "上午暂无达标的新观察。"
    if len(changes) > len(featured):
        summary += f"先看 {len(featured)} 只，其余 {len(changes) - len(featured)} 只按变化列在文末。"
    footnote = f"完整 CSV 含 {len(tracked)} 只历史跟踪标的，以及各量表的达标名单。"
    if unknown:
        footnote += f"仍在跟踪的标的中，{unknown} 只扫描待核验。"
    if "follow_up" not in report:
        footnote += "历史变化按旧归档截止行情复核。"

    locations = {}
    by_code = {r["ts_code"]: r for r in tracked}
    prior_threshold = score_threshold(report.get("config", {}), previous_minimum)
    scale_now = report.get("score_scale", 80)
    lists = (
        ("盘中新观察", f"今日新达标 {len(observations)} 只 · 盘中评分 ＞ {RESONANCE_MIN_SCORE:g}/{scale_now} · 待盘后复核",
         "new", observations, scale_now),
        ("盘中高分候选", f"11:30 达标 {len(current)} 只，含今日新增及延续观察 · 按盘中分降序",
         "intraday", current, scale_now),
        ("前收盘高分候选", previous_issue or f"{report['daily_as_of'][:10]} 正式名单 · 评分 {prior_threshold}/100 · 走势截至今日 11:30",
         "previous", previous, 100),
    )
    blocks, paragraphs = [], [headline, new_lead, cutoff]
    for title, caption, anchor, members, scale in lists:
        html_part, lines = ranked_section(members, charts, by_code, locations, title=title, caption=caption,
                                          anchor=anchor, scale=scale, first=anchor == "new")
        blocks.append(html_part)
        paragraphs.extend(lines)

    alerts = []
    paragraphs.extend(["历史标的跟踪", lead, summary])
    for name, code, event, basis, context in featured:
        paragraphs.append("\n".join(filter(None, (f"{name} {code}", event, basis, context))))
        alerts.append(f'<tr><td bgcolor="#191610" style="padding:9px 13px;border-top:1px solid #493e2f">'
                      f'<b>{escape(name)}</b> <small>{escape(code)}</small><br>'
                      f'<b style="color:#dfb671">{escape(event)}</b><br>{escape(basis)}<br>'
                      f'<small style="color:#b7aa96">{escape(context)}</small></td></tr>')
    blocks.append(section("历史标的跟踪", summary, "".join(alerts), "alerts"))
    if remaining:
        paragraphs.append("其余历史标的")
        other = []
        for event, names in remaining:
            paragraphs.append(f"{event}\n{names}")
            other.append(f'<tr><td style="padding:6px 13px"><b style="color:#dfb671">{escape(event)}</b>'
                         f'<br>{escape(names)}</td></tr>')
        blocks.append(section("其余历史标的", "按变化时间归类，逐股数据见 CSV。", "".join(other), "remaining"))
    links = (("new", "新增", len(observations)), ("intraday", "盘中", len(current)),
             ("previous", "前收盘", len(previous)), ("alerts", "变化", len(changes)))
    html = board(report, cutoff, new_lead, links, "".join(blocks), footnote)
    text = "\n\n".join([*paragraphs, footnote])
    csv_file = StringIO(newline="")
    writer = csv.writer(csv_file)
    writer.writerow(["分组", "代码", "名称", "信号状态", "备注", "上次入选", "原状态", "11:30扫描核验", "本轮达标", f"盘中评分/{scale_now}",
                     "11:30收盘价", "较昨收涨跌幅(%)", "历史参考位", "本期变化", "前收盘评分/100", "评分日期", "入选策略"])
    for group, rows in (("早盘移出", retired), ("历史跟踪", sorted(active, key=lambda r: (not r["events"], _priority(r)))),
                        ("盘中新观察", observations)):
        for row in rows:
            new = group == "盘中新观察"
            change = "待核验" if not row.get("scan_verified") else "无记录变化"
            if new or row["events"]:
                change = "新观察" if new else "有变化"
            fields = [group, row["ts_code"], row["name"], row["state"],
                      row.get("reason", "") if new else "、".join(row["events"]),
                      row.get("last_seen", ""), row.get("previous_state", ""),
                      "已核验" if new or row.get("scan_verified") else "待核验",
                      row.get("watch_since", ""), row.get("score", "") if new else "",
                      (row.get("metrics") or {}).get("close") if new else row.get("close"),
                      row.get("change_pct"), row.get("support"), change, "", report["as_of"][:10] if new else "",
                      version if new else screen_version_label(row.get("source_version"))]
            writer.writerow([f"'{value}" if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value
                             for value in fields])
    for title, members, intraday in (("盘中延续观察", [r for r in current if not r.get("new_today")], True),
                                  ("前收盘候选", previous, False)):
        for row in members:
            code = row["ts_code"]
            follow = by_code.get(code, {})
            bars = charts.get(code, {}).get("bars") or []
            close = (row.get("metrics") or {}).get("close") if intraday else follow.get("close")
            if bars and str(bars[-1]["bar_end"]).replace("T", " ")[:19] == report["as_of"]:
                close = bars[-1]["close"]
            fields = [title, code, row["name"], row.get("state", ""), row.get("reason", ""),
                      follow.get("last_seen"), follow.get("previous_state"),
                      "已核验" if intraday or follow.get("scan_verified") else "待核验",
                      row.get("watch_since"), row["score"] if intraday else "",
                      close, follow.get("change_pct"),
                      follow.get("support"), "；".join(follow.get("events", [])),
                      row["score"] if not intraday else "", (report["daily_as_of"] if not intraday else report["as_of"])[:10],
                      screen_version_label(row.get("source_version")) if not intraday else version]
            writer.writerow([f"'{v}" if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v for v in fields])
    return html, text, csv_file.getvalue(), {"tracked": len(tracked), "changes": len(changes), "new": len(observations)}
