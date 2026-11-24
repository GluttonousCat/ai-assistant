"""Outlook-safe presentation of the market dashboard's midday watchlists."""
from html import escape

from skills.trend.screen_version import screen_version_label
from tools.market.chart_image import MINUTE_BARS, opportunity

_GOLD = "#dfb671"
_PAPER = "#e9dfce"
_MUTED = "#b7aa96"


def section(title, caption, content, anchor):
    return f'''<tr><td style="padding:17px 13px 8px;color:{_PAPER}">
<a id="{anchor}" name="{anchor}"></a><h2 style="margin:0;font-size:20px;line-height:1.35">{escape(title)}</h2>
<p style="margin:4px 0 0;font-size:14px;color:{_MUTED}">{escape(caption)}</p></td></tr>{content}'''


def _price_cells(bars):
    return "".join(
        f'<td width="50%" bgcolor="#211c15" style="padding:6px 9px;border:1px solid #493e2f">'
        f'<span style="font-size:13px;color:{_MUTED}">{escape(str(b["bar_end"])[11:16])} 收盘</span>　'
        f'<b style="font-size:18px;color:{"#e87768" if b["close"] >= b["open"] else "#65bea3"}">{b["close"]:.2f}</b></td>'
        for b in bars)


def ranked_section(rows, charts, tracked, locations, *, title, caption, anchor, scale, first=False):
    cards, lines = [], [title, caption]
    directory = []
    for rank, row in enumerate(rows, 1):
        code = row["ts_code"]
        info = charts.get(code, {})
        bars = info.get("bars") or []
        label, color = opportunity(row)
        identity = " · ".join(str(v) for v in (code, row.get("board"), row.get("industry")) if v)
        score = f'{float(row["score"]):g}'
        row_id = f'{anchor}-{code.replace(".", "-")}'
        directory.append(f'<a href="#{escape(row_id)}" style="display:inline-block;padding:2px 7px 2px 0;'
                         f'color:{_GOLD}">{escape(row["name"])} {score}</a>')
        status = row.get("state") or "观察"
        if anchor != "previous":
            when = str(row.get("watch_since") or "")[11:16]
            if row.get("new_today"):
                status = f"{when} 新结构达标" if when and row.get("watch_status") == "new_structure" else (
                    f"{when} 转入观察" if when else "今日新结构")
            elif row.get("watch_status") == "unknown":
                status = "首次达标时间待核验"
            else:
                status = "延续观察"
        follow = tracked.get(code, {})
        events = "；".join(follow.get("events") or [])
        details = []
        if anchor != "previous":
            if row.get("risk_pct") is not None:
                details.append(f'风险距离 {row["risk_pct"]:.2f}%')
            if row.get("stop_price") is not None:
                details.append(f'60F结构参考 {row["stop_price"]:.2f} 元')
        else:
            details.append(f"入选策略 {screen_version_label(row.get('source_version'))}")
            if follow.get("change_pct") is not None:
                details.append(f'较昨收 {follow["change_pct"]:+.2f}%')
            if follow.get("support") is not None:
                details.append(f'历史参考位 {follow["support"]:.4f}'.rstrip("0").rstrip(".") + " 元")
            details.append(events or follow.get("state") or "午间状态待核验")
            if follow and not follow.get("scan_verified"):
                details.append("扫描待核验")
        basis = " · ".join(details)
        candles = "　".join(f'{str(b["bar_end"])[11:16]} 收盘 {b["close"]:.2f}' for b in bars)
        reason = row.get("reason", "") if first else ""
        lines.append("\n".join(filter(None, (f'{rank}. {row["name"]} {identity}　{score}/{scale}　{label}',
                                              status, candles, basis, reason, info.get("issue")))))
        target = "k-" + code.replace(".", "-")
        figure = ""
        if code in locations:
            figure = (f'<p style="margin:5px 0;font-size:14px"><a href="#{escape(target)}" style="color:{_GOLD}">'
                      f'查看{escape(locations[code])}的 60F 图</a></p>')
        elif info.get("cid"):
            locations[code] = row["name"]
            figure = (f'<a id="{escape(target)}" name="{escape(target)}"></a>'
                      f'<p style="margin:6px 0 3px;font-size:13px;color:{_MUTED}">60F 前复权 · 最近 {MINUTE_BARS} 根</p>'
                      f'<img src="cid:{escape(info["cid"])}" width="610" alt="{escape(row["name"])} 60F K线" '
                      'style="width:100%;max-width:610px;height:auto;display:block;border:0">')
        elif info.get("issue"):
            figure = f'<p style="margin:4px 0;color:{_GOLD}">{escape(info["issue"])}</p>'
        price_table = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                       f'style="margin-top:6px"><tr>{_price_cells(bars)}</tr></table>') if bars else ""
        cards.append(f'''<tr><td bgcolor="#191610" style="padding:11px 13px;border-top:1px solid #493e2f">
<a id="{escape(row_id)}" name="{escape(row_id)}"></a>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td>
<b style="font-size:19px;color:{_PAPER}">{escape(row["name"])}</b><br><span style="font-size:13px;color:{_MUTED}">{escape(identity)}</span></td>
<td align="right" valign="top" style="white-space:nowrap;color:{_GOLD}"><b style="font-size:24px">{score}</b><span style="font-size:13px"> / {scale}</span></td></tr></table>
<p style="margin:5px 0;font-size:14px;color:{_PAPER}"><b style="color:{color}">{escape(label)}</b>　{escape(status)}</p>
{price_table}<p style="margin:4px 0;font-size:14px;color:{_MUTED}">{escape(basis)}</p>
{f'<p style="margin:5px 0;font-size:14px">{escape(reason)}</p>' if reason else ''}{figure}</td></tr>''')
    index = (f'<tr><td style="padding:2px 13px 7px;font-size:14px">{"　".join(directory)}</td></tr>'
             if len(rows) > 2 else "")
    return section(title, caption, index + "".join(cards), anchor), lines


def board(report, cutoff, intro, links, content, footnote):
    nav = "　".join(f'<a style="color:{_GOLD};text-decoration:underline" href="#{anchor}">{label} {count}</a>'
                   for anchor, label, count in links)
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;background:#111110;color:{_PAPER};font:16px/1.5 Arial,'Microsoft YaHei',sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#111110"><tr><td align="center">
<!--[if mso]><table role="presentation" width="640"><tr><td><![endif]-->
<table role="presentation" width="100%" bgcolor="#15130f" cellpadding="0" cellspacing="0"
 style="max-width:640px;table-layout:fixed;text-align:left;overflow-wrap:break-word;color:{_PAPER}">
<tr><td bgcolor="#241d12" style="padding:14px;border-top:3px solid {_GOLD}">
<p style="margin:0;color:{_GOLD};font-size:14px">{escape(report["as_of"][:10])}　午间简报</p>
<h1 style="margin:2px 0 6px;font-size:24px">盘中60F观察</h1>
<p style="margin:0;font-size:17px">{escape(intro)}</p>
<p style="margin:5px 0;font-size:13px;color:{_MUTED}">{escape(cutoff)}</p>
<p style="margin:8px 0 0;font-size:14px">{nav}</p></td></tr>
{content}<tr><td style="padding:12px 13px;font-size:14px;color:{_MUTED}">{escape(footnote)}</td></tr>
</table><!--[if mso]></td></tr></table><![endif]--></td></tr></table></body></html>'''
