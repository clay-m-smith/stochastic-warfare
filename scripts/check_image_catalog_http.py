"""Compare checkout-reviewed catalog summaries with a no-Git image over HTTP.

Only the checkout mode loads project code. The HTTP mode uses the standard
library and an expected digest supplied by the checkout. Neither is a release
trust anchor, and neither submits a run.
"""

from __future__ import annotations

import argparse
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import time
from typing import Any


def digest(value: Any) -> str:
    canonical = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def checkout_reference() -> str:
    from api.scenarios import scan_scenarios
    from stochastic_warfare.validation.historical_backtest import HistoricalClaimLedgerLoader

    root = Path.cwd()
    ledger = HistoricalClaimLedgerLoader(root).load(root / "data/validation/historical_claims.yaml")
    if any(claim.accepted_evidence is not None for claim in ledger.claims):
        raise ValueError("a nonempty ledger requires the positive release verification path")
    summaries = {}
    for row in scan_scenarios(root / "data"):
        if row["name"] in summaries:
            raise ValueError("duplicate public catalog name in checkout")
        summaries[row["name"]] = ledger.scenario_summary(row["path"]).model_dump(mode="json")
    return digest(summaries)


def read_json(path: str) -> Any:
    conn = HTTPConnection("127.0.0.1", 8000, timeout=30)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ValueError(f"{path}: expected HTTP 200 JSON, got {response.status} {response.headers.get_content_type()}")
        return json.load(response)
    finally:
        conn.close()


def check_catalog(listing: list[dict[str, Any]], detail: dict[str, Any], expected: str) -> None:
    """Check the zero-accepted release control, not historical acceptance."""
    witness = "73_easting"
    by_name = {row["name"]: row["historical_validation"] for row in listing}
    if len(by_name) != len(listing) or detail["name"] != witness or witness not in by_name:
        raise ValueError("missing, duplicate or incorrect catalog identity")
    if digest(by_name) != expected:
        raise ValueError("published catalog summaries do not match the audited checkout")
    status = detail["historical_validation"]
    if (
        digest(status) != digest(by_name[witness])
        or status["aggregate_disposition"] != "unsupported"
        or status["current_engine_regression_evidence"] is not True
        or status["accepted_claim_ids"] != []
    ):
        raise ValueError("list/detail status differs from the unsupported regression control")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--checkout-reference", action="store_true")
    mode.add_argument("--expect-sha256")
    args = parser.parse_args()
    if args.checkout_reference:
        print(checkout_reference())
        return
    if not re.fullmatch(r"[0-9a-f]{64}", args.expect_sha256):
        parser.error("--expect-sha256 requires a lowercase SHA-256 from the checkout")

    deadline = time.monotonic() + 60
    while True:
        try:
            live = read_json("/api/health/live")
            break
        except ConnectionRefusedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
    if live != {"status": "ok"}:
        raise ValueError("packaged API is not live")
    listing = read_json("/api/scenarios")
    detail = read_json("/api/scenarios/73_easting")
    check_catalog(listing, detail, args.expect_sha256)
    print(f"{len(listing)} catalog summaries match {args.expect_sha256}; 73_easting list/detail status agrees")


if __name__ == "__main__":
    main()
