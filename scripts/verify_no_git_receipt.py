"""Verify a no-Git synthetic fixture pin or a packaged evidence attestation."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True
if "__file__" in globals() and Path(__file__).is_file():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from stochastic_warfare.validation.historical_backtest.no_git_receipt import (  # noqa: E402
    FixtureTrustAnchor,
    verify_fixture_receipt,
)
from stochastic_warfare.validation.historical_backtest.packaged_attestation import (  # noqa: E402
    verify_packaged_distribution,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--package-root",
        required=True,
        type=Path,
        help="absolute path to the no-Git package or fixture root",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--test-identity-sha256",
        help="independently supplied fixture pin for exact build-identity bytes; never read it from the package",
    )
    mode.add_argument(
        "--verify-attestation",
        action="store_true",
        help="run fail-closed no-Git packaged evidence attestation verification",
    )
    parser.add_argument(
        "--expected-commit",
        help="optional 40-hex commit that --verify-attestation must match",
    )
    args = parser.parse_args()

    if args.verify_attestation:
        try:
            verified = verify_packaged_distribution(args.package_root)
            if args.expected_commit is not None and verified.revision != args.expected_commit:
                raise ValueError(
                    f"packaged attestation commit {verified.revision!r} != expected {args.expected_commit!r}",
                )
        except (ValueError, OSError) as exc:
            print(f"packaged attestation rejected: {exc}", file=sys.stderr)
            return 1
        print(
            json.dumps(
                {
                    "check": "packaged-accepted-evidence-attestation",
                    "release_accepted": bool(verified.accepted_claim_ids),
                    **asdict(verified),
                },
                sort_keys=True,
            ),
        )
        return 0

    try:
        verified_fixture = verify_fixture_receipt(
            args.package_root,
            test_anchor=FixtureTrustAnchor(build_identity_sha256=args.test_identity_sha256),
        )
    except (ValueError, OSError) as exc:
        print(f"fixture receipt rejected: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "check": "synthetic-fixture-only",
                "release_accepted": False,
                "revision": verified_fixture.revision,
                "artifact_layout": verified_fixture.artifact_layout,
                "source_manifest_sha256": verified_fixture.source_manifest_sha256,
                "catalog_sha256": verified_fixture.catalog_sha256,
                "fixture_claim_ids": verified_fixture.claim_ids,
            },
            sort_keys=True,
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
