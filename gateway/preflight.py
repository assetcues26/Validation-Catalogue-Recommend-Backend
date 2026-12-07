"""Startup configuration checks that the services themselves do not make.

Both services report "healthy" from /api/health no matter how they are configured, so a
broken deployment passes Azure's health check and then fails real traffic. This module
checks each service's *effective* environment (gateway/services.py: effective_env):

1. LLM provider (LLM_PROVIDER: gemini, the default, or openai; an unknown value is an error).
   Gemini: an empty GEMINI_API_KEY makes every request fail with HTTP 500; VCR also needs
   GEMINI_MODEL_NAME; every configured model id is looked up with ``models.get`` (metadata
   only, no tokens), so a bad key or a retired model fails the smoke test instead of traffic.
   Disable the lookup with GATEWAY_PREFLIGHT_GEMINI=false.
   OpenAI: OPENAI_API_KEY and OPENAI_MODEL_NAME are required, and each model id is looked up
   with ``models.retrieve`` (GATEWAY_PREFLIGHT_OPENAI=false disables it). The embeddings stay on
   Gemini, so while Pinecone lookup is on, GEMINI_API_KEY and the embedding model are still checked.
2. Embedding dimension vs Pinecone index — both services embed with
   ``output_dimensionality=EMBEDDING_DIMENSION`` (code default **1536** since R-007; was 768). If the index has a
   different dimension (master-data-vectors is 1536), Pinecone rejects every query with 400
   and both services swallow it (``query_pinecone_masterdata`` returns ``[]``): HTTP 200
   with null catalogue IDs.

Run standalone:   python -m gateway.preflight      (exit code 1 when any check fails)

The launcher runs it in the background at startup; results appear in ``GET /api/health``
under ``preflight``; any "error" turns health into 503 "misconfigured".
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any

from gateway.services import REPO_ROOT, SERVICES, Service, effective_env

log = logging.getLogger("gateway.preflight")

# Mirrors the services' own defaults (additional_asset/core/config.py).
CODE_DEFAULT_DIMENSION = 1536

RESULTS: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _truthy(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _configured_dimension(env: dict[str, str]) -> tuple[int | None, str]:
    raw = env.get("EMBEDDING_DIMENSION")
    if raw is None:
        return CODE_DEFAULT_DIMENSION, "unset (code default 1536)"
    try:
        return int(raw.strip()), "set"
    except ValueError:
        # additional_asset falls back to the default; an unparsable value is a configuration error.
        return None, f"invalid value {raw!r}"


def _describe_index(api_key: str, index_name: str) -> dict[str, Any]:
    from pinecone import Pinecone  # imported lazily: only needed when lookup is enabled

    desc = Pinecone(api_key=api_key).describe_index(index_name)

    def field(name: str):
        value = getattr(desc, name, None)
        if value is None and hasattr(desc, "get"):
            value = desc.get(name)
        return value

    return {"dimension": field("dimension"), "metric": field("metric")}


def _describe_with_timeout(api_key: str, index_name: str, timeout: float) -> dict[str, Any]:
    """The Pinecone SDK sets no timeout on describe_index; never let a stalled connection hang the check.

    A daemon thread (not an executor) so a stuck call can never delay interpreter shutdown.
    """
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = _describe_index(api_key, index_name)
        except Exception as exc:  # noqa: BLE001 - re-raised in the caller's thread
            box["error"] = exc

    worker = threading.Thread(target=run, name="preflight-describe", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError(f"describe_index did not answer within {timeout:g}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _gemini_model_exists(api_key: str, model: str) -> None:
    """Raises when the model id is unknown or the key is rejected (metadata call: no tokens billed)."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=10_000))
    client.models.get(model=model)


def _llm_provider(env: dict[str, str]) -> tuple[str, str | None]:
    """The provider the service will use (same rule as additional_asset.core.config.llm_provider)."""
    raw = (env.get("LLM_PROVIDER") or "").strip().lower()
    if not raw:
        return ("gemini" if _truthy(env.get("GEMINI_USE"), True) else "openai"), None
    if raw in ("openai", "gpt"):
        return "openai", None
    if raw in ("gemini", "google"):
        return "gemini", None
    return "gemini", f"LLM_PROVIDER={raw!r} is not 'gemini' or 'openai': the service silently falls back to Gemini"


def _openai_model_exists(api_key: str, base_url: str, model: str) -> None:
    """Raises when the model id is unknown or the key is rejected (metadata call: no tokens billed)."""
    from openai import OpenAI

    OpenAI(api_key=api_key, base_url=base_url or None, max_retries=0, timeout=10).models.retrieve(model)


