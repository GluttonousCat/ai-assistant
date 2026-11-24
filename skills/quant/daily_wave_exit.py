"""Experimental daily support for campaigns opened from an hourly signal."""
from dataclasses import dataclass, replace

import numpy as np

from skills.quant.adaptive_tranches import _review_close
from skills.quant.swing_exit import SwingExit


@dataclass(frozen=True)
class DailyWaveExit(SwingExit):
    follow_wave: bool = False
    exit_failed_probe: bool = False
    after_first_sale: bool = False

    @staticmethod
    def confirmed(p, data, i):
        signal_day = p.signal["i"]
        risk = p.first_price - p.signal["stop"]
        level = max(data["adjusted_high"][signal_day], p.first_price + risk)
        return np.any(data["adjusted_close"][signal_day + 1:i + 1] > level)

    def following(self, p, data, i):
        if not self.follow_wave or not self.confirmed(p, data, i):
            return False
        return not self.after_first_sale or any(
            f["side"] == "sell" and f["reason"] in ("tranche_profit_1", "resting_profit") for f in p.fills
        )

    def __call__(self, p, stock, i, step, previous, decision, cfg, audit):
        rule = self
        if self.following(p, stock.data, i):
            rule = replace(self, support=False)
        return SwingExit.__call__(rule, p, stock, i, step, previous, decision, cfg, audit)

    def review_close(self, p, stock, i, step, policy, plan):
        d = stock.data
        if self.following(p, d, i):
            floor = d["daily_wave_floor"]
            d = {**d, "trail_a": floor, "trail_b": floor}
            if policy.state in ("full", "balanced"):
                policy = replace(policy, exit_weights=(.2, .3, .5))
            plan = replace(plan, base=replace(plan.base, trend_exit=False))
        _review_close(p, d, i, step, policy, plan)
        if (self.exit_failed_probe and not self.confirmed(p, d, i) and p.buys == 1 and i > 0
                and p.mark < p.first_price and p.sell_to != 0):
            hourly_closes = d["swing_close"][i, [5, 7]] * d["scale"][i]
            volumes = d["swing_volume"][i, [5, 7]]
            if (np.all(np.isfinite(volumes) & (volumes > 0)) and np.all(hourly_closes > 0)
                    and np.all(hourly_closes < d["adjusted_low"][i - 1])):
                p.reduce_to(0, "failed_daily_support", step)
