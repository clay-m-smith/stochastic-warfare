"""Filesystem admission for the public metadata routes (not a package manifest)."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator
from pathlib import Path
import stat

from stochastic_warfare.build_identity import _read_regular_file
from stochastic_warfare.catalog_ownership import (
    is_private_catalog_directory,
    require_public_catalog_path,
)


def _public_directory(path: Path) -> bool:
    try:
        require_public_catalog_path(path, directory=True)
    except ValueError:
        return False
    return path.is_dir()


def _member_source(
    path: Path,
    *,
    directory: bool,
    eligible: Callable[[Path], bool],
) -> Path | None:
    """Admit an alias only to a name independently eligible in this same selection.

    Keep the authored name for projection. Never traverse a link to inventory
    its target, or use a YAML extension on a link to admit an arbitrary file.
    """
    seen: set[Path] = set()
    while True:
        info = path.lstat()
        if not stat.S_ISLNK(info.st_mode):
            if directory:
                return path if stat.S_ISDIR(info.st_mode) else None
            return path if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 else None
        if path in seen or len(seen) >= 40:
            return None
        seen.add(path)
        target = path.readlink()
        # Leading '..' components backtrack only over our already checked
        # parent. Never normalize an uninspected intermediate directory away.
        parent = path.parent
        parts = list(target.parts)
        while parts and parts[0] == "..":
            parent = parent.parent
            parts.pop(0)
        target = parent.joinpath(*parts)
        if ".." in target.parts or not eligible(target):
            return None
        if directory and is_private_catalog_directory(target.name):
            return None
        if not directory and not target.name.endswith(".yaml"):
            return None
        try:
            require_public_catalog_path(target.parent, directory=True)
        except ValueError:
            return None
        path = target


def meta_subdirectories(root: Path) -> Iterator[tuple[str, Path]]:
    """Select categories/eras before constructing or probing their child paths."""
    root = root.absolute()
    if _public_directory(root):

        def sibling(candidate: Path) -> bool:
            return candidate.parent == root

        for child in sorted(root.iterdir()):
            if is_private_catalog_directory(child.name):
                continue
            try:
                source = _member_source(child, directory=True, eligible=sibling)
            except FileNotFoundError:
                continue
            if source is not None:
                yield child.name, source


def _search_directories(root: Path, recursive: bool) -> Iterator[Path]:
    yield root
    if recursive:
        # Match the pinned Python 3.12 rglob order for first-match detail lookups.
        for parent, children, _ in root.walk(follow_symlinks=False):
            children[:] = [name for name in children if not is_private_catalog_directory(name)]
            yield from (parent / name for name in children)


def meta_yaml_files(
    root: Path,
    *,
    recursive: bool = False,
    stem: str | None = None,
    collections: Collection[Path] | None = None,
) -> Iterator[tuple[Path, Path]]:
    root = root.absolute()
    if not _public_directory(root):
        return
    selected = (root,) if collections is None else collections

    def eligible(candidate: Path) -> bool:
        return (
            any(directory in candidate.parents for directory in selected)
            if recursive
            else candidate.parent in selected
        )

    for directory in _search_directories(root, recursive):
        for member in directory.glob("*.yaml"):
            if not member.name.endswith(".yaml") or (stem is not None and member.stem != stem):
                continue
            try:
                source = _member_source(member, directory=False, eligible=eligible)
            except FileNotFoundError:
                continue
            except OSError:
                # Never invent a list row, or silently change the winning detail.
                if stem is not None:
                    raise
                continue
            if source is not None:
                yield member, source


def meta_weapon_roots(data_dir: Path) -> list[Path]:
    catalog = data_dir.absolute()
    if not _public_directory(catalog):
        return []
    roots = [catalog / "weapons", *(era / "weapons" for _, era in meta_subdirectories(catalog / "eras"))]
    eligible = set(roots)
    selected = []
    for root in roots:
        try:
            source = _member_source(root, directory=True, eligible=eligible.__contains__)
        except FileNotFoundError:
            continue
        if source is not None:
            selected.append(source)
    return selected


def read_meta_yaml(path: Path) -> object:
    import yaml

    require_public_catalog_path(path, directory=False)
    content, _ = _read_regular_file(path, display_path=path.name, require_single_link=True)
    return yaml.safe_load(content.decode("utf-8"))
