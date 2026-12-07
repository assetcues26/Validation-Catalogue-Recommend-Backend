"""LLM calls for the shared package (simplified port of main gemini_service + llm_provider).

The name is historical: call_llm_with_retry sends each attempt to Gemini or, with
LLM_PROVIDER=openai, to OpenAI (services/openai_client.py); the retries, call caps and JSON
parsing around it are the same for both. generate_embedding always uses Gemini.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime
from typing import Any, Callable

from google import genai
from google.genai import types

from additional_asset.core import config
from additional_asset.prompts.loader import load_prompt
from additional_asset.services import openai_client
from additional_asset.services.prompt_split import HOIST_MARKERS, hoist_split_index
from additional_asset.utils.token_usage import extract_gemini_usage, record_usage

_client = None
_configured = False
_lock = threading.Lock()
_explicit_caches: dict[tuple[str, str], tuple[str, float]] = {}
_explicit_cache_inflight: set[tuple[str, str]] = set()
_explicit_cache_lock = threading.Lock()
_EXPLICIT_CACHE_TTL_SEC = 3600

_HOIST_MARKERS = HOIST_MARKERS  # the table lives in prompt_split (shared with OpenAI's breakpoints)


def _explicit_cache_enabled() -> bool:
    # Profile default (REVIEW.md R-011): on for VCR, off for AA, which never cached explicitly.
    return config.gemini_explicit_cache_enabled()


def split_hoisted_prompt(prompt: str, usage_label: str | None) -> tuple[str, str] | None:
    """Split a hoisted prompt into (static_prefix, variable_tail) when eligible."""
    if not usage_label or not _explicit_cache_enabled():
        return None
    idx = hoist_split_index(prompt, usage_label)
    if idx is None:
        return None
    return prompt[:idx], prompt[idx + 2 :]


def _create_explicit_cache_sync(model_name: str, static_prefix: str) -> str | None:
    _ensure_configured()
    key_hash = hashlib.sha256(static_prefix.encode("utf-8")).hexdigest()[:16]
    cache_key = (model_name, key_hash)
    try:
        created = _client.caches.create(
            model=model_name,
            config=types.CreateCachedContentConfig(
                contents=[static_prefix],
                ttl=f"{_EXPLICIT_CACHE_TTL_SEC}s",
            ),
        )
        name = getattr(created, "name", None)
        if name:
            with _explicit_cache_lock:
                _explicit_caches[cache_key] = (name, time.monotonic() + _EXPLICIT_CACHE_TTL_SEC)
            logging.info(
                "explicit cache ready model=%s hash=%s name=%s tokens=%s",
                model_name,
                key_hash,
                name,
                getattr(getattr(created, "usage_metadata", None), "total_token_count", None),
            )
            return name
    except Exception as exc:
        logging.warning("explicit cache create skipped model=%s hash=%s: %s", model_name, key_hash, exc)
    finally:
        with _explicit_cache_lock:
            _explicit_cache_inflight.discard(cache_key)
    return None


def lookup_explicit_cache(model_name: str, static_prefix: str) -> str | None:
    """Non-blocking lookup; triggers background creation/refresh when needed."""
    if not _explicit_cache_enabled():
        return None
    key_hash = hashlib.sha256(static_prefix.encode("utf-8")).hexdigest()[:16]
    cache_key = (model_name, key_hash)
    now = time.monotonic()
    need_bg = False
    hit_name: str | None = None
    with _explicit_cache_lock:
        entry = _explicit_caches.get(cache_key)
        if entry is not None:
            cname, exp = entry
            if exp > now + 60:
                hit_name = cname
            if exp < now + 300 and cache_key not in _explicit_cache_inflight:
                _explicit_cache_inflight.add(cache_key)
                need_bg = True
        elif cache_key not in _explicit_cache_inflight:
            _explicit_cache_inflight.add(cache_key)
            need_bg = True
    if need_bg:
        threading.Thread(
            target=_create_explicit_cache_sync,
            args=(model_name, static_prefix),
            daemon=True,
        ).start()
    return hit_name


def invalidate_explicit_cache(model_name: str, static_prefix: str) -> None:
    key_hash = hashlib.sha256(static_prefix.encode("utf-8")).hexdigest()[:16]
    with _explicit_cache_lock:
        _explicit_caches.pop((model_name, key_hash), None)


def warm_explicit_caches(prompts_with_labels: list[tuple[str, str, str]]) -> int:
    """Synchronously warm [(model_name, prompt, usage_label), ...] in parallel at startup."""
    if not _explicit_cache_enabled() or not prompts_with_labels:
        return 0
    jobs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for m_name, full_prompt, label in prompts_with_labels:
        sp = split_hoisted_prompt(full_prompt, label)
        if not sp:
            continue
        static_prefix, _ = sp
        key_hash = hashlib.sha256(static_prefix.encode("utf-8")).hexdigest()[:16]
        ck = (m_name, key_hash)
        if ck in seen:
            continue
        seen.add(ck)
        with _explicit_cache_lock:
            _explicit_cache_inflight.add(ck)
        jobs.append((m_name, static_prefix))
    if not jobs:
        return 0
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        results = list(pool.map(lambda j: _create_explicit_cache_sync(j[0], j[1]), jobs))
    return sum(1 for r in results if r)

api_usage_tracker = {
    "daily_calls": 0,
    "hourly_calls": 0,
    "minute_calls": 0,
    "last_reset_day": None,
    "last_reset_hour": None,
    "last_reset_minute": None,
    "lock": threading.Lock(),
}


def _ensure_configured() -> None:
    global _configured, _client
    if _configured:
        return
    with _lock:
        if _configured:
            return
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise ValueError("GEMINI_API_KEY environment variable not set.")
        _client = genai.Client(api_key=api_key)
        _configured = True


def get_genai_client():
    _ensure_configured()
    return _client


def get_shared_models() -> tuple[str, str]:
    """(vision model, text model) of the active provider (LLM_PROVIDER)."""
    if config.llm_provider() == "openai":
        openai_client.ensure_configured()  # ValueError when OPENAI_API_KEY / OPENAI_MODEL_NAME is unset
        return config.openai_model_name(), config.openai_text_model_name()
    _ensure_configured()
    vision = config.gemini_model_name()
    text = config.gemini_text_model_name()
    return vision, text


def _check_api_limits() -> None:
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
        limits = config.API_LIMITS
        if api_usage_tracker["daily_calls"] >= limits["MAX_CALLS_PER_DAY"]:
            raise Exception("DAILY API LIMIT EXCEEDED")
        if api_usage_tracker["hourly_calls"] >= limits["MAX_CALLS_PER_HOUR"]:
            raise Exception("HOURLY API LIMIT EXCEEDED")
        if api_usage_tracker["minute_calls"] >= limits["MAX_CALLS_PER_MINUTE"]:
            raise Exception("MINUTE API LIMIT EXCEEDED")


def _record_api_call() -> None:
    with api_usage_tracker["lock"]:
        api_usage_tracker["daily_calls"] += 1
        api_usage_tracker["hourly_calls"] += 1
        api_usage_tracker["minute_calls"] += 1


def _build_contents(prompt: str, images=None):
    if not images:
        return prompt
    parts: list = [prompt]
    for img in images:
        data = img["data"]
        if isinstance(data, str):
            data = base64.b64decode(data)
        parts.append(types.Part.from_bytes(data=data, mime_type=img.get("mime_type") or "image/jpeg"))
    return parts


def _parse_json_object(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    text = text.strip()
    json_start = text.find("{")
    if json_start == -1:
        raise json.JSONDecodeError("No JSON object found", text, 0)
    text = text[json_start:]
    if len(text) > config.MAX_JSON_LENGTH:
        text = text[: config.MAX_JSON_LENGTH]
    brace_count = 0
    json_end = -1
    for i, char in enumerate(text):
        if char == "{":
            brace_count += 1
        elif char == "}":
            brace_count -= 1
            if brace_count == 0:
                json_end = i + 1
                break
    if json_end != -1:
        text = text[:json_end]
    parsed = json.loads(text.strip())
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


def call_llm_with_retry(
    model: str | None,
    prompt: str,
    images=None,
    max_tokens: int | None = None,
    retries: int | None = None,
    response_mime_type: str | None = "application/json",
    usage_label: str | None = None,
    on_stream_text: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Call the active provider (LLM_PROVIDER); return parsed JSON dict or {"error": ...}."""
    provider = config.llm_provider()
    if provider == "openai":
        model_name = openai_client.resolve_model(model)
    else:
        _ensure_configured()
        model_name = model or config.gemini_model_name()
    if retries is None:
        retries = config.API_LIMITS["MAX_RETRIES"]
    if max_tokens is None:
        max_tokens = config.gemini_default_output_tokens()
    max_tokens = min(max_tokens, config.gemini_max_output_tokens())

    try:
        _check_api_limits()
    except Exception as exc:
        return {"error": f"API_LIMIT_PROTECTION: {exc}"}

    if len(prompt) > config.MAX_PROMPT_LENGTH:
        return {"error": "PROMPT_TOO_LONG"}

    if provider == "openai":
        config_kwargs, generation_config = None, None  # Gemini-only request settings
    else:
        config_kwargs, generation_config = _gemini_generation_config(max_tokens, response_mime_type, images)

    last_error = None
    attempt_prompt = prompt
    for attempt in range(1, retries + 1):
        try:
            _record_api_call()
            if provider == "openai":
                raw_text, usage = openai_client.generate(
                    model_name,
                    attempt_prompt,
                    images,
                    max_tokens=max_tokens,
                    json_mode=response_mime_type == "application/json",
                    timeout_sec=config.openai_call_timeout_sec(),
                    on_stream_text=on_stream_text,
                    label=usage_label,
                )
                raw_text = raw_text.strip()
            else:
                raw_text, usage = _gemini_attempt(
                    model_name, attempt_prompt, images, attempt, usage_label,
                    config_kwargs, generation_config, on_stream_text,
                )

            if usage_label and usage is not None:
                record_usage(
                    usage_label,
                    model_name,
                    usage,
                    has_images=bool(images),
                )
            parsed = _parse_json_object(raw_text)
            logging.info(
                "[%s] %s ok model=%s attempt=%s",
                usage_label or "llm",
                provider,
                model_name,
                attempt,
            )
            return parsed
        except Exception as exc:
            last_error = str(exc)
            err_lower = last_error.lower()
            is_capacity = (
                "503" in last_error
                or "unavailable" in err_lower
                or "high demand" in err_lower
                or "429" in last_error
                or "resourceexhausted" in err_lower
            )
            log_fn = logging.error if is_capacity or attempt >= retries else logging.warning
            log_fn(
                "[%s] %s fail attempt=%s/%s capacity=%s err=%s",
                usage_label or "llm",
                provider,
                attempt,
                retries,
                is_capacity,
                last_error[:500],
            )
            if attempt >= retries or isinstance(exc, openai_client.FatalProviderError):
                break  # no retry fixes an exhausted quota, a rejected key or an unknown model
            # JSON recovery note on retry
            try:
                note = load_prompt("json_reply_retry.md")
                attempt_prompt = prompt + "\n\n" + note
            except Exception:
                attempt_prompt = prompt
            # Capacity / 503: back off longer — this is what inflates wall latency.
            sleep_s = min(2 ** (attempt - 1), 4)
            if is_capacity and config.gemini_capacity_backoff():  # VCR profile; AA kept 1 s, 2 s, 4 s
                sleep_s = min(max(sleep_s, 2.0 * attempt), 12.0)
            time.sleep(sleep_s)

    logging.error(
        "[%s] %s FAILED after %s attempts: %s",
        usage_label or "llm",
        provider,
        retries,
        (last_error or "LLM_CALL_FAILED")[:500],
    )
    return {"error": last_error or "LLM_CALL_FAILED"}


