"""Input check flags for POST /api/validation_catalogue (this route only, not /api/additional_asset).

A request may carry TaggingAI (master switch) and five check flags: TagNumberCheck,
AssetNameDescriptionMatch, AssetMakeModelMatch, AcquisitionDateCostMatch, AssetCondition.
The rules, error texts and disabled values follow the SingleValidation validator (asset_analysis),
whose flag code our asset_validator copy carries unchanged (core/models.py, validation_plan.py,
constants.py):

- Keys match in any case, with or without underscores ("TaggingAI", "taggingai", "Tagging_AI");
  values are pydantic booleans (true/false, 1/0, "yes"/"no", "on"/"off", ...).
- A request with no flag key keeps the route's previous behaviour: every check on.
- With any flag key, TaggingAI is required and an omitted check flag is false. TaggingAI=false with
  a check on, or TaggingAI=true with no check on, is a 400.
- TaggingAI=false with every check off answers 200 with the inputs echoed and every check field
  null, without reading the photos or calling any model.
- A check that is off makes none of its model calls, and its response fields are null (never "N/A").
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable

from pydantic import TypeAdapter, ValidationError

from asset_validator.core.constants import CHECK_FLAGS
from asset_validator.core.validation_plan import ValidationPlan
from asset_validator.utils.helpers import to_db_safe_text

TAG = "tagnumbercheck"
NAME = "assetnamedescriptionmatch"
MAKEMODEL = "assetmakemodelmatch"
COST = "acquisitiondatecostmatch"
CONDITION = "assetcondition"
FLAG_FIELDS: tuple[str, ...] = ("taggingai",) + tuple(CHECK_FLAGS)  # the reference model's field order

_BOOL = TypeAdapter(bool)
_PREFIX = "Request validation failed: "
_RULE = _PREFIX + ": Value error, "  # a model-level rule has an empty location in the reference's message


def _every_check() -> ValidationPlan:
    return ValidationPlan(enabled=frozenset(CHECK_FLAGS))


@dataclass(frozen=True)
class CheckFlags:
    """What the request asked for. The default (no flag sent) is every check on."""

    taggingai: bool = True
    plan: ValidationPlan = field(default_factory=_every_check)
    explicit: bool = False  # the request carried at least one flag key

    def is_enabled(self, check_id: str) -> bool:
        return self.plan.is_enabled(check_id)

    @property
    def requires_ai(self) -> bool:
        """TaggingAI on and at least one check on: photos are read and models are called."""
        return self.plan.requires_ai(self.taggingai)

    @property
    def every_check(self) -> bool:
        return all(self.is_enabled(c) for c in CHECK_FLAGS)

    def as_log(self) -> dict[str, Any]:
        return {"explicit": self.explicit, "taggingai": self.taggingai, **{c: self.is_enabled(c) for c in CHECK_FLAGS}}


def _fail(text: str) -> None:
    raise ValueError(to_db_safe_text(text))


def parse_check_flags(items: Iterable[tuple[Any, Any]]) -> CheckFlags:
    """Read the six flags from the request's (key, value) pairs (JSON object items or form fields).

    Raises ValueError with the reference's message text (e.g. "Request validation failed: : Value
    error, TaggingAI must be true when any check flag is enabled"); the route answers it as a 400.
    """
    found: dict[str, Any] = {}
    for key, value in items:
        if isinstance(key, str):
            compact = key.lower().replace("_", "")
            if compact in FLAG_FIELDS:
                found[compact] = value  # a later spelling of the same flag wins, as in the reference
    if not found:
        return CheckFlags()

    values: dict[str, bool] = {}
    errors: list[str] = []
    for name in FLAG_FIELDS:
        if name not in found:
            if name == "taggingai":
                errors.append("taggingai: Field required")
            else:
                values[name] = False
            continue
        try:
            values[name] = _BOOL.validate_python(found[name])
        except ValidationError as exc:
            errors.append(f"{name}: {exc.errors()[0]['msg']}")
    if errors:
        _fail(_PREFIX + "; ".join(errors))

    taggingai = values["taggingai"]
    any_check = any(values[c] for c in CHECK_FLAGS)
    if not taggingai and any_check:
        _fail(_RULE + "TaggingAI must be true when any check flag is enabled")
    if taggingai and not any_check:
        _fail(_RULE + "At least one check flag must be true when TaggingAI is enabled")
    return CheckFlags(taggingai=taggingai, plan=ValidationPlan.from_flags(values), explicit=True)


def check_flag_input_rules(flags: CheckFlags, *, asset_name: str | None, cost: float | None, acquisition_date: Any) -> None:
    """The reference's per-check input requirements, for requests that sent flags and run checks."""
    if not (flags.explicit and flags.requires_ai):
        return
    if flags.is_enabled(NAME) and not str(asset_name or "").strip():
        _fail(_RULE + "AssetName is required when AssetNameDescriptionMatch is true")
    if flags.is_enabled(COST) and cost is None and acquisition_date is None:
        _fail(_RULE + "AcquisitionCost or AcquisitionDate is required when AcquisitionDateCostMatch is true")


