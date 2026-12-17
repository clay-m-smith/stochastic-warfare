"""Compare staged catalog YAML with a fully audited source checkout.

This read-only preflight neither builds nor authenticates a distribution.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    # A preflight must not populate the checkout's import caches, even on failure.
    sys.dont_write_bytecode = True
sys.path.insert(0, str(PROJECT_ROOT))

import yaml  # noqa: E402

from stochastic_warfare.validation.historical_backtest.staged_catalog import (  # noqa: E402
    inspect_staged_catalog,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-root", required=True, type=Path, help="absolute source checkout path")
    parser.add_argument("--staged-catalog-root", required=True, type=Path, help="absolute staged data directory")
    args = parser.parse_args()
    try:
        parity = inspect_staged_catalog(args.repository_root, args.staged_catalog_root)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as error:
        print(f"catalog comparison failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"check": "staged_catalog_yaml_parity", **asdict(parity)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
