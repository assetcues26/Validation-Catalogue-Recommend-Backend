# `additional_asset` — shared package (version 3.2.0)

One package used by both services, replacing the two diverged copies (REVIEW.md R-011):

| Service | Profile | Uses |
|---|---|---|
| `services/additional-asset` | `aa` | the whole pipeline (`services/pipeline.py`), models, cost recommendation |
| `services/validation-catalogue-recommend` | `vcr` | Gemini client, Pinecone, image, barcode, prompts, logging, `_apply_masterdata_join`, `AdditionalAssetRequest` |

## Profiles keep each service's behaviour

Settings whose defaults differed between the two former copies follow `ASSET_AI_PROFILE`
(`core/config.py`: `profile()`, `is_vcr()`). An environment variable always overrides the default.

| Setting | `vcr` default | `aa` default |
|---|---|---|
| `GEMINI_CALL_TIMEOUT_SEC` | 10 s (10 s floor) | 30 s |
| `GEMINI_THINKING_LEVEL` | `MINIMAL` | SDK default |
| `GEMINI_EXPLICIT_CACHE_ENABLED` | on | off |
| `GEMINI_SDK_SINGLE_ATTEMPT` | on | off |
| `GEMINI_CAPACITY_BACKOFF` | on (up to 12 s after 503/429) | off (1 s, 2 s, 4 s) |
| `ASSET_IMAGE_MAX_EDGE` / `BARCODE_IMAGE_MAX_EDGE` / `IMAGE_JPEG_QUALITY` | 1024 / 1024 / 82 | 896 / 768 / 80 |
| `IMAGE_JPEG_OPTIMIZE` | off | on |
| Content routing | `VCR_CONTENT_ROUTE_ENABLED`, on when unset | `PHASE1_CONTENT_ROUTE_ENABLED`, off |
| `BLIND_VIEW_ENABLED` | off (never with content routing) | on |

`tests/test_shared_package.py` checks this against `tests/golden/*.json`, recorded from the two
copies before the merge: every recorded config value, the exact Gemini request settings and
retry backoff, and an end-to-end additional-asset run (both routes, real barcode decode) must
stay identical. A deliberate behaviour change means re-recording the golden files.

What both services now share that used to exist in one copy only:
- VCR's barcode decoder: size caps, deadline and cancellation (fixes R-009 for AA; AA's pipeline
  uses `BARCODE_DECODE_BUDGET_SEC`, default 2.2 s).
- VCR's thread-safe Pinecone index, faster blank-frame check and better Gemini error logs.
- AA's cost recommendation and response models.

## LLM providers (3.1.0)

`core/config.py: llm_provider()` reads `LLM_PROVIDER` (`gemini` default, or `openai`; unset, the
older `GEMINI_USE=false` means OpenAI). `services/gemini_client.call_llm_with_retry` keeps one
retry loop and sends each attempt to Gemini (`_gemini_attempt`, unchanged) or to
`services/openai_client.generate` (Chat Completions with images as data URLs, JSON mode,
streaming, usage with cached tokens). VCR's validator loop (`asset_validator/services/gemini_service.py`)
uses the same adapter. `generate_embedding` always uses Gemini.

`tests/test_llm_providers.py` fakes the OpenAI SDK and checks the request format, parameter
fallback, retries, streaming, both validator paths, the gateway preflight, and an end-to-end AA run
that must give the golden Gemini answer from the same model replies.

## How the services load it

- Through the gateway: the launcher puts `packages/` on `PYTHONPATH` and sets `ASSET_AI_PROFILE`
  per service process (forced, so one shared setting cannot give both services the same profile).
- Standalone (`uvicorn main:app` from a service folder): each `main.py` adds `packages/` to
  `sys.path` and sets its profile before importing the package.
- Anything else (scripts, notebooks): set `PYTHONPATH=<repo>/packages` and `ASSET_AI_PROFILE`.

Change it once here; both services pick it up. Bump `__version__` in `__init__.py` with each change.
