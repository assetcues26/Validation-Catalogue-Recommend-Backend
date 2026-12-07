# Validation and Catalogue Recommend

> **Monorepo note:** the `additional_asset` package now lives in `packages/additional_asset`, shared with the other service (additional-asset); this service runs it with profile `vcr`. See packages/README.md.

FastAPI service that **wires existing logic** (does not rewrite prompts/rules):

1. **Additional Asset FastAPI** (`additional_asset/`) — image prep, unified Phase 1 generation, Pinecone catalogue join  
2. **validation-ai-backend** (`asset_validator/`) — name/description match + tag/barcode match  

Orchestration-only code lives in `validation_catalogue/`.

---

## Pipeline

Same Stage A / B / C / D business logic, orchestrated with **overlap** for lower latency
(`validation_catalogue/services/stage_orchestrator.py`):

```
POST /api/validation_catalogue
  preprocess → blind_view → route
       │
       ├─ zxing ──────────┐  (parallel)
       └─ unified Phase 1 ┘
            │
            └─ Phase 1 ready → name match FIRST (when AssetName/Description present)
                   │
                   ├─ NameDescriptionMatch != Y  → skip tag / cost / Pinecone AI
                   │                              return those verdicts as N/A
                   └─ NameDescriptionMatch == Y (or name not requested)
                         ├─ early/full tag match
                         ├─ cost LLM (when INCLUDE_COST_* rules)
                         └─ Pinecone catalogue

  After catalogue + cost LLM: category policy + ManualReview (soft; never hard-fails)
  HTTP response waits until name + tag + catalogue + cost finish
  (hung ZXing may be abandoned after gemini_call_timeout_sec)
```

| Stage | When | Source |
|--------|------|--------|
| A Generation | Always | AA preprocess + blind view, then **zxing ∥ unified Phase 1**, tag/condition merge |
| B Name match | AssetName and/or Description present | Starts as soon as Phase 1 is ready (**gate** for other validations) |
| B Tag match | TagNumber present **and** name passed (or name not requested) | Early Y on clear ZXing decode; else full tag; **N/A** if name failed |
| C Pinecone | `INCLUDE_PINECONE_LOOKUP=true` **and** name passed (or name not requested) | Skipped as `pinecone_mode=skipped_name_fail` when name failed |
| D Cost | Cost env rules **and** name passed (or name not requested) | validation cost reuse; **N/A** if name failed; FAIL → **ManualReview** only |

If **neither** name nor description nor tag is provided → Stage B is skipped; Pinecone/cost can start after Phase 1.

**Name-fail gate:** when name/description is sent and `NameDescriptionMatch` is not `Y`, tag match, cost check, and Pinecone selection are **not** sent to AI; match/check fields are returned as `N/A`. Settlement rules for stages that do run are unchanged.

### Pinecone when `NameDescriptionMatch == Y`

| User provided | Search text |
|---------------|-------------|
| Description only | user Description + LLM DetectedAsset + truncated ImageAnalysis |
| AssetName only | user AssetName + LLM Description + truncated ImageAnalysis |
| Both | user AssetName + user Description + truncated ImageAnalysis |

Vision type filter is **skipped** on Y. Selection prompt + pick/join stay Additional Asset.

When match is **N** or matching was skipped → AA vision path (`DetectedAsset + Description + truncated analysis`), filter **on**.

`ImageAnalysis` from Phase 1 is **not** hard-capped in the unified call (prompt soft-target ~60 words). Downstream Pinecone / name-match inject truncate via `PHASE2_IMAGE_ANALYSIS_MAX_CHARS` (default 350).

### Check flags (this route only)

A request may carry `TaggingAI` (master switch) and five check flags, with the SingleValidation validator's rules
(`validation_catalogue/core/check_flags.py`; `/api/additional_asset` ignores them):

