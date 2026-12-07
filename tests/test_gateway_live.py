"""Gateway against real (fake) upstream servers on loopback: the proxy round trip end to end."""

from __future__ import annotations

import socket
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.testclient import TestClient

from gateway import app as gateway_app
from gateway import preflight


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fake_service(name: str, port: int) -> FastAPI:
    app = FastAPI()

    @app.get("/api/health")
    async def health():
        return {"status": "healthy", "service": name, "model_active": "secret-model-id"}

    @app.post("/api/{route}")
    async def endpoint(route: str, request: Request):
        body = await request.body()
        if request.query_params.get("redirect"):
            return RedirectResponse(f"http://127.0.0.1:{port}/aa/api/elsewhere", status_code=307)
        return JSONResponse(
            {
                "service": name,
                "path": request.url.path,
                "query": str(request.query_params),
                "body_len": len(body),
                "xff": request.headers.get("x-forwarded-for"),
                "request_id": request.headers.get("x-request-id"),
            }
        )

    return app


@pytest.fixture(scope="module")
def upstreams():
    servers, threads, ports = [], [], {}
    for key in ("vcr", "aa"):
        port = _free_port()
        ports[key] = port
        server = uvicorn.Server(uvicorn.Config(_fake_service(key, port), host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        servers.append(server)
        threads.append(thread)
    deadline = time.monotonic() + 10
    while not all(s.started for s in servers) and time.monotonic() < deadline:
        time.sleep(0.05)
    yield ports
    for server in servers:
        server.should_exit = True
    for thread in threads:
        thread.join(timeout=5)


@pytest.fixture
def client(upstreams, monkeypatch):
    monkeypatch.setenv("VCR_INTERNAL_PORT", str(upstreams["vcr"]))
    monkeypatch.setenv("AA_INTERNAL_PORT", str(upstreams["aa"]))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # must be ignored for loopback hops
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.delenv("GATEWAY_PASSTHROUGH_ENABLED", raising=False)
    monkeypatch.delenv("GATEWAY_HEALTH_DETAILS", raising=False)
    with TestClient(gateway_app.app) as c:
        yield c
    preflight.RESULTS.clear()


def test_round_trip_routes_query_body_and_ids(client):
    r = client.post("/api/additional_asset?x=1", content=b"abc", headers={"x-request-id": "rid-123"})
    assert r.status_code == 200
    body = r.json()
    assert body["service"] == "aa" and body["path"] == "/api/additional_asset" and body["query"] == "x=1"
    assert body["body_len"] == 3
    assert body["request_id"] == "rid-123" and r.headers["x-request-id"] == "rid-123"
    assert client.post("/api/validation_catalogue", content=b"{}").json()["service"] == "vcr"


def test_trailing_slash_is_routed_not_redirected(client):
    r = client.post("/api/additional_asset/", content=b"x", follow_redirects=False)
    assert r.status_code == 200 and r.json()["path"] == "/api/additional_asset"


def test_chunked_body_over_limit_is_413(client, monkeypatch):
    monkeypatch.setattr(gateway_app, "MAX_BODY_BYTES", 1000)

    def chunks():
        for _ in range(10):
            yield b"x" * 400  # no Content-Length: sent chunked

    r = client.post("/api/additional_asset", content=chunks())
    assert r.status_code == 413 and r.json()["error"] == "PAYLOAD_TOO_LARGE"


def test_client_ip_is_rightmost_forwarded_for(client):
    r = client.post("/api/additional_asset", content=b"", headers={"x-forwarded-for": "6.6.6.6, 203.0.113.7:51234"})
    assert r.json()["xff"] == "203.0.113.7"


def test_redirect_to_internal_address_is_rewritten(client):
    r = client.post("/api/additional_asset?redirect=1", content=b"", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "http://testserver/api/elsewhere"


def test_passthrough_is_off_by_default_and_can_be_enabled(client, monkeypatch):
    assert client.get("/aa/api/health").status_code == 404
    monkeypatch.setenv("GATEWAY_PASSTHROUGH_ENABLED", "true")
    assert client.get("/aa/api/health").json()["service"] == "aa"


def test_health_summary_hides_details_unless_enabled(client, monkeypatch):
    body = client.get("/api/health").json()
    assert body["services"]["aa"] == {"status": "healthy"}
    assert "secret-model-id" not in str(body)
    monkeypatch.setenv("GATEWAY_HEALTH_DETAILS", "true")
    assert "secret-model-id" in str(client.get("/api/health").json())


def test_readyz_reflects_processes_not_config(client):
    preflight.RESULTS.update({"aa": {"status": "error"}})  # config problem: /api/health 503, /readyz still 200
    assert client.get("/api/health").status_code == 503
    assert client.get("/readyz").status_code == 200


def test_cors_on_gateway_errors_and_health_options(client, monkeypatch):
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "https://app.example")
    r = client.get("/nope", headers={"origin": "https://app.example"})
    assert r.status_code == 404 and r.headers["access-control-allow-origin"] == "https://app.example"
    r = client.options("/api/health", headers={"origin": "https://app.example", "access-control-request-method": "GET"})
    assert r.status_code == 204 and r.headers["access-control-allow-origin"] == "https://app.example"
    r = client.get("/nope", headers={"origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
