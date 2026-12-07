"""Cost recommendation for Additional Asset — market L–U from Phase 1 identity.

Separate LLM call (not inside unified_phase1). Soft-fail: errors never fail the request;
caller leaves cost fields null. Gated by COST_RECOMMENDATION_ENABLED.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from additional_asset.core import config
from additional_asset.prompts.cost_recommend import (
    build_cost_recommend_prompt,
    compute_cost_recommend_max_tokens,
)
from additional_asset.services.gemini_client import call_llm_with_retry
from additional_asset.utils.helpers import truncate_for_phase2


@dataclass
class CostRecommendation:
    cost_lower_bound: float | None = None
    cost_upper_bound: float | None = None
    predicted_cost: float | None = None
    cost_range: str | None = None
    currency: str | None = None
    identified_model: str | None = None
    asset_class_detected: str | None = None
    valuation_confidence: float | None = None
    cost_reasoning: str | None = None
    model_release_year: int | None = None
    model_end_year: int | None = None
    timing_ms: float = 0.0
    error: str | None = None

    def as_response_fields(self) -> dict[str, Any]:
        return {
            "cost_lower_bound": self.cost_lower_bound,
            "cost_upper_bound": self.cost_upper_bound,
            "predicted_cost": self.predicted_cost,
            "cost_range": self.cost_range,
            "cost_currency": self.currency,
            "cost_identified_model": self.identified_model,
            "cost_asset_class": self.asset_class_detected,
            "valuation_confidence": self.valuation_confidence,
            "cost_reasoning": self.cost_reasoning,
            "model_release_year": self.model_release_year,
            "model_end_year": self.model_end_year,
        }


def _parse_positive_amount(value: Any) -> float | None:
    if value is None:
        return None
    try:
        amount = float(value)
        return amount if 0 < amount <= 1e18 else None
    except (TypeError, ValueError):
        return None


def _parse_year(value: Any) -> int | None:
    if value is None:
        return None
    try:
        year = int(value)
        if 1900 <= year <= 2100:
            return year
    except (TypeError, ValueError):
        pass
    return None


def _parse_confidence(value: Any) -> float | None:
    if value is None:
        return None
    try:
        conf = float(value)
        if 0.0 <= conf <= 1.0:
            return conf
    except (TypeError, ValueError):
        pass
    return None


def _normalize_bounds(
    lower: float | None, upper: float | None
) -> tuple[float | None, float | None]:
    if lower is None or upper is None:
        return None, None
    if lower > upper:
        lower, upper = upper, lower
    return round(lower, 2), round(upper, 2)


def _format_range(lower: float, upper: float) -> str:
    def _fmt(v: float) -> str:
        return str(int(v)) if v == int(v) else f"{v:.2f}".rstrip("0").rstrip(".")

    return f"{_fmt(lower)}-{_fmt(upper)}"


def parse_cost_recommendation(
    gemini_out: dict[str, Any],
    *,
    currency: str,
) -> CostRecommendation:
    """Parse LLM JSON into recommendation fields (no declared-cost PASS/FAIL)."""
    result = CostRecommendation(currency=currency or config.cost_currency())

    identified = gemini_out.get("identified_model")
    if isinstance(identified, str) and identified.strip():
        result.identified_model = identified.strip()

    asset_class = gemini_out.get("asset_class_detected")
    if isinstance(asset_class, str) and asset_class.strip():
        result.asset_class_detected = asset_class.strip()

    reasoning = gemini_out.get("cost_reasoning")
    if isinstance(reasoning, str) and reasoning.strip():
        result.cost_reasoning = reasoning.strip()

    result.valuation_confidence = _parse_confidence(gemini_out.get("valuation_confidence"))
    result.model_release_year = _parse_year(gemini_out.get("model_release_year"))
    result.model_end_year = _parse_year(gemini_out.get("model_end_year"))

    lower, upper = _normalize_bounds(
        _parse_positive_amount(gemini_out.get("cost_lower_bound")),
        _parse_positive_amount(gemini_out.get("cost_upper_bound")),
    )
    if lower is not None and upper is not None:
        result.cost_lower_bound = lower
        result.cost_upper_bound = upper
        predicted = _parse_positive_amount(gemini_out.get("predicted_cost"))
        if predicted is None:
            predicted = round((lower + upper) / 2, 2)
        result.predicted_cost = predicted
        raw_range = gemini_out.get("cost_range")
        if isinstance(raw_range, str) and raw_range.strip():
            result.cost_range = raw_range.strip()
        else:
            result.cost_range = _format_range(lower, upper)
    else:
        result.predicted_cost = _parse_positive_amount(gemini_out.get("predicted_cost"))

    out_currency = gemini_out.get("currency")
    if isinstance(out_currency, str) and out_currency.strip():
        result.currency = out_currency.strip().upper()

    return result


def run_cost_recommendation(
    *,
    model: str | None,
    detected_asset: str,
    image_analysis: str,
    request_id: str = "",
) -> CostRecommendation:
    """One text-only Gemini call → market cost recommendation.

    Soft-fail: transport / parse problems set ``error`` and leave bounds null.
    """
    currency = config.cost_currency()
    market = config.cost_market()
    analysis = truncate_for_phase2(
        str(image_analysis or ""),
        config.phase2_image_analysis_max_chars(),
    )
    prompt = build_cost_recommend_prompt(
        str(detected_asset or "").strip(),
        analysis,
        market=market,
        currency=currency,
    )
    logging.info("[%s] Cost recommendation (text-only, market=%s %s)", request_id, market, currency)

    start = time.perf_counter()
    try:
        llm_out = call_llm_with_retry(
            model,
            prompt,
            images=None,
            max_tokens=compute_cost_recommend_max_tokens(),
            response_mime_type="application/json",
            usage_label="cost_recommendation",
        ) or {}
        elapsed = round((time.perf_counter() - start) * 1000, 2)
        if llm_out.get("error"):
            result = CostRecommendation(
                currency=currency,
                timing_ms=elapsed,
                error=str(llm_out["error"]),
            )
            logging.warning("[%s] Cost recommendation failed: %s", request_id, result.error)
            return result
        result = parse_cost_recommendation(llm_out, currency=currency)
        result.timing_ms = elapsed
        return result
    except Exception as exc:
        elapsed = round((time.perf_counter() - start) * 1000, 2)
        logging.exception("[%s] Cost recommendation exception", request_id)
        return CostRecommendation(currency=currency, timing_ms=elapsed, error=str(exc))
