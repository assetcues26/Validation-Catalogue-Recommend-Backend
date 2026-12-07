"""Registry of the backend services hosted behind the gateway.

Each service is an unmodified FastAPI app living in its own folder under services/.
They run as separate processes because they cannot share one interpreter:

* both import a top-level package named ``additional_asset`` (two diverged forks), and
* both read the same environment variable names (GEMINI_MODEL_NAME, ASSET_IMAGE_MAX_EDGE,
  BLIND_VIEW_ENABLED, ...) where each service needs its own value.

Environment rules for a child process (applied by ``child_env``):

1. Start from the gateway's environment (App Service "App settings" land here).
2. Drop every variable that carries ANY service prefix (``VCR__``, ``AA__``).
3. Re-add this service's prefixed variables with the prefix stripped, overriding
   any shared value of the same name.

So ``GEMINI_API_KEY`` set once is shared, while ``VCR__GEMINI_MODEL_NAME`` and
``AA__GEMINI_MODEL_NAME`` give each service its own model.

``effective_env`` then adds the service's own ``services/<name>/.env`` for keys still
unset, so the final precedence is:

    VCR__X / AA__X  >  shared X (App Settings / shell / root .env)  >  services/<name>/.env  >  code default

Merging the service ``.env`` here (instead of relying on each ``main.py``'s
``load_dotenv()``) matters: both services read many settings at *import* time, before
their ``load_dotenv()`` runs, so values that only live in ``.env`` would otherwise be
ignored locally while Azure (real environment variables) honours them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SEPARATOR = "__"


@dataclass(frozen=True)
class Service:
    key: str  # short id, also the URL prefix for passthrough (/vcr/..., /aa/...)
    name: str
    folder: Path  # working directory of the child process (contains main.py)
    env_prefix: str  # e.g. "VCR" -> VCR__GEMINI_MODEL_NAME
    port_env: str
    default_port: int
    public_routes: tuple[str, ...]  # path prefixes routed to this service unchanged

    @property
    def port(self) -> int:
        return int(os.getenv(self.port_env, str(self.default_port)))

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


SERVICES: tuple[Service, ...] = (
    Service(
        key="vcr",
        name="validation-catalogue-recommend",
        folder=REPO_ROOT / "services" / "validation-catalogue-recommend",
        env_prefix="VCR",
        port_env="VCR_INTERNAL_PORT",
        default_port=8001,
        public_routes=("/api/validation_catalogue",),
    ),
    Service(
        key="aa",
        name="additional-asset",
        folder=REPO_ROOT / "services" / "additional-asset",
        env_prefix="AA",
        port_env="AA_INTERNAL_PORT",
        default_port=8002,
        public_routes=("/api/additional_asset",),
    ),
)

BY_KEY = {s.key: s for s in SERVICES}


def child_env(service: Service, base: dict[str, str] | None = None) -> dict[str, str]:
    base = dict(os.environ if base is None else base)
    all_prefixes = tuple(s.env_prefix.upper() + SEPARATOR for s in SERVICES)
    own_prefix = service.env_prefix.upper() + SEPARATOR

    env = {k: v for k, v in base.items() if not k.upper().startswith(all_prefixes)}
    for k, v in base.items():
        if k.upper().startswith(own_prefix):
            env[k[len(own_prefix):]] = v
    # Child processes must not inherit gateway-only knobs that could confuse uvicorn.
    env.pop("PORT", None)
    env.setdefault("PYTHONUNBUFFERED", "1")
    # Shared package (REVIEW.md R-011): both services import additional_asset from packages/,
    # each with its own profile. Forced (not a default) so one shared setting can never make
    # both services run the same profile.
    shared = str(REPO_ROOT / "packages")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (shared, env.get("PYTHONPATH", "")) if p)
    env["ASSET_AI_PROFILE"] = service.key
    return env


def service_dotenv(service: Service) -> dict[str, str]:
    """Values from services/<name>/.env (empty when the file does not exist, e.g. on Azure)."""
    path = service.folder / ".env"
    if not path.is_file():
        return {}
    from dotenv import dotenv_values

    return {k: v for k, v in dotenv_values(path).items() if v is not None}


def effective_env(
    service: Service,
    base: dict[str, str] | None = None,
    *,
    include_dotenv: bool | None = None,
) -> dict[str, str]:
    """The environment the service process will see.

    ``include_dotenv`` defaults to True only when ``base`` is None (the real process
    environment), so callers that pass an explicit ``base`` (tests) get exactly that.
    """
    env = child_env(service, base)
    if include_dotenv is None:
        include_dotenv = base is None
    if include_dotenv:
        for key, value in service_dotenv(service).items():
            env.setdefault(key, value)
    # Both services default DEBUG_LOG_TO_FILE to TRUE in code, writing employee names and image
    # analysis to debug/<request_id>.jsonl. Unless someone sets it explicitly, keep it off.
    env.setdefault("DEBUG_LOG_TO_FILE", "false")
    return env


def route_for(path: str) -> Service | None:
    for service in SERVICES:
        for prefix in service.public_routes:
            if path == prefix or path.startswith(prefix + "/"):
                return service
    return None
