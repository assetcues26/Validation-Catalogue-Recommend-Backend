"""Environment configuration for the shared additional_asset package.

One package, two services (REVIEW.md R-011). Settings whose defaults differed between the two
former copies follow ``profile()``: "vcr" (validation-catalogue-recommend) or "aa"
(additional-asset). Each service sets ASSET_AI_PROFILE before importing this package, so it
keeps its exact previous behaviour; an env var always overrides the profile default.
"""

from __future__ import annotations

import os


def _bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        return int(raw)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, str(default)).strip()
    try:
        return float(raw)
    except ValueError:
        return default


# --- Which service is running this package ---
def profile() -> str:
    """"vcr" or "aa" (default). Set via ASSET_AI_PROFILE by the gateway launcher and main.py."""
    value = os.getenv("ASSET_AI_PROFILE", "aa").strip().lower()
    return "vcr" if value in ("vcr", "validation", "validation-catalogue-recommend") else "aa"


def is_vcr() -> bool:
    return profile() == "vcr"


# --- LLM provider: which API answers the text and vision calls ---
def llm_provider() -> str:
    """"gemini" (default) or "openai", from LLM_PROVIDER.

    Unset, the older switch still works: GEMINI_USE=false selects OpenAI.
    Embeddings always stay on Gemini: the Pinecone vectors were built with gemini-embedding-001,
    and a query vector must come from the same model. So GEMINI_API_KEY is still required while
    INCLUDE_PINECONE_LOOKUP is on. An unknown value falls back to Gemini; the gateway's startup
    check reports it as an error.
    """
    raw = os.getenv("LLM_PROVIDER", "").strip().lower()
    if raw:
        return "openai" if raw in ("openai", "gpt") else "gemini"
    return "gemini" if _bool("GEMINI_USE", "true") else "openai"


def llm_provider_label() -> str:
    """The value API responses carry in llm_provider: "gemini" or "openai", in both services."""
    return llm_provider()


def llm_model_name() -> str:
    """The active provider's main (vision) model."""
    return openai_model_name() if llm_provider() == "openai" else gemini_model_name()


def llm_text_model_name() -> str:
    """The active provider's model for text-only calls."""
    return openai_text_model_name() if llm_provider() == "openai" else gemini_text_model_name()


# --- Models (both fields kept; AA uses the same Flash Lite id for both) ---
def gemini_model_name() -> str:
    return os.getenv("GEMINI_MODEL_NAME", "gemini-3.5-flash-lite").strip()


def gemini_text_model_name() -> str:
    return os.getenv("GEMINI_TEXT_MODEL_NAME", "gemini-3.5-flash-lite").strip() or gemini_model_name()


def use_gemini() -> bool:
    """True when Gemini answers the LLM calls (llm_provider)."""
    return llm_provider() == "gemini"


# --- OpenAI (used when LLM_PROVIDER=openai) ---
def openai_api_key() -> str:
    return os.getenv("OPENAI_API_KEY", "").strip()


def openai_base_url() -> str:
    """Empty: api.openai.com. Azure OpenAI: https://<resource>.openai.azure.com/openai/v1/ (key in
    OPENAI_API_KEY). Any server that speaks the Chat Completions API also works."""
    return os.getenv("OPENAI_BASE_URL", "").strip()


def openai_model_name() -> str:
    """Main (vision) model; no default, so a deployment always names its own.

    GPT_MODEL_NAME, the validator's older setting, is accepted too.
    """
    return (os.getenv("OPENAI_MODEL_NAME", "").strip() or os.getenv("GPT_MODEL_NAME", "")).strip()


def openai_text_model_name() -> str:
    """Model for text-only calls; unset: the main model."""
    return os.getenv("OPENAI_TEXT_MODEL_NAME", "").strip() or openai_model_name()


def openai_reasoning_effort() -> str:
    """reasoning_effort sent to reasoning models (none, minimal, low, medium, high).

    Empty: the model's own default. A model that rejects the parameter gets calls without it.
    """
    raw = os.getenv("OPENAI_REASONING_EFFORT", "").strip().lower()
    return "" if raw == "default" else raw


def openai_image_detail() -> str:
    """Image detail: high (default: tags and serial numbers are small text), low, auto or original.

    GPT_IMAGE_DETAIL, the validator's older setting, is accepted too.
    """
    raw = (os.getenv("OPENAI_IMAGE_DETAIL", "").strip() or os.getenv("GPT_IMAGE_DETAIL", "")).strip().lower()
    return raw if raw in ("auto", "low", "high", "original") else "high"


