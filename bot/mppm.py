"""The contest uses 365 periods per year even for partial UTC days."""

import math


def growth(row, gamma=10):
    r, rf = float(row["return"]), float(row["rf"])
    if not (math.isfinite(r) and math.isfinite(rf) and rf > -1 and gamma > 1):
        raise ValueError("invalid return, rate or gamma")
    if r <= -1 or float(row.get("close_equity", 1)) <= 0:
        return math.inf
    return math.exp((1 - gamma) * (math.log1p(r) - math.log1p(rf)))


def score(splits, liquidations=0, gamma=10):
    if liquidations:
        return -100.0
    if not splits:
        return None
    mean = math.fsum(growth(row, gamma) for row in splits) / len(splits)
    return max(-100.0, 365 / (1 - gamma) * math.log(mean))


def required_return(completed, target, next_rf, gamma=10):
    """Return needed in one final split. None means no finite return suffices."""
    remaining = ((len(completed) + 1) * math.exp(target * (1 - gamma) / 365)
                 - math.fsum(growth(row, gamma) for row in completed))
    if remaining <= 0:
        return None
    return (1 + float(next_rf)) * remaining ** (1 / (1 - gamma)) - 1


def rank_key(mppm, drawdown, receipt_time):
    return -mppm, drawdown, receipt_time
