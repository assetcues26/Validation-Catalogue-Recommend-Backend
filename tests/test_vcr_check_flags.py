"""Input check flags on POST /api/validation_catalogue (the validation route only).

TaggingAI + TagNumberCheck, AssetNameDescriptionMatch, AssetMakeModelMatch, AcquisitionDateCostMatch,
AssetCondition, with the SingleValidation validator's rules (its flag code is our asset_validator copy).

Everything is offline. The end-to-end checks run the real route (FastAPI TestClient, no startup
warm-up) with the OpenAI SDK, Gemini embeddings and Pinecone faked (tests/test_llm_providers.py), the
service's .env not loaded, dummy keys and an unreachable OpenAI base URL: no request leaves the machine.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from tests.test_llm_providers import run

GOLDEN = Path(__file__).parent / "golden" / "vcr_flags_all_on.json"
FLAGS = ("TaggingAI", "TagNumberCheck", "AssetNameDescriptionMatch", "AssetMakeModelMatch",
         "AcquisitionDateCostMatch", "AssetCondition")
OFFLINE_ENV = {
    "LLM_PROVIDER": "openai",
    "OPENAI_API_KEY": "test-openai-key",
    "OPENAI_MODEL_NAME": "gpt-test-vision",
    "OPENAI_TEXT_MODEL_NAME": "gpt-test-text",
    "OPENAI_BASE_URL": "http://127.0.0.1:9/v1",  # unreachable: a call that escaped the fakes fails, never bills
    "GEMINI_API_KEY": "test-gemini-key",
    "PINECONE_API_KEY": "test-pinecone-key",
    "PINECONE_INDEX_NAME": "test-index",
    "INCLUDE_PINECONE_LOOKUP": "true",
    "INCLUDE_COST_VALUATION": "true",
    "INCLUDE_COST_CHECK": "true",
    "BLANK_IMAGE_GATE_ENABLED": "false",
    "BLIND_VIEW_ENABLED": "false",
    # Fakes answer at once; a long budget keeps the 10 s ZXing give-up from firing on a loaded machine
    # (it would switch TagNumber to the Phase 1 reading and break the golden comparison).
    "GEMINI_CALL_TIMEOUT_SEC": "120",
}

# --- the parser and the reference's request rules (no pipeline) ---

PARSE = textwrap.dedent("""
    import json
    from validation_catalogue.core.check_flags import parse_check_flags, check_flag_input_rules
    def parse(body):
        try:
            f = parse_check_flags(list(body.items()))
            return {"ok": True, "explicit": f.explicit, "taggingai": f.taggingai, "ai": f.requires_ai,
                    "enabled": sorted(f.plan.enabled)}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
