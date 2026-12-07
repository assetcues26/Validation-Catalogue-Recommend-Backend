"""R-020 (unsafe extracted values) and R-019 (serial source) in finalize_field_extraction, both services."""

from __future__ import annotations

import json

import pytest

from gateway.services import SERVICES
from tests.test_service_fixes import run_in

CASES = [
    # (label, reply, expected serial, expected user name, msg must contain / None)
    ("label prefix stripped", {"serial_no": "S/N:5CD1234ABC", "serial_source": "label"}, "5CD1234ABC", None, None),
    ("serial-no prefix", {"serial_no": "Serial No. 7XY123", "serial_source": "label"}, "7XY123", None, None),
    ("SN kept when part of serial", {"serial_no": "SN12345", "serial_source": "label"}, "SN12345", None, None),
    ("not legible", {"serial_no": "Not legible", "serial_source": "label"}, None, None, None),
    ("N.A.", {"serial_no": "N.A.", "serial_source": "label"}, None, None, None),
    ("illegible", {"serial_no": "Illegible", "serial_source": "label"}, None, None, None),
    ("schema echo", {"serial_no": "string", "serial_source": "label"}, None, None, None),
    ("html serial", {"serial_no": "<script>alert(1)</script>", "serial_source": "label"}, None, None, None),
    ("too long", {"serial_no": "A1" * 20, "serial_source": "label"}, None, None, None),
    ("no digit", {"serial_no": "ABCDEF", "serial_source": "label"}, None, None, None),
    ("short ok", {"serial_no": "1234", "serial_source": "label"}, "1234", None, None),
    ("html name", {"user_names": ["<img src=x onerror=alert(1)>"]}, None, None, None),
    ("id number as name", {"user_names": ["EMP 12345"]}, None, None, None),
    ("name too long", {"user_names": ["A" * 70]}, None, None, None),
    ("plain names", {"user_names": ["R. Kumar", "D'Souza"]}, None, "R. Kumar, D'Souza", "Two ID cards"),
    ("placeholder name", {"user_names": ["Employee Name"]}, None, None, None),
    # R-019: source wording variants keep their warning; unknown or missing source asks for a check
    ("hand-written", {"serial_no": "5CD1234XYZ", "serial_source": "hand-written"}, "5CD1234XYZ", None, "handwritten note"),
    ("display", {"serial_no": "5CD1234XYZ", "serial_source": "display"}, "5CD1234XYZ", None, "from a screen"),
    ("unknown source", {"serial_no": "5CD1234XYZ", "serial_source": "sticky thing"}, "5CD1234XYZ", None, "unclear"),
    ("missing source", {"serial_no": "5CD1234XYZ"}, "5CD1234XYZ", None, "unclear"),
    ("printed label: no msg", {"serial_no": "5CD1234XYZ", "serial_source": "label"}, "5CD1234XYZ", None, None),
]


@pytest.mark.parametrize("key", [s.key for s in SERVICES])
def test_finalize_field_extraction_table(key):
    replies = {label: reply for label, reply, *_ in CASES}
    res = run_in(key, f"""
    import json
    from additional_asset.services.field_extraction import finalize_field_extraction
    replies = json.loads({json.dumps(json.dumps(replies))})
    out = {{label: finalize_field_extraction(reply, ["AT-0001"])[0] for label, reply in replies.items()}}
    print(json.dumps(out))
    """)
    for label, _reply, serial, name, msg_part in CASES:
        got = res[label]
        assert got["suggested_serial_no"] == serial, (label, got)
        assert got["suggested_user_name"] == name, (label, got)
        if msg_part is None:
            assert got["extraction_msg"] is None, (label, got)
        else:
            assert got["extraction_msg"] and msg_part in got["extraction_msg"], (label, got)
        assert "<" not in json.dumps(got), (label, got)  # nothing HTML-like reaches the response
