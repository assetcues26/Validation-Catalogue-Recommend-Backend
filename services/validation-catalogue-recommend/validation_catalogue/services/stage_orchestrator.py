"""Overlapped Stage A/B/C/D orchestration.

After blind/route:
  - zxing parallel with unified Phase 1
  - Phase 1 ready -> name match first when AssetName/Description present
  - Name-fail gate: if name requested and NameDescriptionMatch != Y, skip tag/cost/Pinecone AI (N/A)
  - If name passes (or was not requested): early/full tag, cost LLM, Pinecone as before
  - After catalogue + cost LLM: category policy + ManualReview (orchestrator thread)
  - HTTP response waits until all started work finishes (or zxing give-up timeout)

ZXing give-up uses gemini_call_timeout_sec() (same as Experiment VCR).
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import date
from typing import Any

from additional_asset.core import config
from additional_asset.services.pinecone_service import query_pinecone_masterdata
from additional_asset.utils.logging_utils import StepLogger
from additional_asset.utils.token_usage import (
    bind_request_usage as bind_aa_usage,
    get_request_usage as get_aa_usage,
)
from asset_validator.utils.token_usage import (
    bind_request_usage as bind_val_usage,
    get_request_usage as get_val_usage,
)
from validation_catalogue.core import config as vcr_config
from validation_catalogue.services.catalogue import run_catalogue_phase
from validation_catalogue.services.cost_check import (
    finalize_cost_after_catalogue,
    run_cost_llm_phase,
)
from validation_catalogue.services.generation import (
    apply_field_extraction,
    apply_phase1_to_response,
    begin_generation_phase,
    fill_tag_secondary_from_phase1,
    log_zxing_result,
)
from validation_catalogue.services.matching import (
    apply_early_decode_tag_match,
    find_clear_decode_tag_match,
    run_name_description_match,
    run_tag_match,
    run_wave1_name_llm,
)


class _LockedLogger:
    """Serialize StepLogger.step / close across worker threads."""

    def __init__(self, logger: StepLogger, lock: threading.Lock):
        self._logger = logger
        self._lock = lock

    @property
    def debug_file_path(self) -> str | None:
        return self._logger.debug_file_path

    @property
    def steps(self) -> list:
        return self._logger.steps

    def step(self, phase: str, latency_ms: float | None = None, **detail: Any) -> None:
        with self._lock:
            self._logger.step(phase, latency_ms=latency_ms, **detail)

    def info(self, message: str, **kwargs: Any) -> None:
        with self._lock:
            self._logger.info(message, **kwargs)

    def close(self) -> None:
        with self._lock:
            self._logger.close()


class _TimingsProxy:
    """Thread-safe view over the caller's timings dict (same object identity)."""

    def __init__(self, data: dict[str, float], lock: threading.Lock):
        self._data = data
        self._lock = lock

    def __setitem__(self, key: str, value: float) -> None:
        with self._lock:
            self._data[key] = value

    def __getitem__(self, key: str) -> float:
        with self._lock:
            return self._data[key]

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._data

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def update(self, other: Any = None, **kwargs: Any) -> None:
        with self._lock:
            if other:
                self._data.update(other)
            if kwargs:
                self._data.update(kwargs)


_SKIPPED_NA = "N/A"


def _merge_spec_delta(
    dst: dict[str, Any],
    snap: dict[str, Any],
    spec: dict[str, Any],
) -> None:
    """Copy only keys added or modified in `spec` relative to `snap`."""
    for k, v in spec.items():
        if k not in snap or snap[k] != v:
            dst[k] = v


def _name_match_passed(response: dict[str, Any]) -> bool:
    return str(response.get("namedescriptionmatch") or "").strip().upper() == "Y"