""")


def _parse_run(code: str) -> dict:
    return run("vcr", PARSE + textwrap.dedent(code), {})


def test_flag_keys_values_and_defaults():
    res = _parse_run("""
        out = {
            "none": parse({"AssetName": "x"}),
            "spellings": [parse({k: True, "TagNumberCheck": "yes"}) for k in ("TaggingAI", "taggingai", "TAGGINGAI", "Tagging_AI")],
            "hyphen": parse({"Tagging-AI": True, "TagNumberCheck": True}),
            "last_wins": parse({"TaggingAI": False, "taggingai": True, "AssetCondition": 1}),
            "values": [parse({"TaggingAI": v, "AssetCondition": True})["ok"] for v in
                       (True, 1, 1.0, "true", "TRUE", "Yes", "y", "on", "t", "1")],
            "false_values": [parse({"TaggingAI": v})["ok"] for v in (False, 0, "false", "No", "off", "0", "f", "n")],
            "omitted_check_is_false": parse({"TaggingAI": True, "AssetNameDescriptionMatch": True}),
        }
        print(json.dumps(out))
    """)
    assert res["none"] == {"ok": True, "explicit": False, "taggingai": True, "ai": True,
                           "enabled": ["acquisitiondatecostmatch", "assetcondition", "assetmakemodelmatch",
                                       "assetnamedescriptionmatch", "tagnumbercheck"]}  # no flag sent: as before
    assert all(r["ok"] and r["enabled"] == ["tagnumbercheck"] for r in res["spellings"])
    assert res["hyphen"] == {"ok": False, "error": "Request validation failed: taggingai: Field required"}
    assert res["last_wins"]["taggingai"] is True and res["last_wins"]["enabled"] == ["assetcondition"]
    assert all(res["values"]) and all(res["false_values"])  # TaggingAI=false alone is valid (the echo)
    assert res["omitted_check_is_false"]["enabled"] == ["assetnamedescriptionmatch"]


BODIES = [  # flag part of a body; the rest is filled so only the flags decide
    {"TaggingAI": False, "TagNumberCheck": True},
    {"TaggingAI": True},
    {"TaggingAI": True, "TagNumberCheck": False, "AssetCondition": False},
    {"TagNumberCheck": True},
    {"TaggingAI": "maybe", "TagNumberCheck": 2},
    {"TaggingAI": True, "TagNumberCheck": None},
    {"TaggingAI": "", "AssetCondition": True},
    {"TaggingAI": [1], "AssetCondition": {"a": 1}},
    {"TaggingAI": False},
    {"TaggingAI": "true", "TagNumberCheck": "1", "AssetNameDescriptionMatch": "yes", "AssetMakeModelMatch": 0,
     "AcquisitionDateCostMatch": "off", "AssetCondition": "on"},
]


def test_flag_errors_read_exactly_like_the_reference():
    """Same accept/reject and the same 400 text as the reference's own request model."""
    res = _parse_run(f"""
        from pydantic import ValidationError
        from asset_validator.core.models import AssetAnalysisRequest
        from asset_validator.utils.helpers import to_db_safe_text
        rest = {{"AssetImage": "x", "AssetName": "Dell laptop", "AcquisitionCost": 1}}
        rows = []
        for flags in {BODIES!r}:
            try:
                AssetAnalysisRequest.model_validate({{**rest, **flags}}); ref = None
            except ValidationError as e:
                ref = to_db_safe_text("Request validation failed: " + "; ".join(
                    f"{{'.'.join(str(x) for x in err['loc'])}}: {{err['msg']}}" for err in e.errors()))
            ours = parse(flags)
            rows.append([ref, None if ours["ok"] else ours["error"]])
        print(json.dumps(rows))
    """)
    for (ref, ours), flags in zip(res, BODIES):
        assert ours == ref, (flags, ours, ref)
    assert res[0][0] == "Request validation failed: : Value error, TaggingAI must be true when any check flag is enabled"
    assert res[1][0] == "Request validation failed: : Value error, At least one check flag must be true when TaggingAI is enabled"


def test_input_rules_of_enabled_checks():
    res = _parse_run("""
        def rules(flags, **kw):
            try:
                check_flag_input_rules(parse_check_flags(list(flags.items())), **kw); return "ok"
            except ValueError as exc:
                return str(exc)
        name_on = {"TaggingAI": True, "AssetNameDescriptionMatch": True}
        cost_on = {"TaggingAI": True, "AcquisitionDateCostMatch": True}
        print(json.dumps({
            "blank_name": [rules(name_on, asset_name=v, cost=None, acquisition_date=None) for v in (None, "", "   ")],
            "name": rules(name_on, asset_name="Laptop", cost=None, acquisition_date=None),
            "no_cost_no_date": rules(cost_on, asset_name=None, cost=None, acquisition_date=None),
            "cost_zero": rules(cost_on, asset_name=None, cost=0.0, acquisition_date=None),
            "date_only": rules(cost_on, asset_name=None, cost=None, acquisition_date="2021-01-18"),
            "legacy_body": rules({}, asset_name=None, cost=None, acquisition_date=None),
            "echo": rules({"TaggingAI": False}, asset_name=None, cost=None, acquisition_date=None),
        }))
    """)
    msg = "Request validation failed: : Value error, AssetName is required when AssetNameDescriptionMatch is true"
    assert res["blank_name"] == [msg] * 3 and res["name"] == "ok"
    assert res["no_cost_no_date"] == ("Request validation failed: : Value error, AcquisitionCost or AcquisitionDate "
                                      "is required when AcquisitionDateCostMatch is true")
    assert res["cost_zero"] == res["date_only"] == res["legacy_body"] == res["echo"] == "ok"


# --- the disabled values ---

