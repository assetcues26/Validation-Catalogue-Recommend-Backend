"""FastAPI entry — Validation and Catalogue Recommend.

HTTP shell only. Business logic is wired from:
  - additional_asset/  (shared package in packages/, profile "vcr" — generation + Pinecone)
  - asset_validator/   (validation-ai-backend — name/description + tag match)
  - validation_catalogue/services/pipeline.py (orchestration only)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Shared package (REVIEW.md R-011): packages/additional_asset at the repo root. The gateway sets
# PYTHONPATH and ASSET_AI_PROFILE itself; this keeps `uvicorn main:app` from this folder working.
_SHARED_PACKAGES = Path(__file__).resolve().parents[2] / "packages"
if _SHARED_PACKAGES.is_dir() and str(_SHARED_PACKAGES) not in sys.path:
    sys.path.insert(0, str(_SHARED_PACKAGES))
os.environ.setdefault("ASSET_AI_PROFILE", "vcr")  # must be set before additional_asset is imported

import asyncio
import base64
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from additional_asset.core import config
from additional_asset.utils.helpers import to_int_or_none
from validation_catalogue.core import config as vcr_config
from validation_catalogue.core.check_flags import check_flag_input_rules, parse_check_flags
from validation_catalogue.core.models import (
    ValidationCatalogueRequest,
    parse_optional_acquisition_date,
    parse_optional_cost,
    parse_optional_currency,
    to_external_response,
)
from validation_catalogue.core.payload_guards import (
    MAX_ASSET_NAME_CHARS,
    MAX_DESCRIPTION_CHARS,
    MAX_IMAGE_BYTES,
    MAX_REQUEST_BODY_BYTES,
    MAX_TAG_NUMBER_CHARS,
    decode_and_validate_image_bytes,
    estimate_b64_decoded_size,
    require_content_length_ok,
    sanitize_text,
    validate_positive_id,
)
from validation_catalogue.services.pipeline import run_validation_catalogue

load_dotenv()


def configure_logging() -> None:
    """Make StepLogger / Gemini errors visible under uvicorn --reload."""
    level_name = config.log_level()
    level = getattr(logging, level_name, logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setLevel(level)
        handler.setFormatter(fmt)
        root.addHandler(handler)
    else:
        for handler in root.handlers:
            handler.setLevel(level)
            if not handler.formatter:
                handler.setFormatter(fmt)

    for name in (
        "validation_catalogue",
        "additional_asset",
        "asset_validator",
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
    ):
        log = logging.getLogger(name)
        log.setLevel(level)
        log.propagate = True


configure_logging()

app = FastAPI(
    title="validation-catalogue",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


@app.on_event("startup")
async def _size_pipeline_executor() -> None:
    """Size the pool every request's pipeline runs in (REVIEW.md R-013).

    asyncio.to_thread uses the loop's default executor: min(32, cpu+4) threads, i.e. 5-6 concurrent
    pipelines on a 1-2 vCPU plan, with every other request queued silently. The pipeline mostly waits
    on Gemini, so concurrency, not CPU, is what that limit capped. Total concurrency =
    App Service instances x SERVICE_WORKERS x PIPELINE_MAX_WORKERS.
    """
    workers = max(1, int(_env_number("PIPELINE_MAX_WORKERS", 500)))
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pipeline")
    )
    logging.getLogger("validation_catalogue").info("pipeline executor: %s threads", workers)


@app.on_event("startup")
def _on_startup() -> None:
    # Uvicorn may reconfigure logging after import; re-apply so console stays useful.
    configure_logging()
    log = logging.getLogger("validation_catalogue")
    log.info(
        "validation-catalogue logging ready level=%s debug_file=%s "
        "max_body=%s max_image=%s thinking=%s content_route=%s spec_wave2=%s spec_pc_w1=%s",
        config.log_level(),
        config.debug_log_to_file(),
        MAX_REQUEST_BODY_BYTES,
        MAX_IMAGE_BYTES,
        config.gemini_thinking_level() or "default",
        config.phase1_content_route_enabled(),
        vcr_config.speculative_wave2_enabled(),
        vcr_config.speculative_pinecone_wave1_enabled(),
    )
    try:
        from concurrent.futures import TimeoutError as FuturesTimeout
        from concurrent.futures import wait as wait_futures
        from datetime import date as _date

        from additional_asset.prompts.builders import build_unified_phase1_content_route_prompt
        from additional_asset.services.gemini_client import (
            generate_embedding,
            get_genai_client,
            get_shared_models,
            warm_explicit_caches,
        )
        from additional_asset.services.pinecone_service import get_pinecone_index
        from asset_validator.core.market import market_for_request
        from asset_validator.prompts.checks import build_name_match_phase2_prompt
        from asset_validator.prompts.cost_date import build_cost_date_prompt
        from asset_validator.services.gemini_service import get_genai_client as get_val_client
        from asset_validator.services.gemini_service import get_shared_models as get_val_models

        # LLM_PROVIDER=openai: check the OpenAI model ids instead of warming Gemini; the Gemini
        # embedding + Pinecone warm-up below still runs (embeddings stay on Gemini).
        openai_on = config.llm_provider() == "openai"
        get_shared_models()
        if openai_on:
            get_val_models()  # raises when OPENAI_API_KEY / OPENAI_MODEL_NAME is unset
            g_client = None
        else:
            g_client = get_genai_client()
            get_val_client()
        m_name = config.gemini_model_name()
        # REVIEW.md R-014: every warm-up step is bounded (WARMUP_TIMEOUT_SEC, default 6 s). Before, a
        # stalled connection kept the port closed forever. The pool is not waited for on exit:
        # a step still running finishes in the background without holding up startup.
        warm_timeout = _env_number("WARMUP_TIMEOUT_SEC", 6.0)
        warm_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="warmup")
        cached_cnt = 0
        try:
            if openai_on:
                from additional_asset.services import openai_client

                models = dict.fromkeys(m for m in (config.openai_model_name(), config.openai_text_model_name()) if m)
                futs = [warm_pool.submit(openai_client.check_model, m) for m in models]
            else:
                futs = [warm_pool.submit(g_client.models.get, model=m_name) for _ in range(6)]
            if config.include_pinecone_lookup():
                futs.append(warm_pool.submit(lambda: get_pinecone_index().describe_index_stats()))
                futs.append(warm_pool.submit(generate_embedding, "laptop", "startup_warmup"))
            done, pending = wait_futures(futs, timeout=warm_timeout)
            for f in done:
                f.result()
            if pending:
                log.warning(
                    "startup warmup: %s of %s step(s) not done after %ss; continuing without them",
                    len(pending),
                    len(futs),
                    warm_timeout,
                )
            if not openai_on and vcr_config.gemini_explicit_cache_enabled():
                mkt, _ = market_for_request({}, "startup")
                warm_list = [
                    (
                        m_name,
                        build_name_match_phase2_prompt(
                            user_asset_name="x",
                            user_description="x",
                            detected_asset="",
                            image_analysis="",
                            barcode_position="",
                        ),
                        "name_match_phase2",
                    ),
                    (
                        m_name,
                        build_cost_date_prompt(
                            "x",
                            "x",
                            acquisition_date=_date(2024, 1, 1),
                            use_user_identity=False,
                            market=mkt,
                        ),
                        "cost_check",
                    ),
                ]
                try:
                    cached_cnt = warm_pool.submit(warm_explicit_caches, warm_list).result(timeout=warm_timeout)
                except FuturesTimeout:
                    log.warning("startup warmup: explicit caches not ready after %ss; continuing", warm_timeout)
        finally:
            warm_pool.shutdown(wait=False, cancel_futures=True)
        if openai_on:
            log.info(
                "startup warmup complete (OpenAI model check%s)",
                " + Gemini embedding + Pinecone" if config.include_pinecone_lookup() else "",
            )
        else:
            log.info(
                "startup warmup complete (6 Gemini TLS sockets + embedding + Pinecone + %s explicit caches)",
                cached_cnt,
            )
    except Exception as exc:
        log.warning("startup warmup non-fatal warning: %s", exc)


# CORS: never pair allow_credentials=True with wildcard origins.
_cors_raw = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "*").split(",") if o.strip()]
_cors_wildcard = _cors_raw == ["*"] or not _cors_raw
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if _cors_wildcard else _cors_raw,
    allow_credentials=False if _cors_wildcard else True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    max_age=600,
)


def _error(request_id: str, code: str, detail: str, status: int = 400) -> JSONResponse:
    # Keep client-facing detail short; never echo raw bodies or secrets.
    safe_detail = str(detail or "")[:500]
    body = {
        "request_id": request_id,
        "error": code,
        "detail": safe_detail,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return JSONResponse(content=body, status_code=status)


def _decode_b64_image(value: Any, field: str) -> bytes:
    if value is None:
        raise ValueError(f"Missing required field: {field}")
    if isinstance(value, bytes):
        return decode_and_validate_image_bytes(value, field=field)
    if isinstance(value, bytearray):
        return decode_and_validate_image_bytes(bytes(value), field=field)
    if not isinstance(value, str):
        raise ValueError(f"Invalid type for {field}: expected base64 string")

    text = value.strip()
    if not text:
        raise ValueError(f"Missing required field: {field}")
    if "," in text and text.lower().startswith("data:"):
        # data:[<mediatype>][;base64],<data>
        header, text = text.split(",", 1)
        if ";base64" not in header.lower():
            raise ValueError(f"Invalid data-URL for {field}: expected base64")

    # Reject pathological base64 before allocating decoded buffer.
    est = estimate_b64_decoded_size(text)
    if est > MAX_IMAGE_BYTES:
        raise ValueError(
            f"{field} exceeds maximum size of {MAX_IMAGE_BYTES} bytes "
            f"(estimated decoded size {est})"
        )
    # Cap encoded length roughly as well (base64 expands ~4/3).
    if len(text) > (MAX_IMAGE_BYTES * 4) // 3 + 1024:
        raise ValueError(f"{field} base64 payload is too large")

    try:
        raw = base64.b64decode(text, validate=False)
    except Exception as exc:
        raise ValueError(f"Invalid base64 for {field}") from exc
    return decode_and_validate_image_bytes(raw, field=field)


async def _file_bytes(item: Any, *, field: str) -> bytes:
    if hasattr(item, "read"):
        data = await item.read()
        if isinstance(data, str):
            # Unexpected text upload — treat as UTF-8 bytes then validate as image.
            data = data.encode("utf-8", errors="ignore")
        return decode_and_validate_image_bytes(data or b"", field=field)
    if isinstance(item, (bytes, bytearray)):
        return decode_and_validate_image_bytes(bytes(item), field=field)
    raise ValueError(f"Expected uploaded file for {field}")


def _declared_text(value: Any) -> str | None:
    """A declared classification name, read leniently: only the cost rules use it (never echoed, never a 400)."""
    if value is None or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()[:500]
    return text or None


def _guard_request_size(request: Request) -> None:
    require_content_length_ok(request.headers.get("content-length"))


async def _parse_multipart(request: Request) -> ValidationCatalogueRequest:
    if not config.accept_multipart():
        raise ValueError("Multipart transport is disabled")
    _guard_request_size(request)

    form = await request.form()
    flags = parse_check_flags(form.multi_items())
    asset_file = form.get("assetimage") or form.get("AssetImage")
    barcode_file = form.get("barcodeimage") or form.get("BarcodeImage")
    if flags.requires_ai:  # TaggingAI=false: the photos are neither needed nor read
        if asset_file is None:
            raise ValueError("Missing required field: assetimage")
        if barcode_file is None:
            raise ValueError("Missing required field: barcodeimage")

    customerid = validate_positive_id(
        to_int_or_none(form.get("customerid") or form.get("CustomerId")),
        field="customerid",
        required=True,
    )
    categoryid = validate_positive_id(
        to_int_or_none(form.get("categoryid") or form.get("CategoryId")),
        field="categoryid",
    )
    assetclassid = validate_positive_id(
        to_int_or_none(form.get("assetclassid") or form.get("AssetClassId")),
        field="assetclassid",
    )

    req = ValidationCatalogueRequest(
        asset_image_bytes=(await _file_bytes(asset_file, field="assetimage")) if flags.requires_ai else b"",
        barcode_image_bytes=(await _file_bytes(barcode_file, field="barcodeimage")) if flags.requires_ai else b"",
        customerid=customerid,  # type: ignore[arg-type]
        asset_name=sanitize_text(
            form.get("assetname") or form.get("AssetName"),
            field="AssetName",
            max_chars=MAX_ASSET_NAME_CHARS,
        ),
        description=sanitize_text(
            form.get("description") or form.get("Description"),
            field="Description",
            max_chars=MAX_DESCRIPTION_CHARS,
        ),
        tag_number=sanitize_text(
            form.get("tagnumber")
            or form.get("TagNumber")
            or form.get("barcode")
            or form.get("Barcode"),
            field="TagNumber",
            max_chars=MAX_TAG_NUMBER_CHARS,
        ),
        categoryid=categoryid,
        assetclassid=assetclassid,
        cost=parse_optional_cost(
            form.get("cost") or form.get("Cost") or form.get("AcquisitionCost")
        ),
        acquisition_date=parse_optional_acquisition_date(
            form.get("acquisitiondate")
            or form.get("AcquisitionDate")
            or form.get("acquisition_date")
        ),
        currency=parse_optional_currency(
            form.get("currency") or form.get("Currency")
        ),
        source="multipart",
        flags=flags,
        declared_categoryname=_declared_text(form.get("categoryname") or form.get("CategoryName")),
        declared_subcategoryname=_declared_text(form.get("subcategoryname") or form.get("SubCategoryName")),
        declared_assetclassname=_declared_text(form.get("assetclassname") or form.get("AssetClassName")),
        declared_makemodel=_declared_text(form.get("makemodel") or form.get("MakeModel")),
        declared_makemodelname=_declared_text(form.get("makemodelname") or form.get("MakeModelName")),
        declared_model=_declared_text(form.get("model") or form.get("Model")),
    )
    check_flag_input_rules(flags, asset_name=req.asset_name, cost=req.cost, acquisition_date=req.acquisition_date)
    return req


async def _parse_json(request: Request) -> ValidationCatalogueRequest:
    if not config.accept_json():
        raise ValueError("JSON transport is disabled")
    _guard_request_size(request)

    try:
        body = await request.json()
    except Exception as exc:
        raise ValueError(f"Invalid JSON body: {exc}") from exc
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object")
    # Shallow key-count guard against absurd objects.
    if len(body) > 64:
        raise ValueError("JSON body has too many fields")
    flags = parse_check_flags(body.items())

    def pick(*keys: str) -> Any:
        for k in keys:
            if k in body and body[k] is not None:
                return body[k]
        return None

    customerid = validate_positive_id(
        to_int_or_none(pick("customerid", "CustomerId")),
        field="customerid",
        required=True,
    )
    categoryid = validate_positive_id(
        to_int_or_none(pick("categoryid", "CategoryId")),
        field="categoryid",
    )
    assetclassid = validate_positive_id(
        to_int_or_none(pick("assetclassid", "AssetClassId")),
        field="assetclassid",
    )

    req = ValidationCatalogueRequest(
        # TaggingAI=false: the photos are neither needed nor read.
        asset_image_bytes=(
            _decode_b64_image(pick("assetimage", "AssetImage"), "assetimage") if flags.requires_ai else b""
        ),
        barcode_image_bytes=(
            _decode_b64_image(pick("barcodeimage", "BarcodeImage"), "barcodeimage") if flags.requires_ai else b""
        ),
        customerid=customerid,  # type: ignore[arg-type]
        asset_name=sanitize_text(
            pick("assetname", "AssetName"),
            field="AssetName",
            max_chars=MAX_ASSET_NAME_CHARS,
        ),
        description=sanitize_text(
            pick("description", "Description"),
            field="Description",
            max_chars=MAX_DESCRIPTION_CHARS,
        ),
        tag_number=sanitize_text(
            pick("tagnumber", "TagNumber", "barcode", "Barcode"),
            field="TagNumber",
            max_chars=MAX_TAG_NUMBER_CHARS,
        ),
        categoryid=categoryid,
        assetclassid=assetclassid,
        cost=parse_optional_cost(pick("cost", "Cost", "AcquisitionCost")),
        acquisition_date=parse_optional_acquisition_date(
            pick("acquisitiondate", "AcquisitionDate", "acquisition_date")
        ),
        currency=parse_optional_currency(pick("currency", "Currency")),
        source="json",
        flags=flags,
        declared_categoryname=_declared_text(pick("categoryname", "CategoryName")),
        declared_subcategoryname=_declared_text(pick("subcategoryname", "SubCategoryName")),
        declared_assetclassname=_declared_text(pick("assetclassname", "AssetClassName")),
        declared_makemodel=_declared_text(pick("makemodel", "MakeModel")),
        declared_makemodelname=_declared_text(pick("makemodelname", "MakeModelName")),
        declared_model=_declared_text(pick("model", "Model")),
    )
    check_flag_input_rules(flags, asset_name=req.asset_name, cost=req.cost, acquisition_date=req.acquisition_date)
    return req


async def _parse_request(request: Request) -> ValidationCatalogueRequest:
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        return await _parse_multipart(request)
    if "application/json" in content_type:
        return await _parse_json(request)
    # Fallback: try JSON then multipart (same as Additional Asset)
    try:
        return await _parse_json(request)
    except ValueError:
        return await _parse_multipart(request)


@app.post("/api/validation_catalogue")
async def validation_catalogue(request: Request) -> JSONResponse:
    request_id = str(uuid.uuid4())
    content_type = (request.headers.get("content-type") or "")[:80]
    logging.info(
        "[%s] HTTP POST /api/validation_catalogue content_type=%s",
        request_id,
        content_type,
    )
    try:
        # Early reject oversized Content-Length before reading body into memory.
        _guard_request_size(request)
        parsed = await _parse_request(request)
    except ValueError as exc:
        logging.warning("[%s] payload validation failed: %s", request_id, exc)
        return _error(request_id, "PAYLOAD_VALIDATION_FAILED", str(exc), 400)
    except Exception as exc:
        logging.exception("[%s] parse failed", request_id)
        return _error(request_id, "PAYLOAD_VALIDATION_FAILED", "Unable to parse request", 400)

    logging.info(
        "[%s] parsed source=%s customerid=%s has_name=%s has_desc=%s has_tag=%s "
        "has_cost=%s categoryid=%s assetclassid=%s asset_bytes=%s barcode_bytes=%s flags=%s",
        request_id,
        parsed.source,
        parsed.customerid,
        bool(parsed.user_asset_name()),
        bool(parsed.user_description()),
        bool(parsed.user_tag_number()),
        parsed.cost is not None,
        parsed.categoryid,
        parsed.assetclassid,
        len(parsed.asset_image_bytes or b""),
        len(parsed.barcode_image_bytes or b""),
        parsed.flags.as_log(),
    )

    try:
        result = await asyncio.to_thread(run_validation_catalogue, parsed, request_id)
        if result.get("error") and str(result["error"]).startswith("IMAGE_"):
            status = 400
        elif result.get("error") and str(result["error"]).startswith("PHASE1_"):
            status = 502
        else:
            status = 200
        err = result.get("error")
        log_done = logging.error if err else logging.info
        usage = result.get("llm_usage") or {}
        log_done(
            "[%s] done status=%s total_ms=%s name_match=%s tag_match=%s cost_check=%s "
            "manual_review=%s pinecone_mode=%s llm_calls=%s by_phase=%s error=%s debug=%s",
            request_id,
            status,
            (result.get("timings_ms") or {}).get("total"),
            result.get("namedescriptionmatch"),
            result.get("detectedtagnumbermatch"),
            result.get("cost_check"),
            result.get("manual_review"),
            result.get("pinecone_mode"),
            usage.get("llm_calls"),
            list((usage.get("by_phase") or {}).keys()),
            err,
            f"debug/{request_id}.jsonl" if config.debug_log_to_file() else None,
        )
        return JSONResponse(content=to_external_response(result), status_code=status)
    except Exception as exc:
        logging.exception("[%s] unhandled", request_id)
        return _error(request_id, "INTERNAL_SERVER_ERROR", "Internal server error", 500)


@app.get("/api/health")
async def health() -> JSONResponse:
    body = {
        "status": "healthy",
        "service": "validation-catalogue",
        "llm_provider": config.llm_provider(),
        "model_active": config.llm_model_name(),
        "text_model": config.llm_text_model_name(),
        "embedding_model": config.embedding_model_name(),  # Gemini, whatever the provider
        "pinecone_lookup": config.include_pinecone_lookup(),
        "cost_valuation": vcr_config.include_cost_valuation(),
        "cost_check": vcr_config.include_cost_check(),
        "cost_recommend_when_no_cost": vcr_config.include_cost_recommend_when_no_cost(),
        "pixel_gate": config.blank_image_gate_enabled(),
        "phase1_content_route": config.phase1_content_route_enabled(),
        "blind_view": config.blind_view_enabled(),
        "thinking_level": config.gemini_thinking_level() or "default",
        "explicit_cache": vcr_config.gemini_explicit_cache_enabled(),
        "wave1_name": vcr_config.wave1_name_match_enabled(),
        "stream_early_wave2": vcr_config.phase1_stream_early_wave2_enabled(),
        "speculative_wave2": vcr_config.speculative_wave2_enabled(),
        "accept_multipart": config.accept_multipart(),
        "accept_json": config.accept_json(),
        "limits": {
            "max_request_body_bytes": MAX_REQUEST_BODY_BYTES,
            "max_image_bytes": MAX_IMAGE_BYTES,
            "max_asset_name_chars": MAX_ASSET_NAME_CHARS,
            "max_description_chars": MAX_DESCRIPTION_CHARS,
            "max_tag_number_chars": MAX_TAG_NUMBER_CHARS,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return JSONResponse(content=body, status_code=200)
