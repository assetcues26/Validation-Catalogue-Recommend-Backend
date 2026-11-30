"""Overlapped Stage A/B/C/D orchestration.

After blind/route:
  - zxing ∥ unified Phase 1
  - Phase 1 ready → start name match immediately (tag may still wait on zxing)
  - Phase 1 ready → start cost LLM when env + Cost rules say so (overlaps name/tag/catalogue)
  - ZXing clear user-tag match → early tag Y; Phase 1 only fills secondary fields later
  - ZXing miss/empty → full tag after Phase 1 (zxing timeout → Phase 1 tag only)
  - Final name verdict → start Pinecone (tag may still be running)
  - Tag/zxing may run in parallel with name/Pinecone/cost
  - After catalogue + cost LLM: category policy + ManualReview (orchestrator thread)
  - HTTP response waits until all started work finishes (or zxing give-up timeout)

ZXing give-up uses ``gemini_call_timeout_sec()`` (same as Experiment VCR).
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import date
from typing import Any

from additional_asset.core import config
from additional_asset.utils.logging_utils import StepLogger
from additional_asset.utils.token_usage import (
    bind_request_usage as bind_aa_usage,
    get_request_usage as get_aa_usage,
)
from asset_validator.utils.token_usage import (
    bind_request_usage as bind_val_usage,
    get_request_usage as get_val_usage,
)
from validation_catalogue.services.catalogue import run_catalogue_phase
from validation_catalogue.services.cost_check import (
    finalize_cost_after_catalogue,
    run_cost_llm_phase,
)
from validation_catalogue.services.generation import (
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
) -> tuple[bool, str | None, Any, Any]:
    """Run overlapped generation → matching → catalogue → optional cost.

    Returns ``(ok, error, text_model, vision_model)``.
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
    catalogue_done = False
    catalogue_started = False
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
    if not run_cost:
        clog.step(
            "cost_check",
            skipped=True,
            reason="env_off_or_no_cost_input",
        )
        response.setdefault("manual_review", False)
        response.setdefault("manual_review_reasons", [])

    # name + tag + catalogue + cost may all run concurrently after Phase 1.
    worker = ThreadPoolExecutor(max_workers=5)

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
        )

    def _start_name() -> Future:
        _log_matching_start()

        def _work() -> None:
            bind_val_usage(val_usage)
            bind_aa_usage(aa_usage)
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
            )

        return worker.submit(_work)

    def _start_full_tag() -> Future:
        nonlocal tag_started
        tag_started = True
        _log_matching_start()

        def _work() -> None:
            bind_val_usage(val_usage)
            bind_aa_usage(aa_usage)
            run_tag_match(
                response=response,
                phase1=phase1,
                decoded=decoded,
                user_tag_number=user_tag,
                asset_b64=ctx.asset_b64,
                barcode_b64=ctx.barcode_b64,
                asset_orig_b64=ctx.asset_orig_b64,
                barcode_orig_b64=ctx.barcode_orig_b64,
                request_id=request_id,
                logger=clog,
                timings=tview,
            )

        return worker.submit(_work)

    def _start_catalogue() -> Future:
        nonlocal catalogue_started
        catalogue_started = True
        clog.step(
            "stage_c_catalogue_start",
            namedescriptionmatch=response.get("namedescriptionmatch"),
            use_user_identity=str(response.get("namedescriptionmatch") or "").upper() == "Y",
            overlapped=True,
        )

        def _work() -> None:
            bind_aa_usage(aa_usage)
            bind_val_usage(val_usage)
            run_catalogue_phase(
                response=response,
                customerid=customerid,
                categoryid=categoryid,
                assetclassid=assetclassid,
                user_asset_name=user_name,
                user_description=user_desc,
                text_model=ctx.text_model,
                vision_model=ctx.vision_model,
                request_id=request_id,
                logger=clog,
                timings=tview,
            )

        return worker.submit(_work)

    def _start_cost() -> Future:
        nonlocal cost_started
        cost_started = True
        clog.step(
            "stage_d_cost_start",
            overlapped=True,
            has_cost=user_cost is not None,
            has_acquisition_date=acquisition_date is not None,
        )

        def _work() -> None:
            bind_val_usage(val_usage)
            bind_aa_usage(aa_usage)
            run_cost_llm_phase(
                response=response,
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
                timings=tview,
            )

        return worker.submit(_work)

    def _maybe_fill_secondary() -> None:
        nonlocal secondary_filled
        if early_tag and phase1_done and not secondary_filled:
            fill_tag_secondary_from_phase1(response, phase1, logger=clog)
            secondary_filled = True

    def _maybe_start_tag_after_both() -> None:
        nonlocal tag_future
        if not run_tag or tag_started or early_tag or tag_done:
            return
        if phase1_done and (zxing_done or zxing_timed_out):
            tag_future = _start_full_tag()

    def _on_phase1(p1: dict[str, Any], p1_ms: float) -> None:
        nonlocal phase1, phase1_done, phase1_error, name_future, catalogue_future, cost_future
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
            return
        _maybe_fill_secondary()
        if run_name and name_future is None:
            name_future = _start_name()
        _maybe_start_tag_after_both()
        # Cost overlaps name / tag / catalogue (image-only; needs Phase 1 vision context).
        if run_cost and cost_future is None and not cost_started:
            cost_future = _start_cost()
        # No name match → catalogue can start after Phase 1 (tag may still run).
        if not run_name and not catalogue_started:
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
        if run_tag and not tag_started and not early_tag:
            matched = find_clear_decode_tag_match(decoded, user_tag, request_id)
            if matched:
                _log_matching_start()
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
                tag_future = _start_full_tag()
        elif not run_tag and phase1_done:
            from additional_asset.services.tag_merge import merge_tag_fields

            response.update(merge_tag_fields(phase1, decoded))

    try:
        while True:
            wait_set: set[Future] = set()
            if not phase1_done and ctx.fut_phase1 is not None:
                wait_set.add(ctx.fut_phase1)
            if not zxing_done and not zxing_timed_out and ctx.fut_zxing is not None:
                wait_set.add(ctx.fut_zxing)
            if name_future is not None and not name_done:
                wait_set.add(name_future)
            if tag_future is not None and not tag_done:
                wait_set.add(tag_future)
            if catalogue_future is not None and not catalogue_done:
                wait_set.add(catalogue_future)
            if cost_future is not None and not cost_done:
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
                # Kick any deferred starts then re-check.
                _maybe_start_tag_after_both()
                if name_done and not catalogue_started and phase1_done and not phase1_error:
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
            # After Phase 1, do not block tag forever on hung ZXing.
            if (
                phase1_done
                and not zxing_done
                and not zxing_timed_out
                and run_tag
                and not tag_started
                and not early_tag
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
                if fut is ctx.fut_phase1 and not phase1_done:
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
                    clog.step(
                        "stage_b_name_done",
                        namedescriptionmatch=response.get("namedescriptionmatch"),
                        namedescriptionmatchpercent=response.get("namedescriptionmatchpercent"),
                    )
                    if not catalogue_started and not phase1_error:
                        catalogue_future = _start_catalogue()
                elif fut is tag_future and not tag_done:
                    fut.result()
                    tag_done = True
                    clog.step(
                        "stage_b_tag_done",
                        detectedtagnumbermatch=response.get("detectedtagnumbermatch"),
                        detectedtagnumbermatchpercent=response.get(
                            "detectedtagnumbermatchpercent"
                        ),
                    )
                elif fut is catalogue_future and not catalogue_done:
                    fut.result()
                    catalogue_done = True
                    clog.step(
                        "stage_c_catalogue_end",
                        pinecone_mode=response.get("pinecone_mode"),
                        categoryname=response.get("categoryname"),
                        subcategoryname=response.get("subcategoryname"),
                        makemodel=response.get("makemodel"),
                        recommendedcategory=response.get("recommendedcategory"),
                        recommendedsubcategory=response.get("recommendedsubcategory"),
                        recommendedmakemodel=response.get("recommendedmakemodel"),
                    )
                elif fut is cost_future and not cost_done:
                    fut.result()
                    cost_done = True
                    clog.step(
                        "stage_d_cost_llm_done",
                        cost_check=response.get("cost_check"),
                        cost_range=response.get("cost_range"),
                        predicted_cost=response.get("predicted_cost"),
                    )

            if phase1_error:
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
                mode="overlapped",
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
        )

        return True, None, ctx.text_model, ctx.vision_model
    finally:
        worker.shutdown(wait=True)
        # If ZXing was given up, do not block the request on a hung decode thread.
        abandon_zxing = bool(zxing_timed_out and not zxing_done)
        ctx.shutdown(wait=not abandon_zxing)
