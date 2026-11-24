"""Completed hourly evidence for recent entries in the same industry and setup."""
from collections import defaultdict

import numpy as np
import pandas as pd


HOUR_ENDS = pd.to_timedelta([630, 690, 840, 900], unit="m")


def measure(hours, trigger, sessions, raw_fill):
    """Track five complete sessions after an executable opening, including post-exit bars."""
    if len(sessions) != 5:
        return None
    day = trigger.normalize()
    prior = (day + HOUR_ENDS)
    if trigger not in prior:
        raise ValueError("Trigger is not an hourly close")
    prior = prior[prior >= trigger]
    future = pd.DatetimeIndex([d + offset for d in sessions for offset in HOUR_ENDS])
    bars = hours.reindex(prior.append(future))
    if not (np.isfinite(bars).all().all() and (bars > 0).all().all()):
        return None
    adjusted = bars[["open", "high", "close"]].mul(bars.adj_factor, axis=0)
    floor = adjusted.open.iloc[0]
    path = adjusted.loc[future]
    ceiling = max(adjusted.loc[prior].high.max(), path.high.iloc[0], raw_fill * bars.at[future[0], "adj_factor"])
    held = bool((path.close >= floor * (1 - 1e-10)).all())
    higher = bool(path.close.iloc[1:].max() > ceiling * (1 + 1e-10))
    return dict(held=held, higher=higher, confirmed=held and higher)


def prior_evidence(rows, candidates):
    """Summarize matured external peers; a tied entry day keeps equal representation."""
    history = defaultdict(list)
    for row in rows:
        if row["confirmed"] is not None:
            history[row["sector"], row["family"]].append(row)
    result = {}
    for c in candidates:
        peers = sorted((p for p in history[c["sector"], c["family"]]
                        if p["code"] != c["code"] and c["step"] - 20 <= p["entry_step"]
                        and p["mature_step"] < c["step"]), key=lambda p: -p["entry_step"])
        chosen = {}
        for p in peers:
            if len(chosen) >= 5 and p["entry_step"] < cutoff:
                break
            if p["code"] not in chosen:
                chosen[p["code"]] = p
                cutoff = p["entry_step"]
        enough = len(chosen) >= 3 and len({p["entry_step"] for p in chosen.values()}) >= 2
        rate = sum(p["confirmed"] for p in chosen.values()) / len(chosen) if enough else None
        result[c["key"]] = (len(chosen), rate)
    return result
