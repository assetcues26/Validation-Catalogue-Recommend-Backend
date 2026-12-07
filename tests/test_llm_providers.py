"""LLM_PROVIDER=openai: every text and vision call goes to OpenAI, embeddings stay on Gemini.

The OpenAI SDK client is replaced by a fake that records each request (no network); the
SDK's own error classes are used, so the code sees exactly what the SDK raises. Gemini is
faked too: an embed call is recorded, any generate call fails the test. Each check runs in a
subprocess started like the service (shared package on PYTHONPATH + the service's profile)
with only the variables it sets, so local .env files cannot change a result.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from gateway import preflight
from gateway.services import BY_KEY, REPO_ROOT

GOLDEN = Path(__file__).parent / "golden"
_OS_KEYS = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PROGRAMDATA", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "USERPROFILE", "HOME")
OPENAI_ENV = {
    "LLM_PROVIDER": "openai",
    "OPENAI_API_KEY": "test-openai-key",
    "OPENAI_MODEL_NAME": "gpt-test-vision",
    "OPENAI_TEXT_MODEL_NAME": "gpt-test-text",
}

FAKES = '''
import json, threading, types as T
import openai, httpx2

sent = []      # every OpenAI request, image data included (test images are tiny)
script = []    # replies (dict/str) or exceptions for the next requests; then {"ok": 1}
local = threading.local()
served = {"tier": None}  # the tier the fake reports serving; None = the one asked for

import logging
adapter_log = []  # messages logged by openai_client
class _Collect(logging.Handler):
    def emit(self, record): adapter_log.append(record.getMessage())
logging.getLogger("additional_asset.services.openai_client").addHandler(_Collect())
logging.getLogger("additional_asset.services.openai_client").setLevel(logging.INFO)

def _usage():
    return T.SimpleNamespace(prompt_tokens=120, completion_tokens=30, total_tokens=150,
                             prompt_tokens_details=T.SimpleNamespace(cached_tokens=64),
                             completion_tokens_details=T.SimpleNamespace(reasoning_tokens=0))

def _req():
    return httpx2.Request("POST", "https://api.openai.com/v1/chat/completions")

def api_error(cls, status, message, code=None, param=None):  # as SDK 3.63 builds them
    body = {"message": message, "type": "invalid_request_error", "param": param, "code": code}
    return cls(message=f"Error code: {status} - {message}", response=httpx2.Response(status, request=_req()), body=body)

def bad_request(param, message, code="unsupported_value"):
    return api_error(openai.BadRequestError, 400, message, code=code, param=param)

def rate_limited():
    return api_error(openai.RateLimitError, 429, "Rate limit reached for gpt-test on tokens per min. Please try again in 0.2s.",
                     code="rate_limit_exceeded")

def _part(p):  # Chat Completions parts (text, image_url) and Responses API parts (input_text, input_image)
    if p["type"] in ("text", "input_text"):
        return ["breakpoint", p["text"], p["prompt_cache_breakpoint"]] if "prompt_cache_breakpoint" in p else p["text"]
    if p["type"] == "input_image":
        return ["image", p["image_url"], p.get("detail")]
    return ["image", p["image_url"]["url"], p["image_url"].get("detail")]

def _message(m):
    if isinstance(m["content"], str):
        return [m["role"], m["content"]]
    return [m["role"], [_part(p) for p in m["content"]]]

class FakeStream:
    def __init__(self, text, tier, refusal=None): self.text, self.tier, self.refusal = text, tier, refusal
    def __enter__(self): return self
    def __exit__(self, *exc): return False
    def __iter__(self):
        if self.refusal:
            yield T.SimpleNamespace(choices=[T.SimpleNamespace(delta=T.SimpleNamespace(content=None, refusal=self.refusal), finish_reason=None)], usage=None, service_tier=self.tier)
        for i in range(0, len(self.text), 4):
            yield T.SimpleNamespace(choices=[T.SimpleNamespace(delta=T.SimpleNamespace(content=self.text[i:i + 4]), finish_reason=None)], usage=None, service_tier=self.tier)
        yield T.SimpleNamespace(choices=[T.SimpleNamespace(delta=T.SimpleNamespace(content=None), finish_reason="stop")], usage=None, service_tier=self.tier)
        yield T.SimpleNamespace(choices=[], usage=_usage(), service_tier=self.tier)

class Completions:
    def create(self, **kw):
        rec = {k: v for k, v in kw.items() if k != "messages"}
        rec["messages"] = [_message(m) for m in kw["messages"]]
        rec["label"] = getattr(local, "label", None)
        sent.append(rec)
        item = script.pop(0) if script else {"ok": 1}
        if callable(item):
            item = item(rec)
        if isinstance(item, Exception):
            raise item
        refusal = item.pop("__refusal__", None) if isinstance(item, dict) else None
        text = "" if refusal else (item if isinstance(item, str) else json.dumps(item))
        asked = kw.get("service_tier")
        tier = served["tier"] or {"fast": "priority"}.get(asked, asked) or "default"
        if kw.get("stream"):
            return FakeStream(text, tier, refusal)
        msg = T.SimpleNamespace(content=text or None, refusal=refusal)
        return T.SimpleNamespace(choices=[T.SimpleNamespace(message=msg, finish_reason="stop")], usage=_usage(), service_tier=tier)

# --- the Responses API (OPENAI_API=responses, or the ultrafast tier) ---
def _rusage():
    return T.SimpleNamespace(input_tokens=120, output_tokens=30, total_tokens=150,
                             input_tokens_details=T.SimpleNamespace(cached_tokens=64, cache_write_tokens=53),
                             output_tokens_details=T.SimpleNamespace(reasoning_tokens=0))

def _response(text, tier, refusal=None, status="completed", reason=None, error=None):
    content = [T.SimpleNamespace(type="refusal", refusal=refusal)] if refusal else [T.SimpleNamespace(type="output_text", text=text)]
    return T.SimpleNamespace(status=status, output=[T.SimpleNamespace(type="message", content=content)],
                             output_text="" if refusal else text, usage=_rusage(), service_tier=tier, error=error,
                             incomplete_details=T.SimpleNamespace(reason=reason) if reason else None)

class FakeResponseStream:
    def __init__(self, text, tier, refusal=None, error_event=None, **final):
        self.text, self.tier, self.refusal, self.error_event, self.final = text, tier, refusal, error_event, final
    def __enter__(self): return self
    def __exit__(self, *exc): return False
    def __iter__(self):
        yield T.SimpleNamespace(type="response.created")
        if self.refusal:
            yield T.SimpleNamespace(type="response.refusal.delta", delta=self.refusal)
        for i in range(0, len(self.text), 4):
            yield T.SimpleNamespace(type="response.output_text.delta", delta=self.text[i:i + 4])
        if self.error_event:
            yield T.SimpleNamespace(type="error", code=self.error_event, message="stream broke")
            return
        status = self.final.get("status", "completed")
        yield T.SimpleNamespace(type=f"response.{status}", response=_response(self.text, self.tier, self.refusal, **self.final))

class Responses:
    def create(self, **kw):
        rec = {k: v for k, v in kw.items() if k != "input"}
        rec["input"] = [_message(m) for m in kw["input"]]
        rec["label"] = getattr(local, "label", None)
        sent.append(rec)
        item = script.pop(0) if script else {"ok": 1}
        if callable(item):
            item = item(rec)
        if isinstance(item, Exception):
            raise item
        final = {}
        if isinstance(item, dict):
            item = dict(item)
            for key, name in (("__status__", "status"), ("__reason__", "reason"), ("__error__", "error")):
                if key in item:
                    final[name] = item.pop(key)
        refusal = item.pop("__refusal__", None) if isinstance(item, dict) else None
        error_event = item.pop("__error_event__", None) if isinstance(item, dict) else None
        text = "" if refusal else (item if isinstance(item, str) else json.dumps(item))
        asked = kw.get("service_tier")
        tier = served["tier"] or {"fast": "priority"}.get(asked, asked) or "default"
        if kw.get("stream"):
            return FakeResponseStream(text, tier, refusal, error_event, **final)
        return _response(text, tier, refusal, **final)

from additional_asset.services import openai_client
openai_client._client = T.SimpleNamespace(chat=T.SimpleNamespace(completions=Completions()), responses=Responses())

gemini_calls = []
class GeminiModels:
    def embed_content(self, model, contents, config):
        gemini_calls.append({"embed": model, "dim": config.output_dimensionality})
        return T.SimpleNamespace(embeddings=[T.SimpleNamespace(values=[0.1] * 4)], metadata=None)
    def generate_content(self, **kw):
        raise AssertionError("Gemini generate_content called with LLM_PROVIDER=openai")
    def generate_content_stream(self, **kw):
        raise AssertionError("Gemini stream called with LLM_PROVIDER=openai")

from additional_asset.services import gemini_client as gc
gc._configured = True
gc._client = T.SimpleNamespace(models=GeminiModels())
sleeps = []
gc.time.sleep = lambda s: sleeps.append(round(float(s), 3))
'''


def run(key: str, code: str, env: dict[str, str] | None = None) -> dict:
    full_env = {k: os.environ[k] for k in _OS_KEYS if k in os.environ}
    full_env.update(PYTHONPATH=str(REPO_ROOT / "packages"), ASSET_AI_PROFILE=key, DEBUG_LOG_TO_FILE="false", **(env or {}))
    try:
        proc = subprocess.run(
            [sys.executable, "-c", FAKES + textwrap.dedent(code)],
            cwd=BY_KEY[key].folder, env=full_env, capture_output=True, text=True, timeout=300,
        )
    except subprocess.TimeoutExpired as exc:  # keep the evidence: a hang reads differently from a wrong value
        tail = lambda b: (b.decode("utf-8", "replace") if isinstance(b, bytes) else (b or ""))[-3000:]
        nl = "\n"
        pytest.fail(f"child process timed out after 300 s{nl}--- stderr ---{nl}{tail(exc.stderr)}{nl}--- stdout ---{nl}{tail(exc.stdout)}")
    assert proc.returncode == 0, f"child exit code {proc.returncode}: {proc.stderr[-4000:]}"
    lines = proc.stdout.strip().splitlines()
    try:
        return json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError):
        pytest.fail("child printed no JSON result\n--- stdout ---\n" + proc.stdout[-2000:]
                    + "\n--- stderr ---\n" + proc.stderr[-2000:])


# --- shared package (additional-asset, and VCR's catalogue / generation code) ---

@pytest.mark.parametrize("key,timeout", [("aa", 30.0), ("vcr", 10.0)])
def test_call_goes_to_openai_with_json_mode_images_and_usage(key, timeout):
    res = run(key, """
        from additional_asset.utils.token_usage import start_request_usage, get_request_usage
        start_request_usage()
        img = [{"mime_type": "image/jpeg", "data": "aGVsbG8="}, {"mime_type": "image/png", "data": b"png!"}]
        out = gc.call_llm_with_retry(None, "Read the tag.", images=img, max_tokens=300, usage_label="unified_phase1")
        print(json.dumps({"out": out, "sent": sent, "usage": get_request_usage().totals(),
                          "gemini": gemini_calls, "models": list(gc.get_shared_models())}))
    """, OPENAI_ENV)
    assert res["out"] == {"ok": 1}
    (req,) = res["sent"]
    assert req["model"] == "gpt-test-vision"  # no model passed: OPENAI_MODEL_NAME
    assert req["max_completion_tokens"] == 300 + 1000  # the call's cap + OPENAI_EXTRA_OUTPUT_TOKENS
    assert req["temperature"] == 0 and req["response_format"] == {"type": "json_object"}
    assert req["timeout"] == timeout  # follows GEMINI_CALL_TIMEOUT_SEC's profile default
    assert "reasoning_effort" not in req and "stream" not in req and "service_tier" not in req
    assert req["prompt_cache_key"] == f"{key}-unified_phase1" and "prompt_cache_retention" not in req
    assert req["messages"] == [
        ["system", "Reply with one JSON object only."],
        ["user", ["Read the tag.", ["image", "data:image/jpeg;base64,aGVsbG8=", "high"],
                  ["image", "data:image/png;base64,cG5nIQ==", "high"]]],
    ]
    assert res["usage"]["prompt_tokens"] == 120 and res["usage"]["cached_tokens"] == 64 and res["usage"]["llm_calls"] == 1
    assert res["gemini"] == [] and res["models"] == ["gpt-test-vision", "gpt-test-text"]


def test_rejected_parameters_are_dropped_per_model_without_using_a_retry():
    res = run("aa", """
        outs = []
        script.extend([bad_request("temperature", "Unsupported value: 'temperature' does not support 0 with this model."), {"a": 1}])
        outs.append(gc.call_llm_with_retry("gpt-reasoner", "x", retries=1))  # temperature rejected, resent
        outs.append(gc.call_llm_with_retry("gpt-reasoner", "y", retries=1))  # remembered: never sent again
        script.extend([bad_request(None, "Unrecognized request argument supplied: reasoning_effort", code=None), {"b": 2}])
        outs.append(gc.call_llm_with_retry("gpt-classic", "z", retries=1))   # found in the message text, resent
        print(json.dumps({"outs": outs, "sent": [[r["model"], "temperature" in r, "reasoning_effort" in r] for r in sent]}))
    """, {**OPENAI_ENV, "OPENAI_REASONING_EFFORT": "low"})
    assert res["outs"] == [{"a": 1}, {"ok": 1}, {"b": 2}]
    assert res["sent"] == [
        ["gpt-reasoner", True, True], ["gpt-reasoner", False, True],
        ["gpt-reasoner", False, True],
        ["gpt-classic", True, True], ["gpt-classic", True, False],
    ]


def test_a_bad_value_is_not_mistaken_for_an_unsupported_parameter():
    res = run("aa", """
        script.append(bad_request("max_completion_tokens", "Invalid 'max_completion_tokens': integer above maximum value.",
                                  code="integer_above_max_value"))
        out = gc.call_llm_with_retry("gpt-small", "x", retries=1)
        print(json.dumps({"out": out, "sent": [sorted(k for k in r if "tokens" in k) for r in sent]}))
    """, OPENAI_ENV)
    assert "integer above maximum" in res["out"]["error"]  # reported, not silently retried as max_tokens
    assert res["sent"] == [["max_completion_tokens"]]


@pytest.mark.parametrize("key,backoff", [("aa", [1]), ("vcr", [2.0])])
def test_rate_limit_retries_with_the_profiles_backoff_and_the_json_note(key, backoff):
    res = run(key, """
        script.extend([rate_limited(), {"b": 2}])
        ok = gc.call_llm_with_retry(None, "prompt", usage_label="t", retries=3)
        first_sleeps = list(sleeps)
        script.extend([rate_limited()] * 2)
        failed = gc.call_llm_with_retry(None, "prompt", usage_label="t", retries=2)
        print(json.dumps({"ok": ok, "failed": failed, "sleeps": first_sleeps,
                          "retry_prompt": sent[1]["messages"][-1][1]}))
    """, OPENAI_ENV)
    assert res["ok"] == {"b": 2} and res["sleeps"] == backoff  # AA 1 s; VCR's longer capacity backoff
    assert res["retry_prompt"].startswith("prompt\n\n") and len(res["retry_prompt"]) > len("prompt\n\n")
    assert "429" in res["failed"]["error"]


def test_streaming_reports_growing_text_and_usage():
    res = run("vcr", """
        from additional_asset.utils.token_usage import start_request_usage, get_request_usage
        start_request_usage()
        seen = []
        script.append({"detectedtagnumber": "AT-0001", "note": "streamed"})
        out = gc.call_llm_with_retry(None, "p", usage_label="unified_phase1", on_stream_text=seen.append)
        print(json.dumps({"out": out, "seen": seen, "req": sent[0], "usage": get_request_usage().totals()}))
    """, OPENAI_ENV)
    assert res["out"] == {"detectedtagnumber": "AT-0001", "note": "streamed"}
    assert len(res["seen"]) > 3 and all(b.startswith(a) for a, b in zip(res["seen"], res["seen"][1:]))
    assert res["req"]["stream"] is True and res["req"]["stream_options"] == {"include_usage": True}
    assert res["usage"]["total_tokens"] == 150


def test_a_gemini_model_id_reaching_an_openai_call_is_replaced():
    res = run("aa", """
        out = gc.call_llm_with_retry("gemini-3.1-flash-lite", "p", retries=1)
        print(json.dumps({"out": out, "model": sent[0]["model"]}))
    """, OPENAI_ENV)
    assert res == {"out": {"ok": 1}, "model": "gpt-test-vision"}


def test_missing_openai_settings_fail_like_a_missing_gemini_key():
    res = run("aa", """
        openai_client._client = None  # the real getter, which checks the key
        errors = []
        for fn in (lambda: gc.call_llm_with_retry(None, "p"), gc.get_shared_models):
            try:
                fn()
            except ValueError as exc:
                errors.append(str(exc))
        print(json.dumps(errors))
    """, {"LLM_PROVIDER": "openai", "OPENAI_MODEL_NAME": "gpt-test-vision"})
    assert res == ["OPENAI_API_KEY environment variable not set."] * 2


def test_embeddings_stay_on_gemini():
    res = run("aa", """
        from additional_asset.services import pinecone_service as ps
        class FakeIndex:
            def query(self, **kw):
                return {"matches": [{"score": 0.9, "metadata": {"customerid": 7, "subcategory": "LAPTOP"}}]}
        ps.get_pinecone_index = lambda: FakeIndex()
        rows, _, _ = ps.query_pinecone_masterdata("laptop", 7, request_id="t")
        print(json.dumps({"rows": len(rows), "gemini": gemini_calls, "openai": sent}))
    """, OPENAI_ENV)
    assert res["rows"] == 1 and res["openai"] == []
    assert res["gemini"] == [{"embed": "gemini-embedding-001", "dim": 1536}]


AA_E2E_ON_OPENAI = """
    import io, os
    from PIL import Image
    import zxingcpp
    from additional_asset.core.models import AdditionalAssetRequest
    from additional_asset.services import pipeline as p
    from additional_asset.services import view_classifier as vc

    def jpeg(img):
        buf = io.BytesIO(); img.convert("RGB").save(buf, format="JPEG", quality=90); return buf.getvalue()

    zi = zxingcpp.create_barcode("AT-0001", zxingcpp.BarcodeFormat.Code128).to_image(scale=4)
    mv = memoryview(zi)
    bar = Image.frombuffer("L", (mv.shape[1], mv.shape[0]), mv.tobytes(), "raw", "L", 0, 1)
    tag_photo = Image.new("L", (1600, 1200), 235); tag_photo.paste(bar, (400, 450))
    asset_photo = Image.new("RGB", (1600, 1200), (60, 70, 80))

    # The model replies the golden Gemini run got (tests/support/capture_behaviour.py), now as OpenAI text.
    replies = {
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

    def is_tag_photo(rec):  # the two blind-view calls run in parallel: answer by image, not by order
        import base64
        url = next(part[1] for part in rec["messages"][-1][1] if isinstance(part, list))
        img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))).convert("L")
        return sum(img.getdata()) / (img.width * img.height) > 150  # tag photo: light; asset photo: dark

    def reply(rec):
        label = rec["label"]
        if label == "blind_view":
            tag = is_tag_photo(rec)
            return {"view": "tag_closeup" if tag else "full_asset", "objects": ["tag" if tag else "laptop"], "reason": "stub"}
        return replies[label]

    real_call = gc.call_llm_with_retry
    def labelled(*args, **kwargs):  # tells the fake SDK which call this is
        local.label = kwargs.get("usage_label")
        calls.append(local.label)
        return real_call(*args, **kwargs)
    p.call_llm_with_retry = vc.call_llm_with_retry = labelled
    candidate = {
        "customerid": 1, "category": "IT EQUIPMENT", "categoryid": 11, "subcategory": "LAPTOP", "subcategoryid": 111,
        "makemodel": "DELL", "makemodelid": 5, "model": "LATITUDE 5420", "modelid": 50,
        "assetclass": "COMPUTERS", "assetclassid": 3, "_score": 0.81,
    }
    p.query_pinecone_masterdata = lambda *a, **k: ([dict(candidate)], 1.0, 1.0)

    out = {}
    for route in ("content", "legacy"):
        os.environ["PHASE1_CONTENT_ROUTE_ENABLED"] = "true" if route == "content" else "false"
        os.environ["BLIND_VIEW_ENABLED"] = "true"
        calls.clear(); sent.clear(); script[:] = [reply] * 4
        req = AdditionalAssetRequest(asset_image_bytes=jpeg(asset_photo), barcode_image_bytes=jpeg(tag_photo),
                                     customerid=1, categoryid=None, assetclassid=None, source="multipart")
        res = p.run_additional_asset(req, f"e2e-{route}")
        for volatile in ("request_id", "timings_ms", "llm_usage"):
            res.pop(volatile, None)
        out[route] = {"calls": list(calls), "response": json.loads(json.dumps(res, default=str)),
                      "requests": [[r["label"], r["model"], sum(isinstance(x, list) for x in r["messages"][-1][1])] for r in sent]}
    del script[:]
    print(json.dumps(out))