def openai_extra_output_tokens() -> int:
    """Added to every call's output cap for OpenAI (default 1000).

    The caps were sized for Gemini's replies. A reasoning model's thinking counts against the cap,
    and without this room a short cap can be used up before the reply is written.
    """
    return max(0, _int("OPENAI_EXTRA_OUTPUT_TOKENS", 1000))


def openai_call_timeout_sec() -> float:
    """Per-call timeout for OpenAI. Unset: same as GEMINI_CALL_TIMEOUT_SEC (VCR 10 s, AA 30 s). 0: none."""
    if os.getenv("OPENAI_CALL_TIMEOUT_SEC", "").strip():
        return max(0.0, _float("OPENAI_CALL_TIMEOUT_SEC", 30.0))
    return gemini_call_timeout_sec()


def openai_service_tier() -> str:
    """service_tier for every OpenAI call (fast, priority, ultrafast, flex, default, auto, scale).

    Empty: not sent (the project's default tier). A model or project that rejects the value gets its
    calls without it, with one warning; a reply served on another tier is logged once. ultrafast is
    served only by the Responses API (see openai_api) and only to projects given access.
    """
    return os.getenv("OPENAI_SERVICE_TIER", "").strip().lower()


def openai_api() -> str:
    """Which OpenAI API the calls use: "chat" (Chat Completions) or "responses" (the Responses API).

    OPENAI_API=chat|responses picks one; unset or "auto": the Responses API when OPENAI_SERVICE_TIER
    is ultrafast (that tier exists only there), Chat Completions otherwise. Both send the same
    prompt, images, JSON mode, cap, tier and cache settings. OpenAI-compatible servers
    (OPENAI_BASE_URL) usually speak only Chat Completions.
    """
    raw = os.getenv("OPENAI_API", "").strip().lower()
    if raw in ("chat", "responses"):
        return raw
    return "responses" if openai_service_tier() == "ultrafast" else "chat"


def openai_prompt_cache_key() -> bool:
    """Send prompt_cache_key "<profile>-<call label>" (default on): calls of one kind are routed
    together, which raises OpenAI's cache hit rate for their shared prompt prefix."""
    return _bool("OPENAI_PROMPT_CACHE_KEY", "true")


def openai_prompt_cache_retention() -> str:
    """prompt_cache_retention: "in_memory" or "24h". Empty: not sent (the API default)."""
    raw = os.getenv("OPENAI_PROMPT_CACHE_RETENTION", "").strip().lower()
    return raw if raw in ("in_memory", "24h") else ""


def openai_cache_breakpoints() -> bool:
    """Mark the end of the static part of the long hoisted prompts (VCR's name match and cost check,
    the ones Gemini caches explicitly) as an explicit OpenAI cache breakpoint (default on)."""
    return _bool("OPENAI_CACHE_BREAKPOINTS", "true")


def gemini_call_timeout_sec() -> float:
    if is_vcr():  # VCR: 10 s default with a 10 s floor (0 disables timeouts)
        val = _float("GEMINI_CALL_TIMEOUT_SEC", 10.0)
        return max(val, 10.0) if val > 0 else 0.0
    return _float("GEMINI_CALL_TIMEOUT_SEC", 30.0)


def gemini_max_output_tokens() -> int:
    return _int("GEMINI_MAX_OUTPUT_TOKENS", 2000)


def gemini_default_output_tokens() -> int:
    return _int("GEMINI_DEFAULT_OUTPUT_TOKENS", 500)


def gemini_thinking_level() -> str:
    """ThinkingLevel name (MINIMAL, LOW, MEDIUM, HIGH); "" keeps the SDK default.

    Profile default: VCR "MINIMAL" (its latency work); AA "DEFAULT" (AA never set a thinking
    level; changing it changes model output, so evaluate before switching AA).
    """
    raw = os.getenv("GEMINI_THINKING_LEVEL", "MINIMAL" if is_vcr() else "DEFAULT").strip().upper()
    return "" if raw in ("DEFAULT", "NONE", "OFF", "0", "FALSE") else raw


def gemini_media_resolution() -> str:
    """Optional MediaResolution short name (LOW, MEDIUM, HIGH). Empty keeps SDK default."""
    return os.getenv("GEMINI_MEDIA_RESOLUTION", "").strip().upper()


def gemini_explicit_cache_enabled() -> bool:
    """Explicit prompt caching for hoisted prompts. Profile default: VCR on, AA off."""
    return _bool("GEMINI_EXPLICIT_CACHE_ENABLED", "true" if is_vcr() else "false")


