"""Stage D — Cost valuation / check.

Reuses validation-ai-backend cost prompts + apply_cost_date_from_gemini +
apply_cost_category_policy. Never hard-fails the VCR request: CostCheck FAIL
maps to ManualReview only.
"""

from __future__ import annotations

import logging
import time
from datetime import date
from typing import Any

from additional_asset.utils.logging_utils import StepLogger
from asset_validator.core.config import (
    COST_INCOMPLETE_TRUSTS_DECLARED_ENABLED,
    COST_TRUST_DECLARED_WHEN_UNSURE,
    resolve_currency,
)
from asset_validator.core.market import market_for_request
from asset_validator.services.check_runner import run_cost_check
from asset_validator.services.cost_service import (
    apply_cost_category_policy,
    apply_cost_date_from_gemini,
    compute_declared_fallback_bounds,
    format_cost_range,
    is_placeholder_cost,
    round_cost_fields,
)
from asset_validator.services.llm_provider import get_shared_models as get_validation_models
from asset_validator.utils.date_utils import format_acquisition_date
from asset_validator.utils.token_usage import (
    bind_request_usage as bind_val_usage,
    get_request_usage as get_val_usage,
)
from validation_catalogue.core.config import (
    cost_market_review_factor,
    include_cost_check,
    should_run_cost_stage,
)


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _apply_manual_review_from_cost(response: dict[str, Any]) -> None:
    """VCR soft policy after category bands.

    - Compare declared cost to market L–U × COST_MARKET_REVIEW_FACTOR (default 1.5 → L/1.5 .. U×1.5).
    - Outside that band → ManualReview with reason ``cost_check``, CostCheck stays PASS
      (never FAIL for a pricing mismatch — only placeholder / invalid cost FAILs).
    - Invalid acquisition year/date → ManualReview with reason ``acquisition_date`` (same soft rule).
    """
    reasons: list[str] = []
    user_cost = _as_float(response.get("cost"))
    market_lo = _as_float(response.get("cost_lower_bound"))
    market_hi = _as_float(response.get("cost_upper_bound"))
    factor = cost_market_review_factor()

    if user_cost is not None and is_placeholder_cost(user_cost):
        response["cost_check"] = "FAIL"
        reasons.append("cost_check")
    elif user_cost is not None and market_lo is not None and market_hi is not None:
        soft_lo = round(market_lo / factor, 2)
        soft_hi = round(market_hi * factor, 2)
        if soft_lo > soft_hi:
            soft_lo, soft_hi = soft_hi, soft_lo
        # Accepted range shown in the UI = market × review factor (not the 4×/6× major band).
        response["cost_acceptance_lower"] = soft_lo
        response["cost_acceptance_upper"] = soft_hi
        response["cost_range"] = format_cost_range(soft_lo, soft_hi)
        response["cost_check"] = "PASS"
        if not (soft_lo <= user_cost <= soft_hi):
            reasons.append("cost_check")
    elif response.get("cost_check") == "FAIL":
        # Incomplete valuation / policy FAIL: still soft — review, do not hard-fail the check.
        response["cost_check"] = "PASS"
        reasons.append("cost_check")

    if response.get("acquisition_date_valid") is False:
        reasons.append("acquisition_date")

    # De-dupe while preserving order.
    seen: set[str] = set()
    ordered: list[str] = []
    for reason in reasons:
        if reason not in seen:
            seen.add(reason)
            ordered.append(reason)

    response["manual_review"] = bool(ordered)
    response["manual_review_reasons"] = ordered


def _apply_incomplete_cost_trust(
    response: dict[str, Any],
    *,
    user_cost: float | None,
    acquisition_date: date | None,
    currency: str,
    error: str,
    request_id: str,
) -> None:
    """Mirror validation apply_check_failure_defaults for acquisitiondatecostmatch.

    Never sets top-level response['error'].
    """
    logging.warning(
        "[%s] cost check incomplete (soft): %s",
        request_id,
        (error or "")[:120],
    )
    if user_cost is not None:
        trusted = COST_INCOMPLETE_TRUSTS_DECLARED_ENABLED or COST_TRUST_DECLARED_WHEN_UNSURE
        response["cost_check"] = "PASS" if trusted else "FAIL"
        if is_placeholder_cost(user_cost):
            response["cost_check"] = "FAIL"
        accept_min, accept_max = compute_declared_fallback_bounds(user_cost)
        response["cost_acceptance_lower"] = accept_min
        response["cost_acceptance_upper"] = accept_max
        response["cost_range"] = format_cost_range(accept_min, accept_max)
        response["currency"] = response.get("currency") or currency or "INR"
        response["cost"] = user_cost
    if acquisition_date is not None:
        response["acquisitiondate"] = format_acquisition_date(acquisition_date)
        response["acquisition_date_valid"] = (
            True
            if (COST_INCOMPLETE_TRUSTS_DECLARED_ENABLED or COST_TRUST_DECLARED_WHEN_UNSURE)
            else False
        )


