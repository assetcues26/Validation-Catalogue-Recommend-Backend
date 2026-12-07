"""Start both backend services as supervised child processes, then serve the gateway.

    python -m gateway.launcher            # Azure App Service startup command / local run

* Each service runs ``uvicorn main:app`` from its own folder on 127.0.0.1 with its own
  environment (gateway/services.py: VCR__/AA__ prefixes + services/<name>/.env).
* Startup: refuses to start if a service port is already taken (e.g. an orphan from a killed
  launcher), then waits until both services answer /api/health before opening $PORT, so App
  Service keeps traffic away while VCR's warm-up runs (bounded by GATEWAY_STARTUP_WAIT_SEC).
* A crashed child is restarted with exponential backoff (1 s .. 30 s). A child that stops
  answering /api/health for GATEWAY_WATCHDOG_FAILURES x GATEWAY_WATCHDOG_INTERVAL_SEC is
  restarted too (a hung process never exits on its own).
* The gateway listens on $PORT (App Service sets it; default 8000).
* SIGTERM/SIGINT stops the gateway and then the children.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import uvicorn

from gateway import preflight
from gateway.services import REPO_ROOT, SERVICES, Service, effective_env

log = logging.getLogger("gateway.launcher")
_stopping = threading.Event()
_PROCS: dict[str, subprocess.Popen] = {}
_READY: dict[str, threading.Event] = {s.key: threading.Event() for s in SERVICES}
# Loopback probes must never go through HTTP(S)_PROXY settings meant for outbound calls.
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _child_cmd(service: Service, env: dict[str, str] | None = None) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(service.port),
        "--root-path",
        f"/{service.key}",  # so /vcr/docs and /aa/docs load the right openapi.json
        "--timeout-keep-alive",
        "75",
        "--no-server-header",
    ]
    # SERVICE_WORKERS (per service via VCR__/AA__): uvicorn worker processes sharing the port, to use
    # more than one CPU core for image work. Each process has its own Gemini call caps and caches.
    try:
        workers = int((env or {}).get("SERVICE_WORKERS", "1").strip() or 1)
    except ValueError:
        workers = 1
    if workers > 1:
        cmd += ["--workers", str(workers)]
    return cmd


def _healthy(service: Service, timeout: float = 5.0) -> bool:
    try:
        with _NO_PROXY_OPENER.open(service.base_url + "/api/health", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001 - any failure means "not answering"
        return False


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _supervise(service: Service) -> None:
    backoff = 1.0
    interval = _float_env("GATEWAY_WATCHDOG_INTERVAL_SEC", 15.0)
    max_failures = int(_float_env("GATEWAY_WATCHDOG_FAILURES", 4))
    while not _stopping.is_set():
        started = time.monotonic()
        log.info("starting %s on 127.0.0.1:%s (cwd=%s)", service.name, service.port, service.folder)
        # Re-computed on every (re)start so an edited services/<name>/.env applies after a restart.
        env = effective_env(service)
        proc = subprocess.Popen(_child_cmd(service, env), cwd=service.folder, env=env)
        _PROCS[service.key] = proc
        ready = False
        failures = 0
        next_probe = time.monotonic()
        while proc.poll() is None and not _stopping.is_set():
            time.sleep(0.5)
            now = time.monotonic()
            if now < next_probe:
                continue
            if _healthy(service):
                if not ready:
                    log.info("%s is ready after %.1fs", service.name, now - started)
                ready, failures = True, 0
                _READY[service.key].set()
                next_probe = now + interval
            elif ready:
                failures += 1
                log.warning("%s did not answer /api/health (%s/%s)", service.name, failures, max_failures)
                if failures >= max_failures:
                    log.error("%s is hung; restarting it", service.name)
                    proc.terminate()
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
                next_probe = now + interval
            else:
                next_probe = now + 1.0  # still warming up: poll every second
        if _stopping.is_set():
            return
        log.error("%s exited with code %s", service.name, proc.returncode)
        if time.monotonic() - started > 60:
            backoff = 1.0  # it ran for a while: treat as a fresh crash
        _stopping.wait(backoff)
        backoff = min(backoff * 2, 30.0)


def _stop_children() -> None:
    _stopping.set()
    for proc in _PROCS.values():
        if proc.poll() is None:
            proc.terminate()
    deadline = time.monotonic() + 15
    for proc in _PROCS.values():
        try:
            proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()


def _load_root_dotenv() -> None:
    """Local runs: a root .env provides shared and VCR__/AA__ settings (never overrides real env vars).

    On Azure there is no .env (it is git-ignored and not deployed); App Settings are used.
    """
    path = REPO_ROOT / ".env"
    if path.is_file():
        from dotenv import load_dotenv

        load_dotenv(path, override=False)


def main() -> None:
    _load_root_dotenv()
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    missing = [s.name for s in SERVICES if not (s.folder / "main.py").is_file()]
    if missing:
        sys.exit(f"service folder(s) missing main.py: {missing}")
    busy = [f"{s.name} (127.0.0.1:{s.port})" for s in SERVICES if _port_in_use(s.port)]
    if busy:
        sys.exit(
            f"port already in use: {', '.join(busy)} - an old service process is probably still running "
            "(e.g. after the launcher was killed). Stop it, or set VCR_INTERNAL_PORT / AA_INTERNAL_PORT."
        )

    shutdown = threading.Event()
    server_box: dict[str, uvicorn.Server] = {}

    def _on_signal(signum, _frame):  # noqa: ANN001
        log.info("signal %s received, shutting down", signum)
        shutdown.set()
        if "server" in server_box:
            server_box["server"].should_exit = True

    # Installed BEFORE the children start, so a SIGTERM during warm-up still stops them.
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    try:
        for service in SERVICES:
            threading.Thread(target=_supervise, args=(service,), name=f"supervise-{service.key}", daemon=True).start()

        # Startup checks (Gemini key + models, embedding dimension vs Pinecone); reported in /api/health.
        if os.getenv("GATEWAY_PREFLIGHT_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on"):
            preflight.run_in_background()

        wait = _float_env("GATEWAY_STARTUP_WAIT_SEC", 300.0)
        deadline = time.monotonic() + wait
        for service in SERVICES:
            while not _READY[service.key].is_set() and not shutdown.is_set() and time.monotonic() < deadline:
                _READY[service.key].wait(timeout=0.5)
            if not _READY[service.key].is_set() and not shutdown.is_set():
                log.error("%s not ready after %.0fs; opening the gateway anyway (requests get 503 until it is)", service.name, wait)
        if shutdown.is_set():
            return

        port = int(os.getenv("PORT") or os.getenv("WEBSITES_PORT") or "8000")
        config = uvicorn.Config(
            "gateway.app:app",
            host=os.getenv("GATEWAY_HOST", "0.0.0.0"),
            port=port,
            # The client IP is taken from the right-most X-Forwarded-For entry in gateway/app.py;
            # uvicorn's proxy-header handling would trust caller-supplied (left-most) values.
            proxy_headers=False,
            timeout_keep_alive=75,
            server_header=False,
        )
        server_box["server"] = uvicorn.Server(config)
        # uvicorn installs its own SIGINT/SIGTERM handlers inside run(); those also stop it.
        server_box["server"].run()
    finally:
        _stop_children()


if __name__ == "__main__":
    main()
