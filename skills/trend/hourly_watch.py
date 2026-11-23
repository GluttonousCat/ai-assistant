"""Price-volume observations on completed hourly candles."""
import pandas as pd


def watch_events(frame):
    f = frame
    reversal = (f.setup.eq("reversal") & f.risk_ok & f.effort_60f.ge(1)
                & f.close_location.ge(0.7))
    breakout = (f.pullback_context & f.close.gt(f.ceiling8 + 0.1 * f.atr)
                & f.close.gt(f.open + 0.5 * f.atr) & f.effort_60f.ge(2)
                & f.close_location.ge(0.65))
    events = []
    active = None
    last_reversal = -5
    for i, row in enumerate(f.itertuples(index=False)):
        kind = None
        if breakout.iat[i]:
            kind = "放量突破"
            level = row.ceiling8
            active = (i, level, row.atr, row.effort_60f)
        elif active:
            start, level, atr, effort = active
            if i - start > 20 or row.close < level - 0.25 * atr:
                active = None
            elif row.low <= level + 0.35 * atr:
                active = None
                if (row.close >= level and row.close >= row.open and row.close_location >= 0.6
                        and row.effort_60f < min(1.1, effort)):
                    kind = "首次缩量回踩守稳"
        if kind is None and reversal.iat[i] and i - last_reversal > 4:
            kind, level = "低位反转", row.support
        if reversal.iat[i]:
            last_reversal = i
        if kind:
            events.append(dict(label=kind, at=pd.Timestamp(row.bar_end).isoformat(),
                               level=float(level), volume_ratio=float(row.effort_60f),
                               risk_pct=float(row.risk_pct)))
    return events