| Flag false | Calls not made | Response fields set to `null` |
|---|---|---|
| `TagNumberCheck` | tag settlement and its re-read | `DetectedTagNumberMatch`, `DetectedTagNumberMatchPercent`, every `TagNumber` member |
| `AssetNameDescriptionMatch` | the name-match calls (make/model, cost and catalogue then identify the asset from the photo) | `NameDescriptionMatch`, `NameDescriptionMatchPercent`, `NameDescriptionReasoning`, `Description` |
| `AssetMakeModelMatch` | the Gemini embedding, the Pinecone query and the selection call | `RecommendedMakeModel`, `RecommendedModel`, `AssetClassName`, `CategoryName`, `SubCategoryId`, `SubCategoryName`, `MakeModelId`, `MakeModel`, `Model`, `ModelId`, `PineconeMode` |
| `AcquisitionDateCostMatch` | the cost call | `CostCheck`, `CostLowerBound`, `CostUpperBound`, `CostRange`, `PredictedCost`, `Currency`, `ModelReleaseYear`, `ModelEndYear`, `AcquisitionDateValid`, `AcquisitionDateInvalidReason`; `ManualReview` false, `Cost` as a whole number |
| `AssetCondition` | none (condition comes with the Phase 1 call, whose prompt is unchanged) | `AssetCondition` |

- Keys match in any case, with or without underscores; values are booleans (`true`/`false`, `1`/`0`, `"yes"`/`"no"`, `"on"`/`"off"`).
- No flag key at all: every check on, as before. With any flag key, `TaggingAI` is required and an omitted check flag is false.
- `TaggingAI: false` (every check off): HTTP 200 with the inputs echoed and every check field `null`; the photos are not
  needed or read and no model is called. A check flag on with `TaggingAI: false`, or `TaggingAI: true` with no check on, is a 400.
- With the name check on, `AssetName` is required; with the cost check on, `AcquisitionCost` or `AcquisitionDate` is required (400 otherwise).
- 400 texts are the reference's, in `detail`, e.g. `Request validation failed: : Value error, TaggingAI must be true when any check flag is enabled`.
- With every check on, the answer is exactly what it was before the flags (pinned by `tests/test_vcr_check_flags.py`).
- With `TaggingAI: true` both photos stay required. The name-fail gate (`N/A` for the tag and cost checks) applies only to
  checks that are on. With the catalogue off, the cost rules read the request's own `CategoryName`, `SubCategoryName`,
  `AssetClassName`, `MakeModel`, `MakeModelName` and `Model`, as the reference does (e.g. a Land & Building class is not judged on cost).

---

## Quick start

```powershell
cd "Validation and Catalogue Recommend"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
# Edit .env — set GEMINI_API_KEY and PINECONE_API_KEY
uvicorn main:app --host 0.0.0.0 --port 8001 --reload --log-level info
```

| Endpoint | Method |
|----------|--------|
| `/api/health` | GET |
| `/api/validation_catalogue` | POST |
| `/docs` | Swagger UI |

### Postman (multipart)

| Key | Type | Required |
|-----|------|----------|
| `AssetImage` | File | Yes |
| `BarcodeImage` | File | Yes |
| `CustomerId` | Text | Yes |
| `AssetName` | Text | No |
| `Description` | Text | No |
| `TagNumber` | Text | No |
| `CategoryId` / `AssetClassId` | Text | No |
| `Cost` / `AcquisitionCost` | Text | No (needed for cost **check**) |
| `AcquisitionDate` | Text | No (DD-MM-YYYY or ISO) |
| `Currency` | Text | No (else customer map / INR) |

---

## Package layout

| Path | Role |
|------|------|
| `main.py` | HTTP + payload guards |
| `validation_catalogue/core/models.py` | Request/response contract |
| `validation_catalogue/core/payload_guards.py` | Size / type / magic-byte limits |
| `validation_catalogue/services/pipeline.py` | Entry + llm_usage merge |
| `validation_catalogue/services/stage_orchestrator.py` | Overlapped A/B/C/D join |
| `validation_catalogue/services/generation.py` | Stage A → AA (`begin_generation_phase`) |
| `validation_catalogue/services/matching.py` | Stage B → validation (+ early decode tag) |
| `validation_catalogue/services/catalogue.py` | Stage C → AA + identity gate |
| `validation_catalogue/services/cost_check.py` | Stage D → validation cost reuse + ManualReview |
| `validation_catalogue/core/config.py` | VCR env flags (`INCLUDE_COST_*`) |
| `additional_asset/` | Vendored Additional Asset package |
| `asset_validator/` | Vendored validation-ai-backend package |

