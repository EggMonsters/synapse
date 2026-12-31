"""Statistical helpers shared across controlled experiment reports."""

from __future__ import annotations

import math


def exact_paired_binomial_p(wins: int, losses: int) -> float:
    """Two-sided exact McNemar / sign-test binomial p-value for paired discordant outcomes."""
    n = wins + losses
    if n == 0:
        # EXP-005 reports a numeric p-value even when every pair ties.
        return 1.0
    k = min(wins, losses)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2**n)
    return round(min(1.0, 2.0 * tail), 6)
