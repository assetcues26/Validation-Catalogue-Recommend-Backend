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


def speculative_wave2_enabled() -> bool:
    """Start Cost + Catalogue + Tag alongside Name match in Wave 2; post-filter to N/A if Name != Y."""
    return _bool("SPECULATIVE_WAVE2_ENABLED", "true")


def speculative_pinecone_wave1_enabled() -> bool:
    """Pre-query Pinecone during Wave 1 from user AssetName/Description when present."""
    return _bool("SPECULATIVE_PINECONE_WAVE1_ENABLED", "false")


def wave1_name_match_enabled() -> bool:
    """Run Name/Description vision LLM in Wave 1 alongside Phase 1, then settle against Phase 1."""
    return _bool("WAVE1_NAME_MATCH_ENABLED", "true")


def gemini_explicit_cache_enabled() -> bool:
    """Pre-create Gemini Explicit CachedContent for hoisted static prompt prefixes."""
    return _bool("GEMINI_EXPLICIT_CACHE_ENABLED", "true")


def separate_field_extraction_enabled() -> bool:
    """Where SuggestedSerialNo / SuggestedUserName are read from the photos.

    False (default): the rules are appended to the Phase 1 prompt (no extra call).
    True: one small extra Gemini call with both photos, run in parallel with the main
    work; the Phase 1 prompt is left exactly as before.
    """
    return _bool("SEPARATE_FIELD_EXTRACTION_ENABLED", "false")


def llm_extraction_msg_enabled() -> bool:
    """Who writes the "please verify" msg for the serial / employee name.

    False (default): fixed sentences written by code; the prompt is unchanged.
    True: Gemini also returns a short extraction_note (max 20 words) that is used as msg.
    Code still decides whether a msg appears at all, and falls back to the fixed
    sentences when the note is unusable. The "could not be read" failure msg stays fixed.
    """
    return _bool("LLM_EXTRACTION_MSG_ENABLED", "false")


def phase1_stream_early_wave2_enabled() -> bool:
    """Stream Phase 1 JSON and trigger Wave-2 Cost + Catalogue as soon as identity keys arrive."""
    return _bool("PHASE1_STREAM_EARLY_WAVE2_ENABLED", "true")

