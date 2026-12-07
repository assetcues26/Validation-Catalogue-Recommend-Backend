"""Service-level fixes from REVIEW.md: R-002, R-005, R-007, R-008, R-013, R-014.

Each service imports its own top-level ``additional_asset`` package (two diverged copies that cannot
share a process), so every check runs in a subprocess started from that service's folder. Gemini and
Pinecone are faked; nothing touches the network.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap

import pytest

from gateway.services import BY_KEY, SERVICES, child_env


def run_in(service_key: str, code: str, timeout: int = 180) -> dict:
    out = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=BY_KEY[service_key].folder,
        env={**child_env(BY_KEY[service_key]), "DEBUG_LOG_TO_FILE": "false"},  # shared package + profile; no debug files
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    assert out.returncode == 0, out.stderr[-4000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


BOMB_AND_PHOTO = """
    import io, time
    from PIL import Image

    def png_bomb():  # 12000 x 12000 = 144 MP in a tiny file (1-bit image saved as PNG)
        buf = io.BytesIO(); Image.new("1", (12000, 12000)).save(buf, format="PNG"); return buf.getvalue()

    def photo():  # an ordinary 12 MP JPEG
        buf = io.BytesIO(); Image.new("RGB", (4000, 3000), (90, 120, 150)).save(buf, format="JPEG", quality=80)
        return buf.getvalue()
