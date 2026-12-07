"""LLM calls for the validator, with cost protection and retry logic.

The name is historical. call_gemini_with_retry sends each attempt to Gemini or, with
LLM_PROVIDER=openai, to OpenAI (additional_asset/services/openai_client.py). The call caps,
circuit breaker, JSON recovery and token accounting around the attempt are the same for both.
get_genai_client is always Gemini, because the embeddings (pinecone_service) stay on Gemini.
"""

import base64
import json
import logging
import os
import re
import threading
import time
from datetime import datetime

from google import genai
from google.genai import types

from asset_validator.core.config import (
    API_LIMITS,
    JSON_FALLBACK_ENABLED,
    JSON_FALLBACK_TIME_BUDGET_SEC,
    JSON_RECOVERY_LABELS,
    JSON_RETRY_NOTE_ENABLED,
    TEXT_CALL_USAGE_LABELS,
    effective_gemini_call_timeout_sec,
    MAX_JSON_LENGTH,
    MAX_PROMPT_LENGTH,
    clamp_output_tokens,
    json_fallback_model,
    text_model_name,
    use_gemini,
)
from asset_validator.core.constants import DANGEROUS_RESPONSE_KEYS
from asset_validator.prompts.loader import load_prompt
from asset_validator.utils.token_usage import extract_gemini_usage, record_usage

try:
    import psutil
    MEMORY_MONITORING = True
except ImportError:
    MEMORY_MONITORING = False

api_usage_tracker = {
    "daily_calls": 0,
    "hourly_calls": 0,
    "minute_calls": 0,
    "last_reset_day": None,
    "last_reset_hour": None,
    "last_reset_minute": None,
    "lock": threading.Lock(),
}

circuit_breaker = {
    "failure_count": 0,
    "last_failure_time": 0,
    "is_open": False,
    "probe_in_flight": False,  # half-open: one call is testing whether Gemini is back
    "lock": threading.Lock(),
}

_client = None
_model_name = None
_model_lock = threading.Lock()
_client_lock = threading.Lock()
_configured = False


def _ensure_configured() -> None:
    global _configured, _client, _model_name
    if not _configured:
        if not use_gemini():
            # LLM_PROVIDER=openai: ValueError when OPENAI_API_KEY / OPENAI_MODEL_NAME is unset,
            # just as the Gemini path below raises for its key and model.
            from additional_asset.services import openai_client

            _model_name = openai_client.ensure_configured()
            _configured = True
            return
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise ValueError("GEMINI_API_KEY environment variable not set.")
        model_name = os.getenv("GEMINI_MODEL_NAME")
        if not model_name:
            raise ValueError("GEMINI_MODEL_NAME environment variable not set.")
        try:
            from additional_asset.services.gemini_client import get_genai_client as _get_aa_client

            _client = _get_aa_client()
        except Exception:
            _client = genai.Client(api_key=api_key)
        _model_name = model_name
        _configured = True


def get_genai_client():
    """The Gemini client. With LLM_PROVIDER=openai it serves the embeddings only."""
    global _client
    if use_gemini():
        _ensure_configured()
        return _client
    if _client is None:
        with _client_lock:
            if _client is None:
                from additional_asset.services.gemini_client import get_genai_client as _get_aa_client

                _client = _get_aa_client()  # ValueError when GEMINI_API_KEY is unset
    return _client


def check_api_limits() -> None:
    with api_usage_tracker["lock"]:
        now = datetime.now()
        if api_usage_tracker["last_reset_day"] is None:
            api_usage_tracker["last_reset_day"] = now.day
            api_usage_tracker["last_reset_hour"] = now.hour
            api_usage_tracker["last_reset_minute"] = now.minute
        if now.day != api_usage_tracker["last_reset_day"]:
            api_usage_tracker["daily_calls"] = 0
            api_usage_tracker["last_reset_day"] = now.day
        if now.hour != api_usage_tracker["last_reset_hour"]:
            api_usage_tracker["hourly_calls"] = 0
            api_usage_tracker["last_reset_hour"] = now.hour
        if now.minute != api_usage_tracker["last_reset_minute"]:
            api_usage_tracker["minute_calls"] = 0
            api_usage_tracker["last_reset_minute"] = now.minute

        if api_usage_tracker["daily_calls"] >= API_LIMITS["MAX_CALLS_PER_DAY"]:
            raise Exception("DAILY API LIMIT EXCEEDED - COST PROTECTION ACTIVATED")
        if api_usage_tracker["hourly_calls"] >= API_LIMITS["MAX_CALLS_PER_HOUR"]:
            raise Exception("HOURLY API LIMIT EXCEEDED - COST PROTECTION ACTIVATED")
        if api_usage_tracker["minute_calls"] >= API_LIMITS["MAX_CALLS_PER_MINUTE"]:
            raise Exception("MINUTE API LIMIT EXCEEDED - COST PROTECTION ACTIVATED")


