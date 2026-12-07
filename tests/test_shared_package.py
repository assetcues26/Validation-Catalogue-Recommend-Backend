"""R-011 (one shared additional_asset package) and R-009 (bounded barcode decode in AA).

tests/golden/*.json were recorded from the two separate copies BEFORE the merge (no settings set).
The shared package, run under each service's profile, must reproduce every recorded value:
config settings, the exact Gemini request settings and retry backoff, and an end-to-end
additional-asset run (both routes) with Gemini and Pinecone faked and a real barcode decoded.
New settings may be added; recorded ones may not change.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

from gateway.services import BY_KEY, REPO_ROOT
from tests.test_service_fixes import run_in

GOLDEN = Path(__file__).parent / "golden"
CAPTURE = Path(__file__).parent / "support" / "capture_behaviour.py"
_OS_KEYS = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PROGRAMDATA", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "USERPROFILE", "HOME")


def capture(key: str, mode: str, extra_env: dict[str, str] | None = None) -> dict:
    env = {k: os.environ[k] for k in _OS_KEYS if k in os.environ}  # no service settings: code defaults only
    env.update(PYTHONPATH=str(REPO_ROOT / "packages"), ASSET_AI_PROFILE=key, **(extra_env or {}))
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.json"
        proc = subprocess.run(
            [sys.executable, str(CAPTURE), mode, str(out)],
            cwd=BY_KEY[key].folder, env=env, capture_output=True, text=True, timeout=300,
        )
        assert proc.returncode == 0, proc.stderr[-4000:]
        return json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.parametrize("key", ["vcr", "aa"])
def test_config_matches_the_former_copy(key):
    golden = json.loads((GOLDEN / f"config-{key}.json").read_text(encoding="utf-8"))
    now = capture(key, "config")
    changed = {k: (v, now.get(k, "<missing>")) for k, v in golden.items() if now.get(k, "<missing>") != v}
    assert not changed, f"profile {key}: settings changed by the merge: {changed}"
    assert now["profile()"] == key


@pytest.mark.parametrize("key", ["vcr", "aa"])
def test_gemini_requests_match_the_former_copy(key):
    golden = json.loads((GOLDEN / f"gemini-{key}.json").read_text(encoding="utf-8"))
    assert capture(key, "gemini") == golden


def test_additional_asset_end_to_end_matches_the_former_copy():
    golden = json.loads((GOLDEN / "aa_e2e.json").read_text(encoding="utf-8"))
    assert capture("aa", "aa_e2e", {"DEBUG_LOG_TO_FILE": "false"}) == golden


R009_HARNESS = """
    import io, json, threading, time
    from PIL import Image
    from additional_asset.core.models import AdditionalAssetRequest
    from additional_asset.services import pipeline as p

    buf = io.BytesIO(); Image.new("RGB", (800, 600), (60, 70, 80)).save(buf, format="JPEG"); jpg = buf.getvalue()
    phase1 = {"detectedtagnumber": "AT-0001", "tag_number_status": "READABLE", "imageAnalysis": "laptop",
              "detectedAsset": "Laptop", "detected_description": "laptop", "condition": "Good",
              "serial_no": None, "serial_source": None, "user_names": [], "handwritten_names": []}
    seen = {}

    def slow_decode(*args, cancel_event=None, deadline=None, **kw):
        seen["cancel_event"] = cancel_event
        seen["had_deadline"] = deadline is not None
        time.sleep(8)  # a decoder that ignores its deadline: the pipeline must not wait for it
        return []

    p.decode_codes_from_image = slow_decode
    p.get_shared_models = lambda: ("m", "m")
    p.query_pinecone_masterdata = lambda *a, **k: ([], 1.0, 1.0)
    req = lambda: AdditionalAssetRequest(asset_image_bytes=jpg, barcode_image_bytes=jpg, customerid=1,
                                         categoryid=None, assetclassid=None, source="multipart")
"""


def test_r009_slow_decode_does_not_hold_the_response():
    res = run_in("aa", R009_HARNESS + """
    import os
    os.environ["PHASE1_CONTENT_ROUTE_ENABLED"] = "true"
    p.call_llm_with_retry = lambda *a, **k: dict(phase1)
    t0 = time.perf_counter(); out = p.run_additional_asset(req(), "r009-slow"); elapsed = time.perf_counter() - t0
    print(json.dumps({"elapsed": elapsed, "error": out.get("error"), "tag": out.get("detectedtagnumber"),
                      "deadline": seen["had_deadline"], "cancelled": seen["cancel_event"].is_set()}))
    """)
    assert res["elapsed"] < 4.0, res  # budget 2.2 s + 0.25 s grace, not the decoder's 8 s
    assert res["error"] is None and res["tag"] == "AT-0001"  # Gemini's own tag reading stands
    assert res["deadline"] and res["cancelled"]


def test_r009_phase1_failure_answers_without_waiting_for_the_decode():
    res = run_in("aa", R009_HARNESS + """
    import os
    os.environ["PHASE1_CONTENT_ROUTE_ENABLED"] = "true"
    p.call_llm_with_retry = lambda *a, **k: {"error": "503 UNAVAILABLE"}
    t0 = time.perf_counter(); out = p.run_additional_asset(req(), "r009-fail"); elapsed = time.perf_counter() - t0
    print(json.dumps({"elapsed": elapsed, "error": out.get("error"), "cancelled": seen["cancel_event"].is_set()}))
    """)
    assert res["elapsed"] < 1.5, res
    assert res["error"].startswith("PHASE1_FAILED") and res["cancelled"]
