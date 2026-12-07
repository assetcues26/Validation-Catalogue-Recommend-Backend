# Additional Asset Backend (FastAPI)

> **Monorepo note:** the `additional_asset` package now lives in `packages/additional_asset`, shared with the other service (validation-catalogue-recommend); this service runs it with profile `aa`. See packages/README.md.

Independent **FastAPI** service that generates asset fields from two photos, then **fetches** category / subcategory / make-model (and related ids/names) from **Pinecone**. It never invents master-data rows — classification fields come from the best-fit Pinecone candidate (or stay null).

Optional **cost recommendation** (`COST_RECOMMENDATION_ENABLED`) estimates a new corporate buying price range (L–U) from Phase 1 identity. It is **off by default**, runs as a **separate text-only LLM call in parallel with Pinecone** (not inside unified Phase 1), and soft-fails so catalogue/tag results still return.

Same pipeline and `additional_asset/` package as the Azure Functions sibling; only the HTTP entrypoint is FastAPI (`main.py`).

| | |
|---|---|
| **Version** | `2.0.0` (`additional_asset.__version__`) |
| **Runtime** | Python **≥ 3.11**, Uvicorn |
| **Models** | Gemini (vision + text + embeddings) via `google-genai` |
| **Vector store** | Pinecone (customer-scoped master data) |
| **Barcode** | `zxing-cpp` (optional; can be disabled) |
| **Sibling UI** | `AA_Frontend` (static HTML/CSS/JS client) |
| **Repo** | https://github.com/assetcues26/Additional-Asset-Backend-FastAPI |

---

## Pipeline

1. Parse **multipart** (image files) or **JSON** (base64) — auto-detected from `Content-Type`
2. Image prepare (resize → JPEG; edges from `ASSET_IMAGE_MAX_EDGE` / `BARCODE_IMAGE_MAX_EDGE`)
3. **Pixel gate** (`BLANK_IMAGE_GATE_ENABLED`; when off → skip)
4. **Phase 1 routing**
   - `PHASE1_CONTENT_ROUTE_ENABLED=true`: skip blind view; content-route prompt
   - `PHASE1_CONTENT_ROUTE_ENABLED=false` (legacy):
     - `BLIND_VIEW_ENABLED=true` (default): blind view ×2 → slot swap
     - `BLIND_VIEW_ENABLED=false`: skip blind view; upload slot order
5. **Parallel after route:** **zxing ∥ (Phase 1 → Pinecone [∥ cost])** — Pinecone (and cost, when enabled) wait only on Phase 1, not zxing. Same merge rule: zxing hit replaces LLM barcode.
6. Phase 1 Gemini call: analysis, name, description, condition, tag (vision) — **no cost fields in this call**
7. After Phase 1 (overlapped):
   - Pinecone query when `INCLUDE_PINECONE_LOOKUP=true` (filter by `customerid`; optional category/asset-class filters) → selection LLM → join ids/names
   - Cost recommendation when `COST_RECOMMENDATION_ENABLED=true`: text-only Gemini using Phase 1 `detectedAsset` + truncated `imageAnalysis` → market L–U (soft-fail → nulls)
8. Join zxing + `merge_tag_fields` (zxing preferred on hit)
9. HTTP response mapped to **PascalCase** business field names (`to_external_response`)
10. Structured step logs; optional file mirror under `debug/<request_id>.jsonl`

Clients should allow **≥ 120 s** for a full analyze request.

---

## API

Base prefix: `/api`.

### `POST /api/additional_asset`

| Field | Required | Notes |
|-------|----------|--------|
| `assetimage` / `AssetImage` | yes | File (multipart) or base64 / data-URL (JSON) |
| `barcodeimage` / `BarcodeImage` | yes | Tag / barcode photo |
| `customerid` / `CustomerId` | yes | Positive integer |
| `categoryid` / `CategoryId` | no | Scoped Pinecone filter when set |
| `assetclassid` / `AssetClassId` | no | Scoped Pinecone filter when set |

**JSON example:**