def _gemini_generation_config(max_tokens: int, response_mime_type: str | None, images) -> tuple[dict[str, Any], Any]:
    timeout_sec = config.gemini_call_timeout_sec()
    config_kwargs: dict[str, Any] = {
        "temperature": 0,
        "max_output_tokens": max_tokens,
    }
    if response_mime_type == "application/json":
        config_kwargs["response_mime_type"] = "application/json"
    thinking_lvl = config.gemini_thinking_level()
    if thinking_lvl and hasattr(types, "ThinkingConfig") and hasattr(types, "ThinkingLevel"):
        lvl_enum = getattr(types.ThinkingLevel, thinking_lvl, None)
        if lvl_enum is not None:
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=lvl_enum)
    media_res = config.gemini_media_resolution()
    if images and media_res and hasattr(types, "MediaResolution"):
        mr_enum = getattr(types.MediaResolution, f"MEDIA_RESOLUTION_{media_res}", None) or getattr(
            types.MediaResolution, media_res, None
        )
        if mr_enum is not None:
            config_kwargs["media_resolution"] = mr_enum
    if timeout_sec > 0:
        http_kw: dict[str, Any] = {"timeout": int(timeout_sec * 1000)}
        # VCR disables the SDK's own HTTP retries (this loop retries); AA kept the SDK default.
        if config.gemini_sdk_single_attempt() and hasattr(types, "HttpRetryOptions"):
            http_kw["retry_options"] = types.HttpRetryOptions(attempts=1)
        config_kwargs["http_options"] = types.HttpOptions(**http_kw)
    return config_kwargs, types.GenerateContentConfig(**config_kwargs)