def _apply_name_fail_skip(
    response: dict[str, Any],
    *,
    run_tag: bool,
    run_cost: bool,
    logger: StepLogger,
    run_catalogue: bool = True,
) -> None:
    """Mark downstream validations N/A without calling tag / cost / Pinecone AI.

    Only checks that were requested are marked: a check turned off by its input flag keeps the
    null values the pipeline gives disabled checks.
    """
    skipped: list[str] = []
    if run_tag:
        response["detectedtagnumbermatch"] = _SKIPPED_NA
        response["detectedtagnumbermatchpercent"] = None
        skipped.append("tag")
    if run_cost:
        response["cost_check"] = _SKIPPED_NA
        response["cost_lower_bound"] = None
        response["cost_upper_bound"] = None
        response["cost_acceptance_lower"] = None
        response["cost_acceptance_upper"] = None
        response["cost_range"] = None
        response["predicted_cost"] = None
        response["manual_review"] = False
        response["manual_review_reasons"] = []
        skipped.append("cost")
    if run_catalogue:  # skip catalogue AI when name was requested and failed
        response["pinecone_mode"] = "skipped_name_fail"
        response["recommendedcategory"] = None
        response["recommendedsubcategory"] = None
        response["recommendedmakemodel"] = None
        response["recommendedmodel"] = None
        response["recommendation_confidence"] = None
        response["selection_reasoning"] = None
        response["assetclassname"] = None
        response["categoryname"] = None
        response["subcategoryid"] = None
        response["subcategoryname"] = None
        response["makemodelid"] = None
        response["makemodel"] = None
        response["model"] = None
        response["modelid"] = None
        skipped.append("pinecone")

    ran = dict(response.get("matching_ran") or {})
    if run_tag:
        ran["tag"] = False
    if run_cost:
        ran["cost"] = False
    response["matching_ran"] = ran

    logger.step(
        "name_fail_gate",
        namedescriptionmatch=response.get("namedescriptionmatch"),
        skipped=skipped,
        verdict_fields=_SKIPPED_NA,
    )