def build_cost_req_body(
    *,
    customerid: int,
    user_cost: float | None,
    currency: str | None,
    user_asset_name: str = "",
    user_description: str = "",
    categoryname: str = "",
    subcategoryname: str = "",
    makemodel: str = "",
    extra_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "customerid": customerid,
        "assetname": user_asset_name,
        "description": user_description,
        "categoryname": categoryname,
        "subcategoryname": subcategoryname,
        "makemodel": makemodel,
    }
    # Declared assetclassname / makemodelname / model (catalogue off only); absent otherwise, as before.
    for key, value in (extra_names or {}).items():
        if value:
            body[key] = value
    if user_cost is not None:
        body["cost"] = user_cost
    if currency:
        body["currency"] = currency
    return body


def run_cost_llm_phase(
    *,
    response: dict[str, Any],
    asset_b64: str,
    barcode_b64: str,
    user_asset_name: str,
    user_description: str,
    user_cost: float | None,
    acquisition_date: date | None,
    currency: str | None,
    customerid: int,
    request_id: str,
    logger: StepLogger,
    timings: dict[str, float],
) -> None:
    """LLM valuation only (image-only). Writes cost fields onto ``response``.

    Category policy is applied later on the orchestrator thread after Pinecone join.
    Never raises into the caller as a hard failure; never sets response['error'].
    """
    t0 = time.perf_counter()
    bind_val_usage(get_val_usage())

    check_mode = user_cost is not None and include_cost_check()
    logger.step(
        "cost_check_start",
        mode="check" if check_mode else "recommend",
        has_cost=user_cost is not None,
        has_acquisition_date=acquisition_date is not None,
        currency=currency,
    )

    resolved_currency = resolve_currency(customerid, currency, request_id)
    response["currency"] = resolved_currency
    if user_cost is not None:
        response["cost"] = user_cost
    if acquisition_date is not None:
        response["acquisitiondate"] = format_acquisition_date(acquisition_date)

    req_body = build_cost_req_body(
        customerid=customerid,
        user_cost=user_cost,
        currency=currency,
        user_asset_name=user_asset_name,
        user_description=user_description,
    )

    try:
        vision_model, _ = get_validation_models()
        result = run_cost_check(
            vision_model=vision_model,
            asset_b64=asset_b64,
            barcode_b64=barcode_b64,
            req_body=req_body,
            acquisition_date=acquisition_date,
            request_id=request_id,
            user_asset_name=user_asset_name,
            user_description=user_description,
            use_user_identity=False,  # parallel-fast: do not wait for name Y
            detected_asset=str(response.get("detectedAsset") or "").strip(),
            image_analysis=str(response.get("imageAnalysis") or "").strip(),
        )
        timings["cost_check_llm"] = round(result.timing_ms or 0, 2)

        if result.error:
            _apply_incomplete_cost_trust(
                response,
                user_cost=user_cost,
                acquisition_date=acquisition_date,
                currency=resolved_currency,
                error=str(result.error),
                request_id=request_id,
            )
            logger.step(
                "cost_check_llm",
                error=str(result.error)[:200],
                latency_ms=timings.get("cost_check_llm"),
                soft_incomplete=True,
            )
            return

        llm_out = result.llm_output or {}
        _, priced_natively = market_for_request(req_body, request_id)
        cost_result = apply_cost_date_from_gemini(
            llm_out,
            detected_asset=str(response.get("detectedAsset") or ""),
            image_analysis=str(response.get("imageAnalysis") or ""),
            user_cost=user_cost if check_mode else None,
            acquisition_date=acquisition_date,
            request_id=request_id,
            user_asset_name=user_asset_name,
            user_description=user_description,
            currency=resolved_currency,
            priced_natively=priced_natively,
        )

        response["currency"] = cost_result.currency or resolved_currency
        response["cost_lower_bound"] = cost_result.cost_lower_bound
        response["cost_upper_bound"] = cost_result.cost_upper_bound
        response["cost_range"] = cost_result.cost_range
        response["predicted_cost"] = cost_result.predicted_cost
        response["model_release_year"] = cost_result.model_release_year
        response["model_end_year"] = cost_result.model_end_year
        # Recommend mode: never set cost_check. Check mode: PASS/FAIL from server band.
        if check_mode:
            response["cost_check"] = cost_result.cost_check
            response["cost_acceptance_lower"] = cost_result.cost_acceptance_lower
            response["cost_acceptance_upper"] = cost_result.cost_acceptance_upper
            # Prefer market L-U in cost_range when both bounds exist (display).
            if (
                cost_result.cost_lower_bound is not None
                and cost_result.cost_upper_bound is not None
            ):
                # Keep acceptance band for policy; round_cost_fields later may adjust range.
                pass
        else:
            response["cost_check"] = None
            if (
                cost_result.cost_lower_bound is not None
                and cost_result.cost_upper_bound is not None
            ):
                response["cost_range"] = format_cost_range(
                    cost_result.cost_lower_bound, cost_result.cost_upper_bound
                )

        if acquisition_date is not None:
            response["acquisitiondate"] = format_acquisition_date(acquisition_date)
            response["acquisition_date_valid"] = cost_result.acquisition_date_valid
            response["acquisition_date_invalid_reason"] = (
                cost_result.acquisition_date_invalid_reason
            )

        logger.step(
            "cost_check_llm",
            latency_ms=timings.get("cost_check_llm"),
            mode="check" if check_mode else "recommend",
            cost_check=response.get("cost_check"),
            cost_range=response.get("cost_range"),
            predicted_cost=response.get("predicted_cost"),
        )
    except Exception as exc:
        logging.exception("[%s] cost check worker failed", request_id)
        _apply_incomplete_cost_trust(
            response,
            user_cost=user_cost,
            acquisition_date=acquisition_date,
            currency=resolved_currency,
            error=str(exc),
            request_id=request_id,
        )
        logger.step("cost_check_error", error=str(exc)[:200], soft_incomplete=True)
    finally:
        timings["cost_check"] = round((time.perf_counter() - t0) * 1000, 2)


