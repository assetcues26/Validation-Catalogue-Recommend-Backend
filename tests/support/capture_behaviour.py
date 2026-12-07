"""Capture the observable behaviour of one service's `additional_asset` package as JSON.

Run from a service folder (old layout) or with PYTHONPATH=<repo>/packages + ASSET_AI_PROFILE (new layout).
    python capture.py <mode> <out.json>      mode: config | gemini | aa_e2e
Nothing touches the network: Gemini and Pinecone are faked.
"""
import inspect
import io
import json
import os
import sys
import types as _types

sys.path.insert(0, os.getcwd())
mode, out_path = sys.argv[1], sys.argv[2]


def jsonable(value):
    try:
        json.dumps(value)
        return value
    except TypeError:
        return repr(value)


def capture_config():
    from additional_asset.core import config as c

    out = {}
    for name, obj in sorted(vars(c).items()):
        if name.startswith("_"):
            continue
        if inspect.isfunction(obj) and obj.__module__ == c.__name__:
            params = [p for p in inspect.signature(obj).parameters.values() if p.default is p.empty]
            if params:
                continue
            try:
                out[name + "()"] = jsonable(obj())
            except Exception as exc:  # record, do not hide
                out[name + "()"] = f"RAISES {type(exc).__name__}: {exc}"
        elif name.isupper():
            out[name] = jsonable(obj)
    return out


class _Resp:
    def __init__(self, text):
        self.text = text
        self.usage_metadata = None


def capture_gemini():
    from additional_asset.services import gemini_client as gc

    seen, sleeps = [], []
    state = {"fail": False}

    class Models:
        def generate_content(self, model, contents, config):
            seen.append({"model": model, "config": config.model_dump(mode="json", exclude_none=True)})
            if state["fail"]:
                raise RuntimeError("503 UNAVAILABLE: The model is overloaded (high demand)")
            return _Resp('{"ok": 1}')

        def generate_content_stream(self, model, contents, config):
            yield self.generate_content(model, contents, config)

        def embed_content(self, model, contents, config):
            seen.append({"embed_model": model, "config": config.model_dump(mode="json", exclude_none=True)})
            return _types.SimpleNamespace(embeddings=[_types.SimpleNamespace(values=[0.1, 0.2])], metadata=None)

    class Caches:
        def create(self, model, config):
            return _types.SimpleNamespace(name="cachedContents/test", usage_metadata=None)

    gc._configured = True
    gc._client = _types.SimpleNamespace(models=Models(), caches=Caches())
    gc.time.sleep = lambda s: sleeps.append(round(float(s), 3))
    sig = inspect.signature(gc.call_llm_with_retry).parameters

    def call(**kw):
        kw = {k: v for k, v in kw.items() if k in sig}
        return gc.call_llm_with_retry("gemini-test", **kw)

    img = [{"mime_type": "image/jpeg", "data": "aGVsbG8="}]
    results = {
        "text_call": call(prompt="hello", usage_label="pinecone_selection", max_tokens=350),
        "image_call": call(prompt="look", images=img, usage_label="unified_phase1", max_tokens=1950),
    }
    state["fail"] = True
    results["failing_call"] = call(prompt="x", usage_label="unified_phase1", retries=3)
    state["fail"] = False
    gc.generate_embedding("laptop", "t")
    return {"results": {k: jsonable(v) for k, v in results.items()}, "requests": seen, "sleeps": sleeps}


