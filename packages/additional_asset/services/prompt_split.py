"""Where a hoisted prompt's static part ends.

Used by Gemini's explicit cache (gemini_client.split_hoisted_prompt) and by OpenAI's explicit
cache breakpoint (openai_client), so both providers cache the same prefix.
"""

from __future__ import annotations

HOIST_MARKERS: dict[str, tuple[str, ...]] = {
    # Note: unified_phase1 stays single-turn (unsplit) so dual-image sticker-vs-brand
    # attention is 100% identical to baseline (still gets ~2,009 implicit cached tokens).
    "name_match_phase2": ("\n\n**INPUT DATA:**",),
    "cost_check": ("\n\nContext (from vision",),
}
MIN_STATIC_CHARS = 4000  # a shorter prefix is not worth a cache entry


def hoist_split_index(prompt: str, usage_label: str | None) -> int | None:
    """Index of the marker that ends the static prefix, or None when the prompt is not hoisted."""
    markers = HOIST_MARKERS.get(usage_label or "")
    if not markers:
        return None
    for marker in markers:
        idx = prompt.rfind(marker)
        if idx >= MIN_STATIC_CHARS:
            return idx
    return None