def _check_openai(service: Service, env: dict[str, str]) -> tuple[list[str], list[str], dict[str, Any]]:
    problems: list[str] = []
    warnings: list[str] = []
    api_key = (env.get("OPENAI_API_KEY") or "").strip()
    base_url = (env.get("OPENAI_BASE_URL") or "").strip()
    if not api_key:
        problems.append("OPENAI_API_KEY is empty (LLM_PROVIDER=openai): every request fails with HTTP 500 while the service reports healthy")
    main = (env.get("OPENAI_MODEL_NAME") or "").strip() or (env.get("GPT_MODEL_NAME") or "").strip()
    if not main:
        problems.append("OPENAI_MODEL_NAME is not set (LLM_PROVIDER=openai): every request fails")
    models: list[str] = []
    fallback = env.get("OPENAI_JSON_FALLBACK_MODEL") if service.key == "vcr" else None
    for value in (main, env.get("OPENAI_TEXT_MODEL_NAME"), fallback):
        name = (value or "").strip()
        if name and name not in models:
            models.append(name)
    checked: dict[str, str] = {}
    if api_key and _truthy(os.environ.get("GATEWAY_PREFLIGHT_OPENAI"), True):
        for model in models:
            try:
                _openai_model_exists(api_key, base_url, model)
                checked[model] = "ok"
            except Exception as exc:  # noqa: BLE001
                text = f"{type(exc).__name__}: {str(exc)[:160]}"
                checked[model] = text
                status = getattr(exc, "status_code", None)
                # A custom OPENAI_BASE_URL (Azure deployments, compatible servers) may not list models: warn only.
                if status in (401, 403) or (status == 404 and not base_url):
                    problems.append(f"OpenAI rejected model '{model}' or the key: {text}")
                else:
                    warnings.append(f"could not check OpenAI model '{model}': {text}")
    effort = (env.get("OPENAI_REASONING_EFFORT") or "").strip().lower()
    if effort and effort not in ("default", "none", "minimal", "low", "medium", "high", "xhigh", "max"):
        warnings.append(f"OPENAI_REASONING_EFFORT={effort!r} is not a known value; a model that rejects it gets calls without it")
    return problems, warnings, {"models": models, "checked": checked, "base_url": base_url or "https://api.openai.com/v1"}


def _check_gemini(
    service: Service, env: dict[str, str], *, embeddings_only: bool = False
) -> tuple[list[str], list[str], dict[str, Any]]:
    """The Gemini key and models. With LLM_PROVIDER=openai only the embedding model (embeddings_only)."""
    problems: list[str] = []
    warnings: list[str] = []
    api_key = (env.get("GEMINI_API_KEY") or "").strip()
    if not api_key and embeddings_only:
        problems.append(
            "GEMINI_API_KEY is empty: embeddings stay on Gemini with LLM_PROVIDER=openai, so every "
            "catalogue lookup fails (set the key, or INCLUDE_PINECONE_LOOKUP=false)"
        )
    elif not api_key:
        problems.append("GEMINI_API_KEY is empty: every request fails with HTTP 500 while the service reports healthy")
    main = (env.get("GEMINI_MODEL_NAME") or "").strip()
    if not main and service.key == "vcr" and not embeddings_only:
        # asset_validator/services/gemini_service.py raises when it is unset (additional_asset defaults it).
        problems.append("GEMINI_MODEL_NAME is not set: validation-catalogue-recommend's validator raises on every request")
    models: list[str] = []
    wanted = [env.get("EMBEDDING_MODEL_NAME") or "gemini-embedding-001"]
    if not embeddings_only:
        wanted = [main or "gemini-3.5-flash-lite", env.get("GEMINI_TEXT_MODEL_NAME"), *wanted]
    for value in wanted:
        name = (value or "").strip()
        name = name[len("models/"):] if name.startswith("models/") else name
        if name and name not in models:
            models.append(name)
    checked: dict[str, str] = {}
    if api_key and _truthy(os.environ.get("GATEWAY_PREFLIGHT_GEMINI"), True):
        for model in models:
            try:
                _gemini_model_exists(api_key, model)
                checked[model] = "ok"
            except Exception as exc:  # noqa: BLE001
                text = f"{type(exc).__name__}: {str(exc)[:160]}"
                checked[model] = text
                if any(code in str(exc) for code in ("404", "NOT_FOUND", "400", "401", "403", "PERMISSION_DENIED", "API_KEY_INVALID", "INVALID_ARGUMENT")):
                    problems.append(f"Gemini rejected model '{model}' or the key: {text}")
                else:  # network trouble at startup should not mark the deployment misconfigured
                    warnings.append(f"could not check Gemini model '{model}': {text}")
    return problems, warnings, {"models": models, "checked": checked}


