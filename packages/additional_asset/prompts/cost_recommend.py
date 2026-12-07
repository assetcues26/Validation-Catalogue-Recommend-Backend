"""Cost recommendation prompts for Additional Asset (adapted from validation cost_date).

Text-only path: uses Phase 1 detectedAsset + imageAnalysis. No declared cost / acquisition
date required — prices today's new corporate buying range in the configured market.
"""

from __future__ import annotations

from datetime import date

from additional_asset.core import config
from additional_asset.prompts.loader import hoist_variable_context, load_prompt


def _calibration_block(*, market: str, currency: str, is_india: bool) -> str:
    del currency  # reserved for future market-specific calibration
    examples_file = "cost_examples_india.md" if is_india else "cost_examples_generic.md"
    examples = load_prompt(examples_file)
    if not is_india:
        examples = examples.format(market=market)
    return load_prompt(
        "cost_calibration.md",
        market=market,
        market_examples=examples,
    )


def _self_check_block(*, is_india: bool) -> str:
    """INR self-check corrections; empty outside India (India-priced examples)."""
    if not is_india:
        return ""
    return load_prompt("cost_self_check.md")


def load_cost_output_schema(*, market: str) -> str:
    return load_prompt("output_schema_cost.md", market=market)


def build_cost_recommend_prompt(
    detected_asset: str,
    image_analysis: str,
    *,
    market: str | None = None,
    currency: str | None = None,
) -> str:
    """Standalone text-only cost recommendation prompt (Phase 1 identity → market L–U)."""
    market = (market or config.cost_market()).strip() or "India"
    currency = (currency or config.cost_currency()).strip().upper() or "INR"
    is_india = currency == "INR" and market.lower() in ("india", "indian")

    today_display = date.today().strftime("%Y-%m-%d")
    text = load_prompt(
        "cost_date_standalone.md",
        detected_asset=detected_asset or "(unknown)",
        image_analysis=image_analysis or "(unknown)",
        visible_era="(not estimated)",
        acquisition_date="(not provided)",
        current_date=today_display,
        cost_calibration=_calibration_block(
            market=market, currency=currency, is_india=is_india
        ),
        market=market,
        currency=currency,
    )
    text += _self_check_block(is_india=is_india)
    text += load_cost_output_schema(market=market)
    return hoist_variable_context(text)


def compute_cost_recommend_max_tokens() -> int:
    return min(config.cost_call_max_tokens(), config.gemini_max_output_tokens())
