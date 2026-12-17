"""Copy checkout catalog inputs, not installation-local state, into test fixtures."""

from collections.abc import Callable
from pathlib import Path

from stochastic_warfare.application_paths import _REQUIRED_CATALOG_DIRECTORIES
from stochastic_warfare.build_identity import _read_regular_file
from stochastic_warfare.catalog_ownership import iter_public_catalog_yaml


def copy_public_catalog(
    source: Path,
    destination: Path,
    *,
    include: Callable[[Path], bool] | None = None,
) -> None:
    """Copy public YAML and extant required directories into a fresh test catalog.

    ``include`` can further narrow membership by source-relative path. Parents
    of selected files are always created, even for a scenario-only fixture.
    """
    destination.mkdir(parents=True)
    for member in iter_public_catalog_yaml(source):
        relative = member.relative_to(source)
        if include is not None and not include(relative):
            continue
        if member.lstat().st_nlink != 1:
            raise ValueError(f"catalog fixture requires an unaliased file: {relative}")
        payload, _ = _read_regular_file(member, display_path=relative.as_posix())
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)

    # Some loader roots are required even when empty. Do not invent missing
    # inputs or reproduce arbitrary local directories just because they exist.
    for name in _REQUIRED_CATALOG_DIRECTORIES:
        relative = Path(name)
        if (include is None or include(relative)) and (source / relative).is_dir():
            (destination / relative).mkdir(parents=True, exist_ok=True)
