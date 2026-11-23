"""One-session buy limits declared at the preceding decision close."""

from collections import defaultdict
from math import floor


BID_MODES = (
    "uncapped",
    "at_close",
    "shallow_retest",
    "deep_retest",
    "small_premium",
    "market_bid",
)


def price_ceiling(close, support, scale, mode, policy):
    if mode == "uncapped":
        return None
    if mode == "market_bid":
        multiple = {"trend_up": 0.25, "range": -0.25, "trend_down": -0.5}.get(
            policy.regime, -0.5
        )
    else:
        multiple = {
            "at_close": 0,
            "shallow_retest": -0.25,
            "deep_retest": -0.5,
            "small_premium": 0.25,
        }[mode]
    return floor(((close + multiple * (close - support)) / scale + 1e-10) * 100) / 100


class OpeningBidTape:
    """Apply the stock's own frozen price cap only after ranking and scheduling."""

    def __init__(self, tape, mode, policies, slippage):
        self.tape = tape
        self.rows = tape.rows
        self.mode = mode
        self.policies = policies
        self.slippage = slippage

    def orders(self, series, clock, audit):
        staged = self.tape.orders(series, clock, audit)
        if self.mode == "uncapped":
            return staged
        executable = defaultdict(list)
        for step, orders in staged.items():
            policy = self.policies[clock[step - 1].normalize()]
            for code, signal in orders:
                mode = (
                    signal.get("evidence", {}).get("opening_bid_mode", "uncapped")
                    if self.mode == "per_signal"
                    else self.mode
                )
                if mode == "uncapped":
                    executable[step].append((code, signal))
                    continue
                _, quotes = self.tape.quotes[code]
                i = signal["i"]
                limit = price_ceiling(
                    quotes["adjusted_close"][i],
                    signal["stop"],
                    quotes["scale"][i],
                    mode,
                    policy,
                )
                if quotes["scale"][i + 1] != quotes["scale"][i]:
                    audit["opening_bid_ex_date_cancelled"] += 1
                    continue
                if quotes["open"][i + 1] * (1 + self.slippage) >= limit - 1e-8:
                    audit["opening_bid_unfilled"] += 1
                    continue
                evidence = {
                    **signal.get("evidence", {}),
                    "prior_close_bid": limit,
                    "bid_mode": mode,
                }
                executable[step].append((code, {**signal, "evidence": evidence}))
        return executable
