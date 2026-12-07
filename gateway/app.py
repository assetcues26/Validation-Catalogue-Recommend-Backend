"""Public entry point: one port, path-based routing to the isolated backend services.

Public routes (contracts unchanged from the standalone services):
  POST /api/validation_catalogue   -> validation-catalogue-recommend
  POST /api/additional_asset       -> additional-asset
  GET  /api/health                 -> aggregated status of both services + startup checks
                                      (summary by default; full detail with GATEWAY_HEALTH_DETAILS=true)
  GET  /readyz                     -> readiness for the Azure Health Check: both service processes answer
  GET  /healthz                    -> gateway liveness only (no upstream calls)
  ANY  /vcr/<path>, /aa/<path>     -> raw passthrough (e.g. /vcr/docs); only with GATEWAY_PASSTHROUGH_ENABLED=true
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect

from gateway import preflight
from gateway.services import BY_KEY, SERVICES, Service, route_for

log = logging.getLogger("gateway")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "on")


# Slightly above VCR's own MAX_REQUEST_BODY_BYTES default (25 MiB) so VCR, not the gateway,
# produces its detailed validation error. additional-asset has no body limit of its own, so
# for it this is the only cap (REVIEW.md R-060).
MAX_BODY_BYTES = int(os.getenv("GATEWAY_MAX_BODY_BYTES", str(26 * 1024 * 1024 + 64 * 1024)))
# Azure App Service's front end drops requests after 230 s; stay below it.
UPSTREAM_TIMEOUT_SEC = float(os.getenv("GATEWAY_UPSTREAM_TIMEOUT_SEC", "220"))
# Waiting for a free upstream connection longer than this means the service is saturated: fail fast.
POOL_TIMEOUT_SEC = float(os.getenv("GATEWAY_POOL_TIMEOUT_SEC", "10"))
# Per service. Sized for 500 simultaneous requests per service (REVIEW.md R-013) so the gateway is
# never the queue: each service now runs PIPELINE_MAX_WORKERS (default 500) pipelines at once.
MAX_CONNECTIONS_PER_SERVICE = int(os.getenv("GATEWAY_MAX_CONNECTIONS_PER_SERVICE", "512"))

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
}


class BodyTooLarge(Exception):
    """Raised from the request-body stream once MAX_BODY_BYTES is exceeded (chunked or lying Content-Length)."""


@asynccontextmanager
async def lifespan(app: FastAPI):
    # One pool per service so a backlog on one service cannot starve the other, plus a small
    # separate client for health probes. trust_env=False: proxy env vars meant for the services'
    # outbound calls must never capture these loopback hops.
    app.state.clients = {
        s.key: httpx.AsyncClient(
            timeout=httpx.Timeout(UPSTREAM_TIMEOUT_SEC, connect=5.0, pool=POOL_TIMEOUT_SEC),
            limits=httpx.Limits(
                max_connections=MAX_CONNECTIONS_PER_SERVICE,
                max_keepalive_connections=min(128, MAX_CONNECTIONS_PER_SERVICE),
            ),
            follow_redirects=False,
            trust_env=False,
        )
        for s in SERVICES
    }
    app.state.health_client = httpx.AsyncClient(
        timeout=httpx.Timeout(5.0), limits=httpx.Limits(max_connections=8), trust_env=False
    )
    try:
        yield
    finally:
        for client in app.state.clients.values():
            await client.aclose()
        await app.state.health_client.aclose()


app = FastAPI(title="asset-ai-gateway", version="1.1.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


# ---------------------------------------------------------------- CORS for gateway-owned responses
def _cors_origins() -> list[str]:
    raw = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "*").split(",") if o.strip()]
    return raw or ["*"]


def _cors_headers(request: Request | None) -> dict[str, str]:
    """Same policy as the services (VCR main.py): '*' without credentials, else exact origins with credentials."""
    origin = request.headers.get("origin") if request is not None else None
    if not origin:
        return {}
    allowed = _cors_origins()
    if allowed == ["*"]:
        return {"access-control-allow-origin": "*"}
    if origin in allowed:
        return {"access-control-allow-origin": origin, "access-control-allow-credentials": "true", "vary": "Origin"}
    return {}


def _error(code: str, detail: str, status: int, request_id: str | None = None, request: Request | None = None, headers: dict[str, str] | None = None) -> JSONResponse:
    request_id = request_id or str(uuid.uuid4())
    return JSONResponse(
        status_code=status,
        content={
            "request_id": request_id,
            "error": code,
            "detail": detail,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        headers={"x-request-id": request_id, **_cors_headers(request), **(headers or {})},
    )


# ---------------------------------------------------------------- proxying
def _client_ip(request: Request) -> str:
    """The client as seen by the App Service front end: the RIGHT-most X-Forwarded-For entry.

    Left-most entries are whatever the caller sent and cannot be trusted. App Service appends
    the real address, sometimes as ip:port.
    """
    xff = request.headers.get("x-forwarded-for")
    candidate = xff.split(",")[-1].strip() if xff else (request.client.host if request.client else "")
    if candidate.count(":") == 1:  # IPv4 with port; leave IPv6 untouched
        candidate = candidate.split(":", 1)[0]
    return candidate


def _forward_headers(request: Request, request_id: str) -> dict[str, str]:
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
    ip = _client_ip(request)
    if ip:
        headers["x-forwarded-for"] = ip  # one trusted hop, never the caller's own chain
    else:
        headers.pop("x-forwarded-for", None)
    headers.setdefault("x-forwarded-proto", request.url.scheme)
    headers["x-request-id"] = request_id
    return headers


async def _limited(stream, limit: int):
    total = 0
    async for chunk in stream:
        total += len(chunk)
        if total > limit:
            raise BodyTooLarge(total)
        yield chunk


def _public_location(location: str, request: Request, service: Service, public: bool) -> str:
    """Rewrite redirects that point at the internal 127.0.0.1 address to the public host."""
    if not location.startswith(service.base_url):
        return location
    path = location[len(service.base_url):] or "/"
    prefix = f"/{service.key}"
    if public and (path == prefix or path.startswith(prefix + "/")):
        path = path[len(prefix):] or "/"  # children run with --root-path /<key>
    return str(request.base_url).rstrip("/") + path


async def _proxy(request: Request, service: Service, upstream_path: str, *, public: bool) -> Response:
    request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
    headers = _forward_headers(request, request_id)

    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > MAX_BODY_BYTES:
                return _error("PAYLOAD_TOO_LARGE", f"Request body exceeds {MAX_BODY_BYTES} bytes", 413, request_id, request)
        except ValueError:
            return _error("PAYLOAD_VALIDATION_FAILED", "Invalid Content-Length header", 400, request_id, request)

    url = httpx.URL(service.base_url + upstream_path, query=request.url.query.encode("utf-8"))
    body = None
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        body = _limited(request.stream(), MAX_BODY_BYTES)  # enforced for chunked bodies too
    client: httpx.AsyncClient = request.app.state.clients[service.key]
    upstream_req = client.build_request(request.method, url, headers=headers, content=body)
    try:
        upstream = await client.send(upstream_req, stream=True)
    except BodyTooLarge:
        return _error("PAYLOAD_TOO_LARGE", f"Request body exceeds {MAX_BODY_BYTES} bytes", 413, request_id, request)
    except ClientDisconnect:
        log.info("[%s] client disconnected while uploading to %s", request_id, service.name)
        return Response(status_code=499)
    except httpx.ConnectError:
        log.warning("[%s] %s unavailable at %s", request_id, service.name, service.base_url)
        return _error("SERVICE_UNAVAILABLE", f"{service.name} is not reachable (starting or restarting)", 503, request_id, request, {"retry-after": "5"})
    except httpx.PoolTimeout:
        log.warning("[%s] %s saturated: no free connection within %ss", request_id, service.name, POOL_TIMEOUT_SEC)
        return _error("SERVICE_BUSY", f"{service.name} is at capacity; retry shortly", 503, request_id, request, {"retry-after": "5"})
    except httpx.TimeoutException:
        log.warning("[%s] %s timed out after %ss", request_id, service.name, UPSTREAM_TIMEOUT_SEC)
        return _error("UPSTREAM_TIMEOUT", f"{service.name} did not respond in time", 504, request_id, request)
    except httpx.HTTPError:
        log.exception("[%s] proxy error to %s", request_id, service.name)
        return _error("BAD_GATEWAY", f"Error while calling {service.name}", 502, request_id, request)

    # The gateway's own server adds date/server; content-length is recomputed for the stream.
    resp_headers = {
        k: v for k, v in upstream.headers.items() if k.lower() not in HOP_BY_HOP | {"content-length", "date", "server"}
    }
    if "location" in upstream.headers:
        resp_headers["location"] = _public_location(upstream.headers["location"], request, service, public)
    resp_headers.setdefault("x-request-id", request_id)
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers=resp_headers,
        background=BackgroundTask(upstream.aclose),
    )


# ---------------------------------------------------------------- gateway-owned endpoints
def _options_response(request: Request) -> Response:
    headers = _cors_headers(request)
    if headers:
        headers.update(
            {
                "access-control-allow-methods": "GET, OPTIONS",
                "access-control-allow-headers": request.headers.get("access-control-request-headers", "*"),
                "access-control-max-age": "600",
            }
        )
    return Response(status_code=204, headers=headers)


async def _probe(request: Request, service: Service) -> dict:
    client: httpx.AsyncClient = request.app.state.health_client
    try:
        r = await client.get(service.base_url + "/api/health")
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return {"status": "healthy" if r.status_code == 200 else "unhealthy", "http_status": r.status_code, "detail": body}
    except Exception as exc:  # noqa: BLE001 - report any failure as unavailable
        return {"status": "unavailable", "error": type(exc).__name__}


@app.get("/healthz")
async def liveness(request: Request) -> JSONResponse:
    return JSONResponse({"status": "alive", "service": "asset-ai-gateway"}, headers=_cors_headers(request))


@app.get("/readyz")
async def readiness(request: Request) -> JSONResponse:
    """Azure Health Check path: can THIS instance serve? (configuration problems are reported by /api/health)."""
    results = await asyncio.gather(*(_probe(request, s) for s in SERVICES))
    ready = all(r["status"] == "healthy" for r in results)
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "not-ready", "services": {s.key: r["status"] for s, r in zip(SERVICES, results)}},
        headers=_cors_headers(request),
    )


@app.get("/api/health")
async def health(request: Request) -> JSONResponse:
    results = dict(zip((s.key for s in SERVICES), await asyncio.gather(*(_probe(request, s) for s in SERVICES))))
    checks = preflight.snapshot()
    misconfigured = any(c.get("status") == "error" for c in checks.values())
    healthy = all(v["status"] == "healthy" for v in results.values()) and not misconfigured
    status = "healthy" if healthy else ("misconfigured" if misconfigured else "degraded")
    if _env_bool("GATEWAY_HEALTH_DETAILS", False):
        services_out, preflight_out = results, checks
    else:  # public summary: no model ids, flags, limits or index names
        services_out = {k: {"status": v["status"]} for k, v in results.items()}
        preflight_out = {k: {"status": v.get("status")} for k, v in checks.items()}
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": status,
            "service": "asset-ai-gateway",
            "services": services_out,
            "preflight": preflight_out,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        headers=_cors_headers(request),
    )


@app.options("/api/health")
@app.options("/readyz")
@app.options("/healthz")
async def gateway_options(request: Request) -> Response:
    return _options_response(request)


@app.api_route("/{key}/{path:path}", methods=["GET", "POST", "OPTIONS", "HEAD"], include_in_schema=False)
async def passthrough(key: str, path: str, request: Request):
    service = BY_KEY.get(key)
    if service is None:
        return await public_route(request)
    if not _env_bool("GATEWAY_PASSTHROUGH_ENABLED", False):
        return _error("NOT_FOUND", f"No route for {request.url.path}", 404, request=request)
    return await _proxy(request, service, "/" + path, public=False)


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"], include_in_schema=False)
async def public_route(request: Request):
    path = request.url.path
    service = route_for(path)
    if service is None:
        return _error("NOT_FOUND", f"No route for {path}", 404, request=request)
    # "/api/additional_asset/" would make FastAPI redirect to its internal address: route both forms.
    upstream_path = path.rstrip("/") or "/"
    return await _proxy(request, service, upstream_path, public=True)