def record_api_call() -> None:
    with api_usage_tracker["lock"]:
        api_usage_tracker["daily_calls"] += 1
        api_usage_tracker["hourly_calls"] += 1
        api_usage_tracker["minute_calls"] += 1


def check_circuit_breaker() -> bool:
    """Closed: every call passes. Open: calls fail fast until the cooldown has passed.
    Then half-open: exactly ONE call (the probe) goes through; its success closes the breaker,
    its failure re-opens it for another cooldown. Returns True when this caller is the probe.
    (REVIEW.md R-008: previously all traffic was cut for 300 s with no probe.)
    """
    with circuit_breaker["lock"]:
        if not circuit_breaker["is_open"]:
            return False
        cooled_down = time.time() - circuit_breaker["last_failure_time"] >= API_LIMITS["CIRCUIT_BREAKER_TIMEOUT"]
        if not cooled_down:
            raise Exception("CIRCUIT BREAKER OPEN - API calls suspended")
        if circuit_breaker["probe_in_flight"]:
            raise Exception("CIRCUIT BREAKER HALF-OPEN - probe call in flight")
        circuit_breaker["probe_in_flight"] = True
        return True


def record_api_failure() -> None:
    """A call failed for provider reasons (5xx, 429, timeout, transport) after all its attempts."""
    with circuit_breaker["lock"]:
        circuit_breaker["failure_count"] += 1
        circuit_breaker["last_failure_time"] = time.time()
        was_probe = circuit_breaker["probe_in_flight"]
        circuit_breaker["probe_in_flight"] = False
        if was_probe or circuit_breaker["failure_count"] >= API_LIMITS["CIRCUIT_BREAKER_THRESHOLD"]:
            if not circuit_breaker["is_open"] or was_probe:
                logging.error(
                    "gemini circuit breaker OPEN for %ss after %s failed call(s)%s",
                    API_LIMITS["CIRCUIT_BREAKER_TIMEOUT"],
                    circuit_breaker["failure_count"],
                    " (probe failed)" if was_probe else "",
                )
            circuit_breaker["is_open"] = True


def record_api_success() -> None:
    """Gemini answered (even if the reply was not valid JSON): the provider is reachable."""
    with circuit_breaker["lock"]:
        if circuit_breaker["is_open"]:
            logging.warning("gemini circuit breaker CLOSED: probe call succeeded")
        circuit_breaker["failure_count"] = 0
        circuit_breaker["is_open"] = False
        circuit_breaker["probe_in_flight"] = False


def _release_probe() -> None:
    """Safety net: a probe that ended without recording success or failure must not block forever."""
    with circuit_breaker["lock"]:
        circuit_breaker["probe_in_flight"] = False


def get_shared_models():
    """Return (model_name, model_name) for vision and text calls."""
    _ensure_configured()
    with _model_lock:
        return _model_name, _model_name


def is_models_warmed() -> bool:
    return _configured


def warmup_models() -> None:
    try:
        get_shared_models()
        logging.info("Model warmup complete")
    except Exception as e:
        logging.warning(f"Model warmup failed: {e}")


def _build_contents(prompt: str, images=None):
    if not images:
        return prompt
    parts: list = [prompt]
    for img in images:
        data = img["data"]
        if isinstance(data, str):
            data = base64.b64decode(data)
        parts.append(types.Part.from_bytes(data=data, mime_type=img["mime_type"]))
    return parts


