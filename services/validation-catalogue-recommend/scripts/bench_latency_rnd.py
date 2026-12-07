"""R&D latency bench for POST /api/validation_catalogue (max 10 assets).

Does not change production deploy. Run against a local uvicorn started with either
the baseline .env or .env + .env.latency-rnd overlay.

Examples:
  python scripts/bench_latency_rnd.py --profile baseline --limit 10
  python scripts/bench_latency_rnd.py --profile optimized --limit 10
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import statistics
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
IMG_DIR = ROOT.parent / "Test Images AA"
OUT_DIR = ROOT / "debug" / "latency_rnd"


# Up to 10 fixed pairs from Test Images AA (asset, barcode, optional name/cost).
CASES = [
    {
        "id": "asus_laptop",
        "asset": "Asset (2).jpg",
        "barcode": "Barcode 1.jpeg",
        "name": "ASUS Vivobook S laptop",
        "desc": "Black ASUS laptop with asset tag on palm rest",
        "tag": "10001882",
        "cost": "72000",
        "date": "2024-03-15",
    },
    {
        "id": "hp_printer",
        "asset": "HP Printer.jpeg",
        "barcode": "Barcode 5.jpeg",
        "name": "HP Printer",
        "desc": "HP office printer",
        "tag": "",
        "cost": "100000",
        "date": "1999-01-01",
    },
    {
        "id": "nexon",
        "asset": "Nexon Car Front Side 2.jpeg",
        "barcode": "Nexon Car Backside.jpeg",
        "name": "TATA Nexon",
        "desc": "TATA Nexon parked on the ground",
        "tag": "1000013696",
        "cost": "",
        "date": "",
    },
    {
        "id": "micromax_ac",
        "asset": "Micromax AC.jpeg",
        "barcode": "barcode (2).jpeg",
        "name": "Micromax AC",
        "desc": "Split air conditioner",
        "tag": "",
        "cost": "35000",
        "date": "2022-06-01",
    },
    {
        "id": "media2",
        "asset": "Media (2).jpeg",
        "barcode": "Barcode.png",
        "name": "Laptop",
        "desc": "Office laptop",
        "tag": "",
        "cost": "",
        "date": "",
    },
    {
        "id": "media3",
        "asset": "Media (3).jpeg",
        "barcode": "barcode_image 4.png",
        "name": "Laptop",
        "desc": "Laptop on desk",
        "tag": "",
        "cost": "85000",
        "date": "2023-01-10",
    },
    {
        "id": "media4",
        "asset": "Media (4).jpeg",
        "barcode": "Barcode 1.jpeg",
        "name": "Apple MacBook",
        "desc": "Silver Apple MacBook",
        "tag": "",
        "cost": "",
        "date": "",
    },
    {
        "id": "image1",
        "asset": "image (1).jpeg",
        "barcode": "Barcode 5.jpeg",
        "name": "Office laptop",
        "desc": "Laptop asset",
        "tag": "",
        "cost": "55000",
        "date": "2021-08-20",
    },
    {
        "id": "image7",
        "asset": "image (7).jpeg",
        "barcode": "barcode (2).jpeg",
        "name": "Desktop computer",
        "desc": "Desktop PC",
        "tag": "",
        "cost": "",
        "date": "",
    },
    {
        "id": "expanded4",
        "asset": "Expanded payload image (4).jpeg",
        "barcode": "Expanded payload image (5).jpeg",
        "name": "Laptop",
        "desc": "Corporate laptop",
        "tag": "",
        "cost": "90000",
        "date": "2024-01-01",
    },
    {
        "id": "media7_asset",
        "asset": "Media (7).jpeg",
        "barcode": "Barcode 5.jpeg",
        "name": "Office equipment",
        "desc": "Office asset",
        "tag": "",
        "cost": "45000",
        "date": "2023-05-10",
    },
    {
        "id": "image8_ac",
        "asset": "image (8).jpeg",
        "barcode": "barcode (2).jpeg",
        "name": "Air Conditioner",
        "desc": "Wall mounted air conditioner",
        "tag": "1000001442",
        "cost": "38000",
        "date": "2022-04-12",
    },
    {
        "id": "image0_victus",
        "asset": "image.jpeg",
        "barcode": "Barcode 1.jpeg",
        "name": "HP Victus Laptop",
        "desc": "HP Victus gaming laptop",
        "tag": "10000058",
        "cost": "72000",
        "date": "2023-09-01",
    },
    {
        "id": "macbook_oled",
        "asset": "Apple MacBook Ultra with OLED touchscreen won't replace MacBook Pro, is said to be more expensive - Notebookcheck News.png",
        "barcode": "Barcode.png",
        "name": "Apple MacBook",
        "desc": "Apple MacBook laptop",
        "tag": "",
        "cost": "165000",
        "date": "2024-06-01",
    },
    {
        "id": "screen_nov20",
        "asset": "Screenshot 2026-11-20 150158.png",
        "barcode": "Barcode 5.jpeg",
        "name": "Laptop",
        "desc": "Office laptop",
        "tag": "",
        "cost": "",
        "date": "",
    },
    {
        "id": "screen_aug21",
        "asset": "Screenshot 2026-08-21 111458.png",
        "barcode": "barcode_image 4.png",
        "name": "Monitor",
        "desc": "Desktop monitor",
        "tag": "",
        "cost": "18000",
        "date": "2023-02-15",
    },
    {
        "id": "hp_printer_full",
        "asset": "HP Printer.jpeg",
        "barcode": "Barcode 5.jpeg",
        "name": "HP LaserJet Printer",
        "desc": "HP LaserJet office printer",
        "tag": "10074156",
        "cost": "22000",
        "date": "2021-11-20",
    },
    {
        "id": "dell_monitor_y",
        "asset": "Media (2).jpeg",
        "barcode": "Barcode.png",
        "name": "Dell Monitor",
        "desc": "Dell desktop monitor",
        "tag": "",
        "cost": "14000",
        "date": "2022-08-10",
    },
    {
        "id": "crompton_fan_y",
        "asset": "image (7).jpeg",
        "barcode": "barcode (2).jpeg",
        "name": "Crompton Fan",
        "desc": "Crompton wall mounted fan",
        "tag": "1000001442",
        "cost": "3200",
        "date": "2023-03-01",
    },
    {
        "id": "chair_swapped_y",
        "asset": "Expanded payload image (5).jpeg",
        "barcode": "Expanded payload image (4).jpeg",
        "name": "Office Chair",
        "desc": "Black ergonomic office chair",
        "tag": "",
        "cost": "8500",
        "date": "2023-07-15",
    },
]


def _pick_cases(limit: int) -> list[dict]:
    ready = []
    for case in CASES:
        asset = IMG_DIR / case["asset"]
        barcode = IMG_DIR / case["barcode"]
        if asset.is_file() and barcode.is_file():
            ready.append(case)
        if len(ready) >= limit:
            break
    return ready


def _run_one(client: httpx.Client, base: str, case: dict) -> dict:
    asset_path = IMG_DIR / case["asset"]
    barcode_path = IMG_DIR / case["barcode"]
    data = {
        "customerid": "1063",
    }
    if case.get("name"):
        data["assetname"] = case["name"]
    if case.get("desc"):
        data["description"] = case["desc"]
    if case.get("tag"):
        data["tagnumber"] = case["tag"]
    if case.get("cost"):
        data["cost"] = case["cost"]
    if case.get("date"):
        data["acquisitiondate"] = case["date"]

    files = {
        "assetimage": (asset_path.name, asset_path.read_bytes(), "application/octet-stream"),
        "barcodeimage": (barcode_path.name, barcode_path.read_bytes(), "application/octet-stream"),
    }
    t0 = time.perf_counter()
    try:
        resp = client.post(f"{base}/api/validation_catalogue", data=data, files=files)
        wall_ms = round((time.perf_counter() - t0) * 1000, 2)
        body = {}
        try:
            body = resp.json()
        except Exception:
            body = {"raw": resp.text[:500]}
        timings = body.get("timings_ms") or {}
        return {
            "id": case["id"],
            "ok": resp.status_code == 200 and not body.get("error"),
            "status": resp.status_code,
            "wall_ms": wall_ms,
            "timings_ms": timings,
            "detected": body.get("DetectedAsset"),
            "name_match": body.get("NameDescriptionMatch"),
            "tag_match": body.get("DetectedTagNumberMatch"),
            "make": body.get("MakeModel"),
            "model": body.get("Model"),
            "cost_check": body.get("CostCheck"),
            "manual_review": body.get("ManualReview"),
            "error": body.get("error") or body.get("detail"),
            "request_id": body.get("request_id"),
        }
    except Exception as exc:
        wall_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "id": case["id"],
            "ok": False,
            "status": 0,
            "wall_ms": wall_ms,
            "timings_ms": {},
            "error": str(exc),
        }


def _summarize(rows: list[dict]) -> dict:
    walls = [r["wall_ms"] for r in rows]
    oks = [r for r in rows if r.get("ok")]
    phase_keys = set()
    for r in rows:
        phase_keys.update((r.get("timings_ms") or {}).keys())
    phase_avg = {}
    for k in sorted(phase_keys):
        vals = [float((r.get("timings_ms") or {}).get(k)) for r in rows if (r.get("timings_ms") or {}).get(k) is not None]
        if vals:
            phase_avg[k] = round(statistics.mean(vals), 2)
    return {
        "n": len(rows),
        "ok": len(oks),
        "wall_avg_ms": round(statistics.mean(walls), 2) if walls else None,
        "wall_p50_ms": round(statistics.median(walls), 2) if walls else None,
        "wall_min_ms": round(min(walls), 2) if walls else None,
        "wall_max_ms": round(max(walls), 2) if walls else None,
        "under_3s": sum(1 for w in walls if w <= 3000),
        "under_4s": sum(1 for w in walls if w <= 4000),
        "under_5s": sum(1 for w in walls if w <= 5000),
        "under_8s": sum(1 for w in walls if w <= 8000),
        "phase_avg_ms": phase_avg,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8001")
    ap.add_argument("--profile", required=True, choices=("baseline", "optimized"))
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=120.0, help="HTTP client timeout (sec)")
    args = ap.parse_args()

    cases = _pick_cases(max(1, min(25, args.limit)))
    if not cases:
        print(f"No image pairs found under {IMG_DIR}", file=sys.stderr)
        return 2

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    conc = max(1, min(5, args.concurrency))
    print(f"profile={args.profile} cases={len(cases)} concurrency={conc} base={args.base}", flush=True)

    rows = []
    with httpx.Client(timeout=args.timeout) as client:
        health = client.get(f"{args.base}/api/health")
        print("health", health.status_code, health.text[:140], flush=True)
        if conc == 1:
            for i, case in enumerate(cases, 1):
                print(f"[{i}/{len(cases)}] {case['id']} ...", flush=True)
                row = _run_one(client, args.base.rstrip("/"), case)
                rows.append(row)
                print(
                    f"  wall={row['wall_ms']}ms ok={row['ok']} detected={row.get('detected')!r} "
                    f"make={row.get('make')!r} model={row.get('model')!r}",
                    flush=True,
                )
        else:
            base = args.base.rstrip("/")
            with ThreadPoolExecutor(max_workers=conc) as pool:
                futs = [(i, c, pool.submit(_run_one, client, base, c)) for i, c in enumerate(cases, 1)]
                for i, case, fut in futs:
                    row = fut.result()
                    rows.append(row)
                    print(
                        f"[{i}/{len(cases)}] {case['id']} wall={row['wall_ms']}ms ok={row['ok']} "
                        f"detected={row.get('detected')!r} make={row.get('make')!r} model={row.get('model')!r}",
                        flush=True,
                    )

    summary = _summarize(rows)
    payload = {"profile": args.profile, "concurrency": conc, "limit": len(cases), "summary": summary, "rows": rows}
    suffix = f"_n{len(cases)}_c{conc}" if len(cases) != 10 else f"_c{conc}"
    out = OUT_DIR / f"bench_{args.profile}{suffix}.json"
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print("\n=== SUMMARY", args.profile, "===")
    print(json.dumps(summary, indent=2))
    print("wrote", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
