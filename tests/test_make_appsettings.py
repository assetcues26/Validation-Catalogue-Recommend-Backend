"""deploy/make_appsettings.py: secrets never in plain text, Azure-safe overrides."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "make_appsettings", Path(__file__).resolve().parent.parent / "deploy" / "make_appsettings.py"
)
make_appsettings = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_appsettings)

VALUES = {
    "GEMINI_API_KEY": "real-gemini-key",
    "PINECONE_API_KEY": "fake-pinecone-key",
    "PINECONE_INDEX_NAME": "master-data-vectors",
    "DEBUG_LOG_TO_FILE": "true",
    "CORS_ALLOW_ORIGINS": "*",
    "PORT": "8000",
    "AA_INTERNAL_PORT": "8002",
    "EMPTY": "",
    "VCR__COST_PLACEHOLDER_MAX": "1",
}


def _as_dict(settings):
    return {s["name"]: s["value"] for s in settings}


def test_secrets_become_key_vault_references():
    settings, _ = make_appsettings.build(dict(VALUES), "my-vault")
    out = _as_dict(settings)
    assert out["GEMINI_API_KEY"] == "@Microsoft.KeyVault(VaultName=my-vault;SecretName=GEMINI-API-KEY)"
    assert "fake-pinecone-key" not in str(settings) and "real-gemini-key" not in str(settings)


def test_secrets_omitted_without_vault_and_warned():
    settings, warnings = make_appsettings.build(dict(VALUES), None)
    out = _as_dict(settings)
    assert "GEMINI_API_KEY" not in out and "PINECONE_API_KEY" not in out
    assert any("GEMINI_API_KEY" in w for w in warnings)


def test_openai_key_is_a_secret_but_token_counts_are_plain_settings():
    values = {
        "OPENAI_API_KEY": "sk-real",
        "VCR__OPENAI_API_KEY": "sk-vcr",
        "AUTH_TOKEN": "t",
        "GEMINI_MAX_OUTPUT_TOKENS": "2000",
        "COST_CALL_MAX_TOKENS": "1400",
        "OPENAI_EXTRA_OUTPUT_TOKENS": "1000",
        "LLM_PROVIDER": "openai",
    }
    out = _as_dict(make_appsettings.build(values, "kv")[0])
    assert out["OPENAI_API_KEY"] == "@Microsoft.KeyVault(VaultName=kv;SecretName=OPENAI-API-KEY)"
    assert out["VCR__OPENAI_API_KEY"].startswith("@Microsoft.KeyVault(") and out["AUTH_TOKEN"].startswith("@Microsoft.KeyVault(")
    assert "sk-real" not in str(out) and "sk-vcr" not in str(out)
    # Token counts must reach the services as numbers (a Key Vault reference made VCR's int() crash).
    assert out["GEMINI_MAX_OUTPUT_TOKENS"] == "2000" and out["COST_CALL_MAX_TOKENS"] == "1400"
    assert out["OPENAI_EXTRA_OUTPUT_TOKENS"] == "1000" and out["LLM_PROVIDER"] == "openai"


def test_dev_overrides_layer_on_the_template(capsys):
    repo = Path(__file__).resolve().parent.parent
    assert make_appsettings.main([str(repo / ".env.example"), str(repo / "deploy" / "dev-overrides.env")]) == 0
    out = _as_dict(__import__("json").loads(capsys.readouterr().out))
    assert out["LLM_PROVIDER"] == "openai" and out["OPENAI_MODEL_NAME"] == "gpt-6-luna" and out["OPENAI_SERVICE_TIER"] == "fast"
    assert out["GEMINI_MODEL_NAME"] == "gemini-3.1-flash-lite" and out["EMBEDDING_DIMENSION"] == "1536"  # template kept
    assert out["DEBUG_LOG_TO_FILE"] == "false" and out["GATEWAY_HEALTH_DETAILS"] == "false"  # Azure-safe values forced
    assert out["SCM_DO_BUILD_DURING_DEPLOYMENT"] == "true" and out["ENABLE_ORYX_BUILD"] == "true"  # build on deploy
    assert not any(k.endswith("_API_KEY") for k in out)  # secrets never written without a vault
    assert all("#" not in v for v in out.values())  # inline comments in .env.example are not values


def test_azure_overrides_and_local_keys_dropped():
    settings, warnings = make_appsettings.build(dict(VALUES), "v")
    out = _as_dict(settings)
    assert out["DEBUG_LOG_TO_FILE"] == "false"
    assert out["GATEWAY_PASSTHROUGH_ENABLED"] == "false" and out["GATEWAY_HEALTH_DETAILS"] == "false"
    assert out["SCM_DO_BUILD_DURING_DEPLOYMENT"] == "true"
    assert out["WEBSITES_CONTAINER_START_TIME_LIMIT"] == "600"
    assert "PORT" not in out and "AA_INTERNAL_PORT" not in out and "EMPTY" not in out
    assert out["VCR__COST_PLACEHOLDER_MAX"] == "1"
    assert any("CORS_ALLOW_ORIGINS" in w for w in warnings)
    assert any("DEBUG_LOG_TO_FILE" in w for w in warnings)
