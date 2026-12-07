"""Validation and Catalogue Recommend — end-to-end orchestrator.

Overlapped Stage A/B/C/D via ``stage_orchestrator``:
  zxing ∥ Phase 1 → early name / early clear-decode tag → Pinecone after final name verdict
  (tag may still run in parallel with Pinecone; cost LLM overlaps name/tag/catalogue).
"""

from __future__ import annotations

import time
from typing import Any

from additional_asset.utils.logging_utils import StepLogger
from additional_asset.utils import token_usage as aa_token_usage
from asset_validator.utils import token_usage as val_token_usage
from validation_catalogue.core.check_flags import COST, MAKEMODEL, NAME, TAG, apply_disabled_check_outputs
from validation_catalogue.core.config import should_run_cost_stage
from validation_catalogue.core.models import ValidationCatalogueRequest, empty_response
from validation_catalogue.services.stage_orchestrator import run_overlapped_stages


def _merge_phase_buckets(
    left: dict[str, dict[str, int]], right: dict[str, dict[str, int]]
) -> dict[str, dict[str, int]]:
    merged: dict[str, dict[str, int]] = {k: dict(v) for k, v in left.items()}
    for phase, bucket in right.items():
        dest = merged.setdefault(
            phase,
            {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "calls": 0,
                "cached_tokens": 0,
            },
        )
        for key in ("prompt_tokens", "completion_tokens", "total_tokens", "calls", "cached_tokens"):
            dest[key] = int(dest.get(key) or 0) + int(bucket.get(key) or 0)
    return merged


def _llm_usage_payload() -> dict[str, Any] | None:
    """Merge Additional Asset + validation token trackers into one llm_usage block."""
    aa = aa_token_usage.get_request_usage()
    val = val_token_usage.get_request_usage()
    if not aa and not val:
        return None

    aa_totals = aa.totals() if aa else None
    val_totals = val.totals() if val else None
    aa_phases = aa.by_phase() if aa else {}
    val_phases = val.by_phase() if val else {}

    prompt = int((aa_totals or {}).get("prompt_tokens") or 0) + int(
        (val_totals or {}).get("prompt_tokens") or 0
    )
    cached = int((aa_totals or {}).get("cached_tokens") or 0) + int(
        (val_totals or {}).get("cached_tokens") or 0
    )
    completion = int((aa_totals or {}).get("completion_tokens") or 0) + int(
        (val_totals or {}).get("completion_tokens") or 0
    )
    total = int((aa_totals or {}).get("total_tokens") or 0) + int(
        (val_totals or {}).get("total_tokens") or 0
    )
    calls = int((aa_totals or {}).get("llm_calls") or 0) + int(
        (val_totals or {}).get("llm_calls") or 0
    )
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "llm_calls": calls,
        "cached_tokens": cached,
        "uncached_prompt_tokens": max(prompt - cached, 0),
        "cache_hit_percent": round(cached / prompt * 100, 1) if prompt else 0.0,
        "by_phase": _merge_phase_buckets(aa_phases, val_phases),
    }


def run_validation_catalogue(
    req: ValidationCatalogueRequest, request_id: str
) -> dict[str, Any]:
    logger = StepLogger(request_id, logger_name="validation_catalogue")
    # Stage A/C (AA) and Stage B (validation) use separate thread-local collectors.
    aa_token_usage.start_request_usage()
    val_token_usage.start_request_usage()
    t_all = time.perf_counter()
    timings: dict[str, float] = {}

    user_name = req.user_asset_name()
    user_desc = req.user_description()
    user_tag = req.user_tag_number()

    response = empty_response(
        request_id,
        customerid=req.customerid,
        categoryid=req.categoryid,
        assetclassid=req.assetclassid,
        user_asset_name=user_name or None,
        user_description=user_desc or None,
        user_tag_number=user_tag or None,
        cost=req.cost,
        acquisition_date=req.acquisition_date,
        currency=req.currency,
    )
    response["timings_ms"] = timings

    try:
        return _run_inner(
            req,
            request_id,
            logger,
            timings,
            t_all,
            response,
            user_name,
            user_desc,
            user_tag,
        )
    finally:
        response["timings_ms"] = timings
        usage = _llm_usage_payload()
        response["llm_usage"] = usage
        if usage:
            logger.step("llm_usage", **usage)
        logger.step(
            "debug_log_file",
            path=logger.debug_file_path,
            steps_recorded=len(logger.steps),
        )
        logger.close()
        aa_token_usage.clear_request_usage()
        val_token_usage.clear_request_usage()