# Internal response keys of each check (public names: DetectedTagNumberMatch*, TagNumber.*,
# NameDescriptionMatch*, Description, catalogue / Recommended* / PineconeMode, Cost* / Currency /
# ModelReleaseYear / ModelEndYear / AcquisitionDateValid*, AssetCondition).
_TAG_KEYS = (
    "detectedtagnumbermatch", "detectedtagnumbermatchpercent", "decodedtagnumber", "detectedtagnumber",
    "tagnumbersource", "barcodereadability", "barcodeposition", "tag_number_status", "decodedtagnumbers",
    "detectedtagnumbers", "multiplebarcodesdetected",
)
_NAME_KEYS = ("namedescriptionmatch", "namedescriptionmatchpercent", "namedescriptionreasoning", "detected_description")
_MAKEMODEL_KEYS = (
    "recommendedmakemodel", "recommendedmodel", "recommendedcategory", "recommendedsubcategory",
    "recommendation_confidence", "selection_reasoning", "assetclassname", "categoryname", "subcategoryid",
    "subcategoryname", "makemodelid", "makemodel", "model", "modelid", "pinecone_mode",
)
_COST_KEYS = (
    "currency", "cost_check", "cost_lower_bound", "cost_upper_bound", "cost_acceptance_lower",
    "cost_acceptance_upper", "cost_range", "predicted_cost", "model_release_year", "model_end_year",
    "acquisition_date_valid", "acquisition_date_invalid_reason",
)
_ASSET_SIDE = (NAME, MAKEMODEL, COST, CONDITION)


def apply_disabled_check_outputs(response: dict[str, Any], flags: CheckFlags) -> None:
    """Null the fields of every check that is off; enabled checks are never touched.

    Runs after all stages: enabled checks read some of these fields while they run (the name check
    reads barcodeposition, the catalogue search reads detected_description). No-op when every check
    is on, which keeps those requests exactly as before.
    """
    if flags.every_check:
        return
    ran = dict(response.get("matching_ran") or {})
    if not flags.is_enabled(TAG):
        for key in _TAG_KEYS:
            response[key] = None
        ran["tag"] = False
    if not flags.is_enabled(NAME):
        for key in _NAME_KEYS:
            response[key] = None
        ran["name_description"] = False
    if not flags.is_enabled(MAKEMODEL):
        for key in _MAKEMODEL_KEYS:
            response[key] = None
    if not flags.is_enabled(COST):
        for key in _COST_KEYS:
            response[key] = None
        response["manual_review"] = False
        response["manual_review_reasons"] = []
        ran["cost"] = False
        cost = response.get("cost")
        # The reference rounds the echoed cost on the AI path (round_cost_fields), not on the TaggingAI=false echo.
        if flags.taggingai and isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost):
            response["cost"] = int(round(cost))
    if not flags.is_enabled(CONDITION):
        response["condition"] = None
    if not any(flags.is_enabled(c) for c in _ASSET_SIDE):
        # Tag-only plan: the reference runs no asset lane, so these come back empty.
        for key in ("imageAnalysis", "detectedAsset", "detected_description"):
            response[key] = None
    response["matching_ran"] = ran


__all__ = [
    "TAG", "NAME", "MAKEMODEL", "COST", "CONDITION", "FLAG_FIELDS",
    "CheckFlags", "parse_check_flags", "check_flag_input_rules", "apply_disabled_check_outputs",
]