def test_disabled_values_touch_only_disabled_checks():
    res = run("vcr", """
        import json
        from validation_catalogue.core.check_flags import CheckFlags, apply_disabled_check_outputs, parse_check_flags
        from validation_catalogue.core.models import RESPONSE_KEYS
        def full():
            r = {k: f"v-{k}" for k in RESPONSE_KEYS}
            r.update(cost=85000.4, manual_review=True, manual_review_reasons=["cost_check"], detectedtagnumbermatch="N/A",
                     matching_ran={"name_description": True, "tag": True, "cost": True})
            return r
        def changed(flags):
            r = full(); apply_disabled_check_outputs(r, flags); base = full()
            return {k: r[k] for k in r if r[k] != base.get(k)}
        f = lambda **kw: parse_check_flags(list({"TaggingAI": True, **kw}.items()))
        print(json.dumps({
            "default": changed(CheckFlags()),
            "all_on": changed(f(TagNumberCheck=1, AssetNameDescriptionMatch=1, AssetMakeModelMatch=1,
                                AcquisitionDateCostMatch=1, AssetCondition=1)),
            "tag_off": changed(f(AssetNameDescriptionMatch=1, AssetMakeModelMatch=1, AcquisitionDateCostMatch=1, AssetCondition=1)),
            "name_only": changed(f(AssetNameDescriptionMatch=1)),
            "tag_only": changed(f(TagNumberCheck=1)),
        }, default=str))
    """, {})
    assert res["default"] == {} and res["all_on"] == {}  # every check on: the response is exactly as before
    assert set(res["tag_off"]) == {"detectedtagnumbermatch", "detectedtagnumbermatchpercent", "decodedtagnumber",
                                   "detectedtagnumber", "tagnumbersource", "barcodereadability", "barcodeposition",
                                   "tag_number_status", "decodedtagnumbers", "detectedtagnumbers",
                                   "multiplebarcodesdetected", "matching_ran"}
    assert all(v is None for k, v in res["tag_off"].items() if k != "matching_ran")
    assert res["tag_off"]["matching_ran"] == {"name_description": True, "tag": False, "cost": True}
    name_only = res["name_only"]
    assert name_only["cost"] == 85000 and name_only["manual_review"] is False and name_only["manual_review_reasons"] == []
    for key in ("cost_check", "currency", "cost_range", "predicted_cost", "acquisition_date_valid", "categoryname",
                "makemodel", "recommendedmakemodel", "pinecone_mode", "condition", "detectedtagnumbermatch"):
        assert name_only[key] is None, key
    assert "namedescriptionmatch" not in name_only and "imageAnalysis" not in name_only  # enabled / kept
    tag_only = res["tag_only"]
    assert tag_only["imageAnalysis"] is None and tag_only["detectedAsset"] is None and tag_only["detected_description"] is None
    assert "detectedtagnumbermatch" not in tag_only  # the tag check is on: its value (even the gate's N/A) stays


# --- the route end to end, offline ---

