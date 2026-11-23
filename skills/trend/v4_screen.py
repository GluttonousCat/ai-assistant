"""Presentation and provisional hourly observations for the deployed V4 screen."""

import json

import pandas as pd

from skills.trend.volume_trend import hourly_trend_signals
from skills.trend.hourly_watch import watch_events

VERSION = "60f-v4-dual-volume-regime-1"
LABELS = {"base_rebound": "底部反转", "trend_pullback": "趋势回调"}


def chart_config(config, row):
    if config.get("selection_mode") != "v4":
        return config
    return {
        **config,
        "origin": (row.get("trend60") or {}).get("origin"),
        "pattern": row.get("pattern"),
    }


def chart(frame, code, end, timeframe, settings, issue):
    data = frame.copy()
    if not data.empty:
        for n in (8, 13, 21):
            data[f"ma{n}"] = data.close.rolling(n).mean()
        data = data[
            [
                "bar_end",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "amount",
                "ma8",
                "ma13",
                "ma21",
            ]
        ].copy()
        data["eligible"] = False
        data["reversal_ignition"] = False
        if not issue and timeframe == "60F" and len(data) >= 24:
            features = hourly_trend_signals(data, data.iloc[:0], pd.DataFrame())
            labels = {pd.Timestamp(e["at"]): e["label"] for e in watch_events(features)}
            data["replay_watch"] = pd.to_datetime(data.bar_end).map(labels)
        if not issue and timeframe == "60F" and settings.get("origin"):
            mark = pd.to_datetime(data.bar_end).eq(pd.Timestamp(settings["origin"]))
            data.loc[mark, "reversal_ignition"] = True
            data.loc[mark, "pattern"] = settings["pattern"]
    return dict(
        code=code,
        as_of=end,
        timeframe=timeframe,
        issue=issue,
        time_zone="Asia/Shanghai",
        price_basis="raw" if issue else "forward_asof",
        volume_unit="share",
        amount_unit="CNY",
        data=json.loads(data.tail(1000).to_json(orient="records", date_format="iso")),
    )


def observe_prefix(minute, daily, cutoff):
    cutoff = pd.Timestamp(cutoff)
    liquidity = daily.amount.tail(20).mean() if len(daily) >= 20 else 0
    if not liquidity >= 30_000_000 or len(minute) < 24:
        return {"status": "filtered"}
    tail = minute.tail(5)
    current = pd.to_datetime(tail.bar_end).dt.normalize().eq(cutoff.normalize())
    if not (current & tail.close.ge(tail.open)).any():
        return {"status": "filtered"}
    frame = hourly_trend_signals(minute, minute.iloc[:0], pd.DataFrame())
    today = frame.loc[frame.bar_end.dt.normalize().eq(cutoff.normalize())]
    notices = [e for e in watch_events(frame) if e["at"][:10] == cutoff.date().isoformat()]
    extras = {"hourly_watches": notices} if notices else {}
    triggers = today.loc[today.setup.ne("") & today.risk_ok]
    if triggers.empty:
        return {"status": "filtered", **extras}
    event = triggers.iloc[-1]
    stop, close = float(event.support), float(today.close.iloc[-1])
    risk = 100 * (1 - stop / close)
    if (
        not 0 < risk <= 4
        or today.loc[today.bar_end.gt(event.bar_end), "low"].le(stop).any()
    ):
        return {"status": "filtered", **extras}
    family = "trend_pullback" if event.setup == "pullback" else "base_rebound"
    return dict(
        **extras,
        status="candidate",
        eligible=False,
        setup_watch=True,
        state="盘中观察",
        score=round(80 - 2 * risk, 2),
        pattern=family,
        pattern_label=LABELS[family],
        stop_price=stop,
        risk_pct=risk,
        bar_end=str(cutoff),
        checks=[],
        reason=f"60F{LABELS[family]}出现量价承接，等待盘后30F、市况和全池排序复核",
        trend60=dict(
            origin=event.bar_end.isoformat(),
            fresh=True,
            ready=False,
            state=LABELS[family],
        ),
        metrics=dict(close=close, daily_amount=float(liquidity)),
        today_bars=json.loads(
            today[["bar_end", "open", "high", "low", "close", "volume"]].to_json(
                orient="records", date_format="iso"
            )
        ),
    )