"""


def test_additional_asset_end_to_end_on_openai_gives_the_gemini_answer():
    golden = json.loads((GOLDEN / "aa_e2e.json").read_text(encoding="utf-8"))
    res = run("aa", AA_E2E_ON_OPENAI, OPENAI_ENV)
    for route in ("content", "legacy"):
        got, want = res[route], golden[route]
        assert got["calls"] == want["calls"]
        # Same model replies, same API answer; only the provider label differs.
        assert got["response"] == {**want["response"], "llm_provider": "openai"}
        # Vision calls on OPENAI_MODEL_NAME with their images, the catalogue pick on the text model.
        for label, model, images in got["requests"]:
            assert model == ("gpt-test-text" if label == "pinecone_selection" else "gpt-test-vision"), (label, model)
            assert images == {"unified_phase1": 2, "blind_view": 1, "pinecone_selection": 0}[label], (label, images)


# --- service tier and prompt caching ---

def test_service_tier_cache_key_and_retention_are_sent_and_reported():
    res = run("aa", """
        a = gc.call_llm_with_retry(None, "p", usage_label="pinecone_selection")
        served["tier"] = "fast"  # the live API reports "fast" (the SDK docs say "priority"): both are Fast mode
        gc.call_llm_with_retry(None, "p", usage_label="pinecone_selection")
        served["tier"] = "default"  # OpenAI could not serve "fast" this time
        b = gc.call_llm_with_retry(None, "p", usage_label="pinecone_selection")
        c = gc.call_llm_with_retry(None, "p", usage_label="pinecone_selection")
        print(json.dumps({"outs": [a, b, c], "req": sent[0], "log": adapter_log}))
    """, {**OPENAI_ENV, "OPENAI_SERVICE_TIER": "fast", "OPENAI_PROMPT_CACHE_RETENTION": "24h"})
    assert res["outs"] == [{"ok": 1}] * 3
    req = res["req"]
    assert req["service_tier"] == "fast" and req["prompt_cache_retention"] == "24h"
    assert req["prompt_cache_key"] == "aa-pinecone_selection"
    replies = [m for m in res["log"] if m.startswith("openai reply ")]
    assert len(replies) == 4 and "tier=priority" in replies[0] and "cached=64" in replies[0] and "prompt=120" in replies[0]
    assert not any("served priority" in m or "served fast" in m for m in res["log"])  # both mean Fast mode
    downgraded = [m for m in res["log"] if "asked for service tier fast, served default" in m]
    assert len(downgraded) == 1  # logged once, not per call


def test_cache_key_can_be_turned_off_and_unknown_retention_is_not_sent():
    res = run("vcr", """
        gc.call_llm_with_retry(None, "p", usage_label="t")
        print(json.dumps(sent[0]))
    """, {**OPENAI_ENV, "OPENAI_PROMPT_CACHE_KEY": "false", "OPENAI_PROMPT_CACHE_RETENTION": "forever"})
    assert "prompt_cache_key" not in res and "prompt_cache_retention" not in res


def test_a_rejected_service_tier_is_dropped_for_that_model():
    res = run("aa", """
        script.extend([bad_request("service_tier", "Unsupported value: 'service_tier' does not support 'fast' with this model."), {"a": 1}])
        outs = [gc.call_llm_with_retry("gpt-old", "x", retries=1), gc.call_llm_with_retry("gpt-old", "y", retries=1)]
        print(json.dumps({"outs": outs, "tiers": ["service_tier" in r for r in sent]}))
    """, {**OPENAI_ENV, "OPENAI_SERVICE_TIER": "fast"})
    assert res == {"outs": [{"a": 1}, {"ok": 1}], "tiers": [True, False, False]}


HOISTED = "\n".join(f"Rule {i}: the same static instruction text for every request." for i in range(80))


@pytest.mark.parametrize("breakpoints", ["true", "false"])
def test_hoisted_prompts_get_an_explicit_cache_breakpoint(breakpoints):
    res = run("vcr", VALIDATOR + textwrap.dedent(f"""
        static = {HOISTED!r}
        tail = "\\n\\n**INPUT DATA:**\\nUser asset name: Dell laptop"
        shared = gc.call_llm_with_retry(None, static + tail, usage_label="name_match_phase2")
        validator = lp.call_llm_with_retry("gpt-test-vision", static + "\\n\\nContext (from vision): laptop",
                                           usage_label="cost_check")
        short = gc.call_llm_with_retry(None, "short" + tail, usage_label="name_match_phase2")
        print(json.dumps({{"static_len": len(static), "users": [r["messages"][-1][1] for r in sent]}}))
    """), {**OPENAI_ENV, "OPENAI_CACHE_BREAKPOINTS": breakpoints})
    static = HOISTED
    assert res["static_len"] >= 4000
    shared, validator, short = res["users"]
    if breakpoints == "true":
        assert shared == [["breakpoint", static, {"mode": "explicit"}], "\n\n**INPUT DATA:**\nUser asset name: Dell laptop"]
        assert validator == [["breakpoint", static, {"mode": "explicit"}], "\n\nContext (from vision): laptop"]
    else:
        assert shared == static + "\n\n**INPUT DATA:**\nUser asset name: Dell laptop"
        assert validator == static + "\n\nContext (from vision): laptop"
    assert short == "short\n\n**INPUT DATA:**\nUser asset name: Dell laptop"  # static part under 4,000 chars


def test_a_rejected_breakpoint_falls_back_to_plain_text():
    res = run("vcr", f"""
        static = {HOISTED!r}
        prompt = static + "\\n\\n**INPUT DATA:**\\nx"
        script.extend([bad_request("messages[1].content[0].prompt_cache_breakpoint",
                                   "Unrecognized request argument supplied: prompt_cache_breakpoint"), {{"a": 1}}])
        outs = [gc.call_llm_with_retry("gpt-old", prompt, usage_label="name_match_phase2", retries=1),
                gc.call_llm_with_retry("gpt-old", prompt, usage_label="name_match_phase2", retries=1)]
        print(json.dumps({{"outs": outs, "plain": [isinstance(r["messages"][-1][1], str) for r in sent]}}))
    """, OPENAI_ENV)
    assert res == {"outs": [{"a": 1}, {"ok": 1}], "plain": [False, True, True]}


# --- pre-deploy review findings ---

def test_streaming_refused_falls_back_to_one_normal_request():
    res = run("vcr", """
        seen = []
        refused = bad_request("stream", "Your organization must be verified to stream this model. Please go to: "
                              "https://platform.openai.com/settings/organization/general and click on Verify Organization.")
        script.extend([refused, {"tag": "AT-0001"}, {"tag": "AT-0002"}])
        a = gc.call_llm_with_retry(None, "p", usage_label="unified_phase1", on_stream_text=seen.append, retries=1)
        b = gc.call_llm_with_retry(None, "p", usage_label="unified_phase1", on_stream_text=seen.append, retries=1)
        print(json.dumps({"outs": [a, b], "seen": seen, "streamed": [bool(r.get("stream")) for r in sent],
                          "options": ["stream_options" in r for r in sent], "log": adapter_log}))
    """, OPENAI_ENV)
    assert res["outs"] == [{"tag": "AT-0001"}, {"tag": "AT-0002"}]  # was PHASE1_FAILED -> HTTP 502 on every VCR request
    assert res["streamed"] == [True, False, False] and res["options"] == [True, False, False]  # remembered for the model
    assert res["seen"] == ['{"tag": "AT-0001"}', '{"tag": "AT-0002"}']  # the listener still gets the whole reply
    assert any("does not take 'stream'" in m for m in res["log"])


@pytest.mark.parametrize("kind", ["quota", "key", "model"])
def test_errors_no_retry_can_fix_stop_at_once_in_both_loops(kind):
    res = run("vcr", VALIDATOR + textwrap.dedent(f"""
        def err():
            if {kind!r} == "quota":
                return api_error(openai.RateLimitError, 429, "You exceeded your current quota, please check your plan.", code="insufficient_quota")
            if {kind!r} == "key":
                return api_error(openai.AuthenticationError, 401, "Incorrect API key provided: sk-te****3456.", code="invalid_api_key")
            return api_error(openai.NotFoundError, 404, "The model gpt-test-vision does not exist or you do not have access to it.", code="model_not_found")
        script.extend([err(), err()])
        shared = gc.call_llm_with_retry(None, "p", usage_label="t", retries=3)
        validator = lp.call_llm_with_retry("gpt-test-vision", "p", usage_label="unified_phase1", response_mime_type="application/json")
        print(json.dumps({{"shared": shared, "validator": validator, "requests": len(sent), "sleeps": sleeps,
                          "breaker_failures": gs.circuit_breaker["failure_count"]}}))
    """), OPENAI_ENV)
    assert res["requests"] == 2 and res["sleeps"] == []  # one request per loop, no backoff (was 3 + 2 with waits)
    assert res["shared"]["error"].startswith("Error code:")
    assert res["validator"]["error"].startswith("API_FAILURE: OpenAI failed") and res["breaker_failures"] == 1


def test_a_rejected_setting_value_is_reported_as_a_configuration_error():
    res = run("aa", """
        script.extend([bad_request("reasoning_effort", "Unsupported value: 'reasoning_effort' does not support 'minimal' "
                                   "with this model. Supported values are: 'low', 'medium', and 'high'."), {"a": 1}])
        out = gc.call_llm_with_retry("gpt-6-luna", "x", retries=1)
        print(json.dumps({"out": out, "efforts": [r.get("reasoning_effort") for r in sent], "log": adapter_log}))
    """, {**OPENAI_ENV, "OPENAI_REASONING_EFFORT": "minimal"})
    assert res["out"] == {"a": 1} and res["efforts"] == ["minimal", None]
    assert any("rejected OPENAI_REASONING_EFFORT='minimal'" in m and "Supported values" in m for m in res["log"])


def test_a_streamed_refusal_is_logged():
    res = run("vcr", """
        script.append({"__refusal__": "I can't help with identifying people in images."})
        out = gc.call_llm_with_retry(None, "p", usage_label="unified_phase1", on_stream_text=lambda t: None, retries=1)
        print(json.dumps({"out": out, "log": adapter_log}))
    """, OPENAI_ENV)
    assert "No JSON object found" in res["out"]["error"]
    assert any("refused: I can't help with identifying people" in m for m in res["log"])


# --- the Responses API (OPENAI_API=responses, or the ultrafast tier it alone serves) ---

ULTRAFAST_ENV = {**OPENAI_ENV, "OPENAI_SERVICE_TIER": "ultrafast", "OPENAI_REASONING_EFFORT": "none"}


@pytest.mark.parametrize("key,timeout", [("aa", 30.0), ("vcr", 10.0)])
def test_ultrafast_goes_to_the_responses_api_with_the_same_request(key, timeout):
    res = run(key, """
        from additional_asset.utils.token_usage import start_request_usage, get_request_usage
        start_request_usage()
        img = [{"mime_type": "image/jpeg", "data": "aGVsbG8="}, {"mime_type": "image/png", "data": b"png!"}]
        out = gc.call_llm_with_retry(None, "Read the tag.", images=img, max_tokens=300, usage_label="unified_phase1")
        print(json.dumps({"out": out, "sent": sent, "usage": get_request_usage().totals(), "log": adapter_log}))
    """, ULTRAFAST_ENV)
    assert res["out"] == {"ok": 1}
    (req,) = res["sent"]
    assert "messages" not in req  # the Responses API, not Chat Completions
    assert req["model"] == "gpt-test-vision" and req["max_output_tokens"] == 300 + 1000 and req["timeout"] == timeout
    assert req["temperature"] == 0 and req["reasoning"] == {"effort": "none"}
    assert req["text"] == {"format": {"type": "json_object"}}
    assert req["service_tier"] == "ultrafast" and req["store"] is False  # OpenAI keeps no copy
    assert req["prompt_cache_key"] == f"{key}-unified_phase1" and "stream" not in req
    assert req["input"] == [  # the same messages as on Chat Completions
        ["system", "Reply with one JSON object only."],
        ["user", ["Read the tag.", ["image", "data:image/jpeg;base64,aGVsbG8=", "high"],
                  ["image", "data:image/png;base64,cG5nIQ==", "high"]]],
    ]
    assert res["usage"]["prompt_tokens"] == 120 and res["usage"]["cached_tokens"] == 64
    assert res["usage"]["completion_tokens"] == 30 and res["usage"]["llm_calls"] == 1
    (reply,) = [m for m in res["log"] if m.startswith("openai reply ")]
    assert all(f in reply for f in ("tier=ultrafast", "prompt=120", "cached=64", "cache_write=53", "completion=30"))
    assert not any("asked for service tier" in m for m in res["log"])


@pytest.mark.parametrize("env,api", [
    ({}, "chat"),
    ({"OPENAI_SERVICE_TIER": "fast"}, "chat"),
    ({"OPENAI_SERVICE_TIER": "ultrafast"}, "responses"),
    ({"OPENAI_SERVICE_TIER": "fast", "OPENAI_API": "Responses"}, "responses"),
    ({"OPENAI_SERVICE_TIER": "ultrafast", "OPENAI_API": "chat"}, "chat"),  # an explicit choice wins
    ({"OPENAI_API": "auto"}, "chat"),
])
def test_openai_api_selection(env, api):
    res = run("aa", """
        from additional_asset.core import config
        gc.call_llm_with_retry(None, "p", retries=1)
        print(json.dumps([config.openai_api(), "input" in sent[0]]))
    """, {**OPENAI_ENV, **env})
    assert res == [api, api == "responses"]


def test_responses_streaming_reports_growing_text_and_usage():
    res = run("vcr", """
        from additional_asset.utils.token_usage import start_request_usage, get_request_usage
        start_request_usage()
        seen = []
        script.append({"detectedtagnumber": "AT-0001", "note": "streamed"})
        out = gc.call_llm_with_retry(None, "p", usage_label="unified_phase1", on_stream_text=seen.append)
        print(json.dumps({"out": out, "seen": seen, "req": sent[0], "usage": get_request_usage().totals(), "log": adapter_log}))
    """, ULTRAFAST_ENV)
    assert res["out"] == {"detectedtagnumber": "AT-0001", "note": "streamed"}
    assert len(res["seen"]) > 3 and all(b.startswith(a) for a, b in zip(res["seen"], res["seen"][1:]))
    assert res["req"]["stream"] is True and "stream_options" not in res["req"]  # usage comes with response.completed
    assert res["usage"]["total_tokens"] == 150 and res["usage"]["cached_tokens"] == 64
    assert any(m.startswith("openai reply ") and "tier=ultrafast" in m for m in res["log"])


def test_responses_api_drops_what_a_model_rejects():
    res = run("vcr", f"""
        static = {HOISTED!r}
        prompt = static + "\\n\\n**INPUT DATA:**\\nx"
        script.extend([
            bad_request("reasoning.effort", "Unsupported value: 'reasoning.effort' does not support 'none' with this model."),
            bad_request("text.format", "Unsupported parameter: 'text.format' is not supported in this context."),
            bad_request("input[1].content[0].prompt_cache_breakpoint",
                        "Unknown parameter: 'input[1].content[0].prompt_cache_breakpoint'.", code="unknown_parameter"),
            bad_request("store", "Unsupported parameter: 'store' is not supported with this model."),
            {{"a": 1}},
        ])
        outs = [gc.call_llm_with_retry("gpt-old", prompt, usage_label="name_match_phase2", retries=1),
                gc.call_llm_with_retry("gpt-old", prompt, usage_label="name_match_phase2", retries=1)]
        keys = [sorted(k for k in ("reasoning", "text", "store") if k in r) + [isinstance(r["input"][-1][1], str)] for r in sent]
        print(json.dumps({{"outs": outs, "keys": keys, "log": adapter_log}}))
    """, ULTRAFAST_ENV)
    assert res["outs"] == [{"a": 1}, {"ok": 1}]  # no retry used: each rejection resends at once
    assert res["keys"] == [
        ["reasoning", "store", "text", False], ["store", "text", False], ["store", False], ["store", True],
        [True], [True],  # remembered for the model
    ]
    assert any("rejected OPENAI_REASONING_EFFORT='none'" in m for m in res["log"])
    assert sum("does not take" in m for m in res["log"]) == 3


def test_responses_api_cut_failed_and_broken_stream_replies():
    res = run("vcr", """
        script.extend([
            {"__status__": "incomplete", "__reason__": "max_output_tokens", "partial": 1},
            {"__status__": "failed", "__error__": T.SimpleNamespace(code="server_error", message="boom")},
            {"b": 2},
            {"__error_event__": "server_error", "c": 3},
            {"c": 4},
        ])
        cut = gc.call_llm_with_retry(None, "p", usage_label="t", retries=1)
        failed_then_ok = gc.call_llm_with_retry(None, "p", usage_label="t", retries=2)
        broken_then_ok = gc.call_llm_with_retry(None, "p", usage_label="t", retries=2, on_stream_text=lambda t: None)
        print(json.dumps({"outs": [cut, failed_then_ok, broken_then_ok], "requests": len(sent), "log": adapter_log}))
    """, ULTRAFAST_ENV)
    assert res["outs"] == [{"partial": 1}, {"b": 2}, {"c": 4}]
    assert res["requests"] == 5
    assert any("cut at its output cap" in m for m in res["log"])


def test_validator_calls_use_the_responses_api_for_ultrafast():
    res = run("vcr", VALIDATOR + textwrap.dedent("""
        img = [{"mime_type": "image/jpeg", "data": "aGVsbG8="}]
        a = lp.call_llm_with_retry("gpt-test-vision", "read the tag", images=img, max_tokens=400,
                                   response_mime_type="application/json", usage_label="unified_phase1")
        print(json.dumps({"a": a, "sent": [[r["model"], r.get("text"), r["timeout"], r["max_output_tokens"],
                                            r["service_tier"], r["store"]] for r in sent]}))
    """), ULTRAFAST_ENV)
    assert res["a"] == {"ok": 1}
    assert res["sent"] == [["gpt-test-vision", {"format": {"type": "json_object"}}, 10.0, 400 + 1000, "ultrafast", False]]


# --- validation-catalogue-recommend's validator (asset_validator) ---


def test_validator_sends_openai_the_same_image_sizes_as_gemini():
    res = run("vcr", VALIDATOR + textwrap.dedent("""
        print(json.dumps([vconf.effective_asset_image_max_edge(), vconf.effective_barcode_image_max_edge(),
                          vconf.effective_barcode_retry_on_unreadable(), vconf.ASSET_IMAGE_MAX_EDGE, vconf.BARCODE_IMAGE_MAX_EDGE]))
    """), {**OPENAI_ENV, "BARCODE_RETRY_ON_UNREADABLE": "true"})
    assert res == [1024, 1024, True, 1024, 1024]  # was 768 / 512 / no retry on the old OpenAI path
    res = run("vcr", VALIDATOR + textwrap.dedent("""
        print(json.dumps([vconf.effective_asset_image_max_edge(), vconf.effective_barcode_image_max_edge(),
                          vconf.effective_barcode_retry_on_unreadable()]))
    """), {**OPENAI_ENV, "GPT_ASSET_IMAGE_MAX_EDGE": "768", "GPT_BARCODE_IMAGE_MAX_EDGE": "512",
           "BARCODE_RETRY_ON_UNREADABLE": "true", "GPT_BARCODE_RETRY_ON_UNREADABLE": "false"})
    assert res == [768, 512, False]  # explicit GPT_* settings still win

VALIDATOR = textwrap.dedent("""
    from asset_validator.core import config as vconf
    from asset_validator.services import gemini_service as gs
    from asset_validator.services import llm_provider as lp
    from asset_validator.utils.token_usage import start_request_usage, get_request_usage