E2E = """
import base64, io, os
import dotenv
dotenv.load_dotenv = lambda *a, **k: False  # the service's local .env (real keys) is never loaded here
from PIL import Image, ImageDraw
import zxingcpp
from fastapi.testclient import TestClient
import main
from additional_asset.services import pinecone_service as ps

def jpeg(img):
    buf = io.BytesIO(); img.convert("RGB").save(buf, format="JPEG", quality=90); return buf.getvalue()

zi = zxingcpp.create_barcode("AT-0001", zxingcpp.BarcodeFormat.Code128).to_image(scale=4)
mv = memoryview(zi)
bar = Image.frombuffer("L", (mv.shape[1], mv.shape[0]), mv.tobytes(), "raw", "L", 0, 1)
tag_photo = Image.new("L", (1600, 1200), 235); tag_photo.paste(bar, (400, 450))
asset_photo = Image.new("RGB", (1600, 1200), (60, 70, 80))
d = ImageDraw.Draw(asset_photo)
for i in range(0, 1600, 40):
    d.rectangle([i, 300 + (i % 200), i + 30, 900], fill=(20 + i % 200, 90, 160))

REPLIES = {
    "unified_phase1": {
        "detected_codes": [], "detectedtagnumber": "AT-0001", "tag_detection_reasoning": "stub",
        "barcodeposition": "front", "barcodereadability": "A", "tag_number_status": "READABLE",
        "imageAnalysis": "A black Dell laptop on a desk.", "detectedAsset": "Laptop",
        "detected_description": "Dell Latitude laptop", "full_asset_photo_present": True,
        "visibleModelYearMin": None, "visibleModelYearMax": None, "visible_assets": ["laptop"],
        "expected_asset_visible": True, "inspection_reasoning": "stub",
        "condition": {"grade": "Good", "condition_score": 8, "summary": "Clean, no visible damage.", "damage_items": []},
        "serial_no": "5CD1234XYZ", "serial_source": "label", "user_names": ["Ravi Kumar"], "handwritten_names": [],
    },
    "name_match_phase2": {"namedescriptionmatch": "Y", "namedescriptionmatchpercent": 92,
                          "namedescriptionreasoning": "The photo shows the declared Dell laptop."},
    "pinecone_selection": {"recommendedcategory": "IT EQUIPMENT", "recommendedsubcategory": "LAPTOP",
                           "recommendedmakemodel": "DELL", "recommendedmodel": "LATITUDE 5420",
                           "recommendation_confidence": 90, "selection_reasoning": "stub"},
    "cost_check": {"imageAnalysis": "A black Dell laptop.", "detectedAsset": "Laptop", "detected_description": "Dell laptop",
                   "imageReadability": "A", "visibleModelYearMin": None, "visibleModelYearMax": None,
                   "visible_assets": ["laptop"], "expected_asset_visible": True, "inspection_reasoning": "stub",
                   "identified_model": "Latitude 5420", "asset_class_detected": "laptop", "visual_tier": "business",
                   "tier_evidence": "stub", "model_release_year": 2021, "model_end_year": 2023, "predicted_cost": 80000,
                   "cost_lower_bound": 60000, "cost_upper_bound": 100000, "cost_range": "60000-100000",
                   "cost_reasoning": "stub", "release_year_reasoning": "stub", "valuation_confidence": "medium"},
}
CANDIDATE = {"customerid": 7, "category": "IT EQUIPMENT", "categoryid": 11, "subcategory": "LAPTOP", "subcategoryid": 111,
             "makemodel": "DELL", "makemodelid": 5, "model": "LATITUDE 5420", "modelid": 50,
             "assetclass": "COMPUTERS", "assetclassid": 3}
labels, pc_queries = [], []

def reply(rec):
    label = str(rec.get("prompt_cache_key") or "vcr-?").split("-", 1)[1]
    labels.append(label)
    return REPLIES.get(label, {"ok": 1})

class FakeIndex:
    def query(self, **kw):
        pc_queries.append(1)
        return {"matches": [{"id": "r1", "score": 0.91, "metadata": dict(CANDIDATE)}]}
    def describe_index_stats(self):
        return {}
ps.get_pinecone_index = lambda: FakeIndex()

client = TestClient(main.app)  # no "with": the startup warm-up never runs
b64 = lambda raw: base64.b64encode(raw).decode()
BASE = {"CustomerId": 7, "AssetName": "Dell Latitude laptop", "Description": "Black laptop", "TagNumber": "AT-0001",
        "AcquisitionCost": 85000, "AcquisitionDate": "18-01-2022", "Currency": "INR", "CategoryName": "IT EQUIPMENT",
        "SubCategoryName": "LAPTOP", "MakeModel": "DELL", "AssetImage": b64(jpeg(asset_photo)),
        "BarcodeImage": b64(jpeg(tag_photo))}
FLAGS = %(flags)r

def send(combo, **extra):
    body = {**BASE, **extra}
    if combo is not None:
        body.update({f: bool(v) for f, v in zip(FLAGS, combo)})
    body = {k: v for k, v in body.items() if v is not None}
    labels.clear(); pc_queries.clear(); gemini_calls.clear(); sent.clear(); script[:] = [reply] * 80
    r = client.post("/api/validation_catalogue", json=body)
    resp = r.json()
    for volatile in ("request_id", "timings_ms", "llm_usage", "timestamp"):
        resp.pop(volatile, None)
    return {"status": r.status_code, "labels": sorted(set(labels)), "label_list": sorted(labels),
            "llm_requests": len(sent), "pinecone_queries": len(pc_queries), "embeddings": len(gemini_calls),
            "response": resp}
"""


def _e2e(code: str) -> dict:
    return run("vcr", E2E.replace("%(flags)r", repr(FLAGS)) + textwrap.dedent(code), OFFLINE_ENV)


def test_all_flags_on_and_no_flags_give_exactly_the_previous_answer():
    """31 of 39 production requests send every flag on: same answer and same model calls as before the flags."""
    res = _e2e("""
        print(json.dumps({"no_flags": send(None), "all_on": send((1, 1, 1, 1, 1, 1))}))
    """)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    for name in ("no_flags", "all_on"):
        got = res[name]
        assert got["status"] == 200, got
        # type-strict: 85000 and 85000.0 or True and 1 would compare equal as Python values
        assert json.dumps(got["response"], sort_keys=True) == json.dumps(golden["response"], sort_keys=True), name
        calls = {k: got[k] for k in ("label_list", "llm_requests", "pinecone_queries", "embeddings")}
        assert calls == golden["calls"], (name, calls)


