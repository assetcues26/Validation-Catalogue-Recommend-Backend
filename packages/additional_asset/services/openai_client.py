"""OpenAI requests for the LLM calls when LLM_PROVIDER=openai.

This module only makes the request. Retries, call caps, the validator's circuit breaker, JSON
parsing and token accounting stay in the callers' loops (gemini_client.call_llm_with_retry and
the validator's gemini_service.call_gemini_with_retry), so both providers are treated the same
around the call.

Embeddings are not here. They stay on Gemini whatever LLM_PROVIDER says: the Pinecone vectors
were built with gemini-embedding-001, and a query vector must come from the same model.

The Chat Completions API takes text plus images and supports JSON mode on api.openai.com, on
Azure OpenAI's v1 endpoint and on most OpenAI-compatible servers (OPENAI_BASE_URL). With
OPENAI_API=responses, or with the ultrafast tier (served only there), the same request goes to the
Responses API instead: same prompt, images, JSON mode, output cap, tier and cache settings, plus
store=false, so OpenAI keeps no copy of the reply (Chat Completions stores none by default).

Caching: OpenAI caches prompt prefixes itself (cached tokens are billed at a discount and show
in llm_usage.cached_tokens, as Gemini's do). Each call also sends prompt_cache_key
"<profile>-<call label>", so calls of one kind are routed together, and the long hoisted prompts
(VCR's name match and cost check) mark the end of their static part as an explicit breakpoint,
the same prefix Gemini caches explicitly. Each reply is logged with its cache figures and tier.
"""

from __future__ import annotations

import base64
import logging
import re
import threading
from typing import Any, Callable

from additional_asset.core import config
from additional_asset.services.prompt_split import hoist_split_index

log = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()

# Optional parameters a model rejected (HTTP 400 naming the parameter). They are not sent to that
# model again in this process: e.g. reasoning models accept only the default temperature.
# prompt_cache_breakpoint is a field of a message part, not a top-level parameter. "stream": some
# models stream only for verified organisations; such a model then gets one normal request instead.
# Names of both APIs: reasoning_effort/response_format/max_completion_tokens (Chat Completions) are
# reasoning/text/max_output_tokens in the Responses API. "text" stays last: an error message that
# only mentions the word "text" must not hide the parameter it is about.
_DROPPABLE = (
    "temperature", "reasoning_effort", "reasoning", "response_format", "stream_options", "max_completion_tokens",
    "service_tier", "prompt_cache_key", "prompt_cache_retention", "prompt_cache_breakpoint", "store", "stream",
    "text",
)
# Parameters that carry a value from a setting: a rejected VALUE is a configuration mistake.
_SETTING_OF = {
    "reasoning_effort": "OPENAI_REASONING_EFFORT",
    "reasoning": "OPENAI_REASONING_EFFORT",
    "service_tier": "OPENAI_SERVICE_TIER",
    "prompt_cache_retention": "OPENAI_PROMPT_CACHE_RETENTION",
}
_dropped: dict[str, set[str]] = {}
_dropped_lock = threading.Lock()
_tier_noted: set[tuple[str, str, str]] = set()  # (model, requested, served) already logged
# "fast" and "priority" both mean Fast mode. The SDK docs say replies report "priority", but the
# live API (dev app, 2026-12-04) reports "fast": either counts as the tier that was asked for.
_TIER_SERVED_AS = {"fast": "priority"}

# Errors no retry can fix: the loops stop at once instead of backing off (quota, key, model access).
_FATAL_CODES = {"insufficient_quota", "invalid_api_key", "model_not_found", "billing_hard_limit_reached"}


class FatalProviderError(RuntimeError):
    """An OpenAI error that retrying cannot fix (quota exhausted, key rejected, no such model)."""


def _is_fatal(exc: Exception) -> bool:
    code = str(getattr(exc, "code", "") or "").lower()
    return code in _FATAL_CODES or getattr(exc, "status_code", None) in (401, 403, 404)

# JSON mode requires the word "JSON" somewhere in the messages; this guarantees it.
JSON_INSTRUCTION = "Reply with one JSON object only."
BREAKPOINT = {"mode": "explicit"}