"""


@pytest.mark.parametrize("key", [s.key for s in SERVICES])
def test_r002_pixel_bomb_refused_before_decoding(key):
    res = run_in(key, BOMB_AND_PHOTO + """
    import json
    from additional_asset.services.image_service import prepare_image_bytes
    bomb = png_bomb()
    t0 = time.perf_counter()
    try:
        prepare_image_bytes(bomb, 1024, 82, "t", "asset"); refused = None
    except ValueError as exc:
        refused = str(exc)
    elapsed = time.perf_counter() - t0
    out, meta = prepare_image_bytes(photo(), 1024, 82, "t", "asset")
    # any other Image.open of the bomb in this process (e.g. ZXing on the original) fails too
    try:
        Image.open(io.BytesIO(bomb)); other_open = "allowed"
    except Exception as exc:
        other_open = type(exc).__name__
    print(json.dumps({"bomb_bytes": len(bomb), "refused": refused, "elapsed": elapsed,
                      "photo_out": [meta["output_width"], meta["output_height"]], "other_open": other_open}))
    """)
    assert res["bomb_bytes"] < 500_000
    assert res["refused"] and "too large" in res["refused"] and "144 MP" in res["refused"]
    assert res["elapsed"] < 1.0  # refused from the header, nothing decoded
    assert max(res["photo_out"]) == 1024  # normal photos still work
    # over 2x the cap Pillow raises its hard error; between 1x and 2x, our escalated warning
    assert res["other_open"] in ("DecompressionBombError", "DecompressionBombWarning")


def test_r002_vcr_request_validation_rejects_bomb():
    res = run_in("vcr", BOMB_AND_PHOTO + """
    import json
    from validation_catalogue.core.payload_guards import decode_and_validate_image_bytes
    try:
        decode_and_validate_image_bytes(png_bomb(), field="assetimage"); msg = None
    except ValueError as exc:
        msg = str(exc)
    ok = len(decode_and_validate_image_bytes(photo(), field="assetimage")) > 0
    print(json.dumps({"msg": msg, "photo_ok": ok}))
    """)
    assert res["msg"] and "144 MP" in res["msg"] and "limit is 50 MP" in res["msg"]
    assert res["photo_ok"]


@pytest.mark.parametrize("key", [s.key for s in SERVICES])
def test_r005_r007_r014_defaults(key):
    res = run_in(key, """
    import json
    from additional_asset.core import config as c
    print(json.dumps({"limits": {k: c.API_LIMITS[k] for k in ("MAX_CALLS_PER_MINUTE", "MAX_CALLS_PER_HOUR", "MAX_CALLS_PER_DAY")},
                      "dim": c.embedding_dimension(), "embed_t": c.embedding_timeout_sec(),
                      "pc_t": c.pinecone_timeout_sec(), "pixels": c.max_image_pixels()}))
    """)
    assert res["limits"] == {"MAX_CALLS_PER_MINUTE": 500, "MAX_CALLS_PER_HOUR": 30_000, "MAX_CALLS_PER_DAY": 720_000}
    assert res["dim"] == 1536
    assert res["embed_t"] == 6.0 and res["pc_t"] == 6.0
    assert res["pixels"] == 50_000_000


def test_r005_r008_vcr_validator_limits_are_env_driven():
    code = """
    import json
    from asset_validator.core.config import API_LIMITS
    print(json.dumps(API_LIMITS))
    """
    assert run_in("vcr", code) == {
        "MAX_CALLS_PER_MINUTE": 2000, "MAX_CALLS_PER_HOUR": 30_000, "MAX_CALLS_PER_DAY": 720_000,
        "MAX_RETRIES": 2, "CIRCUIT_BREAKER_THRESHOLD": 15, "CIRCUIT_BREAKER_TIMEOUT": 30,
    }


@pytest.mark.parametrize("key", [s.key for s in SERVICES])
def test_r014_timeouts_reach_the_sdk_calls(key):
    res = run_in(key, """
    import json
    from additional_asset.services import gemini_client as g, pinecone_service as ps
    seen = {}

    class FakeEmbed:
        def embed_content(self, model, contents, config):
            seen["dim"] = config.output_dimensionality
            seen["embed_timeout_ms"] = config.http_options.timeout
            class R: embeddings = [type("E", (), {"values": [0.1] * 4})()]; metadata = None
            return R()

    class FakeClient: models = FakeEmbed()

    class FakeIndex:
        def query(self, **kw):
            seen["pinecone_timeout"] = kw.get("_request_timeout")
            return {"matches": []}

    g.get_genai_client = lambda: FakeClient()
    ps.get_pinecone_index = lambda: FakeIndex()
    ps.generate_embedding = g.generate_embedding
    ps.query_pinecone_masterdata("laptop", 7, request_id="t")
    print(json.dumps(seen))
    """)
    assert res == {"dim": 1536, "embed_timeout_ms": 6000, "pinecone_timeout": 6.0}


def test_r007_r014_vcr_validator_embedding_defaults():
    res = run_in("vcr", """
    import json, os
    os.environ.pop("EMBEDDING_MODEL_NAME", None); os.environ.pop("EMBEDDING_DIMENSION", None)
    from asset_validator.services import pinecone_service as ps
    seen = {}

    class FakeEmbed:
        def embed_content(self, model, contents, config):
            seen.update(model=model, dim=config.output_dimensionality, timeout_ms=config.http_options.timeout)
            class R: embeddings = [type("E", (), {"values": [0.1] * 4})()]; metadata = None
            return R()

    ps.get_genai_client = lambda: type("C", (), {"models": FakeEmbed()})()
    ps.generate_embedding("laptop", "t")
    print(json.dumps(seen))
    """)
    assert res == {"model": "gemini-embedding-001", "dim": 1536, "timeout_ms": 6000}


@pytest.mark.parametrize("key", [s.key for s in SERVICES])
def test_r013_pipeline_executor_sized_for_500(key):
    res = run_in(key, """
    import asyncio, json, main

    async def probe():
        await main._size_pipeline_executor()
        return asyncio.get_running_loop()._default_executor._max_workers

    print(json.dumps({"workers": asyncio.run(probe())}))
    """)
    assert res["workers"] == 500


def test_r008_breaker_half_open_probe_and_json_errors_do_not_count():
    res = run_in("vcr", """
    import json, time
    from asset_validator.services import gemini_service as gs

    gs.API_LIMITS["CIRCUIT_BREAKER_THRESHOLD"] = 2
    gs.API_LIMITS["CIRCUIT_BREAKER_TIMEOUT"] = 0.3
    mode = {"reply": "outage"}

    class Models:
        def generate_content(self, model, contents, config):
            if mode["reply"] == "outage":
                raise RuntimeError("503 UNAVAILABLE: high demand")
            class R: text = '{"ok": true}' if mode["reply"] == "ok" else "not json at all"
            return R()

    gs._configured, gs._client, gs._model_name = True, type("C", (), {"models": Models()})(), "m"
    call = lambda: gs.call_gemini_with_retry("m", "prompt", retries=1)
    log = []

    mode["reply"] = "broken-json"                       # 5 unusable replies: Gemini answered, no outage
    log.append(("json x5", [call().get("error", "ok")[:13] for _ in range(5)], gs.circuit_breaker["is_open"]))
    mode["reply"] = "outage"                            # 2 provider failures -> open
    log.append(("outage x2", [call().get("error", "ok")[:13] for _ in range(2)], gs.circuit_breaker["is_open"]))
    log.append(("while open", call().get("error", "ok")[:20], gs.circuit_breaker["is_open"]))
    time.sleep(0.35)                                    # cooldown over -> half-open, probe fails -> re-open
    log.append(("probe fails", call().get("error", "ok")[:13], gs.circuit_breaker["is_open"]))
    log.append(("right after", call().get("error", "ok")[:20], gs.circuit_breaker["is_open"]))
    time.sleep(0.35)                                    # next probe succeeds -> closed
    mode["reply"] = "ok"
    log.append(("probe ok", call().get("error", "ok"), gs.circuit_breaker["is_open"]))
    log.append(("after close", call().get("error", "ok"), gs.circuit_breaker["is_open"]))
    print(json.dumps(log))
    """)
    assert res[0] == ["json x5", ["API_FAILURE: "] * 5, False]  # bad JSON never opens the breaker
    assert res[1] == ["outage x2", ["API_FAILURE: "] * 2, True]
    assert res[2] == ["while open", "API_LIMIT_PROTECTION", True]
    assert res[3] == ["probe fails", "API_FAILURE: ", True]  # the single probe went through and failed
    assert res[4] == ["right after", "API_LIMIT_PROTECTION", True]  # re-opened for another cooldown
    assert res[5] == ["probe ok", "ok", False] and res[6] == ["after close", "ok", False]