@pytest.mark.parametrize("combo,skipped_labels,catalogue", [
    ((1, 0, 1, 1, 1, 1), set(), True),                               # 2 production requests
    ((1, 0, 1, 0, 0, 0), {"pinecone_selection", "cost_check"}, False),  # 1 production request
    ((1, 1, 1, 0, 0, 0), {"pinecone_selection", "cost_check"}, False),  # 5 production requests
    ((1, 1, 0, 0, 0, 0), {"pinecone_selection", "cost_check", "name_match_phase2"}, False),
    ((1, 0, 0, 0, 1, 0), {"pinecone_selection", "name_match_phase2"}, False),
])
def test_a_check_turned_off_makes_none_of_its_calls_and_returns_nulls(combo, skipped_labels, catalogue):
    res = _e2e(f"""
        print(json.dumps(send({combo!r})))
    """)
    try:
        _check_combo(res, combo, skipped_labels, catalogue)
    except AssertionError as exc:  # show the whole answer, not only the failed comparison
        raise AssertionError(str(exc) + "\n--- response ---\n" + json.dumps(res, indent=1)[:6000]) from None


def _check_combo(res: dict, combo: tuple, skipped_labels: set, catalogue: bool) -> None:
    assert res["status"] == 200, res
    on = dict(zip(FLAGS, combo))
    body = res["response"]
    assert not (skipped_labels & set(res["labels"])), res["labels"]
    assert (res["pinecone_queries"] > 0) == catalogue and (res["embeddings"] > 0) == catalogue
    if not on["TagNumberCheck"]:
        assert body["DetectedTagNumberMatch"] is None and body["DetectedTagNumberMatchPercent"] is None
        assert body["TagNumber"] == dict.fromkeys(("decodedtagnumber", "detectedtagnumber", "tagnumbersource",
                                                  "barcodereadability", "barcodeposition"))
        assert body["MatchingRan"]["tag"] is False
    else:
        assert body["DetectedTagNumberMatch"] == "Y" and body["TagNumber"]["detectedtagnumber"] == "AT-0001"
    if not on["AssetNameDescriptionMatch"]:
        assert body["NameDescriptionMatch"] is None and body["NameDescriptionReasoning"] is None
        assert body["Description"] is None
    else:
        assert body["NameDescriptionMatch"] == "Y"
    if not on["AssetMakeModelMatch"]:
        for key in ("RecommendedMakeModel", "RecommendedModel", "CategoryName", "SubCategoryName", "MakeModel",
                    "Model", "ModelId", "MakeModelId", "SubCategoryId", "AssetClassName", "PineconeMode"):
            assert body[key] is None, key
    else:
        assert body["RecommendedMakeModel"] == "DELL" and body["PineconeMode"]
    if not on["AcquisitionDateCostMatch"]:
        for key in ("CostCheck", "CostRange", "CostLowerBound", "CostUpperBound", "PredictedCost", "Currency",
                    "AcquisitionDateValid", "ModelReleaseYear", "ModelEndYear"):
            assert body[key] is None, key
        assert body["ManualReview"] is False and body["ManualReviewReasons"] == [] and body["Cost"] == 85000
    else:
        assert body["CostCheck"] in ("PASS", "FAIL") and body["CostRange"]
    if not on["AssetCondition"]:
        assert body["AssetCondition"] is None
    else:
        assert body["AssetCondition"]["grade"] == "Good"
    assert body["UserAssetName"] == "Dell Latitude laptop" and body["UserTagNumber"] == "AT-0001"  # echoes stay


def test_cost_rules_read_the_declared_class_when_the_catalogue_is_off():
    """Cost on, make/model off: no catalogue join, so the cost rules read the request's own classification
    (AssetClassName included, as the reference does). Land & Building is a skip class: PASS, no review."""
    res = _e2e("""
        land = dict(AcquisitionCost=5000000, AssetClassName="Land & Building", CategoryName="Other",
                    SubCategoryName="Other", MakeModel=None)
        print(json.dumps({
            "land": send((1, 0, 0, 0, 1, 0), **land),
            "no_class": send((1, 0, 0, 0, 1, 0), **{**land, "AssetClassName": None}),
        }))
    """)
    land, no_class = res["land"]["response"], res["no_class"]["response"]
    assert res["land"]["pinecone_queries"] == 0 and "pinecone_selection" not in res["land"]["labels"]
    # Skip class: never judged on cost, no band.
    assert land["CostCheck"] == "PASS" and land["ManualReview"] is False and land["CostRange"] is None
    # Without the class the normal rule judges 50 lakh against the 0.6-1 lakh band: this route's soft review.
    assert no_class["ManualReview"] is True and no_class["ManualReviewReasons"] == ["cost_check"]
    assert no_class["CostRange"] == "40000-150000"


