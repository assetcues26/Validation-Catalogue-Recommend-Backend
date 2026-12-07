"""Pinecone master-data lookup (ported/simplified from main)."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from additional_asset.core import config
from additional_asset.services.gemini_client import generate_embedding

_index = None
_index_lock = threading.Lock()


def _metadata_id(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        number = float(str(value).strip())
    except ValueError:
        return None
    return int(number) if number.is_integer() else None


def _scope_filter(customer_id, asset_class_id, category_id) -> dict:
    """Always filter by customerid; add category/asset-class only when the caller provides them."""
    clauses = [{"customerid": {"$eq": customer_id}}]
    if config.PINECONE_ASSET_CLASS_SCOPE_ENABLED and asset_class_id is not None:
        clauses.append({"assetclassid": {"$eq": asset_class_id}})
    if category_id is not None:
        clauses.append({"categoryid": {"$eq": category_id}})
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def get_pinecone_index():
    global _index
    if _index is not None:
        return _index
    with _index_lock:
        if _index is not None:
            return _index
        api_key = os.getenv("PINECONE_API_KEY", "").strip()
        name = config.pinecone_index_name()
        if not api_key or not name:
            raise ValueError("PINECONE_API_KEY and PINECONE_INDEX_NAME are required for lookup")
        from pinecone import Pinecone

        pc = Pinecone(api_key=api_key)
        _index = pc.Index(name)
        return _index


def query_pinecone_masterdata(
    search_text: str,
    customer_id: int,
    category_id: int | None = None,
    *,
    asset_class_id: int | None = None,
    top_k: int | None = None,
    request_id: str = "",
) -> tuple[list[dict[str, Any]], float, float]:
    """Return (candidates, embed_ms, query_ms).

    CategoryId / AssetClassId are optional filters. When absent, search runs with
    customerid scope only (plus any ID the caller did provide).
    """
    embed_ms = 0.0
    query_ms = 0.0
    if not search_text.strip():
        return [], embed_ms, query_ms

    t0 = time.perf_counter()
    embedding = generate_embedding(search_text, request_id)
    embed_ms = (time.perf_counter() - t0) * 1000
    if not embedding:
        return [], embed_ms, query_ms

    try:
        metadata_filter = _scope_filter(customer_id, asset_class_id, category_id)
        index = get_pinecone_index()
        t1 = time.perf_counter()
        results = index.query(
            vector=embedding,
            top_k=top_k or config.pinecone_top_k(),
            filter=metadata_filter,
            include_metadata=True,
            _request_timeout=config.pinecone_timeout_sec(),  # the SDK sets none by default
        )
        query_ms = (time.perf_counter() - t1) * 1000
        matches = results.get("matches", []) if isinstance(results, dict) else getattr(results, "matches", [])
        candidates: list[dict] = []
        out_of_tenant = 0
        for match in matches or []:
            if isinstance(match, dict):
                meta = dict(match.get("metadata") or {})
                meta["_score"] = match.get("score", 0)
            else:
                meta = dict(getattr(match, "metadata", None) or {})
                meta["_score"] = getattr(match, "score", 0)
            # Tenant isolation: a row that does not carry THIS customer's id (another customer's,
            # or none at all) cannot be shown to belong to the caller, so it is never returned.
            row_customer = _metadata_id(meta.get("customerid"))
            if row_customer != customer_id:
                out_of_tenant += 1
                continue
            if category_id is not None:
                row_cat = _metadata_id(meta.get("categoryid"))
                if row_cat is not None and row_cat != category_id:
                    continue
            if asset_class_id is not None and config.PINECONE_ASSET_CLASS_SCOPE_ENABLED:
                row_class = _metadata_id(meta.get("assetclassid"))
                if row_class is not None and row_class != asset_class_id:
                    continue
            candidates.append(meta)
        if out_of_tenant:
            logging.warning(
                "[%s] Pinecone returned %s row(s) without customerid %s; dropped",
                request_id,
                out_of_tenant,
                customer_id,
            )
        logging.info(
            "[%s] Pinecone query: %s candidates in %.0fms (embed %.0fms)",
            request_id,
            len(candidates),
            query_ms,
            embed_ms,
        )
        return candidates, embed_ms, query_ms
    except Exception as e:
        logging.error("[%s] Pinecone query failed: %s", request_id, e)
        return [], embed_ms, query_ms


_BLANK_MAKEMODEL = frozenset({"", "na", "n/a", "null", "none", "-", "nil", "unknown"})


def _norm_pinecone_value(value) -> str:
    return str(value or "").strip().casefold()


def clear_top1_selection(candidates: list[dict]) -> dict | None:
    """If rank-1 is unambiguously ahead, build a selection dict without an LLM call.

    Gated by callers via ``pinecone_select_skip_if_clear()``. Used for R&D latency
    profiles; production keeps the selection LLM unless that flag is enabled.
    """
    if not candidates:
        return None
    ranked = sorted(candidates, key=lambda c: float(c.get("_score") or 0), reverse=True)
    top = ranked[0]
    s0 = float(top.get("_score") or 0)
    s1 = float(ranked[1].get("_score") or 0) if len(ranked) > 1 else 0.0
    if s0 < config.pinecone_select_clear_min_score():
        return None
    if len(ranked) > 1 and (s0 - s1) < config.pinecone_select_clear_margin():
        return None
    model = top.get("model")
    if makemodel_is_blank(model):
        model = None
    return {
        "recommendedcategory": top.get("category") or top.get("categoryname"),
        "recommendedsubcategory": top.get("subcategory"),
        "recommendedmakemodel": top.get("makemodel") or top.get("makemodelname"),
        "recommendedmodel": model,
        "recommendation_confidence": max(50, min(95, int(round(s0 * 100)))),
        "selection_reasoning": (
            f"clear top-1 (score={s0:.4f}, margin={s0 - s1:.4f}); select LLM skipped"
        ),
    }


def makemodel_is_blank(value) -> bool:
    """True when selection intentionally omitted makemodel (null / NA / empty)."""
    return _norm_pinecone_value(value) in _BLANK_MAKEMODEL


def _model_display_value(value) -> str | None:
    """Return trimmed model text, or None when blank / NA-like."""
    if makemodel_is_blank(value):
        return None
    text = str(value).strip()
    return text or None


def candidate_for_pick(candidates: list[dict], selection: dict) -> dict | None:
    """Resolve the LLM pick to a candidate row.

    - Subcategory + concrete makemodel (+ optional model) → exact row only
      (no wrong-brand fallback). When recommendedmodel is set, prefer the row
      that also matches model; otherwise keep first sub+makemodel match.
    - Subcategory + blank/null makemodel → first row with that subcategory (ids for
      subcategory only; caller must clear makemodel / model fields).
    """
    if not candidates or not selection:
        return None

    sub = _norm_pinecone_value(selection.get("recommendedsubcategory"))
    makemodel = _norm_pinecone_value(selection.get("recommendedmakemodel"))
    model = _norm_pinecone_value(selection.get("recommendedmodel"))
    if not sub and not makemodel:
        return None

    if makemodel and makemodel not in _BLANK_MAKEMODEL:
        model_blank = model in _BLANK_MAKEMODEL
        if not model_blank:
            for candidate in candidates:
                if (
                    _norm_pinecone_value(candidate.get("subcategory")) == sub
                    and _norm_pinecone_value(
                        candidate.get("makemodel") or candidate.get("makemodelname")
                    )
                    == makemodel
                    and _norm_pinecone_value(candidate.get("model")) == model
                ):
                    return candidate
        for candidate in candidates:
            if (
                _norm_pinecone_value(candidate.get("subcategory")) == sub
                and _norm_pinecone_value(candidate.get("makemodel") or candidate.get("makemodelname"))
                == makemodel
            ):
                return candidate
        # Do NOT fall back to another brand's row when makemodel was specified.
        return None

    # Intentional null/NA makemodel: resolve subcategory id from any matching sub row.
    if sub:
        for candidate in candidates:
            if _norm_pinecone_value(candidate.get("subcategory")) == sub:
                return candidate
    return None


def ids_from_candidate(
    candidate: dict | None,
    *,
    clear_makemodel: bool = False,
) -> dict[str, Any]:
    if not candidate:
        return {
            "assetclassname": None,
            "assetclassid": None,
            "categoryname": None,
            "categoryid": None,
            "subcategoryname": None,
            "subcategoryid": None,
            "makemodel": None,
            "makemodelid": None,
            "model": None,
            "modelid": None,
        }
    model = _model_display_value(candidate.get("model"))
    ids = {
        "assetclassname": candidate.get("assetclass") or candidate.get("assetclassname"),
        "assetclassid": _metadata_id(candidate.get("assetclassid")),
        "categoryname": candidate.get("category") or candidate.get("categoryname"),
        "categoryid": _metadata_id(candidate.get("categoryid")),
        "subcategoryname": candidate.get("subcategory") or candidate.get("subcategoryname"),
        "subcategoryid": _metadata_id(candidate.get("subcategoryid")),
        "makemodel": candidate.get("makemodel") or candidate.get("makemodelname"),
        "makemodelid": _metadata_id(candidate.get("makemodelid")),
        "model": model,
        # Pair with model text only — never orphan an id when model is blank.
        "modelid": _metadata_id(candidate.get("modelid")) if model is not None else None,
    }
    if clear_makemodel:
        ids["makemodel"] = None
        ids["makemodelid"] = None
        ids["model"] = None
        ids["modelid"] = None
    return ids
