"""Scenario and unit discovery helpers.

Scans both ``data/scenarios/`` and ``data/eras/*/scenarios/`` for scenario
YAML files.  Also scans ``data/units/`` and ``data/eras/*/units/`` for unit
definitions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
import stat
from typing import Any

from fastapi import HTTPException

from api.public_scenario_source import InvalidScenarioSource, admit_public_scenario
from stochastic_warfare.catalog_ownership import is_private_catalog_directory, iter_public_catalog_yaml
from stochastic_warfare.scenario_names import validate_scenario_name


@dataclass(frozen=True)
class _Source:
    path: Path  # lexical catalog identity, including ordinary public aliases
    target: Path  # checked target used for the file read
    collection: Path
    era: str | None


@dataclass
class _Scan:
    root: tuple[Path, Path]  # selected spelling and checked target
    files: dict[_Source, tuple[bytes, dict[str, Any] | None]]
    rows: list[dict[str, Any]]


@dataclass
class _ScanCache:
    """Independent scenario and unit snapshots; never cache discovery failures."""

    scenarios: _Scan | None = None
    units: _Scan | None = None


_cache = _ScanCache()


def invalidate_cache() -> None:
    """Reset scan cache. Used by tests."""
    global _cache
    _cache = _ScanCache()


class CatalogDiscoveryUnavailable(HTTPException):
    """An API count/list cannot truthfully describe the public catalog."""

    def __init__(self) -> None:
        super().__init__(status_code=503, detail="Catalog discovery unavailable.")


class _PrivateTarget(Exception):
    """Neither the lexical entry nor any alias target may enter local state."""


def _follow(parent: Path, parts: tuple[str, ...], depth: int = 0) -> tuple[Path, int]:
    """Resolve one component at a time, checking names *before* target I/O.

    Resolving a whole path first would already probe descendants of a reserved
    directory. ``parent`` is a previously checked directory (or filesystem root).
    """
    mode = stat.S_IFDIR
    for part in parts:
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError
        if is_private_catalog_directory(part):
            raise _PrivateTarget
        if part == "..":
            parent = parent.parent
            continue
        path = parent / part
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            if depth >= 40:
                raise CatalogDiscoveryUnavailable()
            link = path.readlink()
            absolute = link.is_absolute()
            try:
                path, mode = _follow(
                    Path(link.anchor) if absolute else parent,
                    link.parts[1:] if absolute else link.parts,
                    depth + 1,
                )
            except FileNotFoundError:
                # A broken public alias is not an absent optional directory.
                raise CatalogDiscoveryUnavailable() from None
        parent = path
    return parent, mode


@dataclass(frozen=True)
class _Entry:
    path: Path
    target: Path
    mode: int

    def child(self, name: str) -> _Entry | None:
        try:
            target, mode = _follow(self.target, (name,))
        except (FileNotFoundError, _PrivateTarget):
            return None
        except OSError:
            # Membership is unknown; this is not a known but unreadable row.
            raise CatalogDiscoveryUnavailable() from None
        return _Entry(self.path / name, target, mode)

    def names(self) -> list[str]:
        try:
            return sorted(entry.name for entry in self.target.iterdir())
        except OSError:
            raise CatalogDiscoveryUnavailable() from None

    def directory(self, name: str, *, required: bool = False) -> _Entry | None:
        child = self.child(name)
        if (child is None and required) or (child is not None and not stat.S_ISDIR(child.mode)):
            raise CatalogDiscoveryUnavailable()
        return child


def _public_root(data_dir: Path) -> _Entry:
    absolute = data_dir.absolute()
    try:
        target, mode = _follow(Path(absolute.anchor), absolute.parts[1:])
    except (_PrivateTarget, OSError):
        raise CatalogDiscoveryUnavailable() from None
    if not stat.S_ISDIR(mode):
        raise CatalogDiscoveryUnavailable()
    return _Entry(data_dir, target, mode)


def _collections(root: _Entry, kind: str) -> Iterator[tuple[_Entry, str | None]]:
    base = root.directory(kind, required=kind == "scenarios")
    if base is not None:
        yield base, None
    eras = root.directory("eras")
    if eras is not None:
        for name in eras.names():
            era = eras.child(name)
            if era is not None and stat.S_ISDIR(era.mode):
                collection = era.directory(kind)
                if collection is not None:
                    yield collection, name


def _candidate(collection: _Entry, name: str) -> _Entry | None:
    row = collection.child(name)
    if row is None or not stat.S_ISDIR(row.mode):
        return None
    return row.child("scenario.yaml")


def _find_scenario(name: str, data_dir: Path) -> _Entry:
    name = validate_scenario_name(name)
    for collection, _ in _collections(_public_root(data_dir), "scenarios"):
        source = _candidate(collection, name)
        if source is not None:
            return source
    raise FileNotFoundError(f"Scenario '{name}' not found")


def resolve_scenario(name: str, data_dir: Path) -> Path:
    """Return the lexical identity of the first matching public scenario."""
    return _find_scenario(name, data_dir).path


def read_public_scenario(name: str, data_dir: Path) -> tuple[Path, dict[str, Any]]:
    """Read the checked file target, preserving its lexical claim-ledger identity."""
    source = _find_scenario(name, data_dir)
    if not stat.S_ISREG(source.mode):
        raise OSError("Not a regular scenario file.")
    return source.path, admit_public_scenario(source.target.read_bytes())


def _scenario_sources(root: _Entry) -> Iterator[_Source]:
    seen: set[str] = set()
    for collection, era in _collections(root, "scenarios"):
        for name in collection.names():
            if name in seen:
                continue
            try:
                validate_scenario_name(name)
            except ValueError:
                continue
            file = _candidate(collection, name)
            if file is not None:
                # An identified winner shadows lower entries even if unreadable.
                seen.add(name)
                if stat.S_ISREG(file.mode):
                    yield _Source(file.path, file.target, collection.path, era)


def _unit_sources(root: _Entry) -> Iterator[_Source]:
    for collection, era in _collections(root, "units"):
        try:
            files = sorted(iter_public_catalog_yaml(collection.target))
        except (OSError, ValueError):
            raise CatalogDiscoveryUnavailable() from None
        for target in files:
            path = collection.path / target.relative_to(collection.target)
            yield _Source(path, target, collection.path, era)


def _scan(
    root: _Entry,
    previous: _Scan | None,
    sources: Iterator[_Source],
    build: Callable[[_Source, bytes], dict[str, Any] | None],
) -> _Scan:
    identity = (root.path.absolute(), root.target)
    old_files = previous.files if previous is not None and previous.root == identity else {}
    files: dict[_Source, tuple[bytes, dict[str, Any] | None]] = {}
    for source in sources:
        try:
            payload = source.target.read_bytes()
        except OSError:
            continue
        cached = old_files.get(source)
        files[source] = cached if cached is not None and cached[0] == payload else (payload, build(source, payload))
    if previous is not None and previous.root == identity and files == previous.files:
        return previous
    return _Scan(identity, files, [row for _, row in files.values() if row is not None])


def _scenario_row(source: _Source, payload: bytes) -> dict[str, Any] | None:
    try:
        config = admit_public_scenario(payload)
    except InvalidScenarioSource:
        return None
    return {"name": source.path.parent.name, "path": str(source.path), "config": config}


def scan_scenarios(data_dir: Path) -> list[dict[str, Any]]:
    """List admitted public scenarios; keep an unchanged scan's list identity."""
    root = _public_root(data_dir)
    scan = _scan(root, _cache.scenarios, _scenario_sources(root), _scenario_row)
    _cache.scenarios = scan
    return scan.rows


def _unit_row(source: _Source, payload: bytes) -> dict[str, Any] | None:
    import yaml

    try:
        defn = yaml.safe_load(payload.decode("utf-8"))
        if not isinstance(defn, dict):
            return None
        return {
            "unit_type": defn.get("unit_type", source.path.stem),
            "display_name": defn.get("display_name", ""),
            "domain": defn.get("domain", ""),
            "category": source.path.parent.name if source.path.parent != source.collection else "",
            "era": source.era or "modern",
            "max_speed": defn.get("max_speed", 0),
            "crew_size": len(defn.get("crew", [])),
            "path": str(source.path),
        }
    except Exception:
        # Preserve the existing per-definition omission, not a discovery error.
        return None


def scan_units(data_dir: Path) -> list[dict[str, Any]]:
    """Enumerate the public unit sources before reusing their parsed rows."""
    root = _public_root(data_dir)
    scan = _scan(root, _cache.units, _unit_sources(root), _unit_row)
    _cache.units = scan
    return scan.rows
