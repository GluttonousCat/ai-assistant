"""Presentation and provisional hourly observations for frozen and current screens."""

import json

import pandas as pd

from skills.trend import family_risk_limit
from skills.trend.screen_version import is_release_config, screen_version_label
from skills.trend.volume_trend import hourly_trend_signals
from skills.trend.hourly_watch import watch_events

from skills.trend.resonance import MODE, VERSION, entry_risk_limit

LABELS = {"base_rebound": "底部反转", "trend_pullback": "趋势回调"}


def chart_config(config, row, run_id=None):
    if not is_release_config(config):
        return config
    return {
        **config,
        "chart_run_id": run_id,
        "origin": (row.get("trend60") or {}).get("origin"),
        "pattern": row.get("pattern"),
        "screen_events": row.get("screen_events", []),
        "decision": row.get("bar_end") if row.get("eligible") else None,
    }


def chart_evidence(config, code, cutoff):
    from tools.market.backtest_data import release_fills
    from tools.market.trend_data import published_chart_events

    run_id = config.get("chart_run_id")
    return {**config, "fills": release_fills(code, cutoff, include_resonance=config.get("release_label") in {"v1.2", "v1.3", "v1.4", "v1.5", "v1.6"},
                                             allocation_revision=config.get("allocation_revision", "reserved-1.2"),
                                             reconstructed=bool(config.get("reconstructed"))),
            "published": published_chart_events(run_id, code) if run_id else []}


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
            risk_limit = entry_risk_limit(settings)
            features = hourly_trend_signals(data, data.iloc[:0], pd.DataFrame(),
                                            max_entry_risk_pct=risk_limit)
            labels = {pd.Timestamp(e["at"]): e["label"] for e in watch_events(features, max_entry_risk_pct=risk_limit)}
            data["replay_watch"] = pd.to_datetime(data.bar_end).map(labels)
        if not issue and timeframe == "60F" and settings.get("origin"):
            mark = pd.to_datetime(data.bar_end).eq(pd.Timestamp(settings["origin"]))
            data.loc[mark, "reversal_ignition"] = True
            data.loc[mark, "pattern"] = settings["pattern"]
        if not issue and timeframe == "60F":
            stamps = pd.to_datetime(data.bar_end)
            marks = {}

            version = settings.get("release_label", "v1.1") if settings.get("selection_mode") == MODE else "v1.0"

            def add(at, stage, family, replay=False, label=version):
                if at:
                    item = {"stage": stage, "family": family, "replay": replay, "version": label}
                    group = marks.setdefault(pd.Timestamp(at), [])
                    for previous in group:
                        if (previous["stage"], previous["family"], previous["version"]) == (stage, family, label):
                            previous["replay"] &= replay
                            break
                    else:
                        group.append(item)

            for event in settings.get("screen_events", []):
                if pd.Timestamp(event["at"]) <= pd.Timestamp(end):
                    replay = settings.get("selection_mode") != MODE or bool(settings.get("reconstructed"))
                    add(event["origin"], "形态观察", event["family"], replay)
                    if event["entry"]:
                        add(event["at"], "入场候选", event["family"], replay)
            for event in settings.get("published", []):
                label = screen_version_label(event["version"]) if event.get("version") else version
                add(event["origin"], "形态观察", event["family"], event.get("replay", False), label)
                if event["entry"]:
                    add(event["at"], "入场候选", event["family"], event.get("replay", False), label)
            add(settings.get("origin"), "形态观察", settings.get("pattern"), bool(settings.get("reconstructed")))
            add(settings.get("decision"), "入场候选", settings.get("pattern"), bool(settings.get("reconstructed")))
            for fill in settings.get("fills", []):
                at = pd.Timestamp(fill["at"])
                if at.time() == pd.Timestamp("09:30").time():
                    at += pd.Timedelta(hours=1)
                add(at, "回测买入" if fill["side"] == "buy" else "回测卖出", fill["family"], label=fill.get("version") or "v1.0")
            data["screen_marks"] = stamps.map(marks)
    return dict(
        code=code,
        as_of=end,
        timeframe=timeframe,
        issue=issue,
        time_zone="Asia/Shanghai",
        price_basis="raw" if issue else "forward_asof",
        volume_unit="share",
        amount_unit="CNY",
        data=json.loads(data.to_json(orient="records", date_format="iso")),
    )


def observe_prefix(minute, daily, cutoff, *, max_entry_risk_pct=4.0):
    cutoff = pd.Timestamp(cutoff)
    liquidity = daily.amount.tail(20).mean() if len(daily) >= 20 else 0
    if not liquidity >= 30_000_000 or len(minute) < 24:
        return {"status": "filtered"}
    tail = minute.tail(5)
    current = pd.to_datetime(tail.bar_end).dt.normalize().eq(cutoff.normalize())
    if not (current & tail.close.ge(tail.open)).any():
        return {"status": "filtered"}
    frame = hourly_trend_signals(minute, minute.iloc[:0], pd.DataFrame(), max_entry_risk_pct=max_entry_risk_pct)
    today = frame.loc[frame.bar_end.dt.normalize().eq(cutoff.normalize())]
    notices = [e for e in watch_events(frame, max_entry_risk_pct=max_entry_risk_pct)
               if e["at"][:10] == cutoff.date().isoformat()]
    return observe_session(today, notices, cutoff, liquidity, max_entry_risk_pct)


def observe_session(today, notices, cutoff, liquidity, max_entry_risk_pct):
    """Evaluate the completed hours of one session on its adjustment basis."""
    extras = {"hourly_watches": notices} if notices else {}
    triggers = today.loc[today.setup.ne("") & today.risk_ok]
    if triggers.empty:
        return {"status": "filtered", **extras}
    event = triggers.iloc[-1]
    family = "trend_pullback" if event.setup == "pullback" else "base_rebound"
    limit = family_risk_limit(max_entry_risk_pct, family)
    stop, close = float(event.support), float(today.close.iloc[-1])
    risk = 100 * (close - stop) / close
    if (
        not 0 < risk <= limit
        or today.loc[today.bar_end.gt(event.bar_end), "low"].le(stop).any()
    ):
        return {"status": "filtered", **extras}
    return dict(
        **extras,
        status="candidate",
        eligible=False,
        setup_watch=True,
        state="盘中观察",
        evidence=dict(closing_risk_pct=risk, close_location=float(event.close_location),
                      effort_60f=float(event.effort_60f)),
        score=round(80 - 2 * risk, 2),
        pattern=family,
        pattern_label=LABELS[family],
        stop_price=stop,
        risk_pct=risk,
        max_entry_risk_pct=limit,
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
