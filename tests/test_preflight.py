"""Preflight: required settings and embedding dimension vs Pinecone index (Pinecone is mocked)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from gateway import app as gateway_app
from gateway import preflight
from gateway.services import BY_KEY

BASE = {
    "GEMINI_API_KEY": "g",
    "GEMINI_MODEL_NAME": "gemini-3.1-flash-lite",
    "PINECONE_API_KEY": "k",
    "PINECONE_INDEX_NAME": "master-data-vectors",
}


@pytest.fixture(autouse=True)
def gemini_models_exist(monkeypatch):
    """Never call Gemini from tests; individual tests override this."""
    monkeypatch.setattr(preflight, "_gemini_model_exists", lambda key, model: None)


@pytest.fixture
def index_1536(monkeypatch):
    monkeypatch.setattr(preflight, "_describe_index", lambda key, name: {"dimension": 1536, "metric": "cosine"})


def test_unknown_gemini_model_is_error(monkeypatch, index_1536):
    def lookup(key, model):
        if model == "gemini-retired":
            raise RuntimeError("404 NOT_FOUND models/gemini-retired is not found")

    monkeypatch.setattr(preflight, "_gemini_model_exists", lookup)
    env = {**BASE, "EMBEDDING_DIMENSION": "1536", "GEMINI_TEXT_MODEL_NAME": "gemini-retired"}
    res = preflight.check_service(BY_KEY["aa"], env)
    assert res["status"] == "error" and any("gemini-retired" in p for p in res["problems"])
    assert res["gemini"]["checked"]["gemini-3.1-flash-lite"] == "ok"


def test_gemini_network_failure_is_only_a_warning(monkeypatch, index_1536):
    def lookup(key, model):
        raise ConnectionError("temporary DNS failure")

    monkeypatch.setattr(preflight, "_gemini_model_exists", lookup)
    res = preflight.check_service(BY_KEY["aa"], {**BASE, "EMBEDDING_DIMENSION": "1536"})
    assert res["status"] == "warning"


def test_model_name_required_for_vcr_only(index_1536):
    env = {k: v for k, v in BASE.items() if k != "GEMINI_MODEL_NAME"}
    env["EMBEDDING_DIMENSION"] = "1536"
    vcr = preflight.check_service(BY_KEY["vcr"], env)
    assert vcr["status"] == "error" and any("GEMINI_MODEL_NAME" in p for p in vcr["problems"])
    assert preflight.check_service(BY_KEY["aa"], env)["status"] == "ok"  # AA defaults it


def test_unset_dimension_uses_code_default_1536_and_passes(index_1536):
    res = preflight.check_service(BY_KEY["aa"], dict(BASE))
    assert res["status"] == "ok"
    assert res["pinecone"]["configured_dimension"] == 1536 and res["pinecone"]["index_dimension"] == 1536


def test_explicit_768_against_1536_index_fails(index_1536):
    res = preflight.check_service(BY_KEY["aa"], {**BASE, "EMBEDDING_DIMENSION": "768"})
    assert res["status"] == "error"
    assert res["pinecone"]["configured_dimension"] == 768


def test_shared_1536_passes_for_both(index_1536):
    env = {**BASE, "EMBEDDING_DIMENSION": "1536"}
    assert preflight.check_service(BY_KEY["vcr"], env)["status"] == "ok"
    assert preflight.check_service(BY_KEY["aa"], env)["status"] == "ok"


def test_per_service_override_is_checked(index_1536):
    env = {**BASE, "EMBEDDING_DIMENSION": "1536", "AA__EMBEDDING_DIMENSION": "768"}
    assert preflight.check_service(BY_KEY["vcr"], env)["status"] == "ok"
    assert preflight.check_service(BY_KEY["aa"], env)["status"] == "error"


def test_invalid_or_empty_dimension_is_error(index_1536):
    assert preflight.check_service(BY_KEY["vcr"], {**BASE, "EMBEDDING_DIMENSION": ""})["status"] == "error"


def test_empty_gemini_key_is_error(index_1536):
    res = preflight.check_service(BY_KEY["vcr"], {**BASE, "GEMINI_API_KEY": "", "EMBEDDING_DIMENSION": "1536"})
    assert res["status"] == "error" and any("GEMINI_API_KEY" in p for p in res["problems"])


def test_lookup_disabled_is_skipped():
    res = preflight.check_service(BY_KEY["aa"], {"GEMINI_API_KEY": "g", "INCLUDE_PINECONE_LOOKUP": "false"})
    assert res["status"] == "ok" and res["pinecone"]["status"] == "skipped"


def test_describe_failure_is_warning_not_crash(monkeypatch):
    def boom(key, name):
        raise RuntimeError("network down")

    monkeypatch.setattr(preflight, "_describe_index", boom)
    res = preflight.check_service(BY_KEY["aa"], {**BASE, "EMBEDDING_DIMENSION": "1536"})
    assert res["status"] == "warning" and res["pinecone"]["status"] == "unknown"


def test_stalled_describe_times_out_as_warning(monkeypatch):
    import time

    monkeypatch.setattr(preflight, "_describe_index", lambda key, name: time.sleep(5))
    monkeypatch.setenv("GATEWAY_PREFLIGHT_TIMEOUT_SEC", "0.3")
    started = time.monotonic()
    res = preflight.check_service(BY_KEY["aa"], {**BASE, "EMBEDDING_DIMENSION": "1536"})
    assert time.monotonic() - started < 2
    assert res["status"] == "warning" and "TimeoutError" in res["pinecone"]["reason"]


def test_non_cosine_metric_warns(monkeypatch):
    monkeypatch.setattr(preflight, "_describe_index", lambda key, name: {"dimension": 1536, "metric": "dotproduct"})
    res = preflight.check_service(BY_KEY["aa"], {**BASE, "EMBEDDING_DIMENSION": "1536"})
    assert res["status"] == "warning" and "normalized" in res["warnings"][0]


def test_health_reports_misconfigured(monkeypatch, index_1536):
    monkeypatch.setenv("AA_INTERNAL_PORT", "1")
    monkeypatch.setenv("VCR_INTERNAL_PORT", "2")
    preflight.run({**BASE, "EMBEDDING_DIMENSION": "768"})  # 768 vs the 1536 index
    try:
        with TestClient(gateway_app.app) as client:
            body = client.get("/api/health").json()
        assert body["status"] == "misconfigured"
        assert body["preflight"]["aa"]["status"] == "error"
    finally:
        preflight.RESULTS.clear()
