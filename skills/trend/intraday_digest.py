"""Text-first midday brief shared by previews and scheduled delivery."""
import csv
from html import escape
from io import StringIO
import re

from skills.trend import MIN_CANDIDATE_SCORE
from skills.trend.digest import opportunity
from skills.trend.intraday_followup import build_followup, new_observations, visible_followup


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
    previous = f"上次入选 {row['last_seen']}　{row.get('previous_state') or '原状态待核验'}"
    if not row.get("scan_verified"):
        previous += " · 11:30 扫描待核验"
    return (row["name"], row["ts_code"], "；".join(row["events"]), "，".join(prices), previous)


def _observation_item(row, day):
    label, _ = opportunity(row)
    def stamp(value):
        return str(value or "").replace("T", " ")[:16].removeprefix(day + " ")
    since = stamp(row.get("watch_since"))
    origin = stamp((row.get("trend60") or {}).get("origin"))
    context = [label]
    if since:
        context.append(f"{since} 达标")
    if origin and origin != since:
        context.append(f"结构起点 {origin}")
    reason = (row.get("reason") or "").removesuffix("，仅作盘中观察")
    reason = re.sub(r"^60F早期结构第\d+根，推进\d+阳；M8转升且收于M8上方，结构风险([\d.]+)%$",
                    r"60分钟图上，8周期均线开始向上，收盘价在均线上方。距参考止损位 \1%。", reason)
    return (row["name"], row["ts_code"], f"{row['score']:g}/80 分", reason, " · ".join(context))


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


def _stack(value, *notes):
    secondary = "".join(f'<br><span style="font-size:13px;color:#455a51">{escape(str(n))}</span>'
                        for n in notes if n)
    return escape(str(value)) + secondary


def _table(title, note, columns, rows):
    heading = (f'<h2 style="margin:0;font-size:18px">{escape(title)}</h2>'
               f'<p style="margin:2px 0 7px;font-size:14px">{escape(note)}</p>')
    if rows:
        headers = "".join(f'<th scope="col" width="{width}%" style="padding:5px;text-align:left">{label}</th>'
                          for label, width in columns)
        lines = []
        for index, cells in enumerate(rows):
            parts = []
            for col, content in enumerate(cells):
                tag, scope = ("th", ' scope="row"') if col == 0 else ("td", "")
                parts.append(f'<{tag}{scope} valign="top" style="border:1px solid #cbd7d0;padding:6px;text-align:left">'
                             f'{content}</{tag}>')
            shade = "#ffffff" if index % 2 == 0 else "#f3f6f4"
            lines.append(f'<tr bgcolor="{shade}">{"".join(parts)}</tr>')
        heading += (f'<table aria-label="{escape(title)}" width="100%" cellspacing="0" cellpadding="0" '
                    'style="border-collapse:collapse;table-layout:fixed;font-size:15px;line-height:1.4">'
                    f'<thead><tr bgcolor="#dae6de">{headers}</tr></thead><tbody>{"".join(lines)}</tbody></table>')
    return f'<tr><td style="padding:10px 8px 2px">{heading}</td></tr>'


def _tracking_cells(row):
    quote = "待核验" if row.get("close") is None else f'{row["close"]:.2f}'
    level = row.get("support")
    reference = "参考位待核验" if level is None else "参考 " + f"{level:.4f}".rstrip("0").rstrip(".")
    pct = row.get("change_pct")
    return (_stack(row["name"], row["ts_code"]),
            _stack("；".join(row["events"]), f'{row["last_seen"]} {row.get("previous_state") or "原状态待核验"}',
                   "" if row.get("scan_verified") else "11:30 扫描待核验"),
            _stack(quote, reference, f"较昨收 {pct:+.2f}%" if pct is not None else ""))


