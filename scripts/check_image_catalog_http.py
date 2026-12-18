"""Compare checkout-reviewed catalog summaries with a no-Git image over HTTP.

Only the checkout mode loads project code. The HTTP mode uses the standard
library and an expected digest (and optional expected accepted scenario list)
supplied by the checkout.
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


def checkout_reference() -> dict[str, Any]:
    from api.scenarios import scan_scenarios
    from stochastic_warfare.validation.historical_backtest import HistoricalClaimLedgerLoader

    root = Path.cwd()
    ledger = HistoricalClaimLedgerLoader(root).load(root / "data/validation/historical_claims.yaml")
    summaries: dict[str, Any] = {}
    accepted_scenarios: list[str] = []
    for row in scan_scenarios(root / "data"):
        if row["name"] in summaries:
            raise ValueError("duplicate public catalog name in checkout")
        summary = ledger.scenario_summary(row["path"]).model_dump(mode="json")
        summaries[row["name"]] = summary
        if summary["aggregate_disposition"] == "production_validated":
            accepted_scenarios.append(row["name"])
    return {
        "sha256": digest(summaries),
        "scenario_count": len(summaries),
        "accepted_scenarios": sorted(accepted_scenarios),
    }


def read_json(path: str, *, host: str = "127.0.0.1", port: int = 8000) -> Any:
    conn = HTTPConnection(host, port, timeout=30)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ValueError(
                f"{path}: expected HTTP 200 JSON, got {response.status} {response.headers.get_content_type()}",
            )
        return json.load(response)
    finally:
        conn.close()


def check_catalog(
    listing: list[dict[str, Any]],
    details_by_name: dict[str, dict[str, Any]],
    expected: str,
    *,
    expected_accepted_scenarios: tuple[str, ...] = (),
) -> None:
    """Verify full list/detail HTTP parity against the checkout reference digest."""
    witness = "73_easting"
    by_name = {row["name"]: row["historical_validation"] for row in listing}
    if len(by_name) != len(listing) or witness not in by_name or witness not in details_by_name:
        raise ValueError("missing, duplicate or incorrect catalog identity")
    if digest(by_name) != expected:
        raise ValueError("published catalog summaries do not match the audited checkout")

    witness_detail = details_by_name[witness]
    status = witness_detail["historical_validation"]
    if (
        witness_detail["name"] != witness
        or digest(status) != digest(by_name[witness])
        or status["aggregate_disposition"] != "unsupported"
        or status["current_engine_regression_evidence"] is not True
        or status["accepted_claim_ids"] != []
    ):
        raise ValueError("73_easting list/detail status differs from the unsupported regression control")

    observed_accepted = tuple(
        sorted(name for name, summary in by_name.items() if summary["aggregate_disposition"] == "production_validated")
    )
    if expected_accepted_scenarios and observed_accepted != tuple(sorted(expected_accepted_scenarios)):
        raise ValueError(
            f"accepted scenario set {observed_accepted!r} differs from expected {expected_accepted_scenarios!r}",
        )
    for name in observed_accepted:
        detail = details_by_name.get(name)
        if detail is None or detail["name"] != name:
            raise ValueError(f"missing detail response for accepted scenario {name!r}")
        detail_status = detail["historical_validation"]
        if (
            digest(detail_status) != digest(by_name[name])
            or detail_status["aggregate_disposition"] != "production_validated"
            or not detail_status["accepted_claim_ids"]
        ):
            raise ValueError(f"accepted scenario {name!r} list/detail historical validation mismatch")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--checkout-reference", action="store_true")
    mode.add_argument("--checkout-reference-json", action="store_true")
    mode.add_argument("--expect-sha256")
    parser.add_argument(
        "--expect-accepted-scenario",
        action="append",
        default=[],
        help="scenario name expected to be exposed as production_validated (repeatable)",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    if args.checkout_reference:
        print(checkout_reference()["sha256"])
        return
    if args.checkout_reference_json:
        print(json.dumps(checkout_reference(), sort_keys=True))
        return
    if not re.fullmatch(r"[0-9a-f]{64}", args.expect_sha256):
        parser.error("--expect-sha256 requires a lowercase SHA-256 from the checkout")

    deadline = time.monotonic() + 60
    while True:
        try:
            live = read_json("/api/health/live", host=args.host, port=args.port)
            break
        except ConnectionRefusedError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
    if live != {"status": "ok"}:
        raise ValueError("packaged API is not live")

    listing = read_json("/api/scenarios", host=args.host, port=args.port)
    detail_names = {"73_easting", *args.expect_accepted_scenario}
    for row in listing:
        if row["historical_validation"]["aggregate_disposition"] == "production_validated":
            detail_names.add(row["name"])
    details_by_name = {
        name: read_json(f"/api/scenarios/{name}", host=args.host, port=args.port)
        for name in sorted(detail_names)
    }
    check_catalog(
        listing,
        details_by_name,
        args.expect_sha256,
        expected_accepted_scenarios=tuple(args.expect_accepted_scenario),
    )
    accepted_names = sorted(
        row["name"]
        for row in listing
        if row["historical_validation"]["aggregate_disposition"] == "production_validated"
    )
    print(
        f"{len(listing)} catalog summaries match {args.expect_sha256}; "
        f"73_easting unsupported control agrees; accepted={accepted_names}",
    )


if __name__ == "__main__":
    main()