```json
{
  "AssetImage": "<base64 or data:image/...;base64,...>",
  "BarcodeImage": "<base64>",
  "CustomerId": 123,
  "CategoryId": 456,
  "AssetClassId": 789
}
```

| Code | When |
|------|------|
| `200` | Success (including soft failures: null master-data / partial tag) |
| `400` | Payload validation, or pipeline `IMAGE_*` errors |
| `502` | Phase 1 hard failure (`PHASE1_*`) |
| `500` | Unhandled server error |

**Response keys (external):**  
`ImageAnalysis`, `AssetName`, `Description`, `AssetClassName`, `MakeModel`, `CategoryName`, `SubCategoryName`, `MakeModelId`, `CategoryId`, `CustomerId`, `AssetClassId`, `SubCategoryId`, `AssetCondition`, `TagNumber`, `CostRecommendation`, `SuggestedSerialNo`, `SuggestedUserName`, `msg`, plus `request_id`, `llm_provider`, `timings_ms`, `llm_usage`, `error`.

**Serial number and employee name** (read from the photos, not verified):

- `SuggestedSerialNo`: the maker's serial number of the tagged asset (label, nameplate, the asset's own screen, or a handwritten note on the asset, next to S/N, Serial No., Serial Number, Service Tag and similar). Never the tag number: a value equal to Gemini's own Phase 1 tag reading becomes `null` (zxing's decode is not used for this check).
- `SuggestedUserName`: names in English letters from employee ID cards or badges, then names handwritten on a note or sticker on the asset, joined with `", "`. Printed "Allotted to" / "Issued to" labels, desk nameplates and names on screens, papers or visiting cards are ignored.
- `msg`: specific sentences built by code from what Gemini reported (no extra tokens), or `null` when nothing needs checking (no names, one ID-card name, printed-label serial). Names first, then the serial, then "Please verify." Examples: "The ID card shows Ravi Kumar, but a handwritten note shows Anita Shah.", "Two ID cards were found: Ravi Kumar and Anita Shah.", "Employee name Anita Shah was read from a handwritten note.", "Handwritten notes show different names: A and B.", "Serial number 5CD1234ABC was read from a handwritten note.", "Serial number 5CD1234ABC was read from a screen."
- With `LLM_EXTRACTION_MSG_ENABLED=true`, a due `msg` (handwritten, screen, several names) uses Gemini's own sentence (`extraction_note`, max 20 words) instead of the code sentences. Code still decides whether a `msg` appears, and falls back to the code sentences when the note is missing, too long, not plain English, or when code changed a value Gemini reported. The failure message below stays fixed.
- Nothing found: all three are `null` (no `msg`). Extraction failed (the call failed after its retries, or with the switch off Phase 1's reply had none of the extraction keys): the fields are `null` and `msg` is "Serial number and employee name could not be read. Please check them manually." The rest of the response is not affected. With `SEPARATE_FIELD_EXTRACTION_ENABLED=false` (default) the rules are added to the Phase 1 prompt, so there is no extra call (their tokens are part of `llm_usage.by_phase.unified_phase1`). With `true` they come from one small extra Gemini call run in parallel with the main work (`timings_ms.field_extraction`, `timings_ms.field_extraction_wait`, `llm_usage.by_phase.field_extraction`).

`CostRecommendation` is **always** present. When cost is disabled or soft-fails, every nested field is `null`.

```json
"CostRecommendation": {
  "CostLowerBound": null,
  "CostUpperBound": null,
  "PredictedCost": null,
  "CostRange": null,
  "Currency": null,
  "IdentifiedModel": null,
  "AssetClass": null,
  "ValuationConfidence": null,
  "CostReasoning": null,
  "ModelReleaseYear": null,
  "ModelEndYear": null
}
```

When `COST_RECOMMENDATION_ENABLED=true` and the call succeeds, bounds are filled (example):

```json
"CostRecommendation": {
  "CostLowerBound": 45000.0,
  "CostUpperBound": 72000.0,
  "PredictedCost": 58500.0,
  "CostRange": "45000-72000",
  "Currency": "INR",
  "IdentifiedModel": "ASUS Vivobook S",
  "AssetClass": "laptop",
  "ValuationConfidence": 0.82,
  "CostReasoning": "India new corporate buying range for this consumer laptop line.",
  "ModelReleaseYear": 2023,
  "ModelEndYear": null
}
```

Timings may include `cost_recommendation` and `cost_pinecone_wall` (wall clock of the overlapped Pinecone + cost window). `llm_usage.by_phase.cost_recommendation` appears only when the cost call ran.

### `GET /api/health`

```json
{
  "status": "healthy",
  "service": "additional-asset",
  "model_active": "...",
  "text_model": "...",
  "pinecone_lookup": true,
  "cost_recommendation": false,
  "cost_currency": "INR",
  "cost_market": "India",
  "pixel_gate": true,
  "phase1_content_route": false,
  "blind_view": true,
  "accept_multipart": true,
  "accept_json": true,
  "timestamp": "..."
}
```

---

## Local setup

Prerequisites: Python 3.11+.

```bash
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS / Linux
# source .venv/bin/activate

pip install -r requirements.txt
copy .env.example .env   # Windows
# cp .env.example .env   # macOS / Linux
```

Fill at least:

- `GEMINI_API_KEY`
- `PINECONE_API_KEY`
- `PINECONE_INDEX_NAME`

Start:

```bash
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

- Health: `http://localhost:8000/api/health`
- Docs: `http://localhost:8000/docs`

### Frontend (`AA_Frontend`)

In API settings, set base URL to:

```text
http://localhost:8000
```

CORS defaults to `*` (`CORS_ALLOW_ORIGINS`).

---

## Environment variables

| Variable | Default | Notes |
|----------|---------|-------|
| `GEMINI_API_KEY` | — | **Required** for live calls; with `LLM_PROVIDER=openai` still required for the embeddings while Pinecone lookup is on |
| `LLM_PROVIDER` | `gemini` | `openai` sends every text and vision call to OpenAI (`OPENAI_API_KEY`, `OPENAI_MODEL_NAME`); see the root README |
| `GEMINI_USE` | `true` | Older switch: `false` selects OpenAI when `LLM_PROVIDER` is unset |
| `GEMINI_MODEL_NAME` | `gemini-3.5-flash-lite` | Vision + unified Phase 1 |
| `GEMINI_TEXT_MODEL_NAME` | `gemini-3.5-flash-lite` | Pinecone selection |
| `GEMINI_CALL_TIMEOUT_SEC` | `30` | Per LLM call |
| `GEMINI_MAX_OUTPUT_TOKENS` | `2000` | Cap for larger prompts |
| `GEMINI_DEFAULT_OUTPUT_TOKENS` | `500` | Default generation budget |
| `ASSET_IMAGE_MAX_EDGE` | `896` | Longest edge after prepare |
| `BARCODE_IMAGE_MAX_EDGE` | `768` | Longest edge after prepare |
| `IMAGE_JPEG_QUALITY` | `80` | Prepare quality |
| `BLANK_IMAGE_GATE_ENABLED` | `true` | Pixel gate on/off |
| `PHASE1_CONTENT_ROUTE_ENABLED` | `false` | Content-route Phase 1 |
| `BLIND_VIEW_ENABLED` | `true` | Legacy path; ignored when content-route is on |
| `SEPARATE_FIELD_EXTRACTION_ENABLED` | `false` | Serial number + employee name: `false` = rules added to the Phase 1 prompt (no extra call); `true` = own small Gemini call in parallel (Phase 1 prompt unchanged) |
| `LLM_EXTRACTION_MSG_ENABLED` | `false` | `msg` wording for the serial / employee name: `false` = specific sentences built by code (no extra tokens); `true` = Gemini's own short note (max 20 words), with the code sentences as fallback |
| `CONDITION_DETAIL_LEVEL` | `minimal` | Condition prompt detail |
| `PHASE2_IMAGE_ANALYSIS_MAX_CHARS` | `350` | Truncation into Pinecone search text |
| `PROMPT_HOT_RELOAD` | `false` | Reload `.md` prompts each call (dev) |
| `PROMPT_CACHE_HOIST` | `true` | Hoist `[[VARCTX_*]]` for cache friendliness |
| `EMBEDDING_MODEL_NAME` | `gemini-embedding-001` | Pinecone query embedding |
| `EMBEDDING_DIMENSION` | `1536` | Must match index |
| `PINECONE_API_KEY` | — | **Required** when lookup enabled |
| `PINECONE_INDEX_NAME` | — | **Required** when lookup enabled |
| `INCLUDE_PINECONE_LOOKUP` | `true` | If false → classification fields null |
| `PINECONE_TOP_K` | `10` | Candidate count |
| `PINECONE_ASSET_CLASS_SCOPE_ENABLED` | `true` | Apply `AssetClassId` filter when provided |
| `PINECONE_CATEGORY_SCOPE_ENABLED` | `true` | Retained for compatibility |
| `COST_RECOMMENDATION_ENABLED` | `false` | Off = no cost LLM; on = text-only cost ∥ Pinecone after Phase 1 |
| `COST_CURRENCY` | `INR` | Currency code returned / priced in |
| `COST_MARKET` | `India` | Pricing market label in the cost prompt |
| `COST_CALL_MAX_TOKENS` | `1400` | Dedicated cost-call output budget (not shared with Phase 1) |
| `BARCODE_DECODE_ENABLED` | `true` | zxing path on/off |
| `ADDITIONAL_ASSET_ACCEPT_MULTIPART` | `true` | Hard-disable multipart |
| `ADDITIONAL_ASSET_ACCEPT_JSON` | `true` | Hard-disable JSON |
| `ADDITIONAL_ASSET_LOG_CANDIDATES` | `true` | Log Pinecone candidate list |
| `LOG_LEVEL` | `INFO` | Root log level |
| `DEBUG_LOG_TO_FILE` | `false` | Prefer `false` in cloud (ephemeral disk) |
| `DEBUG_LOG_DIR` | `debug` | Directory for per-request debug logs |
| `CORS_ALLOW_ORIGINS` | `*` | Comma-separated origins, or `*` |

See `.env.example` for a ready template; cost flags also live in local `.env`. **Never commit `.env`.**

### Cost recommendation (toggle)

| Value | Behaviour |
|-------|-----------|
| `COST_RECOMMENDATION_ENABLED=false` | Existing latency; `CostRecommendation` all null; debug logs `skipped` |
| `COST_RECOMMENDATION_ENABLED=true` | After Phase 1, cost runs **in parallel with Pinecone**; restart Uvicorn after changing `.env` |

Cost failures never fail the HTTP request (soft-fail → null cost fields). Phase 1 identity/tag/condition prompts are unchanged.

---

## Layout

```
main.py                 # FastAPI routes: /api/additional_asset, /api/health
requirements.txt        # production deps
.env.example            # env template (commit this)
.env                    # secrets + local flags (gitignored)
.gitignore              # ignores .env, debug/, .venv/, caches
README.md

additional_asset/       # business logic (pipeline, Gemini, Pinecone, cost, prompts)
  core/                 # config, models
  prompts/              # builders + cost_recommend.py
  prompts/md/           # REQUIRED at runtime — ship with the deploy (incl. cost_*.md)
  services/             # pipeline, pinecone, cost_recommend_service, …
  utils/

debug/                  # local step-log mirrors (gitignored)
```

---

## Deploy (Render)

1. Connect this GitHub repo to a Render **Web Service**.
2. Build: `pip install -r requirements.txt`
3. Start:

```bash
uvicorn main:app --host 0.0.0.0 --port $PORT
```

4. Set environment variables in the Render dashboard (at least Gemini + Pinecone keys and index name).
5. Confirm the deploy includes `additional_asset/prompts/md/`.
6. Allow enough request timeout for long Gemini/Pinecone runs (≥ 120 s recommended).
