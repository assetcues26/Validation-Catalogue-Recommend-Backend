"""services/<name>/.env merging: precedence, isolation, and import-time visibility."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from gateway.services import BY_KEY, effective_env, service_dotenv


@pytest.fixture
def svc_dirs(tmp_path: Path):
    vcr_dir, aa_dir = tmp_path / "vcr", tmp_path / "aa"
    vcr_dir.mkdir()
    aa_dir.mkdir()
    (vcr_dir / ".env").write_text(
        "GEMINI_MODEL_NAME=model-from-vcr-dotenv\n"
        "COST_PLACEHOLDER_MAX=7\n"
        "SHARED_FROM_ENV=dotenv-loses\n"
        "EMPTY_KEY=\n",
        encoding="utf-8",
    )
    (aa_dir / ".env").write_text("COST_MARKET=India\n", encoding="utf-8")
    return replace(BY_KEY["vcr"], folder=vcr_dir), replace(BY_KEY["aa"], folder=aa_dir)


def test_dotenv_fills_only_missing_keys(svc_dirs):
    vcr, _ = svc_dirs
    base = {"SHARED_FROM_ENV": "real-env-wins", "VCR__COST_PLACEHOLDER_MAX": "9"}
    env = effective_env(vcr, base, include_dotenv=True)
    assert env["GEMINI_MODEL_NAME"] == "model-from-vcr-dotenv"  # only in .env
    assert env["SHARED_FROM_ENV"] == "real-env-wins"  # real env beats .env
    assert env["COST_PLACEHOLDER_MAX"] == "9"  # prefixed beats .env
    assert env["EMPTY_KEY"] == ""  # same as python-dotenv's load_dotenv


def test_dotenv_is_per_service(svc_dirs):
    vcr, aa = svc_dirs
    vcr_env = effective_env(vcr, {}, include_dotenv=True)
    aa_env = effective_env(aa, {}, include_dotenv=True)
    assert "COST_MARKET" not in vcr_env
    assert "GEMINI_MODEL_NAME" not in aa_env


def test_explicit_base_skips_dotenv_by_default(svc_dirs):
    vcr, _ = svc_dirs
    assert "GEMINI_MODEL_NAME" not in effective_env(vcr, {})


def test_missing_dotenv_is_empty(tmp_path):
    assert service_dotenv(replace(BY_KEY["aa"], folder=tmp_path)) == {}


def test_import_time_settings_see_dotenv_values(svc_dirs):
    """The bug being fixed: services read settings at import, before their own load_dotenv()."""
    vcr, _ = svc_dirs
    (vcr.folder / "probe_config.py").write_text(
        "import os\nCOST_PLACEHOLDER_MAX = float(os.getenv('COST_PLACEHOLDER_MAX', '1'))\n",
        encoding="utf-8",
    )
    out = subprocess.run(
        [sys.executable, "-c", "import probe_config; print(probe_config.COST_PLACEHOLDER_MAX)"],
        cwd=vcr.folder,
        env=effective_env(vcr, {"SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")}, include_dotenv=True),
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "7.0"
