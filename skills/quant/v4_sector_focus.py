"""Select confirmed hourly demand within sectors exhibiting broad participation."""

import numpy as np

from skills.quant.v4_signal_search import SignalRule


_PATTERNS = ("leaders", "retest", "rotation", "recovery", "quiet_leader")
_TIERS = (60, 80)
_CONFLUENCE_SHAPES = (
    "sector_leadership",
    "sector_rotation",
    "sector_focus_retest_80",
    "sector_focus_quiet_leader_80",
)
_MEMORIES = ("peer_10_10_relative", "peer_10_10_confirmed")
_PRICE_WEIGHTS = (40, 70)


def sector_focus_rules():
    return [
        SignalRule(source, gate, f"sector_focus_{name}_{tier}", daily_limit=cap)
        for name in _PATTERNS
        for tier in _TIERS
        for gate in ("v2", "v4")
        for source in ("native", "combined")
        for cap in (None, 2, 5)
    ]


def sector_focus_priorities(events, sector):
    if not events[["stock", "day", "trigger"]].equals(
        sector[["stock", "day", "trigger"]]
    ):
        raise ValueError("Sector evidence does not align with signal rows")
    day = events.day

    def ranked(value):
        return value.groupby(day).rank(pct=True)

    long = sector.sector_rank20
    short = sector.sector_rank5
    peer5 = ranked(sector.peer_excess5)
    peer20 = ranked(sector.peer_excess20)
    quiet = 1 - ranked(events.compression)
    demand = (
        events.close_location + sector.daily_close_location + ranked(events.effort_60f)
    ) / 3
    rising = short - long
    supported = (sector.sector_breadth20 >= 0.55) & (sector.sector_median20 > 0)
    improving = (sector.sector_breadth5 >= 0.55) & (sector.sector_median5 > 0)
    leader = (sector.peer_excess20 >= 0) & (sector.peer_excess5 >= 0)
    retest = (
        events.family.eq("trend_pullback")
        & sector.prior_drawdown20_pct.between(-15, -2)
        & (sector.peer_excess20 > 0)
        & (sector.peer_excess5 <= 2)
    )
    recovery = (
        events.family.eq("base_rebound")
        & (sector.peer_excess20 < 0)
        & (sector.peer_excess5 > 0)
    )
    scores = {}
    for tier in _TIERS:
        medium = supported & (long >= tier / 100)
        near = improving & (short >= tier / 100)
        candidates = {
            "leaders": ((long + short + peer5 + demand) / 4, medium & leader),
            "retest": ((long + peer20 + quiet + demand) / 4, medium & retest),
            "rotation": (
                (short + ranked(rising) + peer5 + demand) / 4,
                near & (rising > 0) & leader,
            ),
            "recovery": ((short + (1 - peer20) + peer5 + demand) / 4, near & recovery),
            "quiet_leader": (
                (long + short + quiet + peer20) / 4,
                medium & improving & leader & (events.compression <= 1),
            ),
        }
        for name, (score, eligible) in candidates.items():
            scores[f"sector_focus_{name}_{tier}"] = score.where(
                eligible, np.nan
            ).to_numpy(dtype=float)
    return scores


def confluence_rules():
    return [
        SignalRule(
            source, gate, f"confluence_{shape}_{memory}_{weight}", daily_limit=cap
        )
        for shape in _CONFLUENCE_SHAPES
        for memory in _MEMORIES
        for weight in _PRICE_WEIGHTS
        for source in ("native", "combined")
        for gate in ("v2", "v4")
        for cap in (None, 2)
    ]


def confluence_priorities(book, price, history):
    """Rank only peers eligible under both present sector conditions and mature outcomes."""
    rows = book.rows
    scores = {}
    for shape in _CONFLUENCE_SHAPES:
        for memory in _MEMORIES:
            both = np.isfinite(price[shape]) & np.isfinite(history[memory])
            p = rows.day.to_frame().assign(
                price=np.where(both, price[shape], np.nan),
                history=np.where(both, history[memory], np.nan),
            )
            ranks = p.groupby("day")[["price", "history"]].rank(pct=True)
            for weight in _PRICE_WEIGHTS:
                value = (ranks.price * weight + ranks.history * (100 - weight)) / 100
                scores[f"confluence_{shape}_{memory}_{weight}"] = value.to_numpy(
                    dtype=float
                )
    return scores
