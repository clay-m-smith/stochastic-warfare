"""Verify a synthetic package against a caller-supplied test pin. No release authority."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stochastic_warfare.validation.historical_backtest.no_git_receipt import (  # noqa: E402
    FixtureTrustAnchor,
    verify_fixture_receipt,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-root", required=True, type=Path, help="absolute path to the no-Git fixture root")
    parser.add_argument(
        "--test-identity-sha256",
        required=True,
        help="independently supplied fixture pin for exact build-identity bytes; never read it from the package",
    )
    args = parser.parse_args()
    try:
        verified = verify_fixture_receipt(
            args.package_root, test_anchor=FixtureTrustAnchor(build_identity_sha256=args.test_identity_sha256)
        )
    except (ValueError, OSError) as exc:
        print(f"fixture receipt rejected: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "check": "synthetic-fixture-only",
                "release_accepted": False,
                "revision": verified.revision,
                "artifact_layout": verified.artifact_layout,
                "source_manifest_sha256": verified.source_manifest_sha256,
                "catalog_sha256": verified.catalog_sha256,
                "fixture_claim_ids": verified.claim_ids,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