""")


def test_validator_calls_go_to_openai_with_its_routing():
    res = run("vcr", VALIDATOR + textwrap.dedent("""
        start_request_usage()
        vision, text = lp.get_shared_models()
        img = [{"mime_type": "image/jpeg", "data": "aGVsbG8="}]
        a = lp.call_llm_with_retry(vision, "read the tag", images=img, max_tokens=400,
                                   response_mime_type="application/json", usage_label="unified_phase1")
        b = lp.call_llm_with_retry(vision, "match the name", usage_label="name_match_phase2")  # hybrid: text model
        print(json.dumps({"a": a, "b": b, "models": [vision, text],
                          "sent": [[r["model"], r.get("response_format"), r["timeout"], r["max_completion_tokens"]] for r in sent],
                          "cache_keys": [r.get("prompt_cache_key") for r in sent],
                          "usage": get_request_usage().totals(), "provider": [vconf.use_gemini(), vconf.active_llm_provider(), lp.get_active_provider_name()],
                          "embedding_client_is_gemini": gs.get_genai_client() is gc._client}))
    """), {**OPENAI_ENV, "HYBRID_MODEL_ENABLED": "true"})
    assert res["a"] == {"ok": 1} and res["b"] == {"ok": 1}
    assert res["models"] == ["gpt-test-vision", "gpt-test-vision"]
    assert res["sent"] == [
        ["gpt-test-vision", {"type": "json_object"}, 10.0, 400 + 1000],
        ["gpt-test-text", None, 10.0, 200 + 1000],  # validator default cap 200; no JSON mode when not asked
    ]
    assert res["cache_keys"] == ["vcr-unified_phase1", "vcr-name_match_phase2"]
    assert res["usage"]["llm_calls"] == 2
    assert res["provider"] == [False, "openai", "openai"]
    assert res["embedding_client_is_gemini"]  # embeddings still on Gemini


@pytest.mark.parametrize("fallback", ["", "gpt-test-fallback"])
def test_validator_json_recovery_never_sends_a_gemini_model_to_openai(fallback):
    res = run("vcr", VALIDATOR + textwrap.dedent("""
        script.extend(["not json at all"] * 2)  # both attempts (validator MAX_RETRIES = 2) break
        out = lp.call_llm_with_retry("gpt-test-vision", "read the tag", response_mime_type="application/json",
                                     usage_label="unified_phase1")
        print(json.dumps({"out": out, "models": [r["model"] for r in sent],
                          "breaker_open": gs.circuit_breaker["is_open"], "failures": gs.circuit_breaker["failure_count"]}))
    """), {**OPENAI_ENV, "OPENAI_JSON_FALLBACK_MODEL": fallback} if fallback else OPENAI_ENV)
    if fallback:
        assert res["out"] == {"ok": 1}  # the extra attempt, on the fallback model, answered
        assert res["models"] == ["gpt-test-vision", "gpt-test-vision", fallback]
    else:
        assert "Invalid JSON" in res["out"]["error"] and res["out"]["error"].startswith("API_FAILURE: OpenAI failed")
        assert set(res["models"]) == {"gpt-test-vision"}  # no attempt on JSON_FALLBACK_MODEL (a Gemini id)
    assert not res["breaker_open"] and res["failures"] == 0  # unusable replies are not an outage


def test_validator_embedding_uses_gemini():
    res = run("vcr", VALIDATOR + textwrap.dedent("""
        from asset_validator.services import pinecone_service as vps
        vec = vps.generate_embedding("laptop", "t")
        print(json.dumps({"dims": len(vec), "gemini": gemini_calls, "openai": sent}))
    """), OPENAI_ENV)
    assert res["dims"] == 4 and res["openai"] == [] and res["gemini"][0]["embed"].endswith("gemini-embedding-001")


# --- provider selection ---

@pytest.mark.parametrize("env,expected", [
    ({}, "gemini"),
    ({"LLM_PROVIDER": "openai"}, "openai"),
    ({"LLM_PROVIDER": "OpenAI "}, "openai"),
    ({"GEMINI_USE": "false"}, "openai"),                         # the older switch still works
    ({"LLM_PROVIDER": "gemini", "GEMINI_USE": "false"}, "gemini"),  # LLM_PROVIDER wins
    ({"LLM_PROVIDER": "bogus"}, "gemini"),                       # preflight reports it
])
def test_provider_selection(env, expected):
    res = run("aa", """
        from additional_asset.core import config
        print(json.dumps([config.llm_provider(), config.use_gemini(), config.llm_provider_label()]))
    """, env)
    assert res == [expected, expected == "gemini", expected]  # responses carry LLM_PROVIDER's value


# --- gateway preflight ---

PF_BASE = {
    "LLM_PROVIDER": "openai",
    "OPENAI_API_KEY": "sk-test",
    "OPENAI_MODEL_NAME": "gpt-test-vision",
    "GEMINI_API_KEY": "g",
    "PINECONE_API_KEY": "k",
    "PINECONE_INDEX_NAME": "master-data-vectors",
}


@pytest.fixture
def no_network(monkeypatch):
    checked: list[tuple[str, str]] = []
    monkeypatch.setattr(preflight, "_gemini_model_exists", lambda key, model: checked.append(("gemini", model)))
    monkeypatch.setattr(preflight, "_openai_model_exists", lambda key, url, model: checked.append(("openai", model)))
    monkeypatch.setattr(preflight, "_describe_index", lambda key, name: {"dimension": 1536, "metric": "cosine"})
    return checked


@pytest.mark.parametrize("key", ["vcr", "aa"])
def test_preflight_openai_ok_checks_openai_models_and_only_the_gemini_embedding_model(no_network, key):
    res = preflight.check_service(BY_KEY[key], dict(PF_BASE))
    assert res["status"] == "ok", res
    assert res["llm_provider"] == "openai" and res["openai"]["checked"] == {"gpt-test-vision": "ok"}
    assert no_network == [("openai", "gpt-test-vision"), ("gemini", "gemini-embedding-001")]


@pytest.mark.parametrize("missing,needle", [("OPENAI_API_KEY", "OPENAI_API_KEY"), ("OPENAI_MODEL_NAME", "OPENAI_MODEL_NAME"),
                                            ("GEMINI_API_KEY", "embeddings stay on Gemini")])
def test_preflight_openai_missing_settings_are_errors(no_network, missing, needle):
    env = {k: v for k, v in PF_BASE.items() if k != missing}
    res = preflight.check_service(BY_KEY["aa"], env)
    assert res["status"] == "error" and any(needle in p for p in res["problems"]), res


def test_preflight_openai_without_lookup_needs_no_gemini_key(no_network):
    env = {**{k: v for k, v in PF_BASE.items() if k != "GEMINI_API_KEY"}, "INCLUDE_PINECONE_LOOKUP": "false"}
    res = preflight.check_service(BY_KEY["vcr"], env)
    assert res["status"] == "ok" and res["gemini"]["status"] == "skipped"


def test_preflight_unknown_model_is_error_but_only_a_warning_on_a_custom_endpoint(monkeypatch, no_network):
    import httpx2
    import openai

    def not_found(key, url, model):
        req = httpx2.Request("GET", "https://api.openai.com/v1/models/x")
        raise openai.NotFoundError(message="Error code: 404 - model not found", response=httpx2.Response(404, request=req), body=None)

    monkeypatch.setattr(preflight, "_openai_model_exists", not_found)
    assert preflight.check_service(BY_KEY["aa"], dict(PF_BASE))["status"] == "error"
    custom = {**PF_BASE, "OPENAI_BASE_URL": "https://my-resource.openai.azure.com/openai/v1/"}
    assert preflight.check_service(BY_KEY["aa"], custom)["status"] == "warning"


def test_preflight_unknown_provider_is_error(no_network):
    res = preflight.check_service(BY_KEY["aa"], {**PF_BASE, "LLM_PROVIDER": "claude"})
    assert res["status"] == "error" and "LLM_PROVIDER='claude'" in res["problems"][0]
