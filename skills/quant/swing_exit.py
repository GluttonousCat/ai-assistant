"""Research exits for overnight inventory and completed 30F/60F observations."""
from dataclasses import dataclass, replace
from math import ceil, floor, isfinite

import numpy as np
import pandas as pd

from skills.quant.adaptive_tranches import _minimum_order, _review_close


BAR_END_MINUTES = (600, 630, 660, 690, 810, 840, 870, 900)


@dataclass(frozen=True)
class SwingExit:
    name: str
    targets: tuple[float, float] = (.05, .10)
    resting: bool = False
    defend: bool = False
    support: bool = False
    early_add: bool = False
    name_cap: float = .10
    intraday: bool = False
    followthrough: bool = False
    ride: bool = False
    cut_failed_probe: bool = False

    def __post_init__(self):
        if self.resting and self.intraday:
            raise ValueError("Choose one intraday execution method per campaign")
        if not 0 < self.targets[0] < self.targets[1] or not 0 < self.name_cap <= 1:
            raise ValueError("Invalid profit targets or single-name capital cap")

    def closing_terms(self, p, stock, i, policy, plan):
        d = stock.data
        if not (self.ride and d["scale_in_ready"][i] and not d["tranche_trend_failed"][i]
                and d["adjusted_close"][i] > p.first_price and policy.state in ("full", "balanced")):
            return policy, plan
        return replace(policy, take_profit_pct=(10., 20.)), replace(
            plan, base=replace(plan.base, max_holding_bars=30))

    def review_close(self, p, stock, i, step, policy, plan):
        policy, plan = self.closing_terms(p, stock, i, policy, plan)
        _review_close(p, stock.data, i, step, policy, plan)

    def __call__(self, p, stock, i, step, previous, decision, cfg, audit):
        day = stock.times[i].normalize()
        inv = p.inventory
        anchor = p.anchor if p.exit_weights else inv.cost / inv.units
        scale = stock.data["scale"][i]
        highs = stock.data["swing_high"][i]
        cash = 0.
        # A fresh opening fill changes both cost and size after the order deadline.
        overnight = p.fills[-1]["time"][:10] < day.date().isoformat()
        if self.resting and overnight and p.sell_to is None and p.profit_stage < 2:
            cash = self.resting_fill(p, stock, i, day, previous, decision, cfg.base, anchor, audit)
        if self.intraday and overnight and p.sell_to is None:
            cash = self.next_half(p, stock, i, day, previous, cfg.base, anchor, audit)
            if not inv.units:
                return cash
        if self.defend:
            peak = np.maximum.accumulate(np.fmax(p.peak, np.nan_to_num(highs) * scale))
            fading = stock.data["swing_stall"][i] & (peak >= anchor * (1 + self.targets[0]))
            if fading.any():
                # The raised stop becomes actionable at the next auction.
                p.stop = max(p.stop, anchor + .5 * (peak[fading].max() - anchor))
        if self.support and stock.data["scale_in_ready"][i]:
            low = stock.data["swing_low"][i] * scale
            prior, last = low[4:6].min(), low[6:8].min()
            close = stock.data["adjusted_close"][i]
            initial_risk = p.first_price - p.signal["stop"]
            confirmation = .5 if self.early_add else 1.
            if prior < last < close and close >= p.first_price + confirmation * initial_risk:
                p.stop = max(p.stop, prior - .1 * stock.data["atr"][i])
        if self.cut_failed_probe and p.buys == 1 and step - p.first_day <= 1 and p.sell_to is None:
            close = stock.data["adjusted_close"][i]
            peak = np.fmax(p.peak, np.max(highs) * scale)
            initial_risk = p.first_price - p.signal["stop"]
            if (p.stop < close < p.first_price and peak < p.first_price + initial_risk
                    and stock.data["swing_stall"][i, -2:].any()):
                p.reduce_to(0., "failed_followthrough", step)
        return cash

    def next_half(self, p, stock, i, day, policy, base, anchor, audit):
        d, inv = stock.data, p.inventory
        scale = d["scale"][i]
        peak = p.peak
        for slot in range(6):
            high, close = d["swing_high"][i, slot] * scale, d["swing_close"][i, slot] * scale
            if not isfinite(high) or not isfinite(close):
                continue
            peak = max(peak, high)
            gained = peak >= anchor * (1 + self.targets[0])
            floor_price = max(p.stop, anchor + (peak - anchor) * .5) if gained else p.stop
            broken = slot % 2 == 1 and close < floor_price
            stall = (p.profit_stage < 2 and peak >= anchor * (1 + self.targets[p.profit_stage])
                     and d["swing_stall"][i, slot])
            if not broken and not stall:
                continue
            execution = slot + 2
            raw_open = d["swing_open"][i, execution]
            price = raw_open * (1 - base.slippage)
            volume = d["swing_volume"][i, execution - 1]
            if not (d["down_limit"][i] < price <= raw_open <= d["up_limit"][i] and isfinite(volume)):
                return 0.
            weights = p.exit_weights or policy.exit_weights
            original = p.profit_units if p.exit_weights else inv.units
            remaining = 0 if broken else original * (1 - sum(weights[:p.profit_stage + 1]))
            size = min(inv.units - remaining, inv.available(day.date())) * scale
            if size <= 0 or size > volume * base.participation:
                return 0.
            quantity = size if broken else floor((size + 1e-8) / 100) * 100
            if not broken and quantity < _minimum_order(stock.code):
                return 0.
            decision = day + pd.Timedelta(minutes=BAR_END_MINUTES[slot])
            stamp = day + pd.Timedelta(minutes=BAR_END_MINUTES[execution] - 30)
            units, value = quantity / scale, quantity * price
            fee = base.fee(value, True)
            pnl = inv.sell(units, value - fee, day.date())
            p.locked, p.add = True, False
            if not broken:
                p.profit_stage += 1
                p.profit_units, p.exit_weights, p.anchor = original, weights, anchor
            reason = "hour_support_exit" if broken else "half_volume_trim"
            p.record("sell", stamp, price, units, scale, fee, reason, policy, decision, pnl)
            audit["sell_fills"] += 1
            audit["sell_" + reason] += 1
            return value - fee
        return 0.

    def resting_fill(self, p, stock, i, day, previous, decision, base, anchor, audit):
        data, inv = stock.data, p.inventory
        scale = data["scale"][i]
        if i == 0 or scale != data["scale"][i-1]:
            return 0.
        stage = p.profit_stage
        price = ceil(anchor * (1 + self.targets[stage]) / scale * 100 - 1e-9) / 100
        if not data["down_limit"][i] < price < data["up_limit"][i]:
            return 0.
        quantity_base = p.profit_units if p.exit_weights else inv.units
        weights = p.exit_weights or previous.exit_weights
        remaining = quantity_base * (1 - sum(weights[:stage + 1]))
        quantity = floor((min(inv.available(day.date()), inv.units - remaining) * scale + 1e-8) / 100) * 100
        if quantity < _minimum_order(stock.code):
            return 0.
        highs, volumes = data["swing_high"][i], data["swing_volume"][i]
        for slot, (high, volume) in enumerate(zip(highs, volumes, strict=True)):
            if not isfinite(high) or not isfinite(volume) or high <= price / (1 - base.slippage):
                continue
            if quantity > base.participation * volume:
                continue
            minute = BAR_END_MINUTES[slot]
            stamp = day + pd.Timedelta(minutes=minute)
            units = quantity / scale
            value = quantity * price
            fee = base.fee(value, True)
            pnl = inv.sell(units, value - fee, day.date())
            p.profit_units, p.exit_weights, p.anchor = quantity_base, weights, anchor
            p.profit_stage += 1
            p.locked, p.add = True, False
            p.record("sell", stamp, price, units, scale, fee, "resting_profit", previous, decision, pnl)
            p.fills[-1].update(limit_anchor=anchor, target_pct=self.targets[stage])
            audit["sell_fills"] += 1
            audit["sell_resting_profit"] += 1
            return value - fee
        return 0.


@dataclass(frozen=True)
class HourlyStructureExit(SwingExit):
    cut_broken_body: bool = True
    hold_rising_pair: bool = True

    def review_close(self, p, stock, i, step, policy, plan):
        d = stock.data
        previous, last = d["hour_close"][i, -2:]
        prior_low, last_low = d["hour_low"][i, -2:]
        cost = p.inventory.cost / p.inventory.units
        close = d["adjusted_close"][i]
        rising = self.hold_rising_pair and close > cost and last > previous and last_low > prior_low
        policy, plan = self.closing_terms(p, stock, i, policy, plan)
        _review_close(p, d, i, step, policy, plan, defer_profit=rising)
        floor_price = p.signal.get("body_floor", np.nan)
        if (self.cut_broken_body and close < cost and previous < floor_price and last < floor_price
                and p.sell_to != 0):
            p.reduce_to(0., "signal_body_failed", step)
