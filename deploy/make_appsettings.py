"""Turn a dotenv file into Azure App Service app settings (JSON for `az webapp config appsettings set`).

    python deploy/make_appsettings.py .env --key-vault my-vault > appsettings.json
    az webapp config appsettings set -g <rg> -n <app> --settings @appsettings.json

    # several files: later ones override earlier ones (the dev app's overrides on the template)
    python deploy/make_appsettings.py .env.example deploy/dev-overrides.env > appsettings.json

* Secrets (*_API_KEY, *SECRET*, *PASSWORD*, *TOKEN*) are NEVER written in plain text:
  with --key-vault they become Key Vault references (secret name: GEMINI_API_KEY -> GEMINI-API-KEY);
  without it they are left out and listed on stderr so you set them yourself.
* Azure-safe values are forced: DEBUG_LOG_TO_FILE=false (debug files hold employee names),
  GATEWAY_PASSTHROUGH_ENABLED=false and GATEWAY_HEALTH_DETAILS=false (no public docs/config),
  SCM_DO_BUILD_DURING_DEPLOYMENT=true, WEBSITES_CONTAINER_START_TIME_LIMIT=600 (unless set).
* Gateway-local keys (PORT, *_INTERNAL_PORT, GATEWAY_HOST) are dropped.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# TOKEN only as a whole name part (AUTH_TOKEN, TOKEN_VALUE): *_TOKENS settings are token COUNTS
# (GEMINI_MAX_OUTPUT_TOKENS, COST_CALL_MAX_TOKENS), and as Key Vault references to secrets that do
# not exist they would reach the services as "@Microsoft.KeyVault(...)" text; int() of it crashes VCR.
SECRET_RE = re.compile(r"(_API_KEY$|SECRET|PASSWORD|(^|_)TOKEN(_|$))", re.IGNORECASE)
LOCAL_ONLY = re.compile(r"^(PORT|WEBSITES_PORT|GATEWAY_HOST|[A-Z]+_INTERNAL_PORT)$")
FORCED = {
    "DEBUG_LOG_TO_FILE": "false",  # debug files hold employee names
    "SCM_DO_BUILD_DURING_DEPLOYMENT": "true",
    "GATEWAY_PASSTHROUGH_ENABLED": "false",  # no public /vcr/docs, /aa/openapi.json
    "GATEWAY_HEALTH_DETAILS": "false",  # public /api/health shows statuses only
}
DEFAULTS = {
    "WEBSITES_CONTAINER_START_TIME_LIMIT": "600",
    "ENABLE_ORYX_BUILD": "true",  # with SCM_DO_BUILD_DURING_DEPLOYMENT: Oryx pip-installs requirements.txt on deploy
}


def build(values: dict[str, str | None], key_vault: str | None) -> tuple[list[dict], list[str]]:
    warnings: list[str] = []
    settings: dict[str, str] = {}
    for key, value in values.items():
        if value is None or LOCAL_ONLY.match(key):
            continue
        if SECRET_RE.search(key):
            if key_vault:
                secret_name = key.replace("_", "-")
                settings[key] = f"@Microsoft.KeyVault(VaultName={key_vault};SecretName={secret_name})"
            else:
                warnings.append(f"{key}: secret left out; set it as a Key Vault reference or in the portal")
            continue
        if value == "":
            continue
        settings[key] = value

    for key, value in FORCED.items():
        if key in settings and settings[key].lower() != value:
            warnings.append(f"{key}: overriding {settings[key]!r} with {value!r} for Azure")
        settings[key] = value
    for key, value in DEFAULTS.items():
        settings.setdefault(key, value)
    for key in ("CORS_ALLOW_ORIGINS", "VCR__CORS_ALLOW_ORIGINS", "AA__CORS_ALLOW_ORIGINS"):
        if settings.get(key, "").strip() == "*":
            warnings.append(f"{key}=* : set the real frontend origin(s) for production")
    return [{"name": k, "value": v, "slotSetting": False} for k, v in sorted(settings.items())], warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "dotenv", type=Path, nargs="+",
        help="dotenv file(s), e.g. .env.example deploy/dev-overrides.env (later files override earlier ones)",
    )
    parser.add_argument("--key-vault", help="Key Vault name for secret references")
    args = parser.parse_args(argv)

    from dotenv import dotenv_values

    values: dict[str, str | None] = {}
    for path in args.dotenv:
        if not path.is_file():
            parser.error(f"{path}: no such file")
        values.update(dotenv_values(path))
    settings, warnings = build(values, args.key_vault)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    json.dump(settings, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