def finalize_cost_after_catalogue(
    *,
    response: dict[str, Any],
    user_cost: float | None,
    customerid: int,
    currency: str | None,
    request_id: str,
    logger: StepLogger,
    ran_llm: bool,
    declared_names: dict[str, str] | None = None,
) -> None:
    """Apply category policy (needs Pinecone names) + ManualReview. Orchestrator thread only.

    ``declared_names``: the request's own CategoryName / SubCategoryName / AssetClassName / MakeModel /
    MakeModelName / Model, given when the catalogue did not run (AssetMakeModelMatch=false); the
    reference's rules read the same request fields.
    """
    if not ran_llm:
        response.setdefault("manual_review", False)
        response.setdefault("manual_review_reasons", [])
        return

    check_enabled = user_cost is not None and include_cost_check()
    req_body = build_cost_req_body(
        customerid=customerid,
        user_cost=user_cost,
        currency=currency or response.get("currency"),
        user_asset_name=str(response.get("user_asset_name") or ""),
        user_description=str(response.get("user_description") or ""),
        categoryname=str((declared_names or response).get("categoryname") or ""),
        subcategoryname=str((declared_names or response).get("subcategoryname") or ""),
        makemodel=str((declared_names or response).get("makemodel") or ""),
        extra_names={k: declared_names.get(k, "") for k in ("assetclassname", "makemodelname", "model")}
        if declared_names
        else None,
    )
    try:
        policy = apply_cost_category_policy(
            response,
            req_body,
            cost_check_enabled=check_enabled,
        )
        round_cost_fields(response)
        logger.step(
            "cost_category_policy",
            policy=policy,
            cost_check=response.get("cost_check"),
            cost_range=response.get("cost_range"),
        )
    except Exception as exc:
        logging.warning(
            "[%s] cost category policy skipped: %s", request_id, exc
        )
        logger.step("cost_category_policy", error=str(exc)[:200])

    _apply_manual_review_from_cost(response)
    logger.step(
        "cost_check_end",
        cost_check=response.get("cost_check"),
        manual_review=response.get("manual_review"),
        manual_review_reasons=response.get("manual_review_reasons"),
        cost_range=response.get("cost_range"),
        predicted_cost=response.get("predicted_cost"),
    )


__all__ = [
    "should_run_cost_stage",
    "run_cost_llm_phase",
    "finalize_cost_after_catalogue",
]