def test_taggingai_false_echoes_without_photos_or_calls():
    res = _e2e("""
        out = {
            "echo": send((0, 0, 0, 0, 0, 0), AssetImage=None, BarcodeImage=None),
            "bad_photo_not_read": send((0, 0, 0, 0, 0, 0), AssetImage="not-base64!", BarcodeImage=None),
        }
        print(json.dumps(out))
    """)
    for case in res.values():
        assert case["status"] == 200 and case["llm_requests"] == 0 and case["embeddings"] == 0 and case["pinecone_queries"] == 0
    body = res["echo"]["response"]
    assert body["UserAssetName"] == "Dell Latitude laptop" and body["CustomerId"] == 7
    assert body["Cost"] == 85000.0 and body["AcquisitionDate"] == "2022-01-18" and body["Currency"] is None
    assert body["llm_provider"] is None and body["ManualReview"] is False and body["ManualReviewReasons"] == []
    assert body["MatchingRan"] == {"name_description": False, "tag": False, "cost": False}
    for key in ("NameDescriptionMatch", "DetectedTagNumberMatch", "CostCheck", "AssetCondition", "ImageAnalysis",
                "DetectedAsset", "RecommendedMakeModel", "PineconeMode", "SuggestedSerialNo"):
        assert body[key] is None, key
    assert body["TagNumber"] == dict.fromkeys(("decodedtagnumber", "detectedtagnumber", "tagnumbersource",
                                              "barcodereadability", "barcodeposition"))


def test_flag_errors_are_400s_before_any_work():
    res = _e2e("""
        out = {
            "check_without_taggingai": send((0, 1, 0, 0, 0, 0)),
            "no_check": send((1, 0, 0, 0, 0, 0)),
            "name_without_assetname": send((1, 0, 1, 0, 0, 0), AssetName=None),
            "cost_without_cost_or_date": send((1, 0, 0, 0, 1, 0), AcquisitionCost=None, AcquisitionDate=None),
            "legacy_without_photo": send(None, BarcodeImage=None),
            "flags_without_photo": send((1, 1, 1, 1, 1, 1), BarcodeImage=None),
        }
        print(json.dumps(out))
    """)
    for name, case in res.items():
        assert case["status"] == 400 and case["llm_requests"] == 0, (name, case)
        assert case["response"]["error"] == "PAYLOAD_VALIDATION_FAILED", name
    detail = {k: v["response"]["detail"] for k, v in res.items()}
    assert detail["check_without_taggingai"].endswith("TaggingAI must be true when any check flag is enabled")
    assert detail["no_check"].endswith("At least one check flag must be true when TaggingAI is enabled")
    assert detail["name_without_assetname"].endswith("AssetName is required when AssetNameDescriptionMatch is true")
    assert detail["cost_without_cost_or_date"].endswith(
        "AcquisitionCost or AcquisitionDate is required when AcquisitionDateCostMatch is true")
    assert detail["legacy_without_photo"] == detail["flags_without_photo"] == "Missing required field: barcodeimage"


def test_multipart_carries_the_flags_too():
    res = _e2e("""
        def form(fields, files=None):
            labels.clear(); sent.clear(); script[:] = [reply] * 80
            r = client.post("/api/validation_catalogue", data=fields, files=files)
            return {"status": r.status_code, "llm_requests": len(sent), "body": r.json()}
        out = {
            "echo": form({"TaggingAI": "false", "CustomerId": "7", "AssetName": "Laptop"}),
            "bad": form({"TaggingAI": "maybe", "TagNumberCheck": "1", "CustomerId": "7"}),
            "missing_photo": form({"TaggingAI": "true", "TagNumberCheck": "1", "CustomerId": "7"}),
        }
        print(json.dumps(out))
    """)
    assert res["echo"]["status"] == 200 and res["echo"]["llm_requests"] == 0
    assert res["echo"]["body"]["UserAssetName"] == "Laptop"
    assert res["bad"]["status"] == 400
    assert res["bad"]["body"]["detail"] == ("Request validation failed: taggingai: Input should be a valid boolean, "
                                            "unable to interpret input")
    assert res["missing_photo"]["status"] == 400
    assert res["missing_photo"]["body"]["detail"] == "Missing required field: assetimage"
