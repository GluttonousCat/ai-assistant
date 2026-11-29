"""Explainable 60-minute trend screening; pure calculations live in strategy."""

MIN_CANDIDATE_SCORE = 72
RESONANCE_MIN_SCORE = 77.5


def family_risk_limit(maximum, family):
    if family in ("pullback", "trend_pullback"):
        # The two research endpoints pair 8/5 and 10/6 percent.
        return min(maximum, 5.0 + max(0.0, maximum - 8.0) / 2)
    if family in ("reversal", "base_rebound"):
        return maximum
    raise ValueError(f"Unknown 60F setup family: {family}")