def _gemini_attempt(
    model_name: str,
    attempt_prompt: str,
    images,
    attempt: int,
    usage_label: str | None,
    config_kwargs: dict[str, Any],
    generation_config,
    on_stream_text: Callable[[str], None] | None,
) -> tuple[str, dict[str, int] | None]:
    """One Gemini request (explicit cache on the first attempt). Returns (text, usage or None)."""
    effective_cfg = generation_config
    effective_prompt = attempt_prompt
    split_pair = split_hoisted_prompt(attempt_prompt, usage_label) if attempt == 1 else None
    cached_name = lookup_explicit_cache(model_name, split_pair[0]) if split_pair else None
    if cached_name and split_pair:
        effective_prompt = split_pair[1]
        cfg_copy = dict(config_kwargs)
        cfg_copy["cached_content"] = cached_name
        effective_cfg = types.GenerateContentConfig(**cfg_copy)

    contents = _build_contents(effective_prompt, images)
    try:
        if on_stream_text is not None:
            chunks_text: list[str] = []
            last_chunk = None
            for chunk in _client.models.generate_content_stream(
                model=model_name,
                contents=contents,
                config=effective_cfg,
            ):
                last_chunk = chunk
                ct = getattr(chunk, "text", None)
                if ct:
                    chunks_text.append(ct)
                    try:
                        on_stream_text("".join(chunks_text))
                    except Exception:
                        pass
            raw_text = "".join(chunks_text).strip()
            usage_source = last_chunk
        else:
            response = _client.models.generate_content(
                model=model_name,
                contents=contents,
                config=effective_cfg,
            )
            raw_text = (response.text or "").strip()
            usage_source = response
    except Exception:
        if cached_name and split_pair:
            invalidate_explicit_cache(model_name, split_pair[0])
            contents = _build_contents(attempt_prompt, images)
            response = _client.models.generate_content(
                model=model_name,
                contents=contents,
                config=generation_config,
            )
            raw_text = (response.text or "").strip()
            usage_source = response
        else:
            raise

    return raw_text, (extract_gemini_usage(usage_source) if usage_source is not None else None)


