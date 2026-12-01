"""VCR-owned env flags (orchestration only — does not alter AA / validation packages)."""

from __future__ import annotations

import os


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def include_cost_valuation() -> bool:
    """Master switch: may call the cost LLM at all. Default off — existing behaviour unchanged."""
    return _bool("INCLUDE_COST_VALUATION", "false")


def include_cost_check() -> bool:
    """When Cost is present, compare declared cost to the market band (PASS/FAIL)."""
    return _bool("INCLUDE_COST_CHECK", "true")


def include_cost_recommend_when_no_cost() -> bool:
    """When Cost is absent, still run valuation for recommended bounds only. Default off for speed."""
    return _bool("INCLUDE_COST_RECOMMEND_WHEN_NO_COST", "false")


def cost_market_review_factor() -> float:
    """Multiplicative slack around market L–U. Outside → ManualReview, not FAIL.

    Default **1.5**: accepted band is ``L/1.5 .. U×1.5``. A printer valued 16–21k with a
    declared 1L is reviewed instead of silently passing on the wide major-discrepancy band.
    """
    raw = os.getenv("COST_MARKET_REVIEW_FACTOR", "1.5").strip()
    try:
        value = float(raw)
    except ValueError:
        return 1.5
    return value if value >= 1.0 else 1.5


def should_run_cost_stage(*, user_cost: float | None) -> bool:
    """Whether Stage D should call the cost LLM for this request."""
    if not include_cost_valuation():
        return False
    if user_cost is not None and include_cost_check():
        return True
    if user_cost is None and include_cost_recommend_when_no_cost():
        return True
    return False