def gemini_sdk_single_attempt() -> bool:
    """Disable the SDK's own HTTP retries (the app retries). Profile default: VCR on, AA off."""
    return _bool("GEMINI_SDK_SINGLE_ATTEMPT", "true" if is_vcr() else "false")


def gemini_capacity_backoff() -> bool:
    """Longer backoff after 503/429 (up to 12 s). Profile default: VCR on, AA off."""
    return _bool("GEMINI_CAPACITY_BACKOFF", "true" if is_vcr() else "false")


def max_retries() -> int:
    return _int("GEMINI_MAX_RETRIES", 3)


# --- Images ---
def asset_image_max_edge() -> int:
    return _int("ASSET_IMAGE_MAX_EDGE", 1024 if is_vcr() else 896)


def barcode_image_max_edge() -> int:
    return _int("BARCODE_IMAGE_MAX_EDGE", 1024 if is_vcr() else 768)


def image_jpeg_quality() -> int:
    return _int("IMAGE_JPEG_QUALITY", 82 if is_vcr() else 80)


def image_jpeg_optimize() -> bool:
    """JPEG optimize pass on the prepared images. Profile default: AA on, VCR off."""
    return _bool("IMAGE_JPEG_OPTIMIZE", "false" if is_vcr() else "true")


def blank_image_gate_enabled() -> bool:
    """Pixel gate. When false, images go straight to blind view."""
    return _bool("BLANK_IMAGE_GATE_ENABLED", "true")


BLANK_IMAGE_DARK_LEVEL = _int("BLANK_IMAGE_DARK_LEVEL", 16)
BLANK_IMAGE_FLAT_TOLERANCE = _int("BLANK_IMAGE_FLAT_TOLERANCE", 8)
BLANK_IMAGE_DARK_FRACTION = _float("BLANK_IMAGE_DARK_FRACTION", 0.85)
BLANK_IMAGE_FLAT_FRACTION = _float("BLANK_IMAGE_FLAT_FRACTION", 0.95)


def barcode_decode_budget_sec() -> float:
    """Time budget for the ZXing decode of one request (REVIEW.md R-009); VCR uses the same setting."""
    return _float("BARCODE_DECODE_BUDGET_SEC", 2.2)


# --- Transport ---
def accept_multipart() -> bool:
    return _bool("ADDITIONAL_ASSET_ACCEPT_MULTIPART", "true")


def accept_json() -> bool:
    return _bool("ADDITIONAL_ASSET_ACCEPT_JSON", "true")


# --- Logging ---
def log_candidates() -> bool:
    return _bool("ADDITIONAL_ASSET_LOG_CANDIDATES", "true")


def log_level() -> str:
    return os.getenv("LOG_LEVEL", "INFO").strip().upper()


def debug_log_to_file() -> bool:
    """When true, mirror StepLogger lines to debug/<request_id>.jsonl."""
    return _bool("DEBUG_LOG_TO_FILE", "true")


def debug_log_dir() -> str:
    return os.getenv("DEBUG_LOG_DIR", "debug").strip() or "debug"


# --- Prompts ---
def prompt_hot_reload() -> bool:
    return _bool("PROMPT_HOT_RELOAD", "false")


def prompt_cache_hoist() -> bool:
    return _bool("PROMPT_CACHE_HOIST", "true")


def phase1_content_route_enabled() -> bool:
    """When true: skip blind-view Gemini calls; Phase 1 does content-based dual-image routing.

    VCR: follows VCR_CONTENT_ROUTE_ENABLED (on when unset), so legacy deployments that copied
    PHASE1_CONTENT_ROUTE_ENABLED=false still route by content. AA: PHASE1_CONTENT_ROUTE_ENABLED
    (off by default); when off, the legacy path applies (see blind_view_enabled).
    """
    if is_vcr():
        if "VCR_CONTENT_ROUTE_ENABLED" in os.environ:
            return _bool("VCR_CONTENT_ROUTE_ENABLED", "true")
        return True
    return _bool("PHASE1_CONTENT_ROUTE_ENABLED", "false")


def blind_view_enabled() -> bool:
    """Legacy path only. When false: skip blind-view Gemini calls; use upload slot order.

    VCR: never with content routing, otherwise BLIND_VIEW_ENABLED (off by default).
    AA: BLIND_VIEW_ENABLED (on by default); ignored when content routing is on.
    """
    if is_vcr():
        if phase1_content_route_enabled():
            return False
        return _bool("BLIND_VIEW_ENABLED", "false")
    return _bool("BLIND_VIEW_ENABLED", "true")


# --- Serial number + employee name extraction ---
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


# --- Condition / phase2 ---
def condition_detail_level() -> str:
    return os.getenv("CONDITION_DETAIL_LEVEL", "minimal").strip().lower() or "minimal"


