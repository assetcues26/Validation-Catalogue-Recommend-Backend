"""R-001 tenant isolation: a Pinecone row is returned only when it carries the requested customerid.

Each service imports its own top-level ``additional_asset`` package (two diverged copies that cannot
share a process), so each check runs in a subprocess started from that service's folder. Gemini and
Pinecone are faked; nothing touches the network.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap

import pytest

from gateway.services import SERVICES, child_env

PROBE = textwrap.dedent(
    """
    import json
    from additional_asset.services import pinecone_service as ps

    class FakeIndex:
        def query(self, **kwargs):
            flt = kwargs["filter"]
            first = flt["$and"][0] if "$and" in flt else flt
            assert first == {"customerid": {"$eq": 7}}, flt  # the primary Pinecone filter is still applied
            return {"matches": [
                {"score": 0.9, "metadata": {"customerid": 7, "subcategory": "own"}},
                {"score": 0.8, "metadata": {"customerid": "7.0", "subcategory": "own-as-text"}},
                {"score": 0.7, "metadata": {"customerid": 8, "subcategory": "other-customer"}},
                {"score": 0.6, "metadata": {"subcategory": "no-customerid"}},
                {"score": 0.5, "metadata": {"customerid": None, "subcategory": "null-customerid"}},
            ]}

    ps.generate_embedding = lambda text, request_id="": [0.1] * 4
    ps.get_pinecone_index = lambda: FakeIndex()
    rows, _, _ = ps.query_pinecone_masterdata("laptop", 7, request_id="tenant-test")
    print(json.dumps(sorted(r["subcategory"] for r in rows)))
    """
)


@pytest.mark.parametrize("service", SERVICES, ids=[s.key for s in SERVICES])
def test_only_the_callers_rows_are_returned(service):
    out = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=service.folder,
        env=child_env(service),  # shared package on PYTHONPATH + this service's profile
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert out.returncode == 0, out.stderr[-3000:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) == ["own", "own-as-text"]
    assert "without customerid 7; dropped" in out.stderr  # the drop is logged (count only, no row data)