---

## Security (before GitHub push)

### Never commit secrets

- `.env` is gitignored. Use `.env.example` (empty keys) only.
- Do **not** commit `debug/*.jsonl` (may contain asset text / PII).
- Rotate any key that was ever pasted into chat, screenshots, or a committed `.env`.

### Payload safeguards (HTTP layer)

| Guard | Default | Env override |
|--------|---------|--------------|
| Max request `Content-Length` | 25 MB | `MAX_REQUEST_BODY_BYTES` |
| Max per-image bytes | 12 MB | `MAX_IMAGE_BYTES` |
| Min image bytes | 32 | `MIN_IMAGE_BYTES` |
| Image magic (JPEG/PNG/GIF/WEBP/BMP) | required | — |
| AssetName length | 500 | `MAX_ASSET_NAME_CHARS` |
| Description length | 2000 | `MAX_DESCRIPTION_CHARS` |
| TagNumber length | 128 | `MAX_TAG_NUMBER_CHARS` |
| NUL bytes in text | stripped | — |
| JSON field count | ≤ 64 | — |
| Positive IDs only | `customerid` required; optional ids | — |
| Error responses | short detail, no raw body echo | — |
| CORS | `*` → credentials **off**; restrict origins in prod | `CORS_ALLOW_ORIGINS` |

These guards reject bad input **before** Stage A/B/C/D. Pipeline business logic is unchanged for valid requests.

### Production recommendations

1. Set `CORS_ALLOW_ORIGINS` to your front-end origin(s), not `*`.  
2. Put the API behind TLS + auth (API gateway / Azure AD / reverse proxy). This repo does not implement caller auth.  
3. Prefer `DEBUG_LOG_TO_FILE=false` in production, or scrub/rotate `debug/`.  
4. Run with a process manager and body size limits at the reverse proxy as a second line of defense.  
5. Do not expose `/docs` publicly if that conflicts with your policy (disable via FastAPI settings if needed).

---

## Environment

Copy `.env.example` → `.env`. Required:

- `GEMINI_API_KEY`
- `PINECONE_API_KEY` + `PINECONE_INDEX_NAME` (when Pinecone enabled)

Useful flags:

| Variable | Default | Effect |
|----------|---------|--------|
| `PHASE1_CONTENT_ROUTE_ENABLED` | `false` | Content-route Phase 1 vs legacy |
| `BLIND_VIEW_ENABLED` | `true` | Legacy slot routing (2 Gemini calls, parallel) |
| `INCLUDE_PINECONE_LOOKUP` | `true` | Stage C on/off |
| `INCLUDE_COST_VALUATION` | `false` | Stage D master switch (cost LLM) |
| `INCLUDE_COST_CHECK` | `true` | When Cost present, PASS/FAIL vs market band |
| `INCLUDE_COST_RECOMMEND_WHEN_NO_COST` | `false` | When Cost absent, still return photo L–U |
| `PHASE2_IMAGE_ANALYSIS_MAX_CHARS` | `350` | Truncate analysis for Pinecone / name inject |
| `SEPARATE_FIELD_EXTRACTION_ENABLED` | `false` | Serial number + employee name: `false` = rules added to the Phase 1 prompt (no extra call); `true` = own small Gemini call in parallel (Phase 1 prompt unchanged) |
| `LLM_EXTRACTION_MSG_ENABLED` | `false` | `msg` wording for the serial / employee name: `false` = specific sentences built by code (no extra tokens); `true` = Gemini's own short note (max 20 words), with the code sentences as fallback |
| `DEBUG_LOG_TO_FILE` | `true` | Write `debug/<request_id>.jsonl` |
| `LOG_LEVEL` | `INFO` | Console verbosity |

Declared cost outside **market L/`COST_MARKET_REVIEW_FACTOR` .. U×factor** (default **1.5**) → `CostCheck: "PASS"` with `ManualReview: true`, `ManualReviewReasons: ["cost_check"]` (pricing mismatches are reviewed, not failed). Invalid acquisition year/date uses the same soft rule → `"acquisition_date"` in `ManualReviewReasons`, plus `AcquisitionDateValid` / `ModelReleaseYear` / `ModelEndYear` on the response for the UI. Placeholder/zero cost still `CostCheck: "FAIL"`. Name/tag/catalogue and HTTP 200 are unchanged.

