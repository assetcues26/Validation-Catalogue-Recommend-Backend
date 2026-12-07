"""SuggestedSerialNo / SuggestedUserName / msg.

Gemini only reports what it reads (serial_no, serial_source, user_names, handwritten_names).
Everything else here is fixed code rules: code decides WHETHER msg appears and builds specific
sentences from those facts (no extra tokens). With LLM_EXTRACTION_MSG_ENABLED on, Gemini's
extraction_note supplies the wording instead when usable.
"""

from __future__ import annotations

import re
import time
from typing import Any

from additional_asset.prompts.builders import build_field_extraction_prompt
from additional_asset.services.gemini_client import call_llm_with_retry

FIELD_EXTRACTION_MAX_TOKENS = 300
# Extra reply room for Phase 1 when the rules are appended to it (switch off).
PHASE1_EXTRA_TOKENS = 150
MAX_NAMES = 5
MAX_NOTE_WORDS = 20  # Gemini's extraction_note (LLM_EXTRACTION_MSG_ENABLED)

MSG_PLEASE_VERIFY = "Please verify."
MSG_EXTRACTION_FAILED = "Serial number and employee name could not be read. Please check them manually."
_COUNT_WORDS = {2: "Two", 3: "Three", 4: "Four", 5: "Five"}

# The keys Gemini returns for this extraction (separate call, or added to the Phase 1 reply).
EXTRACTION_KEYS = ("serial_no", "serial_source", "user_names", "handwritten_names")


def reply_has_extraction_keys(reply: dict[str, Any] | None) -> bool:
    """False when none of the extraction keys is in the reply (Phase 1 mode: Gemini forgot them)."""
    return isinstance(reply, dict) and any(k in reply for k in EXTRACTION_KEYS)

_EMPTY_WORDS = {"", "null", "none", "n/a", "na", "unreadable", "unknown", "not visible"}

# REVIEW.md R-020: model answers that mean "nothing readable", or echo the prompt/schema, are not
# values. Compared lower-case with every non-alphanumeric character removed ("N.A." -> "na").
_PLACEHOLDERS = {
    re.sub(r"[^a-z0-9]", "", word)
    for word in (
        "null", "none", "nil", "n/a", "na", "unreadable", "unknown", "not visible", "not legible",
        "illegible", "not readable", "unclear", "blurry", "not available", "not found", "none found",
        "no serial", "no serial number", "no name", "cut off", "covered", "string", "serial", "serial no",
        "serial number", "serial_no", "name", "employee name", "user name", "handwritten", "xxx",
    )
} | {""}

# Label words a serial may be copied with ("S/N: 5CD123" -> "5CD123"). The bare forms (SN, Serial,
# Sr. No. ...) are stripped only when a separator follows, so a serial that starts with "SN" stays.
_SERIAL_LABEL = re.compile(
    r"^(?:(?:s\s*/\s*n|s\.\s*n\.?)\s*[:#.\-]?\s*"
    r"|(?:sn|serial(?:\s*(?:no|num|number))?|sr\.?\s*no|sl\.?\s*no|service\s*tag)\s*[:#.\-]+\s*)",
    re.IGNORECASE,
)
# A serial: 4-30 characters, letters/digits plus - / . inside, at least one digit (R-020).
_SERIAL_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-/.]{2,28}[A-Za-z0-9]$")
# A name: 2-60 characters, English letters with spaces, dots, apostrophes and hyphens, no digits (R-020).
_NAME_OK = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,58}[A-Za-z.]$")

# REVIEW.md R-019: the prompt allows "label", "screen" or "handwritten". Common variants are
# mapped; anything else (or nothing, next to a serial) is "unclear" and gets a verify warning
# instead of silently counting as a printed label.
_SOURCE_ALIASES = {
    "label": "label", "printed": "label", "printedlabel": "label", "nameplate": "label",
    "metalnameplate": "label", "plate": "label", "sticker": "label", "engraved": "label", "etched": "label",
    "screen": "screen", "display": "screen", "monitor": "screen", "lcd": "screen", "screenshot": "screen",
    "systeminformation": "screen", "onscreen": "screen",
    "handwritten": "handwritten", "handwriting": "handwritten", "handwrittennote": "handwritten",
    "written": "handwritten", "writtenbyhand": "handwritten", "hand": "handwritten",
}


