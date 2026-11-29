"""Point-in-time participation across stocks and equally weighted industries."""
import numpy as np
import pandas as pd


def probe_market_tape(bars, members, previous, closes):
    industries = {m["ts_code"]: m.get("industry") for m in members}
    universe = len(industries)
    sectors = pd.Series(industries, dtype="object").replace(["", "未知", "未分类"], None).dropna()
    sector_sizes = sectors.value_counts()
    sector_sizes = sector_sizes[sector_sizes >= 4]
    frame = bars.loc[bars.ts_code.isin(industries)].copy() if not bars.empty else bars
    groups = {}
    if not frame.empty:
        for field in ("open", "close", "volume", "adj_factor"):
            frame[field] = pd.to_numeric(frame[field], errors="coerce")
        frame = frame.loc[np.isfinite(frame[["open", "close", "volume", "adj_factor"]]).all(axis=1)
                          & frame[["open", "close", "volume", "adj_factor"]].gt(0).all(axis=1)]
        groups = {at: rows.set_index("ts_code") for at, rows in frame.groupby("bar_end")}
    base = groups.get(pd.Timestamp(f"{previous} 15:00"))
    prices = base.close * base.adj_factor if base is not None else pd.Series(dtype=float)
    impulse_median = None
    tape = {}
    for at in closes:
        row = groups.get(pd.Timestamp(at))
        reading = dict(state="insufficient", covered=0, universe=universe)
        if row is not None:
            moves = pd.DataFrame({"day": (row.close * row.adj_factor / prices - 1) * 100,
                                  "half": (row.close / row.open - 1) * 100}).dropna()
            reading["covered"] = len(moves)
            if universe and len(moves) >= .90 * universe:
                advance = moves.gt(0).mean()
                med = moves.median()
                grouped = moves.groupby(sectors)
                breadth = grouped.median().loc[grouped.size().ge(.8 * sector_sizes.reindex(grouped.size().index))]
                sector_share = breadth.gt(0).mean()
                sufficient = len(breadth) >= max(5, .8 * len(sector_sizes))
                strong = bool(sufficient and advance.day >= .60 and advance.half > .50
                              and med.day > 0 and med.half > 0 and sector_share.day > .50 and sector_share.half > .50)
                weak = (advance.day <= .30 and med.day <= -1) or (advance.half <= .25 and med.half <= -.6)
                held = (sufficient and impulse_median is not None and med.day >= impulse_median
                        and advance.day >= .60 and sector_share.day > .50)
                if weak:
                    state = "stress"
                elif not sufficient:
                    state = "insufficient"
                elif impulse_median is not None and (strong or held):
                    state = "recovery"
                else:
                    state = "improving" if strong else "neutral"
                if state == "improving":
                    impulse_median = float(med.day)
                reading.update(state=state, advance_pct=round(100*advance.day, 2),
                               positive_bar_pct=round(100*advance.half, 2), median_pct=round(med.day, 3),
                               industries=len(breadth), positive_industry_pct=round(100*sector_share.day, 2) if len(breadth) else None)
        tape[str(pd.Timestamp(at))] = reading
        if reading["state"] not in {"improving", "recovery"}:
            impulse_median = None
    return tape


def probe_policy(prior, state):
    if not prior or prior.get("state") == "unknown" or state in {"stress", "insufficient"}:
        return {**prior, "risk_multiplier": 0.}
    if state == "recovery" and prior.get("risk_multiplier") == 0:
        return {**prior, "risk_multiplier": .25, "exposure_cap": prior.get("exposure_cap") or .04}
    return prior
