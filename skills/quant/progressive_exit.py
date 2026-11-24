"""Scale out of confirmed advances and trail the paid runner on hourly pivots."""
from dataclasses import dataclass, replace

import numpy as np

from skills.quant.swing_exit import SwingExit


RUNNER_WEIGHTS = (.2, .3, .5)


def confirmed_floor(stock, i, first_sale):
    start = i
    if i and stock.times[i - 1].date().isoformat() >= first_sale:
        start -= 1
    data = stock.data
    window = slice(start, i + 1)
    scale = data["scale"][window, None]

    def pairs(field):
        return (data["swing_" + field][window] * scale).reshape(-1, 2)

    lows = pairs("low").min(axis=1)
    highs = pairs("high").max(axis=1)
    closes = pairs("close")[:, 1]
    volumes = data["swing_volume"][window].reshape(-1, 2)
    valid = np.isfinite(volumes).all(axis=1) & (volumes > 0).all(axis=1)
    valid &= np.isfinite(lows) & np.isfinite(highs) & np.isfinite(closes) & (lows > 0)
    floors = []
    for k in range(max(2, 4 * (i - start)), len(lows)):
        if (valid[k-2:k+1].all() and lows[k-1] < min(lows[k-2], lows[k])
                and closes[k] > highs[k-1]):
            floors.append(lows[k-1])
    return max(floors, default=None)


@dataclass(frozen=True)
class ProgressiveExit(SwingExit):
    pivot_runner: bool = False

    def review_close(self, p, stock, i, step, policy, plan):
        d = stock.data
        if (not p.exit_weights and policy.state in ("full", "balanced") and d["scale_in_ready"][i]
                and not d["tranche_trend_failed"][i] and d["adjusted_close"][i] > d["adjusted_high"][p.signal["i"]]):
            policy = replace(policy, exit_weights=RUNNER_WEIGHTS)
        super().review_close(p, stock, i, step, policy, plan)

    def __call__(self, p, stock, i, step, previous, decision, cfg, audit):
        first_sale = None
        if self.pivot_runner and p.exit_weights == RUNNER_WEIGHTS and previous.state in ("full", "balanced"):
            first_sale = next((f["time"][:10] for f in p.fills
                               if f["side"] == "sell" and f["reason"] == "tranche_profit_1"), None)
        if first_sale is None:
            return super().__call__(p, stock, i, step, previous, decision, cfg, audit)
        floor = confirmed_floor(stock, i, first_sale)
        atr = stock.data["atr"][i]
        if floor is not None and np.isfinite(atr) and atr > 0:
            p.stop = max(p.stop, floor - .1 * atr)
        return SwingExit.__call__(replace(self, support=False), p, stock, i, step, previous, decision, cfg, audit)