def run_field_extraction_call(
    model: str | None,
    images: list[dict[str, Any]],
    *,
    with_note: bool = False,
) -> tuple[dict[str, Any], float]:
    """The separate call. Same retry / timeout / limits / token logging as every other call."""
    t0 = time.perf_counter()
    result = call_llm_with_retry(
        model,
        build_field_extraction_prompt(with_note=with_note),
        images=images,
        max_tokens=FIELD_EXTRACTION_MAX_TOKENS,
        response_mime_type="application/json",
        usage_label="field_extraction",
    )
    return result, round((time.perf_counter() - t0) * 1000, 2)


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if text.lower() in _EMPTY_WORDS or re.sub(r"[^a-z0-9]", "", text.lower()) in _PLACEHOLDERS:
        return None
    return text


def _clean_serial(value: str, notes: list[str]) -> str | None:
    """Strip a copied label word, remove spaces, and keep only a plausible serial (R-020)."""
    stripped = _SERIAL_LABEL.sub("", value, count=1)
    if stripped != value:
        notes.append("serial: label word removed")
    serial = stripped.replace(" ", "")
    if not serial or re.sub(r"[^a-z0-9]", "", serial.lower()) in _PLACEHOLDERS:
        notes.append("serial dropped: placeholder")
        return None
    if not _SERIAL_OK.fullmatch(serial) or not any(ch.isdigit() for ch in serial):
        notes.append("serial dropped: not 4-30 letters/digits with at least one digit")
        return None
    return serial


def _source_of(value: Any) -> str | None:
    """'label', 'screen', 'handwritten', or 'unclear' for anything else; None when not given (R-019)."""
    if not isinstance(value, str) or not value.strip():
        return None
    key = re.sub(r"[^a-z]", "", value.lower())
    if key in ("", "null", "none", "na", "unknown"):
        return None
    return _SOURCE_ALIASES.get(key, "unclear")


