"""Unified LLM entry point: every validator consumer imports its LLM calls from here.

LLM_PROVIDER selects the API: gemini (default) or openai. The older GEMINI_USE=false still
selects OpenAI. Both providers go through gemini_service.call_gemini_with_retry, which sends each
attempt to the chosen provider (OpenAI requests: additional_asset/services/openai_client.py). So
the call caps, the circuit breaker, JSON recovery and token accounting work the same for both.
Embeddings stay on Gemini either way (pinecone_service).

The former gpt_service.py is gone (REVIEW.md, LLM providers): it serialised every OpenAI call
behind one process-wide lock, with a 2 s gap between calls and a 3 s pause after each image call.
"""

from asset_validator.core.config import use_gemini


def call_llm_with_retry(
    model,
    prompt: str,
    images=None,
    max_tokens: int | None = None,
    retries: int | None = None,
    response_mime_type: str | None = None,
    usage_label: str | None = None,
    retry_prompt_suffix: str | None = None,
    model_fallback: bool = True,
) -> dict:
    """Call the active provider.

    Return contract (both providers):
      - Success: dict with parsed JSON fields
      - Failure: dict with {"error": "..."}

    ``retry_prompt_suffix`` is added to the prompt for retries that follow a reply which was not
    valid JSON — see call_gemini_with_retry.
    """
    from asset_validator.services.gemini_service import call_gemini_with_retry

    return call_gemini_with_retry(
        model, prompt, images, max_tokens, retries, response_mime_type, usage_label,
        retry_prompt_suffix=retry_prompt_suffix,
        model_fallback=model_fallback,
    )


def get_shared_models():
    """Return (vision_model, text_model) for the active provider."""
    from asset_validator.services.gemini_service import get_shared_models as _gsm

    return _gsm()


def warmup_models() -> None:
    """Check the active provider's configuration (key and model)."""
    from asset_validator.services.gemini_service import warmup_models as _wm

    _wm()


def is_models_warmed() -> bool:
    from asset_validator.services.gemini_service import is_models_warmed as _im

    return _im()


def get_api_usage_tracker() -> dict:
    """Per-process call counters (shared by both providers)."""
    from asset_validator.services.gemini_service import api_usage_tracker

    return api_usage_tracker


def get_active_provider_name() -> str:
    """Return 'gemini' or 'openai' (the API response's llm_provider value) for logging and headers."""
    return "gemini" if use_gemini() else "openai"