def _build_generate_config(
    max_tokens: int,
    response_mime_type: str | None,
    has_images: bool = False,
) -> types.GenerateContentConfig:
    config_kwargs: dict = {
        "temperature": 0,
        "max_output_tokens": max_tokens,
    }
    if response_mime_type == "application/json":
        config_kwargs["response_mime_type"] = "application/json"
    thinking_lvl = os.getenv("GEMINI_THINKING_LEVEL", "MINIMAL").strip().upper()
    if thinking_lvl in ("DEFAULT", "NONE", "OFF", "0", "FALSE"):
        thinking_lvl = ""
    if thinking_lvl and hasattr(types, "ThinkingConfig") and hasattr(types, "ThinkingLevel"):
        lvl_enum = getattr(types.ThinkingLevel, thinking_lvl, None)
        if lvl_enum is not None:
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=lvl_enum)
    media_res = os.getenv("GEMINI_MEDIA_RESOLUTION", "").strip().upper()
    if has_images and media_res and hasattr(types, "MediaResolution"):
        mr_enum = getattr(types.MediaResolution, f"MEDIA_RESOLUTION_{media_res}", None) or getattr(
            types.MediaResolution, media_res, None
        )
        if mr_enum is not None:
            config_kwargs["media_resolution"] = mr_enum
    timeout_sec = effective_gemini_call_timeout_sec()
    if timeout_sec > 0:
        http_kw: dict = {"timeout": int(timeout_sec * 1000)}
        if hasattr(types, "HttpRetryOptions"):
            http_kw["retry_options"] = types.HttpRetryOptions(attempts=1)
        config_kwargs["http_options"] = types.HttpOptions(**http_kw)
    return types.GenerateContentConfig(**config_kwargs)


