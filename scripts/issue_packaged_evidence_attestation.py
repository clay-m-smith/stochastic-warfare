"""Build-time issuer for package-bound historical evidence attestations.

Runs the complete repository/Git ``HistoricalClaimLedgerLoader`` verification
on a clean checkout before ``.git`` and ``docs/`` are omitted from Docker
images, wheels, or source distributions.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys

if __name__ == "__main__":
    sys.dont_write_bytecode = True


def _bootstrap_repository_imports(repository_root: Path) -> None:
    resolved = str(repository_root.resolve())
    if resolved not in sys.path:
        sys.path.insert(0, resolved)


def _self_verify_staged_isolated(staged_root: Path) -> dict[str, object]:
    """Verify the sealed no-Git root from a clean child process importing only from staged_root."""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(staged_root.resolve())
    code = (
        "import json, sys; "
        "from dataclasses import asdict; "
        "from pathlib import Path; "
        "import stochastic_warfare; "
        "root = Path(sys.argv[1]).resolve(); "
        "assert Path(stochastic_warfare.__file__).resolve().is_relative_to(root), "
        "'runtime imported outside staged root'; "
        "from stochastic_warfare.validation.historical_backtest.packaged_attestation "
        "import verify_packaged_distribution; "
        "result = verify_packaged_distribution(root); "
        "print(json.dumps(asdict(result), sort_keys=True))"
    )
    completed = subprocess.run(
        [sys.executable, "-B", "-c", code, str(staged_root.resolve())],
        cwd=staged_root.resolve(),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "non-zero exit"
        raise ValueError(f"post-issuance isolated no-Git self-verification failed: {detail}")
    return json.loads(completed.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository-root",
        required=True,
        type=Path,
        help="absolute path to the clean Git checkout",
    )
    parser.add_argument(
        "--staged-root",
        required=True,
        type=Path,
        help="absolute path to the disjoint staged package/sdist directory",
    )
    parser.add_argument(
        "--expected-commit",
        required=True,
        help="expected 40-character lowercase Git HEAD commit",
    )
    parser.add_argument(
        "--artifact-layout",
        default="application-tree",
        choices=("application-tree", "python-distribution", "sdist"),
        help="target artifact layout",
    )
    parser.add_argument(
        "--no-write-identity",
        action="store_true",
        help="emit only the attestation receipt without sealing _build_identity.json",
    )
    parser.add_argument(
        "--no-self-verify",
        action="store_true",
        help="skip immediate post-issuance no-Git verification (automatically skipped for sdist)",
    )
    args = parser.parse_args()

    _bootstrap_repository_imports(args.repository_root)

    from stochastic_warfare.validation.historical_backtest.packaged_attestation import (
        issue_packaged_evidence_attestation,
    )

    try:
        issued = issue_packaged_evidence_attestation(
            args.repository_root,
            args.staged_root,
            expected_commit=args.expected_commit,
            artifact_layout=args.artifact_layout,
            stage_evidence=True,
            write_identity=not args.no_write_identity,
        )
        verification = None
        if args.artifact_layout != "sdist" and not args.no_write_identity and not args.no_self_verify:
            verification = _self_verify_staged_isolated(args.staged_root)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"packaged evidence attestation issuance failed: {exc}", file=sys.stderr)
        return 1

    output = {
        "check": "packaged_evidence_attestation_issued",
        **{
            key: (str(value) if isinstance(value, Path) else value)
            for key, value in asdict(issued).items()
        },
        "self_verified": verification is not None,
    }
    print(json.dumps(output, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