def _check_pinecone(env: dict[str, str]) -> dict[str, Any]:
    if not _truthy(env.get("INCLUDE_PINECONE_LOOKUP"), True):
        return {"status": "skipped", "reason": "INCLUDE_PINECONE_LOOKUP is off"}

    api_key = (env.get("PINECONE_API_KEY") or "").strip()
    index_name = (env.get("PINECONE_INDEX_NAME") or "").strip()
    configured, configured_note = _configured_dimension(env)
    out: dict[str, Any] = {
        "index_name": index_name or None,
        "configured_dimension": configured,
        "configured_note": configured_note,
        "embedding_model": env.get("EMBEDDING_MODEL_NAME") or "gemini-embedding-001 (code default)",
    }
    if not api_key or not index_name:
        return {**out, "status": "error", "reason": "PINECONE_API_KEY / PINECONE_INDEX_NAME not set: catalogue lookup returns nothing"}

    try:
        timeout = float(os.environ.get("GATEWAY_PREFLIGHT_TIMEOUT_SEC", "15"))
        info = _describe_with_timeout(api_key, index_name, timeout)
    except Exception as exc:  # noqa: BLE001 - surface any failure, never crash startup
        return {**out, "status": "unknown", "reason": f"could not describe index: {type(exc).__name__}: {str(exc)[:200]}"}

    out.update(index_dimension=info["dimension"], index_metric=info["metric"])
    if configured is None or info["dimension"] is None or int(info["dimension"]) != configured:
        return {
            **out,
            "status": "error",
            "reason": (
                f"EMBEDDING_DIMENSION ({configured_note}: {configured}) does not match index "
                f"'{index_name}' dimension {info['dimension']}; every Pinecone lookup will fail silently"
            ),
        }
    out["status"] = "ok"
    metric = str(info["metric"] or "").lower()
    if metric and metric != "cosine" and configured != 3072:
        # gemini-embedding-001 only returns normalized vectors at 3072 dims.
        out["warning"] = (
            f"index metric is '{metric}' and {configured}-dim gemini embeddings are not "
            "normalized; scores will be skewed unless vectors are normalized"
        )
    return out


def check_service(service: Service, base_env: dict[str, str] | None = None) -> dict[str, Any]:
    # Same environment the service process gets (incl. services/<name>/.env when base_env is None).
    env = effective_env(service, base_env)
    provider, provider_problem = _llm_provider(env)
    openai_info: dict[str, Any] | None = None
    if provider == "openai":
        problems, warnings, openai_info = _check_openai(service, env)
        if _truthy(env.get("INCLUDE_PINECONE_LOOKUP"), True):
            more_problems, more_warnings, gemini = _check_gemini(service, env, embeddings_only=True)
            problems += more_problems
            warnings += more_warnings
        else:
            gemini = {"status": "skipped", "reason": "LLM_PROVIDER=openai and INCLUDE_PINECONE_LOOKUP is off: no Gemini calls"}
    else:
        problems, warnings, gemini = _check_gemini(service, env)
    if provider_problem:
        problems.insert(0, provider_problem)

    pinecone = _check_pinecone(env)
    if pinecone["status"] == "error":
        problems.append(pinecone["reason"])
    elif pinecone["status"] == "unknown":
        warnings.append(pinecone["reason"])
    if pinecone.get("warning"):
        warnings.append(pinecone["warning"])

    result: dict[str, Any] = {
        "service": service.name,
        "status": "error" if problems else ("warning" if warnings else "ok"),
        "llm_provider": provider,
        "gemini": gemini,
        "pinecone": pinecone,
    }
    if openai_info is not None:
        result["openai"] = openai_info
    if problems:
        result["problems"] = problems
    if warnings:
        result["warnings"] = warnings
    return result


def run(base_env: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    results = {s.key: check_service(s, base_env) for s in SERVICES}
    with _lock:
        RESULTS.clear()
        RESULTS.update(results)
    for key, res in results.items():
        level = {"error": logging.ERROR, "warning": logging.WARNING}.get(res["status"], logging.INFO)
        log.log(level, "preflight %s: %s", key, json.dumps(res, default=str))
    return results


def run_in_background() -> threading.Thread:
    thread = threading.Thread(target=run, name="preflight", daemon=True)
    thread.start()
    return thread


def snapshot() -> dict[str, dict[str, Any]]:
    with _lock:
        return {k: dict(v) for k, v in RESULTS.items()}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for noisy in ("pinecone", "pinecone_plugin_interface"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if (REPO_ROOT / ".env").is_file():  # same rule as the launcher: never override real env vars
        from dotenv import load_dotenv

        load_dotenv(REPO_ROOT / ".env", override=False)
    out = run()  # services/<name>/.env files are merged per service, as for the real processes
    print(json.dumps(out, indent=2, default=str))
    raise SystemExit(1 if any(r["status"] == "error" for r in out.values()) else 0)