def call_gemini_with_retry(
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
    """Call Gemini, retrying failures.

    ``retry_prompt_suffix`` is appended to the prompt for the attempts that follow a reply
    which was not valid JSON. Calls run at temperature 0, so resending the identical prompt
    returns the identical broken reply; the suffix lets the retry ask differently. Transport
    errors and timeouts still retry with the prompt unchanged.

    For a call whose broken reply makes a check incomplete (``usage_label`` in
    JSON_RECOVERY_LABELS, docs §2.6): without a suffix of its own, the retry carries
    prompts/md/json_reply_retry.md; and if EVERY attempt on this model broke, one last attempt
    goes to JSON_FALLBACK_MODEL with the original prompt — unless ``model_fallback`` is False
    (a reply that carries a price) or JSON_FALLBACK_TIME_BUDGET_SEC has passed. Any other call
    retries exactly as before.
    """
    if retries is None:
        retries = API_LIMITS["MAX_RETRIES"]
    if max_tokens is None:
        max_tokens = clamp_output_tokens()
    else:
        max_tokens = clamp_output_tokens(max_tokens)

    _ensure_configured()
    openai_on = not use_gemini()  # LLM_PROVIDER=openai
    provider = "openai" if openai_on else "gemini"
    model_name = model if isinstance(model, str) else _model_name
    # Hybrid routing: text-only phase-2 calls (no tag OCR) run on the cheaper text model
    # when GEMINI_TEXT_MODEL_NAME is set; the vision/OCR call stays on GEMINI_MODEL_NAME.
    if usage_label in TEXT_CALL_USAGE_LABELS:
        _tm = text_model_name()
        if _tm and _tm != model_name:
            model_name = _tm
    if openai_on:
        from additional_asset.core import config as shared_config
        from additional_asset.services import openai_client

        model_name = openai_client.resolve_model(model_name)
        generation_config = None  # Gemini-only request settings
    else:
        generation_config = _build_generate_config(
            max_tokens, response_mime_type, has_images=bool(images)
        )
    fallback_model = json_fallback_model()  # Gemini: JSON_FALLBACK_MODEL; OpenAI: OPENAI_JSON_FALLBACK_MODEL

    # Checked BEFORE the breaker, so a rejected prompt can never hold the half-open probe slot.
    if len(prompt) > MAX_PROMPT_LENGTH:
        return {"error": "PROMPT_TOO_LONG"}

    try:
        check_api_limits()
        check_circuit_breaker()
    except Exception as safety_error:
        return {"error": f"API_LIMIT_PROTECTION: {safety_error}"}

    # From here every exit records success or failure, which also frees a half-open probe slot.
    provider_failure = False  # last failure was the provider's (5xx/429/timeout/transport), not a bad reply
    last_error = None
    raw_text = ""
    attempt_prompt = prompt
    recoverable = usage_label in JSON_RECOVERY_LABELS
    generic_note_due = retry_prompt_suffix is None and recoverable and JSON_RETRY_NOTE_ENABLED
    attempt_model = model_name
    total_attempts = retries
    fell_back = False
    json_breaks = 0
    primary_error = None
    started = time.monotonic()

    attempt = 0
    while attempt < total_attempts:
        try:
            record_api_call()
            if openai_on:
                raw_text, usage = openai_client.generate(
                    attempt_model,
                    attempt_prompt,
                    images,
                    max_tokens=max_tokens,
                    json_mode=response_mime_type == "application/json",
                    timeout_sec=shared_config.openai_call_timeout_sec(),
                    label=usage_label,
                )
                if usage_label:
                    record_usage(usage_label, attempt_model, usage, has_images=bool(images))
                raw_text = (raw_text or "").strip()
            else:
                effective_cfg = generation_config
                effective_prompt = attempt_prompt
                split_pair = None
                cached_name = None
                if attempt == 0 and attempt_model == model_name:
                    try:
                        from additional_asset.services.gemini_client import (
                            invalidate_explicit_cache as _inv_cache,
                            lookup_explicit_cache as _lookup_cache,
                            split_hoisted_prompt as _split_prompt,
                        )
                        split_pair = _split_prompt(attempt_prompt, usage_label)
                        cached_name = _lookup_cache(attempt_model, split_pair[0]) if split_pair else None
                        if cached_name and split_pair:
                            effective_prompt = split_pair[1]
                            effective_cfg = generation_config.model_copy(
                                update={"cached_content": cached_name}
                            )
                    except Exception:
                        cached_name = None
                        split_pair = None

                contents = _build_contents(effective_prompt, images)
                try:
                    response = _client.models.generate_content(
                        model=attempt_model,
                        contents=contents,
                        config=effective_cfg,
                    )
                except Exception:
                    if cached_name and split_pair:
                        _inv_cache(attempt_model, split_pair[0])
                        contents = _build_contents(attempt_prompt, images)
                        response = _client.models.generate_content(
                            model=attempt_model,
                            contents=contents,
                            config=generation_config,
                        )
                    else:
                        raise

                if usage_label:
                    record_usage(
                        usage_label,
                        attempt_model,
                        extract_gemini_usage(response),
                        has_images=bool(images),
                    )

                # An empty reply (output blocked as RECITATION or SAFETY) is a broken reply too: it
                # gets the same retry and fallback instead of failing on None (docs §2.6).
                raw_text = (response.text or "").strip()
            if raw_text.startswith("```json"):
                raw_text = raw_text[7:]
            elif raw_text.startswith("```"):
                raw_text = raw_text[3:]
            if raw_text.endswith("```"):
                raw_text = raw_text[:-3]
            raw_text = raw_text.strip()

            json_start = raw_text.find("{")
            if json_start == -1:
                raise json.JSONDecodeError("No JSON object found", raw_text, 0)
            raw_text = raw_text[json_start:]

            if len(raw_text) > MAX_JSON_LENGTH:
                raw_text = raw_text[:MAX_JSON_LENGTH]

            brace_count = 0
            json_end = -1
            for i, char in enumerate(raw_text):
                if char == "{":
                    brace_count += 1
                elif char == "}":
                    brace_count -= 1
                    if brace_count == 0:
                        json_end = i + 1
                        break
            if json_end != -1:
                raw_text = raw_text[:json_end]

            parsed = json.loads(raw_text.strip())
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")

            for key in DANGEROUS_RESPONSE_KEYS.intersection(parsed.keys()):
                del parsed[key]

            record_api_success()
            if fell_back:
                logging.warning(
                    f"[{usage_label}] reply recovered on {attempt_model} after {retries} "
                    f"replies from {model_name} that were not valid JSON"
                )
            return parsed

        except json.JSONDecodeError as e:
            provider_failure = False  # Gemini answered; the reply was unusable
            last_error = f"Invalid JSON: {e}"
            if fell_back:
                last_error = f"{primary_error}; fallback {attempt_model}: {last_error}"
            else:
                json_breaks += 1
            if generic_note_due and retry_prompt_suffix is None:
                # Read only when a retry is due, and never let a missing file break a call.
                try:
                    retry_prompt_suffix = load_prompt("json_reply_retry.md")
                except Exception as note_error:  # pragma: no cover - deployment fault
                    logging.error(f"[{usage_label}] retry note unavailable: {note_error}")
                    retry_prompt_suffix = ""
            if "recommendedsubcategory" in raw_text and "recommendedmakemodel" in raw_text:
                try:
                    fixed = raw_text
                    if fixed.count('"') % 2 == 1:
                        fixed += '"'
                    if not fixed.strip().endswith("}"):
                        fixed += " }"
                    parsed = json.loads(fixed)
                    record_api_success()
                    return parsed
                except json.JSONDecodeError:
                    pass
            if (
                retry_prompt_suffix
                and attempt < retries - 1
                and len(prompt) + len(retry_prompt_suffix) <= MAX_PROMPT_LENGTH
            ):
                if attempt_prompt is prompt:
                    logging.warning(
                        f"[{usage_label}] reply was not valid JSON ({str(e)[:80]}); "
                        "retrying with the corrective note"
                    )
                attempt_prompt = prompt + retry_prompt_suffix
            if attempt < retries - 1:
                time.sleep(0.5 * (attempt + 1))
            elif (
                not fell_back
                and recoverable
                and model_fallback
                and JSON_FALLBACK_ENABLED
                and fallback_model
                and fallback_model != model_name
                and json_breaks == retries
                and time.monotonic() - started <= JSON_FALLBACK_TIME_BUDGET_SEC
            ):
                # Every reply from this model broke (usually a repetition loop cut at the cap):
                # one last attempt on another model, with the original prompt (docs §2.6).
                logging.warning(
                    f"[{usage_label}] {retries} replies from {model_name} were not valid JSON "
                    f"({str(e)[:80]}); one last attempt on {fallback_model}"
                )
                fell_back = True
                primary_error = last_error
                attempt_model = fallback_model
                attempt_prompt = prompt
                total_attempts += 1
        except Exception as e:
            # A non-dict JSON reply is the model's fault, not an outage.
            provider_failure = not (isinstance(e, ValueError) and str(e).startswith("Expected JSON object"))
            last_error = str(e)
            if fell_back:
                last_error = f"{primary_error}; fallback {attempt_model}: {last_error}"
            err_lower = last_error.lower()
            is_capacity = (
                "503" in last_error
                or "unavailable" in err_lower
                or "high demand" in err_lower
                or "429" in err_lower
                or "rate limit" in err_lower
                or "rate_limit" in err_lower
                or "quota" in err_lower
                or "resourceexhausted" in err_lower
            )
            logging.error(
                "[%s] %s fail attempt=%s model=%s capacity=%s err=%s",
                usage_label or "llm",
                provider,
                attempt + 1,
                attempt_model,
                is_capacity,
                last_error[:500],
            )
            if openai_on and isinstance(e, openai_client.FatalProviderError):
                break  # quota exhausted, key rejected or unknown model: no retry can succeed
            if attempt < retries - 1:
                wait_time = 1.0 * (attempt + 1)
                if is_capacity:
                    match = re.search(r"try again in ([0-9.]+)s", last_error, re.IGNORECASE)
                    if match:
                        try:
                            wait_time = max(float(match.group(1)) + 0.5, wait_time)
                        except ValueError:
                            wait_time = max(3.0 * (2 ** attempt), 4.0)
                    else:
                        # 503 high-demand: longer backoff (major latency source).
                        wait_time = max(3.0 * (2 ** attempt), 4.0)
                time.sleep(min(wait_time, 20.0))
        attempt += 1

    if provider_failure:
        record_api_failure()
    else:
        # Every attempt reached Gemini and got a reply, only an unusable one: that is not an
        # outage, so it must not open the breaker for every customer (REVIEW.md R-008).
        record_api_success()
    logging.error(
        "[%s] %s FAILED after %s attempts: %s",
        usage_label or "llm",
        provider,
        retries,
        (last_error or "unknown")[:500],
    )
    return {"error": f"API_FAILURE: {'OpenAI' if openai_on else 'Gemini'} failed after {retries} attempts: {last_error}"}