def get_client():
    """The process-wide client. It is thread-safe, and every call shares its connection pool."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                api_key = config.openai_api_key()
                if not api_key:
                    raise ValueError("OPENAI_API_KEY environment variable not set.")
                from openai import OpenAI  # imported here: a Gemini-only process never loads it

                _client = OpenAI(
                    api_key=api_key,
                    base_url=config.openai_base_url() or None,
                    max_retries=0,  # the callers' loops retry, with their own backoff and call caps
                )
    return _client


def ensure_configured() -> str:
    """Raise ValueError when the key or the model is missing (like the Gemini path); return the model."""
    get_client()
    model = config.openai_model_name()
    if not model:
        raise ValueError("OPENAI_MODEL_NAME environment variable not set.")
    return model


_remapped: set[str] = set()


def resolve_model(model: str | None) -> str:
    """The model id to send to OpenAI. A Gemini id here (a Gemini-only setting reaching an OpenAI
    call) would fail every attempt, so it is replaced by OPENAI_MODEL_NAME, with one warning."""
    name = (model or "").strip()
    if name and not name.lower().removeprefix("models/").startswith("gemini"):
        return name
    main = ensure_configured()
    if name and name not in _remapped:
        _remapped.add(name)
        log.warning("Gemini model '%s' requested with LLM_PROVIDER=openai: using %s", name, main)
    return main


def build_messages(
    prompt: str,
    images: list[dict[str, Any]] | None,
    json_mode: bool,
    split_at: int | None = None,
) -> list[dict[str, Any]]:
    """Prompt text first, then the images, in the same order as the Gemini request.

    ``split_at``: where the prompt's static part ends; that part becomes its own text block with
    an explicit cache breakpoint (the text the model reads is unchanged).
    """
    messages: list[dict[str, Any]] = []
    if json_mode:
        messages.append({"role": "system", "content": JSON_INSTRUCTION})
    if not images and split_at is None:
        messages.append({"role": "user", "content": prompt})
        return messages
    parts = _text_parts(prompt, split_at, "text")
    detail = config.openai_image_detail()
    for img in images or []:
        parts.append({"type": "image_url", "image_url": {"url": _data_url(img), "detail": detail}})
    messages.append({"role": "user", "content": parts})
    return messages


def _text_parts(prompt: str, split_at: int | None, kind: str) -> list[dict[str, Any]]:
    """The prompt as one text part, or as static part (with the breakpoint) + the rest."""
    if split_at is None:
        return [{"type": kind, "text": prompt}]
    return [
        {"type": kind, "text": prompt[:split_at], "prompt_cache_breakpoint": dict(BREAKPOINT)},
        {"type": kind, "text": prompt[split_at:]},
    ]


def _data_url(img: dict[str, Any]) -> str:
    data = img.get("data") or b""
    if isinstance(data, (bytes, bytearray)):
        data = base64.b64encode(bytes(data)).decode("ascii")
    return data if data.startswith("data:") else f"data:{img.get('mime_type') or 'image/jpeg'};base64,{data}"


def build_input(
    prompt: str,
    images: list[dict[str, Any]] | None,
    json_mode: bool,
    split_at: int | None = None,
) -> list[dict[str, Any]]:
    """build_messages for the Responses API: the same messages, with its part types."""
    items: list[dict[str, Any]] = []
    if json_mode:
        items.append({"role": "system", "content": JSON_INSTRUCTION})
    if not images and split_at is None:
        items.append({"role": "user", "content": prompt})
        return items
    parts = _text_parts(prompt, split_at, "input_text")
    detail = config.openai_image_detail()
    for img in images or []:
        parts.append({"type": "input_image", "image_url": _data_url(img), "detail": detail})
    items.append({"role": "user", "content": parts})
    return items


def build_responses_request(
    model: str,
    prompt: str,
    images: list[dict[str, Any]] | None,
    *,
    max_tokens: int,
    json_mode: bool,
    stream: bool = False,
    label: str | None = None,
) -> dict[str, Any]:
    """build_request for the Responses API (the only API that serves the ultrafast tier)."""
    with _dropped_lock:
        dropped = set(_dropped.get(model, ()))
    split_at = None
    if config.openai_cache_breakpoints() and "prompt_cache_breakpoint" not in dropped:
        split_at = hoist_split_index(prompt, label)
    kwargs: dict[str, Any] = {
        "model": model,
        "input": build_input(prompt, images, json_mode, split_at),
        "max_output_tokens": max(1, int(max_tokens)) + config.openai_extra_output_tokens(),
    }
    if "temperature" not in dropped:
        kwargs["temperature"] = 0
    effort = config.openai_reasoning_effort()
    if effort and "reasoning" not in dropped:
        kwargs["reasoning"] = {"effort": effort}
    if json_mode and "text" not in dropped:
        kwargs["text"] = {"format": {"type": "json_object"}}
    tier = config.openai_service_tier()
    if tier and "service_tier" not in dropped:
        kwargs["service_tier"] = tier
    if config.openai_prompt_cache_key() and "prompt_cache_key" not in dropped:
        kwargs["prompt_cache_key"] = f"{config.profile()}-{label or 'llm'}"[:64]
    retention = config.openai_prompt_cache_retention()
    if retention and "prompt_cache_retention" not in dropped:
        kwargs["prompt_cache_retention"] = retention
    if "store" not in dropped:
        kwargs["store"] = False  # the Responses API keeps replies for 30 days unless told not to
    if stream and "stream" not in dropped:
        kwargs["stream"] = True
    return kwargs


def build_request(
    model: str,
    prompt: str,
    images: list[dict[str, Any]] | None,
    *,
    max_tokens: int,
    json_mode: bool,
    stream: bool = False,
    label: str | None = None,
) -> dict[str, Any]:
    with _dropped_lock:
        dropped = set(_dropped.get(model, ()))
    split_at = None
    if config.openai_cache_breakpoints() and "prompt_cache_breakpoint" not in dropped:
        split_at = hoist_split_index(prompt, label)
    cap = max(1, int(max_tokens)) + config.openai_extra_output_tokens()
    kwargs: dict[str, Any] = {"model": model, "messages": build_messages(prompt, images, json_mode, split_at)}
    # max_completion_tokens is the current name; older compatible servers only know max_tokens.
    kwargs["max_tokens" if "max_completion_tokens" in dropped else "max_completion_tokens"] = cap
    if "temperature" not in dropped:
        kwargs["temperature"] = 0  # same as the Gemini calls
    effort = config.openai_reasoning_effort()
    if effort and "reasoning_effort" not in dropped:
        kwargs["reasoning_effort"] = effort
    if json_mode and "response_format" not in dropped:
        kwargs["response_format"] = {"type": "json_object"}
    tier = config.openai_service_tier()
    if tier and "service_tier" not in dropped:
        kwargs["service_tier"] = tier
    if config.openai_prompt_cache_key() and "prompt_cache_key" not in dropped:
        kwargs["prompt_cache_key"] = f"{config.profile()}-{label or 'llm'}"[:64]
    retention = config.openai_prompt_cache_retention()
    if retention and "prompt_cache_retention" not in dropped:
        kwargs["prompt_cache_retention"] = retention
    if stream and "stream" not in dropped:
        kwargs["stream"] = True
        if "stream_options" not in dropped:
            kwargs["stream_options"] = {"include_usage": True}
    return kwargs


def _usage_figures(usage: Any) -> dict[str, int | None]:
    """Token figures of either API's usage object (None: not reported).

    Chat Completions: prompt_tokens / completion_tokens (+ *_details); the Responses API:
    input_tokens / output_tokens (+ *_details). cached and cache_write are parts of prompt;
    reasoning is part of completion.
    """
    if usage is None:
        return {}
    responses = getattr(usage, "prompt_tokens", None) is None and getattr(usage, "input_tokens", None) is not None
    prompt = getattr(usage, "input_tokens" if responses else "prompt_tokens", None)
    completion = getattr(usage, "output_tokens" if responses else "completion_tokens", None)
    in_details = getattr(usage, "input_tokens_details" if responses else "prompt_tokens_details", None)
    out_details = getattr(usage, "output_tokens_details" if responses else "completion_tokens_details", None)
    return {
        "prompt": prompt,
        "completion": completion,
        "total": getattr(usage, "total_tokens", None),
        "cached": getattr(in_details, "cached_tokens", None) if in_details is not None else None,
        "cache_write": getattr(in_details, "cache_write_tokens", None) if in_details is not None else None,
        "reasoning": getattr(out_details, "reasoning_tokens", None) if out_details is not None else None,
    }


def usage_of(usage: Any) -> dict[str, int]:
    """OpenAI usage (either API) -> the dict record_usage takes (same keys as extract_gemini_usage)."""
    if usage is None:
        return {}
    f = _usage_figures(usage)
    prompt = int(f["prompt"] or 0)
    completion = int(f["completion"] or 0)  # includes reasoning tokens
    total = int(f["total"] or 0) or prompt + completion
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total,
            "cached_tokens": int(f["cached"] or 0)}


def _sent_params(kwargs: dict[str, Any]) -> list[str]:
    """The droppable parameters this request carries (top level, plus a breakpoint in a message part)."""
    sent = [p for p in _DROPPABLE if p in kwargs]
    for message in kwargs.get("messages") or kwargs.get("input") or []:
        content = message.get("content")
        if isinstance(content, list) and any("prompt_cache_breakpoint" in part for part in content):
            sent.append("prompt_cache_breakpoint")
            break
    return sent


def _names(text: str) -> set[str]:
    """Parameter-like words: "reasoning.effort" -> reasoning, effort; "context" stays "context"."""
    return set(re.findall(r"[a-z_]+", text.lower()))


def _rejected_param(exc: Exception, kwargs: dict[str, Any]) -> str | None:
    """The optional parameter a 400 response says the model does not take, if any."""
    if getattr(exc, "status_code", None) != 400:
        return None
    code = str(getattr(exc, "code", "") or "").lower()
    text = str(exc).lower()
    param = str(getattr(exc, "param", None) or "")
    if kwargs.get("stream") and (param == "stream" or ("stream" in text and "verif" in text)):
        return "stream"  # "Your organization must be verified to stream this model"
    # Only "this model does not take it", never "bad value" (e.g. a cap above the model's maximum).
    if not (code.startswith("unsupported") or any(
        w in text for w in ("unsupported", "not supported", "unrecognized", "unknown parameter", "extra inputs")
    )):
        return None
    sent = _sent_params(kwargs)
    # e.g. "temperature", "reasoning.effort", "messages[1].content[0].prompt_cache_breakpoint"
    in_param = _names(param)
    for p in sent:
        if p in in_param:
            return p
    in_text = _names(text)
    for p in sent:
        if p in in_text:
            return p
    return None


def _note_finish(model: str, finish: str | None, usage: Any, text: str) -> None:
    if finish == "length":
        reasoning = int(_usage_figures(usage).get("reasoning") or 0)
        hint = ""
        if reasoning and not text.strip():
            hint = "; the reasoning used the whole cap: raise OPENAI_EXTRA_OUTPUT_TOKENS or lower OPENAI_REASONING_EFFORT"
        log.warning("openai reply from %s cut at its output cap (%s reasoning tokens)%s", model, reasoning, hint)
    elif finish == "content_filter":
        log.warning("openai reply from %s stopped by the content filter", model)


def _note_reply(kwargs: dict[str, Any], label: str | None, usage: Any, served_tier: str | None) -> None:
    """One INFO line per reply: the figures that show whether caching and the tier work."""
    model = kwargs["model"]
    requested = kwargs.get("service_tier")
    same_tier = _TIER_SERVED_AS.get(str(served_tier), served_tier) == _TIER_SERVED_AS.get(str(requested), requested)
    if requested and served_tier and requested != "auto" and not same_tier:
        key = (model, str(requested), str(served_tier))
        if key not in _tier_noted:
            _tier_noted.add(key)
            log.warning("openai model %s: asked for service tier %s, served %s", model, requested, served_tier)
    f = _usage_figures(usage)
    log.info(
        "openai reply label=%s model=%s tier=%s prompt=%s cached=%s cache_write=%s completion=%s reasoning=%s",
        label or "llm",
        model,
        served_tier or requested or "-",
        f.get("prompt"),
        f.get("cached"),
        f.get("cache_write"),
        f.get("completion"),
        f.get("reasoning"),
    )


def _complete(client, kwargs: dict[str, Any], label: str | None) -> tuple[str, dict[str, int]]:
    response = client.chat.completions.create(**kwargs)
    choice = response.choices[0] if response.choices else None
    message = getattr(choice, "message", None)
    text = (getattr(message, "content", None) or "") if message is not None else ""
    refusal = getattr(message, "refusal", None) if message is not None else None
    if refusal and not text:
        log.warning("openai model %s refused: %s", kwargs["model"], str(refusal)[:200])
    _note_finish(kwargs["model"], getattr(choice, "finish_reason", None), response.usage, text)
    _note_reply(kwargs, label, response.usage, getattr(response, "service_tier", None))
    return text, usage_of(response.usage)


def _stream(
    client, kwargs: dict[str, Any], on_text: Callable[[str], None], label: str | None
) -> tuple[str, dict[str, int]]:
    parts: list[str] = []
    refusal: list[str] = []
    usage = None
    finish = None
    served_tier = None
    with client.chat.completions.create(**kwargs) as stream:
        for chunk in stream:
            if getattr(chunk, "usage", None) is not None:
                usage = chunk.usage  # the last chunk, with stream_options.include_usage
            served_tier = getattr(chunk, "service_tier", None) or served_tier
            for choice in chunk.choices or []:
                delta = getattr(choice, "delta", None)
                piece = getattr(delta, "content", None)
                if piece:
                    parts.append(piece)
                    try:
                        on_text("".join(parts))
                    except Exception:  # a failing listener must not fail the call (as for Gemini)
                        pass
                if getattr(delta, "refusal", None):
                    refusal.append(delta.refusal)
                if getattr(choice, "finish_reason", None):
                    finish = choice.finish_reason
    text = "".join(parts)
    if refusal and not text:
        log.warning("openai model %s refused: %s", kwargs["model"], "".join(refusal)[:200])
    _note_finish(kwargs["model"], finish, usage, text)
    _note_reply(kwargs, label, usage, served_tier)
    return text, usage_of(usage)


# Responses API status -> the Chat Completions finish reason _note_finish knows.
_INCOMPLETE_AS_FINISH = {"max_output_tokens": "length", "content_filter": "content_filter"}


def _refusal_in(response: Any) -> str:
    texts = []
    for item in getattr(response, "output", None) or []:
        for part in getattr(item, "content", None) or []:
            if getattr(part, "type", None) == "refusal":
                texts.append(str(getattr(part, "refusal", "") or ""))
    return "".join(texts)


def _finish_response(
    kwargs: dict[str, Any], label: str | None, response: Any, text: str | None, refusal: str = ""
) -> tuple[str, dict[str, int]]:
    """Common end of a Responses API call. ``text``: the streamed text (None: read it from the response)."""
    status = getattr(response, "status", None)
    if status == "failed":  # e.g. a server error: raised, so the caller's loop retries it
        err = getattr(response, "error", None)
        raise RuntimeError(f"openai response failed: {getattr(err, 'code', '')}: {getattr(err, 'message', '')}")
    if text is None:
        text = (getattr(response, "output_text", "") or "") if response is not None else ""
    refusal = refusal or (_refusal_in(response) if response is not None else "")
    if refusal and not text:
        log.warning("openai model %s refused: %s", kwargs["model"], refusal[:200])
    usage = getattr(response, "usage", None) if response is not None else None
    finish = None
    if status == "incomplete":
        finish = _INCOMPLETE_AS_FINISH.get(getattr(getattr(response, "incomplete_details", None), "reason", None))
    _note_finish(kwargs["model"], finish, usage, text)
    _note_reply(kwargs, label, usage, getattr(response, "service_tier", None) if response is not None else None)
    return text, usage_of(usage)


def _responses_complete(client, kwargs: dict[str, Any], label: str | None) -> tuple[str, dict[str, int]]:
    return _finish_response(kwargs, label, client.responses.create(**kwargs), None)


def _responses_stream(
    client, kwargs: dict[str, Any], on_text: Callable[[str], None], label: str | None
) -> tuple[str, dict[str, int]]:
    parts: list[str] = []
    refusal: list[str] = []
    final = None
    with client.responses.create(**kwargs) as stream:
        for event in stream:
            kind = getattr(event, "type", "")
            if kind == "response.output_text.delta":
                piece = getattr(event, "delta", None)
                if piece:
                    parts.append(piece)
                    try:
                        on_text("".join(parts))
                    except Exception:  # a failing listener must not fail the call (as for Gemini)
                        pass
            elif kind == "response.refusal.delta":
                refusal.append(str(getattr(event, "delta", "") or ""))
            elif kind in ("response.completed", "response.incomplete", "response.failed"):
                final = getattr(event, "response", None)
            elif kind == "error":  # raised, so the caller's loop retries it
                raise RuntimeError(f"openai stream error: {getattr(event, 'code', '')}: {getattr(event, 'message', '')}")
    return _finish_response(kwargs, label, final, "".join(parts), "".join(refusal))


def generate(
    model: str,
    prompt: str,
    images: list[dict[str, Any]] | None = None,
    *,
    max_tokens: int,
    json_mode: bool,
    timeout_sec: float,
    on_stream_text: Callable[[str], None] | None = None,
    label: str | None = None,
) -> tuple[str, dict[str, int]]:
    """One request. Returns (reply text, usage for record_usage); raises on any API error.

    ``label`` is the call's usage label: it names the prompt cache key and finds the hoisted
    prompts' breakpoint. If the model rejects an optional parameter (HTTP 400 naming it), the
    request is sent once more without it, which costs no retry attempt, and the parameter is not
    sent to that model again.
    """
    client = get_client()
    responses = config.openai_api() == "responses"
    build = build_responses_request if responses else build_request
    complete, stream = (_responses_complete, _responses_stream) if responses else (_complete, _stream)
    kwargs = build(
        model, prompt, images, max_tokens=max_tokens, json_mode=json_mode,
        stream=on_stream_text is not None, label=label,
    )
    if timeout_sec and timeout_sec > 0:
        kwargs["timeout"] = float(timeout_sec)
    for _ in range(len(_DROPPABLE) + 1):
        try:
            if kwargs.get("stream"):
                return stream(client, kwargs, on_stream_text, label)
            text, usage = complete(client, kwargs, label)
            if on_stream_text is not None:  # streaming refused for this model: the whole reply at once
                try:
                    on_stream_text(text)
                except Exception:
                    pass
            return text, usage
        except Exception as exc:
            if _is_fatal(exc):
                raise FatalProviderError(str(exc)) from exc
            param = _rejected_param(exc, kwargs)
            if param is None:
                raise
            with _dropped_lock:
                first = param not in _dropped.setdefault(model, set())
                _dropped[model].add(param)
            if first:
                setting = _SETTING_OF.get(param)
                if setting and str(getattr(exc, "code", "") or "").lower() == "unsupported_value":
                    value = kwargs.get(param)
                    if isinstance(value, dict):  # the Responses API's reasoning={"effort": ...}
                        value = value.get("effort", value)
                    log.error(
                        "openai model %s rejected %s=%r (%s): its calls go without it, at the model's default",
                        model, setting, value, str(exc)[:200],
                    )
                else:
                    log.warning("openai model %s does not take '%s': sending its calls without it", model, param)
            if param == "prompt_cache_breakpoint":
                if responses:
                    kwargs["input"] = build_input(prompt, images, json_mode)
                else:
                    kwargs["messages"] = build_messages(prompt, images, json_mode)
            elif param == "stream":
                kwargs.pop("stream", None)
                kwargs.pop("stream_options", None)
            else:
                value = kwargs.pop(param)
                if param == "max_completion_tokens":
                    kwargs["max_tokens"] = value
    raise RuntimeError("openai request kept being rejected")  # pragma: no cover - every parameter dropped


def check_model(model: str, timeout_sec: float = 10.0) -> None:
    """Metadata lookup, no tokens billed. Raises when the key is rejected or the model id is unknown."""
    get_client().models.retrieve(model, timeout=timeout_sec)
