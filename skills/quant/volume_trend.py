"""Evaluate closed native bars on the execution series' adjustment basis."""

from skills.quant.prepare import swing_frame
from skills.trend.volume_trend import hourly_trend_signals


def evaluate_volume_trend(hour, half, market, frozen):
    if hour.empty:
        return None, "没有原生60F"
    adjusted_hour, issue = swing_frame(hour, frozen)
    if issue:
        return None, issue
    if half.empty:
        adjusted_half = adjusted_hour.iloc[:0]
    else:
        adjusted_half, issue = swing_frame(half, frozen)
        if issue:
            return None, issue.replace("60F", "30F")
    return hourly_trend_signals(adjusted_hour, adjusted_half, market), None
