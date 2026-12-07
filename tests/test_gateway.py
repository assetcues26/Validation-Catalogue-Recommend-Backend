"""Gateway unit tests (no network, no LLM): routing table and per-service env isolation."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from gateway import app as gateway_app
from gateway.services import BY_KEY, child_env, route_for


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/api/validation_catalogue", "vcr"),
        ("/api/validation_catalogue/", "vcr"),
        ("/api/additional_asset", "aa"),
        ("/api/additional_asset/x", "aa"),
        ("/api/additional_assetX", None),  # prefix must end at a path boundary
        ("/api/health", None),  # served by the gateway itself
        ("/", None),
    ],
)
def test_route_for(path, expected):
    service = route_for(path)
    assert (service.key if service else None) == expected


def test_child_env_prefix_override_and_isolation():
    base = {
        "GEMINI_API_KEY": "shared",
        "GEMINI_MODEL_NAME": "shared-model",
        "VCR__GEMINI_MODEL_NAME": "vcr-model",
        "AA__GEMINI_MODEL_NAME": "aa-model",
        "AA__COST_RECOMMENDATION_ENABLED": "true",
        "PORT": "8000",
    }
    vcr = child_env(BY_KEY["vcr"], base)
    aa = child_env(BY_KEY["aa"], base)

    assert vcr["GEMINI_API_KEY"] == aa["GEMINI_API_KEY"] == "shared"
    assert vcr["GEMINI_MODEL_NAME"] == "vcr-model"
    assert aa["GEMINI_MODEL_NAME"] == "aa-model"
    assert aa["COST_RECOMMENDATION_ENABLED"] == "true"
    assert "COST_RECOMMENDATION_ENABLED" not in vcr
    # No prefixed keys leak into either child, and the gateway's PORT is not inherited.
    for env in (vcr, aa):
        assert not any(k.startswith(("VCR__", "AA__")) for k in env)
        assert "PORT" not in env


def test_unknown_route_404_and_oversized_body_413():
    with TestClient(gateway_app.app) as client:
        r = client.get("/nope")
        assert r.status_code == 404 and r.json()["error"] == "NOT_FOUND"
        r = client.post(
            "/api/additional_asset",
            content=b"{}",
            headers={"content-type": "application/json", "content-length": str(gateway_app.MAX_BODY_BYTES + 1)},
        )
        assert r.status_code == 413


def test_upstream_down_returns_503(monkeypatch):
    monkeypatch.setenv("AA_INTERNAL_PORT", "1")  # nothing listens on port 1
    with TestClient(gateway_app.app) as client:
        r = client.post("/api/additional_asset", json={})
        assert r.status_code == 503 and r.json()["error"] == "SERVICE_UNAVAILABLE"


def test_health_degraded_when_services_down(monkeypatch):
    monkeypatch.setenv("AA_INTERNAL_PORT", "1")
    monkeypatch.setenv("VCR_INTERNAL_PORT", "2")
    with TestClient(gateway_app.app) as client:
        r = client.get("/api/health")
        assert r.status_code == 503
        assert r.json()["services"]["aa"]["status"] == "unavailable"
