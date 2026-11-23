"""Prior-close auction bid ceilings expressed in units of confirmed structural risk."""

from collections import defaultdict
from dataclasses import dataclass, replace
from math import floor, isfinite


@dataclass(frozen=True)
class BidCurve:
    name: str
    trend_up: float
    range: float
    trend_down: float

    def coefficient(self, regime):
        if regime == "trend_up":
            return self.trend_up
        if regime == "range":
            return self.range
        return self.trend_down


CURVES = (
    BidCurve("original", 0.25, -0.25, -0.50),
    BidCurve("small_discount", 0.125, -0.375, -0.625),
    BidCurve("moderate_discount", 0, -0.50, -0.75),
    BidCurve("deep_discount", -0.25, -0.625, -0.875),
    BidCurve("no_up_premium", 0, -0.25, -0.50),
    BidCurve("up_retest", -0.25, -0.25, -0.50),
    BidCurve("range_retest", 0.25, -0.50, -0.50),
    BidCurve("weak_retest", 0.25, -0.25, -0.75),
)


def declare_limits(stocks, policies, curve, *, cap_gap=False):
    declared = []
    for stock in stocks:
        signals = []
        for signal in stock.signals:
            evidence = signal["evidence"]
            if evidence["opening_bid_mode"] == "uncapped" and not (
                cap_gap and evidence["opportunity_lane"] == "gap"
            ):
                signals.append(signal)
                continue
            i = signal["i"]
            day = stock.times[i].normalize()
            close = stock.data["adjusted_close"][i]
            scale = stock.data["scale"][i]
            support = signal["stop"]
            if (
                not all(map(isfinite, (close, scale, support)))
                or not 0 < support < close
                or scale <= 0
            ):
                raise ValueError(
                    "A structural bid needs a valid close, scale and support"
                )
            coeff = curve.coefficient(policies[day].regime)
            limit = (
                floor(((close + coeff * (close - support)) / scale + 1e-10) * 100) / 100
            )
            proof = dict(
                evidence,
                declared_auction_limit=limit,
                bid_coefficient=coeff,
                declared_decision_date=day.date().isoformat(),
                bid_curve=curve.name,
            )
            signals.append({**signal, "evidence": proof})
        declared.append(replace(stock, signals=signals))
    return declared


class DeclaredBidTape:
    """Filter the original proposal tape only at the auction, after reservations are determined."""

    def __init__(self, tape, slippage):
        self._tape = tape
        self.rows = tape.rows
        self.quotes = tape.quotes
        self.slippage = slippage

    def orders(self, series, clock, audit):
        orders = self._tape.orders(series, clock, audit)
        executable = defaultdict(list)
        for step, proposals in orders.items():
            for code, signal in proposals:
                evidence = signal["evidence"]
                limit = evidence.get("declared_auction_limit")
                if limit is None:
                    if evidence["opening_bid_mode"] != "uncapped":
                        raise ValueError("Capped lane has no declared auction limit")
                    executable[step].append((code, signal))
                    continue
                if (
                    evidence["declared_decision_date"]
                    != clock[step - 1].date().isoformat()
                ):
                    raise ValueError(
                        "Auction limit date does not precede the fill session"
                    )
                _, quotes = self.quotes[code]
                i = signal["i"]
                if quotes["scale"][i + 1] != quotes["scale"][i]:
                    audit["opening_bid_ex_date_cancelled"] += 1
                    continue
                if quotes["open"][i + 1] * (1 + self.slippage) >= limit - 1e-8:
                    audit["opening_bid_unfilled"] += 1
                    continue
                # The enclosing reservation matcher must not apply a second ceiling.
                proof = dict(
                    evidence,
                    opening_bid_mode="uncapped",
                    prior_close_bid=limit,
                    bid_mode="declared_curve",
                )
                executable[step].append((code, {**signal, "evidence": proof}))
        return executable