def phase2_image_analysis_max_chars() -> int:
    return _int("PHASE2_IMAGE_ANALYSIS_MAX_CHARS", 350)


# --- Cost recommendation (parallel with Pinecone after Phase 1; default off) ---
def cost_recommendation_enabled() -> bool:
    """When true: text-only cost LLM after Phase 1, overlapped with Pinecone.

    When false (default): no cost call; cost response fields stay null.
    Does not change Phase 1 / tag / Pinecone behaviour.
    """
    return _bool("COST_RECOMMENDATION_ENABLED", "false")


def cost_currency() -> str:
    return (os.getenv("COST_CURRENCY", "INR").strip().upper() or "INR")


def cost_market() -> str:
    return (os.getenv("COST_MARKET", "India").strip() or "India")


def cost_call_max_tokens() -> int:
    """Dedicated cost call budget (validation docs §7.6 uses 1400)."""
    return _int("COST_CALL_MAX_TOKENS", 1400)


# --- Pinecone ---
def include_pinecone_lookup() -> bool:
    return _bool("INCLUDE_PINECONE_LOOKUP", "true")


def pinecone_top_k() -> int:
    """Dynamic so R&D profiles can change TOP_K without code edits (restart still required)."""
    return _int("PINECONE_TOP_K", 10)


# Kept for import compatibility; prefer pinecone_top_k() in new code.
PINECONE_TOP_K = pinecone_top_k()
PINECONE_ASSET_CLASS_SCOPE_ENABLED = _bool("PINECONE_ASSET_CLASS_SCOPE_ENABLED", "true")
# Legacy env key retained for settings compatibility. CategoryId is optional;
# when absent, Pinecone searches with customerid (+ optional AssetClassId) only.
PINECONE_CATEGORY_SCOPE_ENABLED = _bool("PINECONE_CATEGORY_SCOPE_ENABLED", "true")


def pinecone_select_skip_if_clear() -> bool:
    """R&D / latency: skip selection LLM when top-1 score is clearly ahead.

    Default off — production keeps the selection LLM. Enable only on rnd profiles.
    """
    return _bool("PINECONE_SELECT_SKIP_IF_CLEAR", "false")


def pinecone_select_clear_min_score() -> float:
    return _float("PINECONE_SELECT_CLEAR_MIN_SCORE", 0.62)


def pinecone_select_clear_margin() -> float:
    """Minimum score gap between rank-1 and rank-2 to treat top-1 as unambiguous."""
    return _float("PINECONE_SELECT_CLEAR_MARGIN", 0.03)


def embedding_model_name() -> str:
    return os.getenv("EMBEDDING_MODEL_NAME", "gemini-embedding-001").strip()


def embedding_dimension() -> int:
    # Must equal the Pinecone index dimension; master-data-vectors is 1536 (cosine).
    return _int("EMBEDDING_DIMENSION", 1536)


def embedding_timeout_sec() -> float:
    """Timeout for the embedding call (google-genai sets none by default)."""
    return _float("EMBEDDING_TIMEOUT_SEC", 6.0)


def pinecone_timeout_sec() -> float:
    """Timeout for the Pinecone query (the SDK sets none by default)."""
    return _float("PINECONE_TIMEOUT_SEC", 6.0)


def max_image_pixels() -> int:
    """Largest accepted image (width x height). Bigger uploads are refused before any pixel is decoded."""
    return _int("MAX_IMAGE_PIXELS", 50_000_000)


def pinecone_index_name() -> str:
    return os.getenv("PINECONE_INDEX_NAME", "").strip()


# Per-process Gemini CALL caps (cost protection; every retry counts). 500/min, and the hour/day
# caps scaled to match (500 x 60, x 24). Set them to the Google project's real quota.
API_LIMITS = {
    "MAX_CALLS_PER_DAY": _int("GEMINI_MAX_CALLS_PER_DAY", 720_000),
    "MAX_CALLS_PER_HOUR": _int("GEMINI_MAX_CALLS_PER_HOUR", 30_000),
    "MAX_CALLS_PER_MINUTE": _int("GEMINI_MAX_CALLS_PER_MINUTE", 500),
    "MAX_RETRIES": max_retries(),
    "CIRCUIT_BREAKER_THRESHOLD": 8,
    "CIRCUIT_BREAKER_TIMEOUT": 60,
}

MAX_PROMPT_LENGTH = _int("MAX_PROMPT_LENGTH", 200_000)
MAX_JSON_LENGTH = _int("MAX_JSON_LENGTH", 100_000)