def _remaining_groups(rows):
    groups = {}
    for row in rows:
        events = "；".join(e.partition("（收盘 ")[0] for e in row["events"])
        if not row.get("scan_verified"):
            events += " · 11:30 扫描待核验"
        groups.setdefault(events, []).append(row["name"])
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
    changes = sorted(retired + [row for row in active if row["events"]], key=_priority)
    unknown = sum(not row.get("scan_verified") for row in active)
    headline = "午间 60F 简报"
    cutoff = f"60F 截至 {report['as_of'][:16]}　·　日 K 截至 {report['daily_as_of'][:16]}"
    summary = f"上午 {len(changes)} 只发生变化。"
    summary += f"历史跟踪名单早盘移出 {len(retired)} 只。" if retired else "没有标的移出历史跟踪名单。"
    lead = _round_summary(changes)
    featured = [_tracking_item(row) for row in changes[:_FEATURED]]
    remaining = _remaining_groups(changes[_FEATURED:])
    new_items = [_observation_item(row, report["as_of"][:10]) for row in observations]
    new_names = "、".join(row["name"] for row in observations[:_FEATURED])
    if len(observations) > _FEATURED:
        new_names += f"等 {len(observations)} 只"
    new_lead = f"新增观察　{new_names}。" if observations else "上午暂无达标的新观察。"
    if len(changes) > len(featured):
        summary += f"先看 {len(featured)} 只，其余 {len(changes) - len(featured)} 只按变化列在文末。"
    new_note = f"盘中评分 ≥ {minimum:g}/80，等待盘后日 K 确认。" if new_items else f"暂无达到 {minimum:g}/80 的新观察。"
    footnote = f"附件含 {len(tracked)} 只历史标的和 {len(observations)} 只新观察。"
    if unknown:
        footnote += f"仍在跟踪的标的中，{unknown} 只的扫描状态待核验。"
    if "follow_up" not in report:
        footnote += "本期为旧归档，历史变化按当轮截止行情复核；缺少逐股扫描记录的状态列为待核验。"
    sections = (("历史标的跟踪", summary, featured), ("盘中新观察", new_note, new_items))
    paragraphs = [headline, lead, new_lead, cutoff]
    for title, note, items in sections:
        paragraphs.append(title + "\n" + note)
        paragraphs.extend("\n".join(filter(None, (f"{name} {code}", event, basis, context)))
                          for name, code, event, basis, context in items)
    body = _table("历史标的跟踪", summary, (("标的", 25), ("变化 / 原状态", 43), ("收盘 / 参考位", 32)),
                  [_tracking_cells(row) for row in changes[:_FEATURED]])
    body += _table("盘中新观察", new_note, (("标的", 25), ("分数/80", 20), ("信号依据", 55)),
                   [(_stack(name, code), _stack(score.removesuffix("/80 分")), _stack(context, reason))
                    for name, code, score, reason, context in new_items])
    if remaining:
        paragraphs.append("其余历史标的")
        body += _table("其余历史标的", "按发生时间和变化归类。", (("跟踪变化", 35), ("标的名单", 65)),
                       [(_stack(event), _stack(names)) for event, names in remaining])
        for event, names in remaining:
            paragraphs.append(f"{event}\n{names}")
    text = "\n\n".join([*paragraphs, footnote])
    html = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;background:#eef2ef;color:#1b332b;font:16px/1.55 Arial,'Microsoft YaHei',sans-serif">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center">
<!--[if mso]><table role="presentation" width="640"><tr><td><![endif]-->
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" bgcolor="#ffffff" style="max-width:640px;table-layout:fixed;text-align:left;overflow-wrap:break-word">
<tr><td bgcolor="#173d34" style="padding:10px 12px;color:#fff">
<h1 style="margin:0 0 8px;font-size:19px;color:#cce3d8">{headline}</h1>
<p style="margin:0;font-size:17px;line-height:1.45;font-weight:bold">{escape(lead)}</p>
<p style="margin:8px 0;font-size:17px">{escape(new_lead)}</p>
<p style="margin:0;font-size:13px;color:#e1ede7">{escape(cutoff)}</p></td></tr>
{body}<tr><td style="padding:14px 16px;font-size:15px">{escape(footnote)}</td></tr>
</table><!--[if mso]></td></tr></table><![endif]--></td></tr></table></body></html>'''
    csv_file = StringIO(newline="")
    writer = csv.writer(csv_file)
    writer.writerow(["分组", "代码", "名称", "信号状态", "备注", "上次入选", "原状态", "11:30扫描核验", "本轮达标", "盘中评分/80",
                     "11:30收盘价", "较昨收涨跌幅(%)", "历史参考位", "本期变化"])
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
                      row.get("change_pct"), row.get("support"), change]
            writer.writerow([f"'{value}" if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value
                             for value in fields])
    return html, text, csv_file.getvalue(), {"tracked": len(tracked), "changes": len(changes), "new": len(observations)}
