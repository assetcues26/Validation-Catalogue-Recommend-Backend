"""Request / response contracts for Validation and Catalogue Recommend."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from asset_validator.utils.date_utils import format_acquisition_date, parse_acquisition_date
from validation_catalogue.core.check_flags import CheckFlags


@dataclass
class ValidationCatalogueRequest:
    asset_image_bytes: bytes
    barcode_image_bytes: bytes
    customerid: int
    asset_name: str | None = None
    description: str | None = None
    tag_number: str | None = None
    categoryid: int | None = None
    assetclassid: int | None = None
    # Optional cost inputs (validation aliases accepted at HTTP parse).
    cost: float | None = None
    acquisition_date: date | None = None
    currency: str | None = None
    source: str = "multipart"  # multipart | json
    # Input check flags (TaggingAI + five checks); the default is every check on.
    flags: CheckFlags = field(default_factory=CheckFlags)
    # The declared classification, used only by the cost rules when AssetMakeModelMatch is off
    # (no catalogue join to read it from): the same request fields the reference's rules read. Never echoed.
    declared_categoryname: str | None = None
    declared_subcategoryname: str | None = None
    declared_assetclassname: str | None = None
    declared_makemodel: str | None = None
    declared_makemodelname: str | None = None
    declared_model: str | None = None

    def declared_names(self) -> dict[str, str]:
        return {
            "categoryname": self.declared_categoryname or "",
            "subcategoryname": self.declared_subcategoryname or "",
            "assetclassname": self.declared_assetclassname or "",
            "makemodel": self.declared_makemodel or "",
            "makemodelname": self.declared_makemodelname or "",
            "model": self.declared_model or "",
        }

    def user_asset_name(self) -> str:
        return str(self.asset_name or "").strip()

    def user_description(self) -> str:
        return str(self.description or "").strip()

    def user_tag_number(self) -> str:
        return str(self.tag_number or "").strip()

    def has_name_or_description(self) -> bool:
        return bool(self.user_asset_name() or self.user_description())

    def has_tag_number(self) -> bool:
        return bool(self.user_tag_number())


def parse_optional_cost(value: Any) -> float | None:
    """Same rules as validation-ai-backend AssetAnalysisRequest.parse_cost."""
    if value is None or (isinstance(value, str) and not str(value).strip()):
        return None
    try:
        cost = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"cost must be a positive number, got: {value!r}") from exc
    if not math.isfinite(cost):
        raise ValueError(f"cost must be a finite number, got: {value!r}")
    if cost < 0:
        raise ValueError("cost cannot be negative")
    if cost > 1e18:
        raise ValueError(f"cost is too large, got: {value!r}")
    return cost


def parse_optional_acquisition_date(value: Any) -> date | None:
    """Same rules as validation-ai-backend (DD-MM-YYYY / ISO). Blank → None."""
    if value is None or (isinstance(value, str) and not str(value).strip()):
        return None
    return parse_acquisition_date(value)


def parse_optional_currency(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


RESPONSE_KEYS = (
    # User-provided echoes
    "user_asset_name",
    "user_description",
    "user_tag_number",
    "customerid",
    "categoryid",
    "assetclassid",
    # Stage A — LLM generation (Additional Asset)
    "imageAnalysis",
    "detectedAsset",
    "detected_description",
    "condition",
    "decodedtagnumber",
    "detectedtagnumber",
    "tagnumbersource",
    "decodedtagnumbers",
    "detectedtagnumbers",
    "barcodereadability",
    "barcodeposition",
    "tag_number_status",
    "multiplebarcodesdetected",
    # Stage B — matching (validation)
    "namedescriptionmatch",
    "namedescriptionmatchpercent",
    "namedescriptionreasoning",
    "detectedtagnumbermatch",
    "detectedtagnumbermatchpercent",
    # Stage C — Pinecone / catalogue (Additional Asset)
    "assetclassname",
    "categoryname",
    "subcategoryid",
    "subcategoryname",
    "makemodelid",
    "makemodel",
    "model",
    "modelid",
    "recommendedcategory",
    "recommendedsubcategory",
    "recommendedmakemodel",
    "recommendedmodel",
    "recommendation_confidence",
    "selection_reasoning",
    # Stage D — cost (validation reuse; soft ManualReview on FAIL)
    "cost",
    "currency",
    "acquisitiondate",
    "acquisition_date_valid",
    "acquisition_date_invalid_reason",
    "model_release_year",
    "model_end_year",
    "cost_check",
    "cost_lower_bound",
    "cost_upper_bound",
    "cost_range",
    "predicted_cost",
    "manual_review",
    "manual_review_reasons",
    # Serial number / employee name read from the photos (null when nothing usable).
    # extraction_msg is shown as "msg"; kept separate from validation's internal msg.
    "suggested_serial_no",
    "suggested_user_name",
    "extraction_msg",
    # Meta
    "request_id",
    "llm_provider",
    "timings_ms",
    "llm_usage",
    "error",
    "matching_ran",
    "pinecone_mode",
)


def empty_response(
    request_id: str,
    *,
    customerid=None,
    categoryid=None,
    assetclassid=None,
    user_asset_name: str | None = None,
    user_description: str | None = None,
    user_tag_number: str | None = None,
    cost: float | None = None,
    acquisition_date: date | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {k: None for k in RESPONSE_KEYS}
    body["request_id"] = request_id
    body["customerid"] = customerid
    body["categoryid"] = categoryid
    body["assetclassid"] = assetclassid
    body["user_asset_name"] = user_asset_name or None
    body["user_description"] = user_description or None
    body["user_tag_number"] = user_tag_number or None
    body["cost"] = cost
    body["acquisitiondate"] = format_acquisition_date(acquisition_date) if acquisition_date else None
    body["currency"] = currency
    from additional_asset.core.config import llm_provider_label

    body["llm_provider"] = llm_provider_label()  # "gemini" or "openai", as the validator reports
    body["timings_ms"] = {}
    body["llm_usage"] = None
    body["error"] = None
    body["matching_ran"] = {"name_description": False, "tag": False, "cost": False}
    body["pinecone_mode"] = None
    body["manual_review"] = False
    body["manual_review_reasons"] = []
    return body


def to_external_response(internal: dict[str, Any]) -> dict[str, Any]:
    """Public PascalCase API: user fields + LLM generation + match + Pinecone join + cost."""
    return {
        # User-provided
        "UserAssetName": internal.get("user_asset_name"),
        "UserDescription": internal.get("user_description"),
        "UserTagNumber": internal.get("user_tag_number"),
        "CustomerId": internal.get("customerid"),
        "CategoryId": internal.get("categoryid"),
        "AssetClassId": internal.get("assetclassid"),
        # LLM generation (Additional Asset Phase 1)
        "ImageAnalysis": internal.get("imageAnalysis"),
        "DetectedAsset": internal.get("detectedAsset"),
        "Description": internal.get("detected_description"),
        "AssetCondition": internal.get("condition"),
        "TagNumber": {
            "decodedtagnumber": internal.get("decodedtagnumber"),
            "detectedtagnumber": internal.get("detectedtagnumber"),
            "tagnumbersource": internal.get("tagnumbersource"),
            "barcodereadability": internal.get("barcodereadability"),
            "barcodeposition": internal.get("barcodeposition"),
        },
        # Matching (validation)
        "NameDescriptionMatch": internal.get("namedescriptionmatch"),
        "NameDescriptionMatchPercent": internal.get("namedescriptionmatchpercent"),
        "NameDescriptionReasoning": internal.get("namedescriptionreasoning"),
        "DetectedTagNumberMatch": internal.get("detectedtagnumbermatch"),
        "DetectedTagNumberMatchPercent": internal.get("detectedtagnumbermatchpercent"),
        "MatchingRan": internal.get("matching_ran"),
        # Catalogue / Pinecone join (Additional Asset)
        "AssetClassName": internal.get("assetclassname"),
        "CategoryName": internal.get("categoryname"),
        "SubCategoryId": internal.get("subcategoryid"),
        "SubCategoryName": internal.get("subcategoryname"),
        "MakeModelId": internal.get("makemodelid"),
        "MakeModel": internal.get("makemodel"),
        "Model": internal.get("model"),
        "ModelId": internal.get("modelid"),
        "RecommendedMakeModel": internal.get("recommendedmakemodel"),
        "RecommendedModel": internal.get("recommendedmodel"),
        "PineconeMode": internal.get("pinecone_mode"),
        # Cost (Stage D — soft ManualReview on FAIL)
        "Cost": internal.get("cost"),
        "Currency": internal.get("currency"),
        "AcquisitionDate": internal.get("acquisitiondate"),
        "AcquisitionDateValid": internal.get("acquisition_date_valid"),
        "AcquisitionDateInvalidReason": internal.get("acquisition_date_invalid_reason"),
        "ModelReleaseYear": internal.get("model_release_year"),
        "ModelEndYear": internal.get("model_end_year"),
        "CostCheck": internal.get("cost_check"),
        "CostLowerBound": internal.get("cost_lower_bound"),
        "CostUpperBound": internal.get("cost_upper_bound"),
        "CostRange": internal.get("cost_range"),
        "PredictedCost": internal.get("predicted_cost"),
        "ManualReview": internal.get("manual_review"),
        "ManualReviewReasons": internal.get("manual_review_reasons") or [],
        # Serial number / employee name (read from the photos, not verified)
        "SuggestedSerialNo": internal.get("suggested_serial_no"),
        "SuggestedUserName": internal.get("suggested_user_name"),
        "msg": internal.get("extraction_msg"),
        # Meta
        "request_id": internal.get("request_id"),
        "llm_provider": internal.get("llm_provider"),
        "timings_ms": internal.get("timings_ms"),
        "llm_usage": internal.get("llm_usage"),
        "error": internal.get("error"),
    }
