# Asset AI services (monorepo)

Two FastAPI backends deployed as **one Azure App Service**, each on its own route, each with its
codebase kept separate and unmodified:

| Public route | Service | Source |
|---|---|---|
| `POST /api/validation_catalogue` | validation-catalogue-recommend (VCR) | `services/validation-catalogue-recommend/` — from `Validation-Catalogue-Recommend-Backend@feature/serialno-employee-extraction` (c0e3dff) |
| `POST /api/additional_asset` | additional-asset (AA) | `services/additional-asset/` — from `Additional-Asset-Backend-FastAPI@feature/aa-serialno-employee-extraction` (bb58541) |
| `GET /api/health` | gateway | Smoke test: 200 only if both services are healthy **and** the startup checks pass, else 503 (`degraded` / `misconfigured`). Statuses only, unless `GATEWAY_HEALTH_DETAILS=true` |
| `GET /readyz` | gateway | **Azure Health Check path**: 200 when both service processes answer (config problems do not pull the instance) |
| `GET /healthz` | gateway | Gateway liveness, no upstream calls |
| `/vcr/*`, `/aa/*` | passthrough | e.g. `/vcr/docs`, `/aa/api/health` — only with `GATEWAY_PASSTHROUGH_ENABLED=true` (local dev) |

Gateway behaviour worth knowing: one connection pool per service (a backlog on one cannot
starve the other; a saturated service gets `503 SERVICE_BUSY` + `Retry-After` within 10 s
instead of hanging), body limit enforced on chunked uploads too, client IP taken from the
right-most `X-Forwarded-For` entry (the one App Service adds), internal redirects rewritten to
the public host, CORS headers on gateway-generated responses, `$PORT` opened only after both
services answer, and a watchdog restarts a service that stops answering for ~60 s.

The gateway does not change any request/response contract: clients only change the host name.
Note that the imported feature branches themselves add three response keys to both services
(`SuggestedSerialNo`, `SuggestedUserName`, `msg`) compared with the services' main branches.
Both repos' git histories are preserved in this repo (subtree merge commits).

## Why two processes behind a gateway (not one FastAPI app)

The two services still run as **separate processes**:

1. They share one `additional_asset` package (`packages/additional_asset`, REVIEW.md R-011),
   but each selects its own behaviour with `ASSET_AI_PROFILE` (`vcr` or `aa`), which is read
   when the package is imported. Before the merge, VCR vendored a fork that had diverged both
   ways (about 1,600 lines); see [packages/README.md](packages/README.md).
2. Both read the **same env var names with different required values** (model name, image
   edges, `BLIND_VIEW_ENABLED`, `PHASE1_CONTENT_ROUTE_ENABLED`, `BLANK_IMAGE_GATE_ENABLED`,
   call timeout, …). One process has one environment.
3. Both keep module-level singletons (Gemini client, Pinecone index, prompt caches).

So `gateway/launcher.py` starts each service with `uvicorn main:app` from its own folder on
`127.0.0.1` (8001/8002), with its own environment, supervises and restarts them, and serves
`gateway/app.py` (a streaming reverse proxy) on `$PORT`.

```
            App Service ($PORT)
                   │
           gateway (FastAPI + httpx)
           ├── /api/validation_catalogue ──► 127.0.0.1:8001  VCR  (cwd services/validation-catalogue-recommend)
           └── /api/additional_asset    ──► 127.0.0.1:8002  AA   (cwd services/additional-asset)
```

### Configuration: shared vs per-service settings

| You set | VCR sees | AA sees |
|---|---|---|
| `GEMINI_API_KEY=k` | `GEMINI_API_KEY=k` | `GEMINI_API_KEY=k` |
| `VCR__GEMINI_MODEL_NAME=m1` | `GEMINI_MODEL_NAME=m1` | — |
| `AA__GEMINI_MODEL_NAME=m2` | — | `GEMINI_MODEL_NAME=m2` |

Precedence for each service (highest first):

```
VCR__X / AA__X   >   X (App Settings / shell / root .env)   >   services/<name>/.env   >   code default
```

The gateway merges `services/<name>/.env` into the service's process environment **before**
it starts. This matters: both services read many settings at *import* time, before their own
`load_dotenv()` runs, so when run standalone those `.env` values are silently ignored locally
(but honoured on Azure, where App Settings are real environment variables). Under the gateway,
local and Azure behave the same. [.env.example](.env.example) holds the team's current dev
values (secrets blank): shared keys unprefixed, service-only keys prefixed.

Note: `validation-catalogue-recommend` ignores `PHASE1_CONTENT_ROUTE_ENABLED` and
`BLIND_VIEW_ENABLED` (it follows `VCR_CONTENT_ROUTE_ENABLED`, content route ON when unset);
`additional-asset` honours them. `GET /vcr/api/health` and `/aa/api/health` show the effective
routing.

### LLM provider: Gemini or OpenAI

One setting switches every text and vision call in both services:

| Setting | Effect |
|---|---|
| `LLM_PROVIDER=gemini` (default) | Gemini, exactly as before (verified against the golden recordings) |
| `LLM_PROVIDER=openai` | OpenAI Chat Completions; needs `OPENAI_API_KEY` and `OPENAI_MODEL_NAME` (no default) |
| `VCR__LLM_PROVIDER=…` / `AA__LLM_PROVIDER=…` | a different provider per service |

- **Embeddings always use Gemini.** The Pinecone vectors were built with `gemini-embedding-001`,
  and a query vector must come from the same model. So `GEMINI_API_KEY` stays required while
  `INCLUDE_PINECONE_LOOKUP=true`, whatever the provider.
- Both providers go through the same retry loops. Call caps, backoff, the JSON retry note, VCR's
  circuit breaker and JSON fallback, and token accounting (including cached tokens) work the same
  way, and API responses report `llm_provider`: `"gemini"` or `"openai"`.
- OpenAI settings (all optional except key and model; see [.env.example](.env.example)):
  `OPENAI_TEXT_MODEL_NAME`, `OPENAI_BASE_URL` (Azure OpenAI v1 endpoint or a compatible server),
  `OPENAI_REASONING_EFFORT`, `OPENAI_IMAGE_DETAIL` (default `high`), `OPENAI_CALL_TIMEOUT_SEC`
  (default: the Gemini timeout), `OPENAI_EXTRA_OUTPUT_TOKENS` (default 1000: room for reasoning
  tokens on top of each call's cap), `OPENAI_JSON_FALLBACK_MODEL` (VCR) and `OPENAI_SERVICE_TIER`
  (for example `fast`; a tier the project cannot use is dropped with one warning, and a reply served
  on another tier is logged once). `OPENAI_API` picks the API: `chat` (Chat Completions) or
  `responses`; unset, the Responses API is used only for `OPENAI_SERVICE_TIER=ultrafast`, which no
  other API serves. Both send the same prompt, images and settings; the Responses API calls also send
  `store=false`, so OpenAI keeps no copy of the replies.
- Caching under OpenAI: OpenAI caches prompt prefixes itself. Each call also sends
  `prompt_cache_key` `<service>-<call>` (`OPENAI_PROMPT_CACHE_KEY=false` turns it off), and the long
  hoisted prompts (VCR's name match and cost check) mark their static part with an explicit cache
  breakpoint, the same prefix Gemini caches explicitly (`OPENAI_CACHE_BREAKPOINTS`). Cached tokens
  show in each response's `llm_usage.cached_tokens`, and every reply logs a line
  `openai reply label=… tier=… prompt=… cached=… cache_write=…`. Optional:
  `OPENAI_PROMPT_CACHE_RETENTION=24h`.
- Gemini-only features turn off under OpenAI: VCR's industrial photo decision and vision
  escalation (both name Gemini models). OpenAI gets the same image sizes as Gemini unless
  `GPT_ASSET_IMAGE_MAX_EDGE` / `GPT_BARCODE_IMAGE_MAX_EDGE` are set (the old GPT path used 768 / 512).
- A model that rejects an optional parameter (for example `temperature` on reasoning models) gets
  the call again without it at once, which costs no retry, and never gets it again in that process.
- Before switching production, run the same evaluation set on both providers: the prompts were
  tuned on Gemini, and a reply can be valid JSON and still differ.

### Startup checks (`gateway/preflight.py`)

Both services answer `/api/health` with "healthy" however they are configured, so the gateway
checks each service's effective settings at startup and reports them under `preflight` in
`GET /api/health` (**503 `misconfigured`** on any error):

- **`LLM_PROVIDER`** not `gemini`/`openai` → error (the service would silently use Gemini).
  With `openai`: `OPENAI_API_KEY` and `OPENAI_MODEL_NAME` must be set, each model id is looked up
  (`GATEWAY_PREFLIGHT_OPENAI=false` skips the lookup), and `GEMINI_API_KEY` plus the embedding
  model are still checked while Pinecone lookup is on.
- **`GEMINI_API_KEY` empty** → every request fails with HTTP 500.
- **`EMBEDDING_DIMENSION` ≠ Pinecone index dimension** → both services swallow Pinecone's 400
  and answer **HTTP 200 with null catalogue IDs**. Code default is now 1536 (it was 768); `master-data-vectors`
  is **1536 / cosine** (verified), so `EMBEDDING_DIMENSION=1536` is a shared setting.

Run it on demand: `python -m gateway.preflight` (exit code 1 on any error).

### Capacity (REVIEW.md R-013)

Each service now runs up to `PIPELINE_MAX_WORKERS` (default 500) requests at once; before, the
default thread pool allowed `min(32, CPUs + 4)`, which is 5-6 on a 1-2 vCPU plan, and queued
the rest. Measured on a dev machine with the pipeline stubbed to a 2.5 s Gemini-like wait:

| Test | Result |
|---|---|
| Old pool (6 threads), 60 requests at once | all 200, done in 25.7 s (queued in waves) |
| New pool, 500 requests at once, through the gateway | all 200, done in 9.5 s (p50 7.1 s) |
| Same, direct to the service (no gateway) | done in 9.4 s: the gateway adds about 0.1 s |
| 1 request through the gateway | 2.51 s: about 10 ms of gateway overhead |

The remaining ~14 ms per request is HTTP handling in one service process (Windows event loop);
Linux uses uvloop, and `SERVICE_WORKERS` (worker processes per service) or more instances split
it. Multi-worker was unreliable on Windows, so it defaults to 1: validate it in the Azure load
test (REVIEW.md TP-32) before using it. Real requests also need CPU for images (about 0.1-0.4 s
each) and Gemini quota for about 4-5 calls each; see REVIEW.md R-013 for sizing.

## Run locally

**Python 3.11** (the additional-asset baseline; verified: every pinned dependency has native
3.11 wheels for Linux and Windows, all 116 source files compile, all 101 service modules
import, and the gateway tests pass on 3.11.9). 3.11 receives security fixes until October 2027,
so plan the move to 3.12/3.13 before then; nothing in the code blocks it.

```bash
py -3.11 -m venv .venv
.venv/Scripts/pip install -r requirements.txt          # Linux/macOS: .venv/bin/pip
# Either keep each service's own services/<name>/.env (git-ignored), or: cp .env.example .env
.venv/Scripts/python -m gateway.launcher              # http://localhost:8000
```

Tests (gateway, deploy script, and service behaviour against golden recordings; Gemini, OpenAI
and Pinecone are faked, so nothing leaves the machine):

```bash
.venv/Scripts/pip install pytest==8.3.4
.venv/Scripts/python -m pytest -q tests
```

## Deploy to Azure App Service (Linux, code deployment)

1. **Plan**: Linux, **Python 3.11** (`az webapp create ... --runtime "PYTHON:3.11"`, or for an
   existing app `az webapp config set -g <rg> -n <app> --linux-fx-version "PYTHON|3.11"`).
   Use at least **P0v3 / P1v3** (VCR's history documents stalls on fractional vCPUs, and two
   services + Pillow/ZXing share the instance). Enable **Always On** so the startup warm-up
   (Gemini sockets, explicit caches, Pinecone) is not repeated on cold starts.
2. **Startup command**: `python -m gateway.launcher`
3. **App settings**: generate them from a dotenv file. Secrets become Key Vault references
   (never plain text); `DEBUG_LOG_TO_FILE=false`, `SCM_DO_BUILD_DURING_DEPLOYMENT=true` and
   `WEBSITES_CONTAINER_START_TIME_LIMIT=600` are forced; a warning reminds you to set real
   `CORS_ALLOW_ORIGINS`:

   ```bash
   python deploy/make_appsettings.py .env --key-vault <vault-name> > appsettings.json
   az webapp config appsettings set -g <rg> -n <app> --settings @appsettings.json
   ```

   Store `GEMINI-API-KEY` and `PINECONE-API-KEY` (and `OPENAI-API-KEY` when using OpenAI) in
   that Key Vault and give the Web App's managed identity "Key Vault Secrets User" on it.
4. **Health check path**: `/readyz` (not `/api/health`: a configuration error would otherwise
   make Azure pull or replace every instance; `/api/health` is for the smoke test and monitoring)
5. **Deploy** (zip deploy, from the repo root):

   ```bash
   git archive --format=zip -o app.zip HEAD
   az webapp config set -g <rg> -n <app> --startup-file "python -m gateway.launcher"
   az webapp deploy -g <rg> -n <app> --src-path app.zip --type zip
   ```

   `git archive` ships only tracked files — no `.venv`, `.env` or `debug/`.
6. **Smoke test**: `GET https://<app>.azurewebsites.net/api/health` → `"status": "healthy"`,
   both services healthy and `preflight.*.status == "ok"` (the provider's key is valid and every
   model id exists, index dimension matches `EMBEDDING_DIMENSION`). If it says `misconfigured`, see the
   reasons in Log stream (`preflight vcr/aa: ...`) or run `python -m gateway.preflight` over SSH.

Notes:
- App Service's front end ends requests at **230 s**; the gateway's upstream timeout is 220 s.
- Scale out adds instances that each run both services. To scale or release the services
  independently, deploy the same repo to two Web Apps on the same plan (startup command
  `cd services/<name> && uvicorn main:app --host 0.0.0.0 --port 8000`) and route by path with
  Front Door / APIM — the code needs no change.

## Layout

```
gateway/            launcher (process supervisor), app (reverse proxy), services (registry + env rules),
                    preflight (startup config checks)
deploy/             make_appsettings.py (dotenv -> Azure App Settings JSON with Key Vault references)
packages/additional_asset/                 shared package used by both services (profiles vcr / aa)
services/validation-catalogue-recommend/   VCR
services/additional-asset/                 AA
tests/              gateway, deploy and service tests (golden files: tests/golden/)
requirements.txt    union of both services' pins (+ openai for LLM_PROVIDER=openai)
```