def run_overlapped_stages(
    *,
    response: dict[str, Any],
    asset_image_bytes: bytes,
    barcode_image_bytes: bytes,
    user_name: str,
    user_desc: str,
    user_tag: str,
    run_name: bool,
    run_tag: bool,
    customerid: int,
    categoryid: int | None,
    assetclassid: int | None,
    request_id: str,
    logger: StepLogger,
    timings: dict[str, float],
    run_cost: bool = False,
    user_cost: float | None = None,
    acquisition_date: date | None = None,
    currency: str | None = None,
    run_catalogue: bool = True,
    declared_names: dict[str, str] | None = None,
) -> tuple[bool, str | None, Any, Any]:
    """Run overlapped generation → matching → catalogue → optional cost.

    ``run_catalogue`` False (input flag AssetMakeModelMatch=false): no Pinecone embedding, query or
    selection call is started on any path; ``declared_names`` then feed the cost rules instead of
    the catalogue join. Returns ``(ok, error, text_model, vision_model)``.
    """
    lock = threading.Lock()
    clog = _LockedLogger(logger, lock)
    tview: Any = _TimingsProxy(timings, lock)

    clog.step("stage_a_generation_start", overlapped=True)
    ctx = begin_generation_phase(
        asset_image_bytes=asset_image_bytes,
        barcode_image_bytes=barcode_image_bytes,
        request_id=request_id,
        logger=clog,
        timings=tview,
    )
    if not ctx.ok:
        clog.step("stage_a_generation_end", ok=False, error=ctx.error)
        return False, ctx.error, None, None

    assert ctx.fut_zxing is not None and ctx.fut_phase1 is not None

    aa_usage = get_aa_usage()
    val_usage = get_val_usage()
    zxing_timeout_sec = float(config.gemini_call_timeout_sec())
    t_parallel = time.perf_counter()
    zxing_deadline = t_parallel + zxing_timeout_sec

    phase1: dict[str, Any] = {}
    decoded: list[dict[str, Any]] = []
    phase1_done = False
    zxing_done = False
    zxing_timed_out = False
    early_tag = False
    secondary_filled = False
    tag_started = False
    tag_done = not run_tag
    name_done = not run_name
    catalogue_done = not run_catalogue  # off: every start site sees it as started, the loop as done
    catalogue_started = not run_catalogue
    cost_done = not run_cost
    cost_started = False
    matching_logged = False
    phase1_error: str | None = None

    name_future: Future | None = None
    tag_future: Future | None = None
    catalogue_future: Future | None = None
    cost_future: Future | None = None

    response["matching_ran"] = {
        "name_description": run_name,
        "tag": run_tag,
        "cost": run_cost,
    }
    if not run_name and not run_tag:
        clog.step("matching", skipped=True, reason="no_user_name_description_or_tag")
    if not run_catalogue:
        clog.step("stage_c_catalogue", skipped=True, reason="AssetMakeModelMatch=false")
    if not run_cost:
        clog.step(
            "cost_check",
            skipped=True,
            reason="env_off_or_no_cost_input",
        )
        response.setdefault("manual_review", False)
        response.setdefault("manual_review_reasons", [])

    # name + tag + catalogue + cost (+ optional wave-1 name/pinecone) may all run concurrently.
    worker = ThreadPoolExecutor(max_workers=6)
    wave1_name = bool(run_name and vcr_config.wave1_name_match_enabled())
    spec_wave2 = bool(run_name and vcr_config.speculative_wave2_enabled())
    spec_wave1_pc = bool(
        run_catalogue
        and (spec_wave2 or wave1_name)
        and vcr_config.speculative_pinecone_wave1_enabled()
        and config.include_pinecone_lookup()
        and (user_name or user_desc)
    )
    abandon_speculative = False
    wave1_name_future: Future | None = None
    if wave1_name:
        def _wave1_name_work() -> Any:
            bind_val_usage(val_usage)
            bind_aa_usage(aa_usage)
            return run_wave1_name_llm(
                user_asset_name=user_name,
                user_description=user_desc,
                user_tag_number=user_tag,
                asset_b64=ctx.asset_b64,
                barcode_b64=ctx.barcode_b64,
                asset_orig_b64=ctx.asset_orig_b64,
                barcode_orig_b64=ctx.barcode_orig_b64,
                customerid=customerid,
                categoryid=categoryid,
                assetclassid=assetclassid,
                request_id=request_id,
            )

        wave1_name_future = worker.submit(_wave1_name_work)

    pre_pinecone_future: Future | None = None
    if spec_wave1_pc:
        user_pre_text = " ".join(p for p in (user_name, user_desc) if p).strip()

        def _pre_pc_work() -> tuple[list[dict[str, Any]], float, float, str]:
            bind_aa_usage(aa_usage)
            cands, em_ms, q_ms = query_pinecone_masterdata(
                user_pre_text,
                customerid,
                categoryid,
                asset_class_id=assetclassid,
                request_id=request_id,
            )
            return cands, em_ms, q_ms, user_pre_text

        pre_pinecone_future = worker.submit(_pre_pc_work)

    spec_snap: dict[str, Any] = {}
    spec_cat_resp: dict[str, Any] | None = None
    spec_cat_timings: dict[str, float] = {}
    spec_cat_finished = False
    spec_cost_resp: dict[str, Any] | None = None
    spec_cost_timings: dict[str, float] = {}
    spec_cost_finished = False
    spec_tag_snap: dict[str, Any] = {}
    spec_tag_resp: dict[str, Any] | None = None
    spec_tag_timings: dict[str, float] = {}
    spec_tag_finished = False
    spec_early_tag = False
    early_identity_done = ctx.fut_phase1_early is None

    def _is_known_wave1_fail() -> bool:
        if wave1_name_future is not None and wave1_name_future.done():
            try:
                w1_res = wave1_name_future.result()
                w1_raw = (
                    str((getattr(w1_res, "llm_output", None) or {}).get("namedescriptionmatch") or "")
                    .strip()
                    .upper()
                )
                if w1_raw == "N":
                    return True
            except Exception:
                pass
        return False

    def _log_matching_start() -> None:
        nonlocal matching_logged
        if matching_logged or (not run_name and not run_tag):
            return
        matching_logged = True
        clog.step(
            "stage_b_matching_start",
            run_name=run_name,
            run_tag=run_tag,
            overlapped=True,
            speculative_wave2=spec_wave2 or None,
        )

    def _start_name() -> Future:
        _log_matching_start()

        def _work() -> None:
            bind_val_usage(val_usage)
            bind_aa_usage(aa_usage)
            pre_res = None
            if wave1_name_future is not None:
                try:
                    pre_res = wave1_name_future.result()
                except Exception:
                    pre_res = None
            run_name_description_match(
                response=response,
                phase1=phase1,
                user_asset_name=user_name,
                user_description=user_desc,
                asset_b64=ctx.asset_b64,
                barcode_b64=ctx.barcode_b64,
                asset_orig_b64=ctx.asset_orig_b64,
                barcode_orig_b64=ctx.barcode_orig_b64,
                customerid=customerid,
                categoryid=categoryid,
                assetclassid=assetclassid,
                request_id=request_id,
                logger=clog,
                timings=tview,
                precomputed_name_result=pre_res,
            )

        return worker.submit(_work)

    def _start_full_tag(
        *,
        target_resp: dict[str, Any] | None = None,
        target_timings: Any = None,
    ) -> Future:
        nonlocal tag_started
        tag_started = True
        _log_matching_start()
        resp_dst = response if target_resp is None else target_resp
        tim_dst = tview if target_timings is None else target_timings

        def _work() -> None:
            bind_val_usage(val_usage)
            bind_aa_usage(aa_usage)
            run_tag_match(
                response=resp_dst,
                phase1=phase1,
                decoded=decoded,
                user_tag_number=user_tag,
                asset_b64=ctx.asset_b64,
                barcode_b64=ctx.barcode_b64,
                asset_orig_b64=ctx.asset_orig_b64,
                barcode_orig_b64=ctx.barcode_orig_b64,
                request_id=request_id,
                logger=clog,
                timings=tim_dst,
            )

        return worker.submit(_work)

    def _start_catalogue(
        *,
        target_resp: dict[str, Any] | None = None,
        target_timings: Any = None,
        assume_name_pass: bool = False,
    ) -> Future:
        nonlocal catalogue_started
        if not run_catalogue:  # every start site checks catalogue_started first; never bill a disabled check
            raise RuntimeError("catalogue started with AssetMakeModelMatch=false")
        catalogue_started = True
        resp_dst = response if target_resp is None else target_resp
        tim_dst = tview if target_timings is None else target_timings
        clog.step(
            "stage_c_catalogue_start",
            namedescriptionmatch=resp_dst.get("namedescriptionmatch"),
            use_user_identity=assume_name_pass
            or str(resp_dst.get("namedescriptionmatch") or "").upper() == "Y",
            overlapped=True,
            speculative=assume_name_pass or None,
        )

        def _work() -> None:
            bind_aa_usage(aa_usage)
            bind_val_usage(val_usage)
            pre_q = None
            if pre_pinecone_future is not None:
                try:
                    pre_q = pre_pinecone_future.result()
                except Exception:
                    pre_q = None
            run_catalogue_phase(
                response=resp_dst,
                customerid=customerid,
                categoryid=categoryid,
                assetclassid=assetclassid,
                user_asset_name=user_name,
                user_description=user_desc,
                text_model=ctx.text_model,
                vision_model=ctx.vision_model,
                request_id=request_id,
                logger=clog,
                timings=tim_dst,
                assume_name_pass=assume_name_pass,
                pre_queried=pre_q,
            )

        return worker.submit(_work)

    def _start_cost(
        *,
        target_resp: dict[str, Any] | None = None,
        target_timings: Any = None,
        speculative: bool = False,
    ) -> Future:
        nonlocal cost_started
        cost_started = True
        resp_dst = response if target_resp is None else target_resp
        tim_dst = tview if target_timings is None else target_timings
        clog.step(
            "stage_d_cost_start",
            overlapped=True,
            speculative=speculative or None,
            has_cost=user_cost is not None,
            has_acquisition_date=acquisition_date is not None,
        )

        def _work() -> None:
            bind_val_usage(val_usage)
            bind_aa_usage(aa_usage)
            run_cost_llm_phase(
                response=resp_dst,
                asset_b64=ctx.asset_b64,
                barcode_b64=ctx.barcode_b64,
                user_asset_name=user_name,
                user_description=user_desc,
                user_cost=user_cost,
                acquisition_date=acquisition_date,
                currency=currency,
                customerid=customerid,
                request_id=request_id,
                logger=clog,
                timings=tim_dst,
            )

        return worker.submit(_work)

    def _maybe_fill_secondary() -> None:
        nonlocal secondary_filled
        if early_tag and phase1_done and not secondary_filled:
            fill_tag_secondary_from_phase1(response, phase1, logger=clog)
            secondary_filled = True

    def _name_gate_blocks_downstream() -> bool:
        """When name was requested, downstream waits until name finishes and must be Y."""
        return bool(run_name) and (not name_done or not _name_match_passed(response))

    def _commit_spec_cat() -> None:
        nonlocal catalogue_done
        if catalogue_done:
            return
        if spec_cat_resp is not None:
            _merge_spec_delta(response, spec_snap, spec_cat_resp)
            for k, v in spec_cat_timings.items():
                tview[k] = v
        catalogue_done = True
        clog.step(
            "stage_c_catalogue_end",
            pinecone_mode=response.get("pinecone_mode"),
            categoryname=response.get("categoryname"),
            subcategoryname=response.get("subcategoryname"),
            makemodel=response.get("makemodel"),
            model=response.get("model"),
            modelid=response.get("modelid"),
            recommendedcategory=response.get("recommendedcategory"),
            recommendedsubcategory=response.get("recommendedsubcategory"),
            recommendedmakemodel=response.get("recommendedmakemodel"),
            recommendedmodel=response.get("recommendedmodel"),
        )

    def _commit_spec_cost() -> None:
        nonlocal cost_done
        if cost_done:
            return
        if spec_cost_resp is not None:
            _merge_spec_delta(response, spec_snap, spec_cost_resp)
            for k, v in spec_cost_timings.items():
                tview[k] = v
        cost_done = True
        clog.step(
            "stage_d_cost_llm_done",
            cost_check=response.get("cost_check"),
            cost_range=response.get("cost_range"),
            predicted_cost=response.get("predicted_cost"),
        )

    def _commit_spec_tag() -> None:
        nonlocal tag_done, early_tag
        if tag_done:
            return
        if spec_tag_resp is not None:
            _merge_spec_delta(response, spec_tag_snap or spec_snap, spec_tag_resp)
            for k, v in spec_tag_timings.items():
                tview[k] = v
        if spec_early_tag:
            early_tag = True
            _maybe_fill_secondary()
        tag_done = True
        clog.step(
            "stage_b_tag_done",
            detectedtagnumbermatch=response.get("detectedtagnumbermatch"),
            detectedtagnumbermatchpercent=response.get(
                "detectedtagnumbermatchpercent"
            ),
        )

    def _maybe_start_tag_after_both() -> None:
        nonlocal tag_future
        if not run_tag or tag_started or early_tag or tag_done:
            return
        if _name_gate_blocks_downstream():
            return
        if phase1_done and (zxing_done or zxing_timed_out):
            tag_future = _start_full_tag()

    def _try_early_or_full_tag(*, speculative: bool = False) -> None:
        """Apply clear-decode early tag or start full tag once name gate (or spec Wave 2) allows."""
        nonlocal early_tag, tag_done, tag_started, tag_future, spec_early_tag, spec_tag_finished
        if not run_tag or tag_started or early_tag or tag_done:
            return
        if not speculative and _name_gate_blocks_downstream():
            return
        if not (zxing_done or zxing_timed_out):
            return
        matched = find_clear_decode_tag_match(decoded, user_tag, request_id) if decoded else None
        if matched:
            _log_matching_start()
            if speculative and spec_tag_resp is not None:
                apply_early_decode_tag_match(
                    response=spec_tag_resp,
                    decoded=decoded,
                    user_tag_number=user_tag,
                    matched_value=matched,
                    request_id=request_id,
                    logger=clog,
                    timings=spec_tag_timings,
                )
                spec_early_tag = True
                spec_tag_finished = True
                tag_started = True
            else:
                apply_early_decode_tag_match(
                    response=response,
                    decoded=decoded,
                    user_tag_number=user_tag,
                    matched_value=matched,
                    request_id=request_id,
                    logger=clog,
                    timings=tview,
                )
                early_tag = True
                tag_done = True
                tag_started = True
                _maybe_fill_secondary()
        elif phase1_done:
            if speculative and spec_tag_resp is not None:
                tag_future = _start_full_tag(
                    target_resp=spec_tag_resp,
                    target_timings=spec_tag_timings,
                )
            else:
                tag_future = _start_full_tag()

    def _start_downstream_after_name_pass() -> None:
        """Name matched Y — commit any finished speculative work or start remaining work."""
        nonlocal catalogue_future, cost_future
        if spec_cat_finished:
            _commit_spec_cat()
        if spec_cost_finished:
            _commit_spec_cost()
        if spec_tag_finished:
            _commit_spec_tag()
        _try_early_or_full_tag()
        if run_cost and cost_future is None and not cost_started and phase1_done:
            cost_future = _start_cost()
        if not catalogue_started and phase1_done and not phase1_error:
            catalogue_future = _start_catalogue()

    def _skip_downstream_after_name_fail() -> None:
        nonlocal tag_done, tag_started, cost_done, cost_started, catalogue_done, catalogue_started
        _apply_name_fail_skip(
            response, run_tag=run_tag, run_cost=run_cost, logger=clog, run_catalogue=run_catalogue
        )
        tag_done = True
        tag_started = True
        cost_done = True
        cost_started = False  # finalize_cost_after_catalogue must skip LLM policy on Name != Y
        catalogue_done = True
        catalogue_started = True

    def _on_early_identity(early_fields: dict[str, Any]) -> None:
        nonlocal catalogue_future, cost_future, spec_snap, spec_cat_resp, spec_cost_resp
        if phase1_done or not early_fields or "detectedAsset" not in early_fields:
            return
        early_ms = early_fields.get("_early_ms")
        if early_ms is not None:
            tview["phase1_early_identity"] = float(early_ms)
        if run_name:
            if not spec_wave2 or _is_known_wave1_fail():
                return
            if not spec_snap:
                spec_snap = dict(response)
                for k in ("imageAnalysis", "detectedAsset", "detected_description"):
                    if k in early_fields:
                        spec_snap[k] = early_fields[k]
                spec_cat_resp = dict(spec_snap)
                spec_cost_resp = dict(spec_snap)
            if run_cost and cost_future is None and not cost_started:
                cost_future = _start_cost(
                    target_resp=spec_cost_resp,
                    target_timings=spec_cost_timings,
                    speculative=True,
                )
            if not catalogue_started:
                catalogue_future = _start_catalogue(
                    target_resp=spec_cat_resp,
                    target_timings=spec_cat_timings,
                    assume_name_pass=True,
                )

    def _on_phase1(p1: dict[str, Any], p1_ms: float) -> None:
        nonlocal phase1, phase1_done, phase1_error, name_future, catalogue_future, cost_future
        nonlocal spec_snap, spec_cat_resp, spec_cost_resp, spec_tag_snap, spec_tag_resp, abandon_speculative
        phase1 = p1 or {}
        phase1_done = True
        phase1_error = apply_phase1_to_response(
            response=response,
            phase1=phase1,
            decoded=decoded if zxing_done else [],
            logger=clog,
            timings=tview,
            phase1_ms=p1_ms,
            route_mode=ctx.route_mode,
            preserve_tag_verdict=early_tag,
        )
        if phase1_error:
            abandon_speculative = True
            return
        _maybe_fill_secondary()
        if run_name and name_future is None:
            name_future = _start_name()
            known_wave1_fail = _is_known_wave1_fail()
            if spec_wave2 and not known_wave1_fail:
                if not spec_snap:
                    spec_snap = dict(response)
                if spec_cat_resp is None:
                    spec_cat_resp = dict(spec_snap)
                if spec_cost_resp is None:
                    spec_cost_resp = dict(spec_snap)
                spec_tag_snap = dict(response)
                spec_tag_resp = dict(spec_tag_snap)
                _try_early_or_full_tag(speculative=True)
                if run_cost and cost_future is None and not cost_started:
                    cost_future = _start_cost(
                        target_resp=spec_cost_resp,
                        target_timings=spec_cost_timings,
                        speculative=True,
                    )
                if not catalogue_started:
                    catalogue_future = _start_catalogue(
                        target_resp=spec_cat_resp,
                        target_timings=spec_cat_timings,
                        assume_name_pass=True,
                    )
            return
        # No name match requested → existing overlap (tag / cost / catalogue).
        _maybe_start_tag_after_both()
        if run_cost and cost_future is None and not cost_started:
            cost_future = _start_cost()
        if not catalogue_started:
            catalogue_future = _start_catalogue()

    def _on_zxing(codes: list[dict[str, Any]], z_ms: float, *, timed_out: bool = False) -> None:
        nonlocal decoded, zxing_done, early_tag, tag_done, tag_started, tag_future
        decoded = codes or []
        zxing_done = True
        wall_ms = round((time.perf_counter() - t_parallel) * 1000, 2)
        log_zxing_result(
            logger=clog,
            timings=tview,
            decoded=decoded,
            zxing_ms=z_ms,
            route_mode=ctx.route_mode,
            wall_ms=wall_ms,
            timed_out=timed_out,
        )
        if run_tag:
            if spec_wave2 and not name_done and phase1_done and not phase1_error:
                _try_early_or_full_tag(speculative=True)
            else:
                # When name was requested, wait until name Y before early/full tag.
                _try_early_or_full_tag()
        elif phase1_done:
            from additional_asset.services.tag_merge import merge_tag_fields

            response.update(merge_tag_fields(phase1, decoded))

    try:
        while True:
            wait_set: set[Future] = set()
            if not early_identity_done and not phase1_done and ctx.fut_phase1_early is not None:
                wait_set.add(ctx.fut_phase1_early)
            if not phase1_done and ctx.fut_phase1 is not None:
                wait_set.add(ctx.fut_phase1)
            if not zxing_done and not zxing_timed_out and ctx.fut_zxing is not None:
                wait_set.add(ctx.fut_zxing)
            if name_future is not None and not name_done:
                wait_set.add(name_future)
            if tag_future is not None and not tag_done and not spec_tag_finished:
                wait_set.add(tag_future)
            if catalogue_future is not None and not catalogue_done and not spec_cat_finished:
                wait_set.add(catalogue_future)
            if cost_future is not None and not cost_done and not spec_cost_finished:
                wait_set.add(cost_future)

            # Done when Phase 1 ok, matching finished, catalogue + cost finished.
            # ZXing: either done, timed out (tag used Phase 1), or not needed for waiting
            # beyond give-up once Phase 1 + downstream are settled.
            gen_joined = phase1_done and (zxing_done or zxing_timed_out)
            if (
                phase1_done
                and not phase1_error
                and name_done
                and tag_done
                and catalogue_done
                and cost_done
                and gen_joined
            ):
                break
            if phase1_error and (zxing_done or zxing_timed_out):
                break

            if not wait_set:
                # Kick any deferred starts then re-check (respect name-fail gate).
                if not _name_gate_blocks_downstream():
                    _maybe_start_tag_after_both()
                    if (
                        name_done
                        and not catalogue_started
                        and phase1_done
                        and not phase1_error
                    ):
                        catalogue_future = _start_catalogue()
                    if (
                        run_cost
                        and not cost_started
                        and phase1_done
                        and not phase1_error
                        and cost_future is None
                    ):
                        cost_future = _start_cost()
                if (
                    phase1_done
                    and not phase1_error
                    and name_done
                    and tag_done
                    and catalogue_done
                    and cost_done
                    and (zxing_done or zxing_timed_out)
                ):
                    break
                # ZXing still running past deadline while everything else done → give up.
                if (
                    phase1_done
                    and not phase1_error
                    and name_done
                    and tag_done
                    and catalogue_done
                    and cost_done
                    and not zxing_done
                ):
                    zxing_timed_out = True
                    tview["zxing"] = round(zxing_timeout_sec * 1000, 2)
                    clog.step(
                        "zxing",
                        latency_ms=tview["zxing"],
                        timed_out=True,
                        abandoned=True,
                        reason="downstream_complete",
                    )
                    break
                time.sleep(0.01)
                continue

            timeout: float | None = None
            # After Phase 1 (+ name gate when name requested), do not block tag forever on hung ZXing.
            if (
                phase1_done
                and not zxing_done
                and not zxing_timed_out
                and run_tag
                and not tag_started
                and not early_tag
                and not _name_gate_blocks_downstream()
            ):
                timeout = max(0.0, zxing_deadline - time.perf_counter())
            elif (
                phase1_done
                and not zxing_done
                and not zxing_timed_out
                and name_done
                and tag_done
                and catalogue_done
                and cost_done
            ):
                if not run_tag and (
                    vcr_config.speculative_wave2_enabled()
                    or vcr_config.wave1_name_match_enabled()
                ):
                    timeout = 0.05
                else:
                    timeout = max(0.0, zxing_deadline - time.perf_counter())

            done, _pending = wait(wait_set, timeout=timeout, return_when=FIRST_COMPLETED)

            if not done:
                # Timeout fired → treat ZXing as give-up for tag / join purposes.
                if not zxing_done and not zxing_timed_out:
                    zxing_timed_out = True
                    tview["zxing"] = round(zxing_timeout_sec * 1000, 2)
                    clog.step(
                        "zxing",
                        latency_ms=tview["zxing"],
                        timed_out=True,
                        mode=ctx.route_mode,
                        fallback="phase1_tag",
                    )
                    decoded = []
                    _maybe_start_tag_after_both()
                continue

            for fut in done:
                if fut is ctx.fut_phase1_early and not early_identity_done:
                    early_identity_done = True
                    try:
                        _on_early_identity(fut.result() or {})
                    except Exception:
                        pass
                elif fut is ctx.fut_phase1 and not phase1_done:
                    early_identity_done = True
                    p1, p1_ms = fut.result()
                    _on_phase1(p1, p1_ms)
                    if phase1_error:
                        continue
                    clog.step(
                        "stage_a_generation_phase1_ready",
                        detectedAsset=response.get("detectedAsset"),
                        early_tag=early_tag,
                        zxing_done=zxing_done,
                    )
                elif fut is ctx.fut_zxing and not zxing_done:
                    codes, z_ms = fut.result()
                    _on_zxing(codes, z_ms)
                elif fut is name_future and not name_done:
                    fut.result()
                    name_done = True
                    name_ok = _name_match_passed(response)
                    clog.step(
                        "stage_b_name_done",
                        namedescriptionmatch=response.get("namedescriptionmatch"),
                        namedescriptionmatchpercent=response.get(
                            "namedescriptionmatchpercent"
                        ),
                        name_gate_pass=name_ok,
                    )
                    if phase1_error:
                        continue
                    if name_ok:
                        _start_downstream_after_name_pass()
                    else:
                        abandon_speculative = True
                        _skip_downstream_after_name_fail()
                elif fut is tag_future and not tag_done and not spec_tag_finished:
                    fut.result()
                    if spec_wave2 and spec_tag_resp is not None:
                        spec_tag_finished = True
                        if name_done and _name_match_passed(response):
                            _commit_spec_tag()
                    else:
                        tag_done = True
                        clog.step(
                            "stage_b_tag_done",
                            detectedtagnumbermatch=response.get("detectedtagnumbermatch"),
                            detectedtagnumbermatchpercent=response.get(
                                "detectedtagnumbermatchpercent"
                            ),
                        )
                elif fut is catalogue_future and not catalogue_done and not spec_cat_finished:
                    fut.result()
                    if spec_wave2 and spec_cat_resp is not None:
                        spec_cat_finished = True
                        if name_done and _name_match_passed(response):
                            _commit_spec_cat()
                    else:
                        catalogue_done = True
                        clog.step(
                            "stage_c_catalogue_end",
                            pinecone_mode=response.get("pinecone_mode"),
                            categoryname=response.get("categoryname"),
                            subcategoryname=response.get("subcategoryname"),
                            makemodel=response.get("makemodel"),
                            model=response.get("model"),
                            modelid=response.get("modelid"),
                            recommendedcategory=response.get("recommendedcategory"),
                            recommendedsubcategory=response.get("recommendedsubcategory"),
                            recommendedmakemodel=response.get("recommendedmakemodel"),
                            recommendedmodel=response.get("recommendedmodel"),
                        )
                elif fut is cost_future and not cost_done and not spec_cost_finished:
                    fut.result()
                    if spec_wave2 and spec_cost_resp is not None:
                        spec_cost_finished = True
                        if name_done and _name_match_passed(response):
                            _commit_spec_cost()
                    else:
                        cost_done = True
                        clog.step(
                            "stage_d_cost_llm_done",
                            cost_check=response.get("cost_check"),
                            cost_range=response.get("cost_range"),
                            predicted_cost=response.get("predicted_cost"),
                        )

            if phase1_error:
                abandon_speculative = True
                # Still drain zxing if possible so executor can shut down cleanly.
                if not zxing_done and not zxing_timed_out and ctx.fut_zxing is not None:
                    try:
                        codes, z_ms = ctx.fut_zxing.result(
                            timeout=max(0.0, zxing_deadline - time.perf_counter())
                        )
                        _on_zxing(codes, z_ms)
                    except Exception:
                        zxing_timed_out = True
                break

        # Late ZXing completion after timeout: log only; do not overwrite a finished tag verdict.
        if zxing_timed_out and not zxing_done and ctx.fut_zxing is not None:
            try:
                codes, z_ms = ctx.fut_zxing.result(timeout=0.05)
                # If it finished in the grace window, record codes for debug; tag already settled.
                decoded = codes or decoded
                wall_ms = round((time.perf_counter() - t_parallel) * 1000, 2)
                log_zxing_result(
                    logger=clog,
                    timings=timings,
                    decoded=decoded,
                    zxing_ms=z_ms,
                    route_mode=ctx.route_mode,
                    wall_ms=wall_ms,
                    timed_out=True,
                )
                zxing_done = True
                if (
                    run_tag
                    and early_tag is False
                    and tag_done
                    and str(response.get("tagnumbersource") or "") != "decoded"
                ):
                    # Tag already ran with Phase 1 only — keep that result.
                    pass
            except Exception:
                pass

        if phase1_error:
            clog.step("stage_a_generation_end", ok=False, error=phase1_error)
            return False, phase1_error, ctx.text_model, ctx.vision_model

        clog.step(
            "stage_a_generation_end",
            ok=True,
            overlapped=True,
            detectedAsset=response.get("detectedAsset"),
            detected_description=response.get("detected_description"),
            decoded_count=len(decoded or []),
            tagnumbersource=response.get("tagnumbersource"),
            early_tag=early_tag,
            zxing_timed_out=zxing_timed_out or None,
        )
        if run_name or run_tag:
            clog.step(
                "stage_b_matching_end",
                matching_ran=response.get("matching_ran"),
                namedescriptionmatch=response.get("namedescriptionmatch"),
                namedescriptionmatchpercent=response.get("namedescriptionmatchpercent"),
                detectedtagnumbermatch=response.get("detectedtagnumbermatch"),
                detectedtagnumbermatchpercent=response.get("detectedtagnumbermatchpercent"),
                early_tag=early_tag or None,
                name_fail_gate=(
                    run_name and not _name_match_passed(response)
                )
                or None,
                mode="overlapped",
            )

        # Serial number + employee name: joined last, after every other stage has finished.
        apply_field_extraction(
            response=response,
            ctx=ctx,
            phase1=phase1,
            logger=clog,
            timings=tview,
            name_failed=bool(run_name and not _name_match_passed(response)),
            user_tag=user_tag,
        )

        # Category policy needs Pinecone-joined names; ManualReview after policy.
        finalize_cost_after_catalogue(
            response=response,
            user_cost=user_cost,
            customerid=customerid,
            currency=currency,
            request_id=request_id,
            logger=clog,
            ran_llm=bool(run_cost and cost_started),
            declared_names=None if run_catalogue else declared_names,
        )

        return True, None, ctx.text_model, ctx.vision_model
    finally:
        worker.shutdown(wait=not abandon_speculative)
        # If ZXing was given up, do not block the request on a hung decode thread.
        abandon_zxing = bool(zxing_timed_out and not zxing_done)
        ctx.shutdown(wait=not abandon_zxing)
