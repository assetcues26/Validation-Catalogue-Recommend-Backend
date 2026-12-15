"""Stage A — Generation.

Reuses Additional Asset FastAPI phase-1 flow (image prep, blind-view/content-route,
zxing, unified Phase 1, tag merge, condition) without Pinecone.

Exposes ``begin_generation_phase`` so the pipeline can overlap zxing ∥ Phase 1 with
later stages; ``run_generation_phase`` remains a wait-for-both wrapper.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from additional_asset.core import config
from validation_catalogue.core import config as vcr_config
from additional_asset.prompts.builders import (
    build_field_extraction_phase1_section,
    build_unified_phase1_content_route_prompt,
    build_unified_phase1_prompt,
    compute_unified_max_tokens,
)
from additional_asset.services.barcode_decode import decode_codes_from_image
from additional_asset.services.condition_service import normalize_condition
from additional_asset.services.field_extraction import (
    PHASE1_EXTRA_TOKENS,
    finalize_field_extraction,
    reply_has_extraction_keys,
    run_field_extraction_call,
)
from additional_asset.services.gemini_client import call_llm_with_retry, get_shared_models
from additional_asset.services.image_service import bytes_to_b64, prepare_image_bytes
from additional_asset.services.tag_merge import merge_tag_fields, order_decoded_prefer_tag_like
from additional_asset.services.view_classifier import ViewClassification, pick_asset_and_tag_slots
from additional_asset.utils.helpers import truncate_for_phase2
from additional_asset.utils.logging_utils import StepLogger
from additional_asset.utils.token_usage import bind_request_usage, get_request_usage

# Tag verdict fields preserved when Phase 1 lands after an early ZXing clear match.
_TAG_VERDICT_KEYS = (
    "detectedtagnumber",
    "detectedtagnumbers",
    "detectedtagnumbermatch",
    "detectedtagnumbermatchpercent",
    "matchedtagnumber",
    "tagnumbersource",
    "decodedtagnumber",
    "decodedtagnumbers",
    "multiplebarcodesdetected",
)


@dataclass
class GenerationResult:
    ok: bool
    phase1: dict[str, Any] = field(default_factory=dict)
    decoded: list[dict[str, Any]] = field(default_factory=list)
    asset_b64: str = ""
    barcode_b64: str = ""
    asset_orig_b64: str = ""
    barcode_orig_b64: str = ""
    vision_model: Any = None
    text_model: Any = None
    error: str | None = None


_EARLY_IDENTITY_PATTERNS: dict[str, re.Pattern[str]] = {
    "imageAnalysis": re.compile(r'"imageAnalysis"\s*:\s*(null(?=\s*[,}])|"(?:[^"\\]|\\.)*")'),
    "detectedAsset": re.compile(r'"detectedAsset"\s*:\s*(null(?=\s*[,}])|"(?:[^"\\]|\\.)*")'),
    "detected_description": re.compile(
        r'"detected_description"\s*:\s*(null(?=\s*[,}])|"(?:[^"\\]|\\.)*")'
    ),
}


def _extract_early_identity(partial_json: str) -> dict[str, Any] | None:
    out: dict[str, Any] = {}
    for key, rx in _EARLY_IDENTITY_PATTERNS.items():
        m = rx.search(partial_json)
        if not m:
            return None
        try:
            out[key] = json.loads(m.group(1))
        except Exception:
            return None
    return out


@dataclass
class GenerationContext:
    """Stage A setup with zxing / Phase 1 already submitted (not yet joined)."""

    ok: bool
    error: str | None = None
    asset_b64: str = ""
    barcode_b64: str = ""
    _asset_orig_b64: str = ""
    _barcode_orig_b64: str = ""
    asset_orig_bytes: bytes = b""
    barcode_orig_bytes: bytes = b""
    vision_model: Any = None
    text_model: Any = None
    content_route: bool = False
    route_mode: str = ""
    executor: ThreadPoolExecutor | None = None
    fut_zxing: Future | None = None
    fut_phase1: Future | None = None
    fut_phase1_early: Future | None = None
    zxing_cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    phase1: dict[str, Any] = field(default_factory=dict)
    decoded: list[dict[str, Any]] = field(default_factory=list)
    # Serial number + employee name extraction (separate call when the switch is on).
    separate_fx: bool = True
    llm_note: bool = False
    fx_executor: ThreadPoolExecutor | None = None
    fut_fx: Future | None = None
    _b64_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def asset_orig_b64(self) -> str:
        if self._asset_orig_b64:
            return self._asset_orig_b64
        if not self.asset_orig_bytes:
            return ""
        with self._b64_lock:
            if not self._asset_orig_b64:
                self._asset_orig_b64 = bytes_to_b64(self.asset_orig_bytes)
            return self._asset_orig_b64

    @property
    def barcode_orig_b64(self) -> str:
        if self._barcode_orig_b64:
            return self._barcode_orig_b64
        if not self.barcode_orig_bytes:
            return ""
        with self._b64_lock:
            if not self._barcode_orig_b64:
                self._barcode_orig_b64 = bytes_to_b64(self.barcode_orig_bytes)
            return self._barcode_orig_b64

    def shutdown(self, *, wait: bool = True) -> None:
        self.zxing_cancel.set()
        if self.executor is not None:
            self.executor.shutdown(wait=wait)
            self.executor = None
        # Never block on the extraction call here; it is already joined on the normal path.
        if self.fx_executor is not None:
            self.fx_executor.shutdown(wait=False)
            self.fx_executor = None


def begin_generation_phase(
    *,
    asset_image_bytes: bytes,
    barcode_image_bytes: bytes,
    request_id: str,
    logger: StepLogger,
    timings: dict[str, float],
) -> GenerationContext:
    """Preprocess + route, then fire zxing ∥ unified Phase 1 without waiting."""
    logger.step(
        "generation_entry",
        asset_bytes=len(asset_image_bytes),
        barcode_bytes=len(barcode_image_bytes),
        pixel_gate=config.blank_image_gate_enabled(),
        phase1_content_route=config.phase1_content_route_enabled(),
        blind_view=config.blind_view_enabled(),
    )

    vision_model, text_model = get_shared_models()
    model = vision_model or text_model

    t0 = time.perf_counter()
    try:
        with ThreadPoolExecutor(max_workers=2) as prep_pool:
            fut_a = prep_pool.submit(
                prepare_image_bytes,
                asset_image_bytes,
                config.asset_image_max_edge(),
                config.image_jpeg_quality(),
                request_id,
                "asset",
            )
            fut_b = prep_pool.submit(
                prepare_image_bytes,
                barcode_image_bytes,
                config.barcode_image_max_edge(),
                config.image_jpeg_quality(),
                request_id,
                "barcode",
            )
            asset_jpeg, asset_meta = fut_a.result()
            barcode_jpeg, barcode_meta = fut_b.result()
    except Exception as exc:
        logger.step("preprocess", error=str(exc))
        return GenerationContext(ok=False, error=f"IMAGE_PREPROCESS_FAILED: {exc}")

    preprocess_ms = round((time.perf_counter() - t0) * 1000, 2)
    timings["preprocess"] = preprocess_ms
    logger.step("preprocess", latency_ms=preprocess_ms, asset=asset_meta, barcode=barcode_meta)

    asset_b64 = bytes_to_b64(asset_jpeg)
    barcode_b64 = bytes_to_b64(barcode_jpeg)

    # --- Serial number + employee name ---
    # Switch off (default): the rules go into the Phase 1 prompt. Switch on: own small call with
    # both photos, started now so it runs in parallel with everything else; joined at the end.
    separate_fx = vcr_config.separate_field_extraction_enabled()
    llm_note = vcr_config.llm_extraction_msg_enabled()
    fx_executor: ThreadPoolExecutor | None = None
    fut_fx: Future | None = None
    if separate_fx:
        usage_for_fx = get_request_usage()
        fx_images = [
            {"mime_type": "image/jpeg", "data": asset_b64},
            {"mime_type": "image/jpeg", "data": barcode_b64},
        ]

        def _field_extraction_job() -> tuple[dict[str, Any], float]:
            bind_request_usage(usage_for_fx)
            return run_field_extraction_call(model, fx_images, with_note=llm_note)

        fx_executor = ThreadPoolExecutor(max_workers=1)
        fut_fx = fx_executor.submit(_field_extraction_job)

    # Same value as before when the switch is on; a little more reply room when the
    # extraction rules are added to Phase 1.
    phase1_max_tokens = compute_unified_max_tokens()
    if not separate_fx:
        phase1_max_tokens = min(
            phase1_max_tokens + PHASE1_EXTRA_TOKENS,
            config.gemini_max_output_tokens(),
        )

    content_route = config.phase1_content_route_enabled()
    stream_early = vcr_config.phase1_stream_early_wave2_enabled()
    fut_phase1_early: Future | None = Future() if stream_early else None
    zxing_cancel = threading.Event()
    zxing_budget_sec = float(os.getenv("BARCODE_DECODE_BUDGET_SEC", "2.2") or "2.2")
    usage = get_request_usage()

    if content_route:
        logger.step("blind_view", skipped=True, reason="PHASE1_CONTENT_ROUTE_ENABLED")
        timings["blind_view"] = 0.0
        if asset_meta.get("unusable"):
            logger.step("pixel_gate", asset_unusable=asset_meta.get("unusable"))
        logger.step(
            "route",
            mode="content_route",
            asset_slot="upload_asset",
            tag_slot="upload_barcode",
            swapped=False,
        )
        route_mode = "content_route"
        prompt = build_unified_phase1_content_route_prompt()
        if not separate_fx:
            prompt += build_field_extraction_phase1_section(with_note=llm_note)
        images = [
            {"mime_type": "image/jpeg", "data": asset_b64},
            {"mime_type": "image/jpeg", "data": barcode_b64},
        ]

        def _zxing() -> tuple[list[dict[str, Any]], float]:
            # Yield briefly so Wave-1 HTTPS payloads flush before C++ ZXing burns vCPU on fractional cloud cores.
            time.sleep(0.06)
            t_z = time.perf_counter()
            z_deadline = t_z + zxing_budget_sec
            raw_codes = decode_codes_from_image(
                barcode_image_bytes,
                user_tagnumber=None,
                request_id=request_id,
                label="barcode",
                cancel_event=zxing_cancel,
                deadline=z_deadline,
            )
            if not raw_codes and not zxing_cancel.is_set() and time.perf_counter() < z_deadline:
                raw_codes = decode_codes_from_image(
                    asset_image_bytes,
                    user_tagnumber=None,
                    request_id=request_id,
                    label="asset_slot_backup",
                    cancel_event=zxing_cancel,
                    deadline=z_deadline,
                )
            codes = order_decoded_prefer_tag_like(raw_codes)
            return codes, round((time.perf_counter() - t_z) * 1000, 2)

        def _phase1() -> tuple[dict[str, Any], float]:
            bind_request_usage(usage)
            t_p = time.perf_counter()

            def _on_stream(partial: str) -> None:
                if fut_phase1_early is not None and not fut_phase1_early.done():
                    early = _extract_early_identity(partial)
                    if early is not None:
                        early["_early_ms"] = round((time.perf_counter() - t_p) * 1000, 2)
                        fut_phase1_early.set_result(early)

            try:
                result = call_llm_with_retry(
                    model,
                    prompt,
                    images=images,
                    max_tokens=phase1_max_tokens,
                    response_mime_type="application/json",
                    usage_label="unified_phase1",
                    on_stream_text=_on_stream if stream_early else None,
                )
                return result, round((time.perf_counter() - t_p) * 1000, 2)
            finally:
                if fut_phase1_early is not None and not fut_phase1_early.done():
                    fut_phase1_early.set_result({})

    else:
        views: dict[str, str] = {}
        if config.blind_view_enabled():
            t0 = time.perf_counter()
            blind = ViewClassification(
                model,
                {"asset": asset_b64, "barcode": barcode_b64},
                request_id=request_id,
            )
            views = blind.result(timeout=config.gemini_call_timeout_sec())
            asset_slot, tag_slot, swapped = pick_asset_and_tag_slots(views)
            blind_ms = round((time.perf_counter() - t0) * 1000, 2)
            timings["blind_view"] = blind_ms
            logger.step(
                "blind_view",
                latency_ms=blind_ms,
                views=views,
                asset_slot=asset_slot,
                tag_slot=tag_slot,
                swapped=swapped,
            )
        else:
            asset_slot, tag_slot, swapped = "asset", "barcode", False
            timings["blind_view"] = 0.0
            logger.step(
                "blind_view",
                skipped=True,
                reason="BLIND_VIEW_ENABLED=false",
                asset_slot=asset_slot,
                tag_slot=tag_slot,
                swapped=swapped,
            )

        slot_b64 = {"asset": asset_b64, "barcode": barcode_b64}
        slot_orig = {"asset": asset_image_bytes, "barcode": barcode_image_bytes}
        routed_asset_b64 = slot_b64.get(asset_slot) or asset_b64
        routed_tag_b64 = slot_b64.get(tag_slot) or barcode_b64
        routed_tag_orig = slot_orig.get(tag_slot) or barcode_image_bytes
        routed_asset_meta = asset_meta if asset_slot == "asset" else barcode_meta
        if routed_asset_meta.get("unusable"):
            logger.step("pixel_gate", asset_unusable=routed_asset_meta.get("unusable"))

        route_mode = "legacy_slot_order" if not views else "legacy_blind_view"
        logger.step(
            "route",
            mode=route_mode,
            asset_slot=asset_slot,
            tag_slot=tag_slot,
            swapped=swapped,
        )

        prompt = build_unified_phase1_prompt()
        if views:
            prompt += (
                "\n\nSLOT NOTE AFTER BLIND VIEW: "
                f"Image 1 is the routed asset photo (upload slot '{asset_slot}', view={views.get(asset_slot)}). "
                f"Image 2 is the routed barcode/tag photo (upload slot '{tag_slot}', view={views.get(tag_slot)}). "
                "Prefer Image 1 for asset analysis/condition and Image 2 for tag/barcode fields.\n"
            )
        else:
            prompt += (
                "\n\nSLOT NOTE (upload order; blind view skipped): "
                "Image 1 is the asset upload slot. Image 2 is the barcode/tag upload slot. "
                "Prefer Image 1 for asset analysis/condition and Image 2 for tag/barcode fields.\n"
            )
        if not separate_fx:
            prompt += build_field_extraction_phase1_section(with_note=llm_note)
        images = [
            {"mime_type": "image/jpeg", "data": routed_asset_b64},
            {"mime_type": "image/jpeg", "data": routed_tag_b64},
        ]
        asset_slot_orig = slot_orig.get(asset_slot) or asset_image_bytes

        def _zxing() -> tuple[list[dict[str, Any]], float]:
            t_z = time.perf_counter()
            codes = decode_codes_from_image(
                routed_tag_orig, user_tagnumber=None, request_id=request_id, label="tag"
            )
            if not codes:
                codes = decode_codes_from_image(
                    asset_slot_orig,
                    user_tagnumber=None,
                    request_id=request_id,
                    label="asset_slot_backup",
                )
            return codes, round((time.perf_counter() - t_z) * 1000, 2)

        def _phase1() -> tuple[dict[str, Any], float]:
            bind_request_usage(usage)
            t_p = time.perf_counter()
            try:
                result = call_llm_with_retry(
                    model,
                    prompt,
                    images=images,
                    max_tokens=phase1_max_tokens,
                    response_mime_type="application/json",
                    usage_label="unified_phase1",
                )
                return result, round((time.perf_counter() - t_p) * 1000, 2)
            finally:
                if fut_phase1_early is not None and not fut_phase1_early.done():
                    fut_phase1_early.set_result({})

    executor = ThreadPoolExecutor(max_workers=2)
    fut_zxing = executor.submit(_zxing)
    fut_phase1 = executor.submit(_phase1)
    logger.step(
        "zxing_phase1_started",
        parallel=True,
        mode=route_mode,
        zxing_timeout_sec=config.gemini_call_timeout_sec(),
    )

    return GenerationContext(
        ok=True,
        asset_b64=asset_b64,
        barcode_b64=barcode_b64,
        asset_orig_bytes=asset_image_bytes,
        barcode_orig_bytes=barcode_image_bytes,
        vision_model=vision_model,
        text_model=text_model,
        content_route=content_route,
        route_mode=route_mode,
        executor=executor,
        fut_zxing=fut_zxing,
        fut_phase1=fut_phase1,
        fut_phase1_early=fut_phase1_early,
        zxing_cancel=zxing_cancel,
        separate_fx=separate_fx,
        llm_note=llm_note,
        fx_executor=fx_executor,
        fut_fx=fut_fx,
    )


def apply_field_extraction(
    *,
    response: dict[str, Any],
    ctx: GenerationContext,
    phase1: dict[str, Any],
    logger: StepLogger,
    timings: Any,
    name_failed: bool,
    user_tag: str | None,
) -> None:
    """Fill suggested_serial_no / suggested_user_name / extraction_msg. Never raises.
    On a failure the fields stay empty, msg says to check manually, and the rest of the
    response is untouched.

    name_failed: AssetName/Description was checked and is not Y. The photo may then show a
    different asset than the declared one, so the serial is null; the employee name stays.
    """
    reply: dict[str, Any] = {}
    call_ms = None
    wait_ms = None
    error = None
    notes: list[str] = []
    try:
        if ctx.separate_fx:
            if ctx.fut_fx is None:
                return
            t_wait = time.perf_counter()
            reply, call_ms = ctx.fut_fx.result()  # option A: always wait for it
            wait_ms = round((time.perf_counter() - t_wait) * 1000, 2)
            timings["field_extraction"] = call_ms
            timings["field_extraction_wait"] = wait_ms
        else:
            reply = phase1 or {}
        failed = False
        if reply.get("error"):
            # Separate call failed after its retries.
            error = reply.get("error")
            reply = {}
            failed = True
        elif not ctx.separate_fx and not reply_has_extraction_keys(reply):
            # Phase 1 mode: Gemini left out all the extraction keys.
            error = "phase1 reply has none of the extraction keys"
            failed = True
        # Gemini's own Phase 1 tag reading + the user's TagNumber (not zxing, not the merged
        # response field: zxing can read the maker's serial barcode as the "tag").
        fields, notes = finalize_field_extraction(
            reply,
            [(phase1 or {}).get("detectedtagnumber"), user_tag],
            serial_skipped=name_failed,
            failed=failed,
            use_llm_note=ctx.llm_note,
        )
        response.update(fields)
    except Exception as exc:
        error = str(exc)
        fields, notes = finalize_field_extraction(
            {}, [], serial_skipped=name_failed, failed=True
        )
        response.update(fields)

    usage = get_request_usage()
    logger.step(
        "field_extraction",
        latency_ms=call_ms,
        wait_ms=wait_ms,
        mode="separate" if ctx.separate_fx else "phase1",
        tokens=usage.by_phase().get("field_extraction") if (usage and ctx.separate_fx) else None,
        gemini_reply={
            k: reply.get(k)
            for k in ("serial_no", "serial_source", "user_names", "handwritten_names", "extraction_note")
        },
        llm_note=ctx.llm_note or None,
        final={
            "SuggestedSerialNo": response.get("suggested_serial_no"),
            "SuggestedUserName": response.get("suggested_user_name"),
            "msg": response.get("extraction_msg"),
        },
        notes=notes or None,
        error=error,
    )


def apply_phase1_to_response(
    *,
    response: dict[str, Any],
    phase1: dict[str, Any],
    decoded: list[dict[str, Any]] | None,
    logger: StepLogger,
    timings: dict[str, float],
    phase1_ms: float,
    route_mode: str,
    preserve_tag_verdict: bool = False,
) -> str | None:
    """Map Phase 1 (+ optional decode) onto response. Returns error string or None."""
    timings["unified_phase1"] = phase1_ms
    if phase1.get("error"):
        logger.step("unified_phase1", latency_ms=phase1_ms, error=phase1.get("error"))
        return f"PHASE1_FAILED: {phase1.get('error')}"

    saved_tag: dict[str, Any] = {}
    if preserve_tag_verdict and str(response.get("detectedtagnumbermatch") or "").upper() == "Y":
        saved_tag = {k: response.get(k) for k in _TAG_VERDICT_KEYS}

    response["imageAnalysis"] = phase1.get("imageAnalysis")
    response["detectedAsset"] = phase1.get("detectedAsset")
    response["detected_description"] = phase1.get("detected_description")
    response["condition"] = normalize_condition(
        phase1.get("condition") if isinstance(phase1.get("condition"), dict) else None,
        str(phase1.get("detectedAsset") or ""),
    )
    for key in (
        "barcodeposition",
        "barcodereadability",
        "tag_number_status",
        "detected_codes",
        "detectedtagnumbers",
    ):
        if key in phase1 and response.get(key) is None:
            response[key] = phase1.get(key)

    ignored_scans: list[dict[str, str]] = []
    tag_fields = merge_tag_fields(phase1, decoded, ignored_scans)
    if ignored_scans:
        # IGNORE_MAKER_CODES=true: a scanned maker's code was not used as the tag number.
        logger.step("tag_merge", tag=tag_fields, ignored_scans=ignored_scans)
    if saved_tag:
        # ZXing clear-match win stays; only fill gaps from merge/phase1.
        for key, value in tag_fields.items():
            if response.get(key) is None and value is not None:
                response[key] = value
        for key, value in saved_tag.items():
            if value is not None:
                response[key] = value
    else:
        response.update(tag_fields)

    logger.step(
        "unified_phase1",
        latency_ms=phase1_ms,
        mode=route_mode,
        detectedAsset=response.get("detectedAsset"),
        detected_description=response.get("detected_description"),
        imageAnalysis_preview=truncate_for_phase2(str(response.get("imageAnalysis") or ""), 200),
        condition_grade=(response.get("condition") or {}).get("grade")
        if isinstance(response.get("condition"), dict)
        else None,
        tag={k: response.get(k) for k in ("decodedtagnumber", "detectedtagnumber", "tagnumbersource")},
        preserved_early_tag=bool(saved_tag),
    )
    return None


def fill_tag_secondary_from_phase1(
    response: dict[str, Any],
    phase1: dict[str, Any],
    logger: StepLogger | None = None,
) -> None:
    """After early decode match Y: fill Phase-1-only fields without touching verdict."""
    for key in ("barcodeposition", "barcodereadability", "tag_number_status", "detected_codes"):
        if response.get(key) is None and key in (phase1 or {}):
            response[key] = phase1.get(key)
    if logger is not None:
        logger.step(
            "tag_secondary_fill",
            barcodeposition=response.get("barcodeposition"),
            barcodereadability=response.get("barcodereadability"),
            match=response.get("detectedtagnumbermatch"),
            source=response.get("tagnumbersource"),
        )


def log_zxing_result(
    *,
    logger: StepLogger,
    timings: dict[str, float],
    decoded: list[dict[str, Any]],
    zxing_ms: float,
    route_mode: str,
    wall_ms: float | None = None,
    timed_out: bool = False,
) -> None:
    timings["zxing"] = zxing_ms
    if wall_ms is not None:
        timings["zxing_phase1_wall"] = wall_ms
    logger.step(
        "zxing",
        latency_ms=zxing_ms,
        mode=route_mode,
        parallel_with="unified_phase1",
        wall_ms=wall_ms,
        timed_out=timed_out or None,
        codes=[
            {
                "text": c.get("text") or c.get("value"),
                "format": c.get("format"),
                "image": c.get("image"),
                "type": c.get("type"),
            }
            for c in (decoded or [])
        ],
    )


def run_generation_phase(
    *,
    asset_image_bytes: bytes,
    barcode_image_bytes: bytes,
    request_id: str,
    logger: StepLogger,
    timings: dict[str, float],
    response: dict[str, Any],
) -> GenerationResult:
    """Run Stage A through unified Phase 1 + tag/condition mapping (waits for both)."""
    ctx = begin_generation_phase(
        asset_image_bytes=asset_image_bytes,
        barcode_image_bytes=barcode_image_bytes,
        request_id=request_id,
        logger=logger,
        timings=timings,
    )
    if not ctx.ok:
        return GenerationResult(ok=False, error=ctx.error)

    assert ctx.fut_zxing is not None and ctx.fut_phase1 is not None
    t_wall = time.perf_counter()
    try:
        decoded, zxing_ms = ctx.fut_zxing.result()
        phase1, phase1_ms = ctx.fut_phase1.result()
    finally:
        ctx.shutdown(wait=True)

    wall_ms = round((time.perf_counter() - t_wall) * 1000, 2)
    log_zxing_result(
        logger=logger,
        timings=timings,
        decoded=decoded or [],
        zxing_ms=zxing_ms,
        route_mode=ctx.route_mode,
        wall_ms=wall_ms,
    )
    err = apply_phase1_to_response(
        response=response,
        phase1=phase1,
        decoded=decoded or [],
        logger=logger,
        timings=timings,
        phase1_ms=phase1_ms,
        route_mode=ctx.route_mode,
    )
    if err:
        return GenerationResult(
            ok=False,
            phase1=phase1,
            decoded=decoded or [],
            asset_b64=ctx.asset_b64,
            barcode_b64=ctx.barcode_b64,
            asset_orig_b64=ctx.asset_orig_b64,
            barcode_orig_b64=ctx.barcode_orig_b64,
            vision_model=ctx.vision_model,
            text_model=ctx.text_model,
            error=err,
        )

    return GenerationResult(
        ok=True,
        phase1=phase1,
        decoded=decoded or [],
        asset_b64=ctx.asset_b64,
        barcode_b64=ctx.barcode_b64,
        asset_orig_b64=ctx.asset_orig_b64,
        barcode_orig_b64=ctx.barcode_orig_b64,
        vision_model=ctx.vision_model,
        text_model=ctx.text_model,
    )