---

## Debug logging

```powershell
uvicorn main:app --host 0.0.0.0 --port 8001 --reload --log-level info
```

- Console: StepLogger phases + Gemini 503/capacity **ERROR** lines  
- File: `debug/<request_id>.jsonl`  
- `llm_usage.by_phase` merges AA phases **and** validation phases (`name_match_phase2`, `cost_check`, …)

---

## Response shape (public)

Includes user echoes, LLM generation fields, match fields, joined catalogue ids/names, cost fields (`Cost`, `CostCheck`, bounds, `PredictedCost`), `ManualReview` / `ManualReviewReasons`, `MatchingRan` (incl. `cost`), `PineconeMode`, timings, `llm_usage`.

Does **not** expose raw Recommended* selection fields or redundant `AssetName` alias (use `UserAssetName` + `DetectedAsset`).  
`TagNumber` public object: `decodedtagnumber`, `detectedtagnumber`, `tagnumbersource`, `barcodereadability`, `barcodeposition`.

**Serial number and employee name** (read from the photos, not verified):

- `SuggestedSerialNo`: the maker's serial number of the tagged asset (label, nameplate, the asset's own screen, or a handwritten note on the asset, next to S/N, Serial No., Serial Number, Service Tag and similar). Never a tag number: a value equal to Gemini's own Phase 1 tag reading or to the user-sent `TagNumber` becomes `null` (zxing's decode is not used for this check). When `NameDescriptionMatch` was checked and is not `Y`, it is `"N/A"`, because the photo may show a different asset.
- `SuggestedUserName`: names in English letters from employee ID cards or badges, then names handwritten on a note or sticker on the asset, joined with `", "`. Printed "Allotted to" / "Issued to" labels, desk nameplates and names on screens, papers or visiting cards are ignored. Still filled when the name check fails.
- `msg`: specific sentences built by code from what Gemini reported (no extra tokens), or `null` when nothing needs checking (no names, one ID-card name, printed-label serial). Names first, then the serial, then "Please verify." Examples: "The ID card shows Ravi Kumar, but a handwritten note shows Anita Shah.", "Two ID cards were found: Ravi Kumar and Anita Shah.", "Employee name Anita Shah was read from a handwritten note.", "Handwritten notes show different names: A and B.", "Serial number 5CD1234ABC was read from a handwritten note.", "Serial number 5CD1234ABC was read from a screen."
- With `LLM_EXTRACTION_MSG_ENABLED=true`, a due `msg` (handwritten, screen, several names) uses Gemini's own sentence (`extraction_note`, max 20 words) instead of the code sentences. Code still decides whether a `msg` appears, and falls back to the code sentences when the note is missing, too long, not plain English, or when code changed a value Gemini reported (serial dropped or `"N/A"`, a name skipped). The failure message below stays fixed.
- Nothing found: all three are `null` (no `msg`). Extraction failed (the call failed after its retries, or with the switch off Phase 1's reply had none of the extraction keys): the fields are empty (`SuggestedSerialNo` stays `"N/A"` when the name check failed) and `msg` is "Serial number and employee name could not be read. Please check them manually." The rest of the response is not affected. With `SEPARATE_FIELD_EXTRACTION_ENABLED=false` (default) the rules are added to the Phase 1 prompt, so there is no extra call (their tokens are part of `llm_usage.by_phase.unified_phase1`). With `true` they come from one small extra Gemini call run in parallel with the main work (`timings_ms.field_extraction`, `timings_ms.field_extraction_wait`, `llm_usage.by_phase.field_extraction`).

---

## GitHub checklist

- [ ] Confirm `.env` is **not** staged (`git status` / `git check-ignore -v .env`)  
- [ ] Confirm `debug/` and `.venv/` are ignored  
- [ ] Secrets only in CI/hosting env vars or a private secret store  
- [ ] Set production `CORS_ALLOW_ORIGINS`  
- [ ] README + `.env.example` committed; real `.env` never committed  

```powershell
# From this folder after git init
git status
git check-ignore -v .env .venv debug
```