def _run_inner(
    req: ValidationCatalogueRequest,
    request_id: str,
    logger: StepLogger,
    timings: dict[str, float],
    t_all: float,
    response: dict[str, Any],
    user_name: str,
    user_desc: str,
    user_tag: str,
) -> dict[str, Any]:
    flags = req.flags  # input check flags; the default (none sent) is every check on
    run_name = flags.is_enabled(NAME) and req.has_name_or_description()
    run_tag = flags.is_enabled(TAG) and req.has_tag_number()
    run_cost = flags.is_enabled(COST) and should_run_cost_stage(user_cost=req.cost)
    run_catalogue = flags.is_enabled(MAKEMODEL)

    logger.step(
        "entry",
        source=req.source,
        customerid=req.customerid,
        categoryid=req.categoryid,
        assetclassid=req.assetclassid,
        asset_bytes=len(req.asset_image_bytes or b""),
        barcode_bytes=len(req.barcode_image_bytes or b""),
        has_user_asset_name=bool(user_name),
        has_user_description=bool(user_desc),
        has_user_tag=bool(user_tag),
        has_cost=req.cost is not None,
        has_acquisition_date=req.acquisition_date is not None,
        currency=req.currency,
        user_asset_name_preview=(user_name[:80] if user_name else None),
        user_description_preview=(user_desc[:120] if user_desc else None),
        user_tag_preview=(user_tag[:64] if user_tag else None),
        run_name_match=run_name,
        run_tag_match=run_tag,
        run_cost=run_cost,
        run_catalogue=run_catalogue,
        flags=flags.as_log(),
        debug_log_file=logger.debug_file_path,
    )

    if not flags.requires_ai:
        # TaggingAI=false (every check off): echo the inputs, no photo work and no model call.
        apply_disabled_check_outputs(response, flags)
        response["llm_provider"] = None
        timings["total"] = round((time.perf_counter() - t_all) * 1000, 2)
        logger.step("exit", total_ms=timings["total"], no_ai=True, reason="TaggingAI=false")
        return response

    # Catalogue off: the cost rules read the declared classification (as the reference does) instead of the join.
    declared_names = None if run_catalogue else req.declared_names()

    # --- Overlapped Stage A/B/C/D ---
    ok, err, _text_model, _vision_model = run_overlapped_stages(
        response=response,
        asset_image_bytes=req.asset_image_bytes,
        barcode_image_bytes=req.barcode_image_bytes,
        user_name=user_name,
        user_desc=user_desc,
        user_tag=user_tag,
        run_name=run_name,
        run_tag=run_tag,
        run_cost=run_cost,
        run_catalogue=run_catalogue,
        declared_names=declared_names,
        user_cost=req.cost,
        acquisition_date=req.acquisition_date,
        currency=req.currency,
        customerid=req.customerid,
        categoryid=req.categoryid,
        assetclassid=req.assetclassid,
        request_id=request_id,
        logger=logger,
        timings=timings,
    )
    apply_disabled_check_outputs(response, flags)  # after every stage: enabled checks read some of these fields
    if not ok:
        response["error"] = err
        timings["total"] = round((time.perf_counter() - t_all) * 1000, 2)
        logger.step("exit", total_ms=timings["total"], error=err, early_exit=True)
        return response

    # Echo IDs (user-provided always win when set)
    response["customerid"] = req.customerid
    if req.categoryid is not None:
        response["categoryid"] = req.categoryid
    if req.assetclassid is not None:
        response["assetclassid"] = req.assetclassid

    timings["total"] = round((time.perf_counter() - t_all) * 1000, 2)
    logger.step(
        "exit",
        total_ms=timings["total"],
        timings_ms=timings,
        namedescriptionmatch=response.get("namedescriptionmatch"),
        detectedtagnumbermatch=response.get("detectedtagnumbermatch"),
        cost_check=response.get("cost_check"),
        manual_review=response.get("manual_review"),
        pinecone_mode=response.get("pinecone_mode"),
        detectedAsset=response.get("detectedAsset"),
        error=response.get("error"),
        debug_log_file=logger.debug_file_path,
    )
    return response