def capture_aa_e2e():
    from PIL import Image
    import zxingcpp

    from additional_asset.core.models import AdditionalAssetRequest
    from additional_asset.services import pipeline as p
    from additional_asset.services import view_classifier as vc

    def jpeg(img):
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=90)
        return buf.getvalue()

    zi = zxingcpp.create_barcode("AT-0001", zxingcpp.BarcodeFormat.Code128).to_image(scale=4)
    mv = memoryview(zi)
    bar = Image.frombuffer("L", (mv.shape[1], mv.shape[0]), mv.tobytes(), "raw", "L", 0, 1)
    tag_photo = Image.new("L", (1600, 1200), 235)
    tag_photo.paste(bar, (400, 450))
    asset_photo = Image.new("RGB", (1600, 1200), (60, 70, 80))

    replies = {
        "blind_view": lambda prompt, images: {"view": "tag_closeup" if len(images or []) and b"tag" in b"" else "full_asset", "objects": ["laptop"], "reason": "stub"},
        "unified_phase1": {
            "detected_codes": [], "detectedtagnumber": "AT-0001", "tag_detection_reasoning": "stub",
            "barcodeposition": "front", "barcodereadability": "A", "tag_number_status": "READABLE",
            "imageAnalysis": "A black Dell laptop on a desk.", "detectedAsset": "Laptop",
            "detected_description": "Dell Latitude laptop", "full_asset_photo_present": True,
            "visibleModelYearMin": None, "visibleModelYearMax": None, "visible_assets": ["laptop"],
            "expected_asset_visible": True, "inspection_reasoning": "stub", "condition": "Good",
            "serial_no": "5CD1234XYZ", "serial_source": "label", "user_names": ["Ravi Kumar"], "handwritten_names": [],
        },
        "pinecone_selection": {
            "recommendedcategory": "IT EQUIPMENT", "recommendedsubcategory": "LAPTOP",
            "recommendedmakemodel": "DELL", "recommendedmodel": "LATITUDE 5420",
            "recommendation_confidence": 90, "selection_reasoning": "stub",
        },
    }
    calls = []

    def fake_llm(model, prompt, images=None, max_tokens=None, response_mime_type=None, usage_label=None, **kw):
        calls.append(usage_label)
        reply = replies.get(usage_label, {"error": f"unexpected label {usage_label}"})
        if callable(reply):
            # blind view: first image slot is the asset, second the barcode
            return {"view": "full_asset", "objects": ["laptop"], "reason": "stub"} if calls.count("blind_view") == 1 else {"view": "tag_closeup", "objects": ["tag"], "reason": "stub"}
        return json.loads(json.dumps(reply))

    candidate = {
        "customerid": 1, "category": "IT EQUIPMENT", "categoryid": 11, "subcategory": "LAPTOP", "subcategoryid": 111,
        "makemodel": "DELL", "makemodelid": 5, "model": "LATITUDE 5420", "modelid": 50,
        "assetclass": "COMPUTERS", "assetclassid": 3, "_score": 0.81,
    }
    for mod in (p, vc):
        if hasattr(mod, "call_llm_with_retry"):
            mod.call_llm_with_retry = fake_llm
    p.get_shared_models = lambda: ("gemini-test", "gemini-test")
    p.query_pinecone_masterdata = lambda *a, **k: ([dict(candidate)], 1.0, 1.0)

    out = {}
    for route in ("content", "legacy"):
        os.environ["PHASE1_CONTENT_ROUTE_ENABLED"] = "true" if route == "content" else "false"
        os.environ["VCR_CONTENT_ROUTE_ENABLED"] = os.environ["PHASE1_CONTENT_ROUTE_ENABLED"]
        os.environ["BLIND_VIEW_ENABLED"] = "true"
        calls.clear()
        req = AdditionalAssetRequest(asset_image_bytes=jpeg(asset_photo), barcode_image_bytes=jpeg(tag_photo),
                                     customerid=1, categoryid=None, assetclassid=None, source="multipart")
        res = p.run_additional_asset(req, f"e2e-{route}")
        for volatile in ("request_id", "timings_ms", "llm_usage"):
            res.pop(volatile, None)
        out[route] = {"calls": list(calls), "response": json.loads(json.dumps(res, default=str))}
    return out


result = {"config": capture_config, "gemini": capture_gemini, "aa_e2e": capture_aa_e2e}[mode]()
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(result, fh, indent=1, sort_keys=True, default=str)
print(f"{mode}: captured -> {out_path}")
