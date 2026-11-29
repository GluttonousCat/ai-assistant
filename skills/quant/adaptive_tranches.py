"""Research-only, next-open execution of daily portfolio and campaign policies."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from math import ceil, floor, isfinite

import numpy as np
import pandas as pd

from skills.quant.metrics import summarize
from skills.quant.tranches import Inventory, TrancheConfig
from skills.trend import family_risk_limit


def _minimum_order(code):
    return 200 if code.startswith(("688", "689")) and code.endswith(".SH") else 100


@dataclass
class _Campaign:
    signal: dict
    first_day: int
    entry_weights: tuple
    stop: float
    inventory: Inventory = field(default_factory=Inventory)
    fills: list = field(default_factory=list)
    buys: int = 0
    profit_stage: int = 0
    exit_weights: tuple = ()
    profit_units: float = 0
    anchor: float = 0
    first_price: float = 0
    highest_buy: float = 0
    risk_limit: float = 0
    budget: float = 0
    peak: float = 0
    mark: float = 0
    add: bool = False
    locked: bool = False
    reclaimed: bool = False
    sell_to: float | None = None
    sell_reason: str = ""
    sell_step: int | None = None
    trimmed: bool = False

    def reduce_to(self, units, reason, step):
        if reason != "market_exposure_trim":
            self.locked = True
        self.add = False
        if (
            self.sell_to is None
            or units < self.sell_to
            or (units == 0 and self.sell_reason == "market_exposure_trim")
        ):
            self.sell_to = units
            self.sell_reason = reason
            self.sell_step = step

    @property
    def value(self):
        return self.inventory.units * self.mark

    def record(
        self,
        side,
        when,
        raw,
        units,
        scale,
        fee,
        reason,
        policy,
        decision_time,
        pnl=None,
    ):
        self.fills.append(
            dict(
                side=side,
                time=when.isoformat(),
                price=raw,
                quantity=units * scale,
                notional=raw * units * scale,
                fee=fee,
                reason=reason,
                pnl=pnl,
                state=policy.state,
                regime=policy.regime,
                decision_time=decision_time.isoformat(),
                observed_date=policy.observed_date,
                stop_adjusted=self.stop,
                inventory_risk=self.inventory.risk_at(self.stop),
                risk_limit=self.risk_limit,
            )
        )


def _fill_buy(
    p, stock, i, when, nav, cash, exposure_room, policy, decision_time, base, audit
):
    d = stock.data
    stage = p.buys
    if policy.risk_multiplier <= 0 or (stage and not policy.allow_add):
        audit["policy_buy_blocked"] += 1
        return 0
    if (
        i < 1
        or d["volume"][i] <= 0
        or not all(
            isfinite(d[k][i]) and d[k][i] > 0 for k in ("up_limit", "down_limit")
        )
    ):
        audit["entry_missing_limit_or_bar"] += 1
        return 0
    raw = d["open"][i] * (1 + base.slippage)
    if d["open"][i] < d["down_limit"][i] - 1e-8:
        audit["open_outside_price_limits"] += 1
        return 0
    if raw >= d["up_limit"][i] - 1e-8:
        audit["entry_limit_up_rejected"] += 1
        return 0
    scale = d["scale"][i]
    fill = raw * scale
    risk = (fill - p.stop) / fill
    ceiling = min(base.max_entry_risk_pct, policy.max_entry_risk_pct)
    if ceiling > 4:
        ceiling = min(ceiling, family_risk_limit(base.max_entry_risk_pct, p.signal["family"]))
    if not 0 < risk <= ceiling / 100 + 1e-12:
        audit["gap_or_risk_rejected"] += 1
        return 0
    if stage and fill <= p.highest_buy + 1e-10:
        audit["averaging_down_rejected"] += 1
        return 0
    sizing = policy.risk_multiplier
    risk_cap = nav * min(0.35, base.risk_budget_pct) / 100 * sizing
    name_cap = nav * base.position_weight * sizing
    inv = p.inventory
    if stage == 0:
        p.risk_limit = risk_cap
        p.budget = min(name_cap, risk_cap / risk)
    risk_room = max(0, min(p.risk_limit, risk_cap) - inv.risk_at(p.stop))
    budget = max(
        0,
        min(
            p.budget * p.entry_weights[stage],
            name_cap - inv.units * fill,
            exposure_room,
            cash,
        ),
    )
    quantity = (
        floor(
            min(
                budget / raw,
                risk_room / (raw * risk),
                d["volume"][i - 1] * base.participation,
            )
            / 100
        )
        * 100
    )
    minimum = _minimum_order(stock.code)
    while quantity >= minimum:
        value = quantity * raw
        fee = base.fee(value)
        if value + fee <= budget + 1e-8 and value * risk + fee <= risk_room + 1e-8:
            break
        quantity -= 100
    if quantity < minimum:
        audit["cash_risk_cap_or_lot_rejected"] += 1
        return 0
    units = quantity / scale
    inv.buy(units, value + fee, when.date())
    if stage == 0:
        p.first_price = p.peak = fill
    p.mark = fill
    p.highest_buy = fill
    p.buys += 1
    p.record(
        "buy",
        when,
        raw,
        units,
        scale,
        fee,
        "confirmed_add" if stage else "probe",
        policy,
        decision_time,
    )
    if stage and p.trimmed:
        audit["confirmed_add_after_trim"] += 1
        p.trimmed = False
    audit["buy_fills"] += 1
    return value + fee


def _fill_sell(p, stock, i, when, policy, decision_time, base, audit):
    d = stock.data
    if (
        i < 1
        or d["volume"][i] <= 0
        or not isfinite(d["down_limit"][i])
        or d["down_limit"][i] <= 0
    ):
        audit["exit_missing_limit_or_bar"] += 1
        return 0
    raw = d["open"][i] * (1 - base.slippage)
    if np.isfinite(d["up_limit"][i]) and d["open"][i] > d["up_limit"][i] + 1e-8:
        audit["open_outside_price_limits"] += 1
        return 0
    limit = d["down_limit"][i]
    if d["open"][i] <= limit + 1e-8 or raw < limit - 1e-8:
        audit["exit_limit_down_deferred"] += 1
        return 0
    scale = d["scale"][i]
    if p.sell_to > 0 and d["adjusted_open"][i] <= p.stop:
        p.reduce_to(
            0,
            "protected_stop" if p.stop > p.signal["stop"] else "stop_loss",
            p.sell_step,
        )
    inv = p.inventory
    available = inv.available(when.date())
    desired = max(0, inv.units - p.sell_to)
    capacity = floor(d["volume"][i - 1] * base.participation / 100) * 100 / scale
    minimum = _minimum_order(stock.code) / scale
    units = min(available, capacity, desired)
    # Market trims round up to reach the cap; staged profit orders round down.
    if p.sell_reason == "market_exposure_trim" and desired > 0:
        desired = min(
            inv.units, max(minimum, ceil(desired * scale / 100 - 1e-10) * 100 / scale)
        )
        units = min(available, capacity, desired)
    if units < inv.units - 1e-8:
        units = floor((units * scale + 1e-8) / 100) * 100 / scale
        if units < minimum - 1e-8:
            units = 0
    if units <= 1e-10:
        if capacity + 1e-8 < desired:
            audit["exit_participation_deferred"] += 1
        elif available + 1e-8 < desired:
            audit["t1_exit_deferred"] += 1
        else:
            audit["exit_below_lot"] += 1
            p.sell_to = None
        return 0
    value = units * scale * raw
    fee = base.fee(value, True)
    pnl = inv.sell(units, value - fee, when.date())
    p.record(
        "sell", when, raw, units, scale, fee, p.sell_reason, policy, decision_time, pnl
    )
    if p.sell_reason == "market_exposure_trim":
        p.trimmed = True
    if capacity + 1e-8 < desired:
        audit["exit_participation_deferred"] += 1
    audit["sell_fills"] += 1
    audit["sell_" + p.sell_reason] += 1
    if inv.units <= p.sell_to + 1e-8 or (
        p.sell_to > 0 and inv.units - p.sell_to < 100 / scale
    ):
        p.sell_to = None
    return value - fee


def _review_close(p, d, i, step, policy, cfg, *, defer_profit=False):
    base = cfg.base
    family = p.signal["family"]
    close = d["adjusted_close"][i]
    p.mark = close
    p.peak = max(p.peak, d["adjusted_high"][i])
    line = d["trail_a" if family == "trend_pullback" else "trail_b"][i]
    p.reclaimed |= bool(isfinite(line) and close >= line)
    initial_risk = p.first_price - p.signal["stop"]
    held = step - p.first_day + 1
    if close <= p.stop:
        p.reduce_to(
            0, "protected_stop" if p.stop > p.signal["stop"] else "stop_loss", step
        )
    elif held >= base.max_holding_bars:
        p.reduce_to(0, "holding_timeout", step)
    elif (
        base.trend_exit
        and p.reclaimed
        and held >= base.min_trend_holding_bars
        and d["tranche_trend_failed"][i]
    ):
        p.reduce_to(0, "structure_failed", step)
    elif (
        family == "base_rebound"
        and held >= base.rebound_patience
        and close < p.first_price
        and p.peak - p.first_price < base.rebound_min_progress_r * initial_risk
    ):
        p.reduce_to(0, "rebound_failed", step)
    if p.sell_to is not None:
        return
    inv = p.inventory
    anchor = p.anchor if p.exit_weights else inv.cost / inv.units
    gain_pct = 100 * (close / anchor - 1)
    atr = d["atr"][i]
    eps = 1e-8 * atr if isfinite(atr) else 1e-10 * close
    if p.profit_stage < 2 and gain_pct + 1e-8 >= policy.take_profit_pct[p.profit_stage]:
        if not defer_profit:
            if not p.exit_weights:
                p.exit_weights = policy.exit_weights
                p.profit_units = inv.units
                p.anchor = anchor
            p.profit_stage += 1
            remaining = p.profit_units * (1 - sum(p.exit_weights[: p.profit_stage]))
            if inv.units > remaining:
                p.reduce_to(remaining, f"tranche_profit_{p.profit_stage}", step)
    elif not p.locked and p.buys < 3 and policy.allow_add and d["scale_in_ready"][i]:
        p.add = bool(
            close > p.highest_buy + eps
            and close - p.first_price + eps >= cfg.add_at_r[p.buys - 1] * initial_risk
        )
    if gain_pct >= policy.protect_at_pct and isfinite(atr) and atr > 0:
        floor_price = (
            (inv.cost + base.fee(inv.cost, True)) / inv.units / (1 - base.slippage)
        )
        candidate = (
            max(floor_price, line - 0.5 * atr) if isfinite(line) else floor_price
        )
        p.stop = max(p.stop, min(candidate, close - 0.1 * atr))


def _cap_positions(positions, nav, cap, step, audit):
    # Account for already queued exits before slicing the remaining inventory.
    values = [
        (p, p.inventory.units if p.sell_to is None else p.sell_to) for p in positions
    ]
    projected = sum(p.mark * units for p, units in values)
    if projected <= cap * nav + 1e-8:
        return
    retain = cap * nav / projected
    for p, units in values:
        if units > 0:
            p.reduce_to(units * retain, "market_exposure_trim", step)
            audit["market_trim_orders"] += 1


class AdaptiveTape:
    """Validate an immutable quote panel once when replaying different signal lists."""

    def __init__(self, series, timeline):
        self.clock = pd.DatetimeIndex(timeline)
        self.rows, self.steps = _quote_indexes(series, self.clock)
        self.quotes = {s.code: (s.times, s.data) for s in series}

    def orders(self, series, clock, audit):
        if not self.clock.equals(clock):
            raise ValueError("Prepared quote calendar differs from the replay")
        orders = defaultdict(list)
        for stock in series:
            times, data = self.quotes[stock.code]
            if times is not stock.times or data is not stock.data:
                raise ValueError("Prepared quotes must be shared across signal trials")
            mapping = self.steps[stock.code]
            for signal in stock.signals:
                if not signal["preferred"]:
                    continue
                i = signal["i"]
                if not 0 <= i < len(mapping):
                    raise ValueError("Signal does not map to its stock session")
                audit["signals"] += 1
                if i + 1 < len(mapping) and mapping[i + 1] == mapping[i] + 1:
                    orders[mapping[i + 1]].append((stock.code, signal))
                else:
                    audit["no_next_bar"] += 1
        return orders


def _quote_indexes(series, clock):
    rows = {}
    steps = {}
    for stock in series:
        mapping = clock.get_indexer(stock.times)
        if (mapping < 0).any() or np.any(np.diff(mapping) <= 0) or stock.code in rows:
            raise ValueError("Duplicate stock or unaligned stock sessions")
        rows[stock.code] = np.full(len(clock), -1, dtype=int)
        rows[stock.code][mapping] = np.arange(len(mapping))
        steps[stock.code] = mapping
        for k in ("open", "high", "low", "close"):
            if not np.allclose(
                stock.data[k] * stock.data["scale"],
                stock.data["adjusted_" + k],
                rtol=1e-10,
                atol=1e-8,
            ):
                raise ValueError("Execution and adjusted prices disagree")
    return rows, steps


def _report_position(p, stock):
    inv = p.inventory
    first, last = p.fills[0], p.fills[-1]
    signal = p.signal
    item = dict(
        ts_code=stock.code,
        name=stock.name,
        family=signal["family"],
        leg=signal["leg"],
        signal_time=stock.times[signal["i"]].isoformat(),
        entry_time=first["time"],
        entry_price=first["price"],
        initial_stop=signal["stop"],
        exit_stop=p.stop,
        entry_evidence=signal.get("evidence"),
        buy_legs=p.buys,
        sell_legs=len(p.fills) - p.buys,
        fees=sum(f["fee"] for f in p.fills),
        entry_notional=sum(f["notional"] for f in p.fills if f["side"] == "buy"),
        exit_notional=sum(f["notional"] for f in p.fills if f["side"] == "sell"),
        entry_weights=p.entry_weights,
        exit_weights=p.exit_weights,
        fills=p.fills,
    )
    if inv.units:
        item.update(
            market_value=p.value,
            unrealized_pnl=p.value - inv.cost,
            partial_realized_pnl=inv.realized,
            pending_exit=p.sell_reason if p.sell_to is not None else None,
        )
    else:
        item.update(
            exit_time=last["time"],
            exit_price=last["price"],
            reason=last["reason"],
            pnl=inv.realized,
            return_pct=100 * inv.realized / inv.bought_cost,
        )
    return item


def simulate_adaptive(series, timeline, plans, cfg=TrancheConfig(), *, tape=None):
    """Match close decisions next open. Policy keys are normalized decision sessions."""
    clock = pd.DatetimeIndex(timeline)
    if (
        clock.empty
        or not clock.is_monotonic_increasing
        or clock.normalize().has_duplicates
    ):
        raise ValueError("Expected ordered, unique daily sessions")
    if len(cfg.add_at_r) != 2:
        raise ValueError("Adaptive positions use three entry stages")
    policies = [plans[day] for day in clock.normalize()]
    audit = Counter()
    stocks = {s.code: s for s in series}
    if len(stocks) != len(series):
        raise ValueError("Duplicate stock in signal trial")
    if tape is None:
        tape = AdaptiveTape(series, clock)
    rows, orders = tape.rows, tape.orders(series, clock, audit)
    cash = cfg.base.initial_cash
    positions, trades, equity, consumed = {}, [], [], set()
    for step, end in enumerate(clock):
        policy = policies[step]
        when = end.normalize() + pd.Timedelta(hours=9, minutes=30)
        previous = policies[step - 1] if step else None
        market_disposals = set()
        for code, p in list(positions.items()):
            i = rows[code][step]
            if i >= 0:
                p.mark = stocks[code].data["adjusted_open"][i]
            if p.sell_to is not None:
                cash += _fill_sell(
                    p,
                    stocks[code],
                    i,
                    when,
                    policies[p.sell_step],
                    clock[p.sell_step],
                    cfg.base,
                    audit,
                )
                if not p.inventory.units:
                    if p.sell_reason == "market_exposure_trim":
                        market_disposals.add(code)
                    trades.append(_report_position(p, stocks[code]))
                    del positions[code]
        nav = cash + sum(p.value for p in positions.values())
        room = max(0, nav * previous.exposure_cap - (nav - cash)) if previous else 0
        for code, p in positions.items():
            if p.add:
                p.add = False
                used = _fill_buy(
                    p,
                    stocks[code],
                    rows[code][step],
                    when,
                    nav,
                    cash,
                    room,
                    previous,
                    clock[step - 1],
                    cfg.base,
                    audit,
                )
                room -= used
                cash -= used
        for code, signal in sorted(
            orders[step], key=lambda order: (-order[1]["score"], order[0])
        ):
            key = (code, signal["family"], signal["leg"])
            if code in positions or key in consumed or code in market_disposals:
                continue
            if len(positions) >= cfg.base.max_positions:
                audit["capacity_rejected"] += 1
                continue
            p = _Campaign(signal, step, previous.entry_weights, signal["stop"])
            used = _fill_buy(
                p,
                stocks[code],
                rows[code][step],
                when,
                nav,
                cash,
                room,
                previous,
                clock[step - 1],
                cfg.base,
                audit,
            )
            if used:
                room -= used
                cash -= used
                positions[code] = p
                consumed.add(key)
                audit["campaigns_started"] += 1
        for code, p in positions.items():
            i = rows[code][step]
            if i >= 0:
                _review_close(p, stocks[code].data, i, step, policy, cfg)
        invested = sum(p.value for p in positions.values())
        nav = cash + invested
        _cap_positions(positions.values(), nav, policy.exposure_cap, step, audit)
        equity.append(
            dict(
                date=end.date().isoformat(),
                equity=nav,
                cash=cash,
                positions=len(positions),
                exposure=invested / nav,
                decision_policy=asdict(policy),
            )
        )
    opened = [_report_position(p, stocks[c]) for c, p in positions.items()]
    metrics = summarize(equity, trades, cfg.base.initial_cash, len(opened))
    metrics.update(
        total_fees=sum(p["fees"] for p in trades + opened),
        realized_pnl=metrics["realized_pnl"]
        + sum(p["partial_realized_pnl"] for p in opened),
        buy_fills=audit["buy_fills"],
        sell_fills=audit["sell_fills"],
    )
    return dict(
        execution_version="adaptive-tranches-board-lots-v2",
        config=asdict(cfg),
        metrics=metrics,
        equity=equity,
        trades=trades,
        open_positions=opened,
        execution_audit=dict(audit),
    )