def _alnum_upper(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()


def _names_from(raw: Any, notes: list[str]) -> list[str]:
    """Clean one name list from the reply: English letters only, no commas inside a name."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        name = _clean_text(item)
        if not name:
            continue
        name = " ".join(name.replace(",", " ").split())
        if not name.isascii():
            notes.append("name skipped: not in English letters")
            continue
        if not _NAME_OK.fullmatch(name):  # R-020: digits (ID numbers), HTML, symbols, over 60 chars
            notes.append("name skipped: not a plain name (letters only, at most 60 characters)")
            continue
        out.append(name)
    return out


def _join_names(names: list[str]) -> str:
    """["A"] -> "A";  ["A", "B"] -> "A and B";  ["A", "B", "C"] -> "A, B and C"."""
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _name_sentence(card: list[str], hand: list[str]) -> str | None:
    """Specific sentence about the names, or None when there is nothing to check
    (no names, or exactly one ID-card name)."""
    if card and hand:
        cards = "The ID card shows" if len(card) == 1 else "The ID cards show"
        notes = "a handwritten note shows" if len(hand) == 1 else "handwritten notes show"
        return f"{cards} {_join_names(card)}, but {notes} {_join_names(hand)}."
    if len(card) > 1:
        return f"{_COUNT_WORDS.get(len(card), str(len(card)))} ID cards were found: {_join_names(card)}."
    if len(hand) == 1:
        return f"Employee name {hand[0]} was read from a handwritten note."
    if len(hand) > 1:
        return f"Handwritten notes show different names: {_join_names(hand)}."
    return None


def _serial_sentence(serial: str | None, source: str | None) -> str | None:
    """Specific sentence about the serial, or None for a printed label / no serial / "N/A".

    An unclear or missing source asks for a check too (R-019): previously any wording other than
    exactly "handwritten" or "screen" (e.g. "hand-written") silently counted as a printed label.
    """
    if not serial or serial == "N/A":
        return None
    if source == "handwritten":
        return f"Serial number {serial} was read from a handwritten note."
    if source == "screen":
        return f"Serial number {serial} was read from a screen."
    if source == "label":
        return None
    return f"Serial number {serial} was read, but where it was read from is unclear."


def finalize_field_extraction(
    reply: dict[str, Any] | None,
    tag_numbers: list[Any],
    *,
    serial_skipped: bool = False,
    failed: bool = False,
    use_llm_note: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Turn Gemini's reply into the 3 response fields. Returns (fields, notes for the debug log).

    tag_numbers: the tag readings a serial must not equal. Callers pass Gemini's own Phase 1
    tag reading (and the user's TagNumber), never zxing's decode: zxing can read the maker's
    serial barcode as the "tag", which would wrongly drop a correct serial.

    serial_skipped (Validation-Catalogue only): the name check failed, so the photo may show a
    different asset than the declared one. The serial becomes "N/A"; the employee name stays.

    failed: the extraction could not run (the call failed after its retries, or Phase 1's reply
    has none of the extraction keys). The fields stay empty and msg says to check manually.
    "Nothing found" is not a failure: it gives null fields and no msg.

    use_llm_note (LLM_EXTRACTION_MSG_ENABLED): when a msg is due (handwritten, screen, several
    names), use Gemini's extraction_note as its wording instead of the code sentences. Falls
    back to the code sentences when the note is missing, longer than MAX_NOTE_WORDS, not plain
    English letters, or when our code changed or removed a value Gemini reported (the note
    could then mention something that is not in the response).
    """
    if failed:
        return (
            {
                "suggested_serial_no": "N/A" if serial_skipped else None,
                "suggested_user_name": None,
                "extraction_msg": MSG_EXTRACTION_FAILED,
            },
            ["extraction failed: fields not read"],
        )

    reply = reply if isinstance(reply, dict) else {}
    notes: list[str] = []

    # --- Serial number ---
    serial_raw = reply.get("serial_no")
    if isinstance(serial_raw, int) and not isinstance(serial_raw, bool):
        serial_raw = str(serial_raw)  # an all-digit serial sent as a JSON number
    serial = _clean_text(serial_raw)
    if serial and not serial.isascii():
        notes.append("serial dropped: not plain letters/digits")
        serial = None
    if serial:
        serial = _clean_serial(serial, notes)
    if serial:
        tags = {_alnum_upper(t) for t in tag_numbers if _alnum_upper(t)}
        if _alnum_upper(serial) in tags:
            notes.append("serial dropped: same as tag number")
            serial = None
    source = _source_of(reply.get("serial_source"))
    if serial and source is None:
        source = "unclear"  # a serial with no source given: ask for a check (R-019)
    if source == "unclear":
        notes.append("serial source unclear")
    if serial_skipped:
        notes.append("serial set to N/A: name check failed")
        serial = "N/A"
        source = None  # no "read from a screen" warning for a skipped serial

    # --- Employee names: ID card / badge names first, then handwritten ones; each once ---
    picked: list[tuple[str, str]] = []  # (name, "card" | "handwritten")
    seen: set[str] = set()
    for origin, key in (("card", "user_names"), ("handwritten", "handwritten_names")):
        for name in _names_from(reply.get(key), notes):
            if name.lower() in seen:
                continue  # a name already found on an ID card stays an ID-card name
            seen.add(name.lower())
            picked.append((name, origin))
    if len(picked) > MAX_NAMES:
        notes.append(f"names cut to {MAX_NAMES}")
        picked = picked[:MAX_NAMES]
    names = [name for name, _ in picked]
    card_names = [name for name, origin in picked if origin == "card"]
    hand_names = [name for name, origin in picked if origin == "handwritten"]
    # Every note so far means our code changed or removed a value Gemini reported.
    code_changed = bool(notes)

    # --- Specific sentences built by code from Gemini's facts (no extra tokens) ---
    # Names first, then the serial, then "Please verify."; null when nothing needs checking.
    parts = [
        s
        for s in (_name_sentence(card_names, hand_names), _serial_sentence(serial, source))
        if s
    ]
    msg = " ".join(parts + [MSG_PLEASE_VERIFY]) if parts else None

    # --- Optional: Gemini's own wording, only when a message is due anyway ---
    if use_llm_note and msg:
        note = _clean_text(reply.get("extraction_note"))
        if not note:
            notes.append("msg: code sentences (Gemini gave no note)")
        elif code_changed:
            notes.append("msg: code sentences (code changed a value Gemini reported)")
        elif not note.isascii():
            notes.append("msg: code sentences (note not in plain English letters)")
        elif len(note.split()) > MAX_NOTE_WORDS:
            notes.append(f"msg: code sentences (note longer than {MAX_NOTE_WORDS} words)")
        else:
            msg = note
            notes.append("msg: Gemini's note used")

    fields = {
        "suggested_serial_no": serial,
        "suggested_user_name": ", ".join(names) or None,
        "extraction_msg": msg,
    }
    return fields, notes