def generate_embedding(text: str, request_id: str = "") -> list[float]:
    """Embed search text for Pinecone (same pattern as main)."""
    if not (text or "").strip():
        return []
    try:
        client = get_genai_client()
        model_name = config.embedding_model_name()
        if model_name.startswith("models/"):
            model_name = model_name[len("models/") :]
        start = time.time()
        result = client.models.embed_content(
            model=model_name,
            contents=text,
            config=types.EmbedContentConfig(
                output_dimensionality=config.embedding_dimension(),
                # google-genai sets no timeout by default: a stalled connection would hold a worker forever.
                http_options=types.HttpOptions(timeout=int(config.embedding_timeout_sec() * 1000)),
            ),
        )
        elapsed_ms = (time.time() - start) * 1000
        embedding = result.embeddings[0].values
        # Same billable fallback as main pinecone_service.generate_embedding
        billable = getattr(result, "billable_character_count", None)
        if billable is None:
            meta = getattr(result, "metadata", None)
            if meta is not None:
                billable = getattr(meta, "billable_character_count", None)
        if billable is not None:
            usage = {"prompt_tokens": int(billable), "total_tokens": int(billable), "completion_tokens": 0}
        else:
            usage = {"prompt_tokens": len(text), "total_tokens": len(text), "completion_tokens": 0}
        record_usage("embedding", model_name, usage, has_images=False)
        logging.info(
            "[%s] Embedding in %.0fms (dims=%s, text_len=%s)",
            request_id,
            elapsed_ms,
            len(embedding),
            len(text),
        )
        return list(embedding)
    except Exception as exc:
        logging.error("[%s] Embedding generation failed: %s", request_id, exc)
        return []
