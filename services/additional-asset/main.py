"""FastAPI entry — Additional Asset generation API.

HTTP shell only. All business logic lives in the shared additional_asset package
(packages/additional_asset, profile "aa").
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
os.environ.setdefault("ASSET_AI_PROFILE", "aa")  # must be set before additional_asset is imported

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
from additional_asset.core.models import AdditionalAssetRequest, to_external_response
from additional_asset.services.pipeline import run_additional_asset
from additional_asset.utils.helpers import to_int_or_none

load_dotenv()

logging.basicConfig(level=getattr(logging, config.log_level(), logging.INFO))

app = FastAPI(title="additional-asset", version="2.0.0")

# Mirror `func start --cors "*"` so AA_Frontend (file:// or other origin) can call this API.
_cors_origins = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins if _cors_origins != ["*"] else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def _size_pipeline_executor() -> None:
    """Size the pool every request's pipeline runs in (REVIEW.md R-013).

    asyncio.to_thread uses the loop's default executor: min(32, cpu+4) threads, i.e. 5-6 concurrent
    pipelines on a 1-2 vCPU plan, with every other request queued silently. The pipeline mostly waits
    on Gemini, so concurrency, not CPU, is what that limit capped. Total concurrency =
    App Service instances x SERVICE_WORKERS x PIPELINE_MAX_WORKERS.
    """
    try:
        workers = max(1, int(float(os.getenv("PIPELINE_MAX_WORKERS", "").strip() or 500)))
    except ValueError:
        workers = 500
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pipeline")
    )
    logging.info("pipeline executor: %s threads", workers)


def _error(request_id: str, code: str, detail: str, status: int = 400) -> JSONResponse:
    body = {
        "request_id": request_id,
        "error": code,
        "detail": detail,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return JSONResponse(content=body, status_code=status)


def _decode_b64_image(value: Any, field: str) -> bytes:
    if value is None:
        raise ValueError(f"Missing required field: {field}")
    if isinstance(value, bytes):
        return value
    text = str(value).strip()
    if "," in text and text.lower().startswith("data:"):
        text = text.split(",", 1)[1]
    try:
        return base64.b64decode(text, validate=False)
    except Exception as exc:
        raise ValueError(f"Invalid base64 for {field}") from exc


async def _parse_multipart(request: Request) -> AdditionalAssetRequest:
    if not config.accept_multipart():
        raise ValueError("Multipart transport is disabled")

    form = await request.form()
    asset_file = form.get("assetimage") or form.get("AssetImage")
    barcode_file = form.get("barcodeimage") or form.get("BarcodeImage")
    if asset_file is None:
        raise ValueError("Missing required field: assetimage")
    if barcode_file is None:
        raise ValueError("Missing required field: barcodeimage")

    async def _file_bytes(item: Any) -> bytes:
        if hasattr(item, "read"):
            data = await item.read()
            if isinstance(data, str):
                return data.encode("utf-8")
            return data or b""
        if isinstance(item, (bytes, bytearray)):
            return bytes(item)
        raise ValueError("Expected uploaded file for image field")

    customerid = to_int_or_none(form.get("customerid") or form.get("CustomerId"))
    categoryid = to_int_or_none(form.get("categoryid") or form.get("CategoryId"))
    assetclassid = to_int_or_none(form.get("assetclassid") or form.get("AssetClassId"))

    if customerid is None:
        raise ValueError("Missing or invalid required field: customerid")

    return AdditionalAssetRequest(
        asset_image_bytes=await _file_bytes(asset_file),
        barcode_image_bytes=await _file_bytes(barcode_file),
        customerid=customerid,
        categoryid=categoryid,
        assetclassid=assetclassid,
        source="multipart",
    )


async def _parse_json(request: Request) -> AdditionalAssetRequest:
    if not config.accept_json():
        raise ValueError("JSON transport is disabled")
    try:
        body = await request.json()
    except Exception as exc:
        raise ValueError(f"Invalid JSON body: {exc}") from exc
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object")

    def pick(*keys: str) -> Any:
        for k in keys:
            if k in body and body[k] is not None:
                return body[k]
        return None

    customerid = to_int_or_none(pick("customerid", "CustomerId"))
    categoryid = to_int_or_none(pick("categoryid", "CategoryId"))
    assetclassid = to_int_or_none(pick("assetclassid", "AssetClassId"))

    if customerid is None:
        raise ValueError("Missing or invalid required field: customerid")

    return AdditionalAssetRequest(
        asset_image_bytes=_decode_b64_image(pick("assetimage", "AssetImage"), "assetimage"),
        barcode_image_bytes=_decode_b64_image(pick("barcodeimage", "BarcodeImage"), "barcodeimage"),
        customerid=customerid,
        categoryid=categoryid,
        assetclassid=assetclassid,
        source="json",
    )


async def _parse_request(request: Request) -> AdditionalAssetRequest:
    content_type = (request.headers.get("content-type") or "").lower()

    if "multipart/form-data" in content_type:
        return await _parse_multipart(request)
    if "application/json" in content_type:
        return await _parse_json(request)

    # Fallback: try JSON then multipart (same as Azure function_app.py)
    try:
        return await _parse_json(request)
    except Exception:
        return await _parse_multipart(request)


@app.post("/api/additional_asset")
async def additional_asset(request: Request) -> JSONResponse:
    request_id = str(uuid.uuid4())
    try:
        parsed = await _parse_request(request)
    except ValueError as exc:
        return _error(request_id, "PAYLOAD_VALIDATION_FAILED", str(exc), 400)
    except Exception as exc:
        logging.exception("[%s] parse failed", request_id)
        return _error(request_id, "PAYLOAD_VALIDATION_FAILED", str(exc), 400)

    try:
        # Pipeline is sync (ThreadPoolExecutor inside); run in thread to avoid blocking the event loop.
        result = await asyncio.to_thread(run_additional_asset, parsed, request_id)
        # Soft failures still return 200 with field-level nulls when phase1 worked;
        # only hard preprocess / phase1 total failure uses 502 via error set early.
        if result.get("error") and str(result["error"]).startswith("IMAGE_"):
            status = 400
        elif result.get("error") and str(result["error"]).startswith("PHASE1_"):
            status = 502
        else:
            status = 200
        external = to_external_response(result)
        return JSONResponse(content=external, status_code=status)
    except Exception as exc:
        logging.exception("[%s] unhandled", request_id)
        return _error(request_id, "INTERNAL_SERVER_ERROR", str(exc), 500)


@app.get("/api/health")
async def health() -> JSONResponse:
    body = {
        "status": "healthy",
        "service": "additional-asset",
        "llm_provider": config.llm_provider(),
        "model_active": config.llm_model_name(),
        "text_model": config.llm_text_model_name(),
        "embedding_model": config.embedding_model_name(),  # Gemini, whatever the provider
        "pinecone_lookup": config.include_pinecone_lookup(),
        "cost_recommendation": config.cost_recommendation_enabled(),
        "cost_currency": config.cost_currency(),
        "cost_market": config.cost_market(),
        "pixel_gate": config.blank_image_gate_enabled(),
        "phase1_content_route": config.phase1_content_route_enabled(),
        "blind_view": config.blind_view_enabled(),
        "accept_multipart": config.accept_multipart(),
        "accept_json": config.accept_json(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return JSONResponse(content=body, status_code=200)
