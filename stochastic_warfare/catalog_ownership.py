"""Filesystem ownership rules shared by catalog consumers and isolated builds."""

from __future__ import annotations

from collections.abc import Iterator
from fnmatch import fnmatchcase
import os
from pathlib import Path, PurePath
import stat


# Basename patterns shared with Git's command-line directory exclusions.
# The database basename must contain at least one character.
PRIVATE_DIRECTORY_PATTERNS = (".?*.replay-auth", ".?*.replay-audit")


def is_private_catalog_directory(name: str) -> bool:
    """Match one installation-owned directory basename, not all hidden names."""
    return name.startswith(".") and any(fnmatchcase(name, pattern) for pattern in PRIVATE_DIRECTORY_PATTERNS)


def in_private_catalog_directory(path: PurePath) -> bool:
    """Classify a member by its lexical parent components, without filesystem I/O."""
    return any(is_private_catalog_directory(part) for part in path.parts[:-1])


def is_excluded_catalog_directory(name: str) -> bool:
    return name == "terrain_cache" or is_private_catalog_directory(name)


def require_public_catalog_path(path: Path, *, directory: bool) -> None:
    """Check an authored path before resolving, probing children or opening a file.

    Missing public components are permitted. Do not erase a reserved ancestor
    via ``resolve`` or follow a directory link to discover where it leads.
    """
    absolute = path.absolute()
    parts = absolute.parts if directory else absolute.parts[:-1]
    if any(is_private_catalog_directory(part) for part in parts):
        raise ValueError("catalog path is in a private directory")
    for component in (*reversed(absolute.parents), absolute):
        if component.is_symlink():
            raise ValueError("catalog path must not traverse a symlink")


def contains_private_directory(directory: Path) -> bool:
    """Check directory names only in a sealed but otherwise unmeasured subtree.

    A source walk should prune these caches instead. Do not follow links,
    enter a private directory, open payloads or suppress enumeration errors.
    """
    require_public_catalog_path(directory, directory=True)
    pending = [directory]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if is_private_catalog_directory(entry.name):
                        return True
                    pending.append(Path(entry.path))
    return False


def iter_public_catalog_yaml(catalog_root: Path) -> Iterator[Path]:
    """Yield regular YAML paths under the supplied root, in manifest order.

    Check directory links before pruning. An inaccessible public directory
    is an error, not an empty subtree. Never descend into private state.
    """
    root = Path(catalog_root)
    require_public_catalog_path(root, directory=True)
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError(f"catalog root is not a regular directory: {root}")

    def fail_scan(error: OSError) -> None:
        raise error

    for directory, children, filenames in os.walk(root, onerror=fail_scan, followlinks=False):
        current = Path(directory)
        retained = []
        for name in sorted(children):
            child = current / name
            mode = child.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError(f"catalog resources do not permit directory symlinks: {child.relative_to(root)}")
            if not stat.S_ISDIR(mode):
                raise ValueError(f"catalog resource entry is not a directory: {child.relative_to(root)}")
            if not is_excluded_catalog_directory(name):
                retained.append(name)
        children[:] = retained

        for name in sorted(filenames):
            if not name.endswith(".yaml"):
                continue
            path = current / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                raise ValueError(f"catalog resources do not permit symlinks: {path.relative_to(root)}")
            if not stat.S_ISREG(mode):
                raise ValueError(f"catalog resource is not a regular file: {path.relative_to(root)}")
            yield path
