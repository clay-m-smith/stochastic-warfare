"""Direct metadata handler checks; no application setup or database."""

import builtins
import io
import os
from pathlib import Path

from fastapi import HTTPException
import pytest

from api.config import ApiSettings
from api.routers import meta

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.mark.test_evidence("behavioral_oracle")
async def test_era_commander_choices_match_physical_catalog_and_fail_closed(tmp_path: Path, monkeypatch) -> None:
    import yaml
    from stochastic_warfare.core import era

    monkeypatch.setattr(era, "_ERA_REGISTRY", dict(era._ERA_REGISTRY))
    era.register_era_config("Archive_Year", era.EraConfig(era=era.Era.WW1))
    fields = dict(display_name="Registry clerk", description="", aggression=.5, caution=.5, flexibility=.5,
                  initiative=.5, experience=.5)
    base = tmp_path / "commander_profiles/base.yaml"
    local = tmp_path / "eras/ww1/commanders/records/local.yaml"
    for path, key in ((base, "Base_02"), (local, "Clerk_17")):
        path.parent.mkdir(parents=True)
        path.write_text(yaml.safe_dump({**fields, "profile_id": key, "school_id": "external" if path == local else None}))
    settings = ApiSettings.model_construct(data_dir=str(tmp_path))
    for name, ids in (("modern", ["Base_02"]), ("WW1", ["Base_02", "Clerk_17"]), ("archive_year", ["Base_02", "Clerk_17"])):
        rows = await meta.list_commanders(settings, name)
        assert [r.profile_id for r in rows] == ids
        assert all(r.display_name == "Registry clerk" and r.requires_school == (r.profile_id == "Clerk_17") for r in rows)
    for invalid in ("missing", " ww1 "):
        with pytest.raises(HTTPException) as error:
            await meta.list_commanders(settings, invalid)
        assert error.value.status_code == 400
    local.write_text(base.read_text())
    with pytest.raises(HTTPException) as conflict:
        await meta.list_commanders(settings, "ww1")
    assert conflict.value.status_code == 503


def _guard_catalog(
    patch: pytest.MonkeyPatch, root: Path, *, scans: set[Path], reads: set[Path], closed: set[Path],
) -> None:
    """Allowlist fixture traversal and opens; also refuse child probes below closed roots."""
    def guard(original, allowed):
        def checked(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                candidate = Path(path)
                if candidate.is_relative_to(root):
                    if closed.intersection(candidate.parents) or (allowed is not None and candidate not in allowed):
                        pytest.fail(f"unexpected {original.__name__} in catalog: {candidate.relative_to(root)}")
            return original(path, *args, **kwargs)
        return checked

    for module, name, allowed in (
        (os, "scandir", scans), (os, "listdir", scans), (builtins, "open", reads),
        (io, "open", reads), (os, "open", reads), (os, "stat", None), (os, "lstat", None),
    ):
        patch.setattr(module, name, guard(getattr(module, name), allowed))


async def test_public_members_depth_order_and_projections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "catalog"
    # Only ordinary, inert labels. The same stem in multiple roots checks detail precedence.
    records = {
        "doctrine/.note.replay-auth-extra/card.yaml": "name: Header",
        "doctrine/b/card.yaml": "name: Other",
        "doctrine/terrain_cache/card.yaml": "name: Cache label",
        "schools/.index.yaml": "display_name: Index",
        "schools/malformed.yaml": "label: [",
        "commander_profiles/card.yaml": "description: A label",
        "weapons/board/last.yaml": "label: Nested",
        "weapons/board/first.yaml": "label: Base",
        "weapons/last.yaml": "label: Last",
        "weapons/terrain_cache/index.yaml": "label: Index",
        "eras/.replay-audit/weapons/pages/first.yaml": "label: Second",
        "eras/terrain_cache/weapons/card.yaml": "label: Card",
        "eras/z/weapons/pages/notice.yaml": "label: Third",
    }
    outside_selection = {
        "doctrine/index.yaml", "doctrine/b/nested/omit.yaml", "schools/nested/omit.yaml",
        "commander_profiles/nested/omit.yaml", "weapons/board/text.yml",
    }
    for name in records.keys() | outside_selection:
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(records.get(name, "label: Omitted"), encoding="utf-8")
    closed = {root / name for name in (
        "doctrine/.sample.replay-auth", "eras/.sample.replay-audit",
        "weapons/board/.another.replay-audit",
    )}
    for path in closed:
        path.mkdir()
    reads = {root / name for name in records}
    scans = {ancestor for path in reads for ancestor in path.parents if ancestor.is_relative_to(root)}
    _guard_catalog(monkeypatch, root, scans=scans - {root}, reads=reads, closed=closed)
    settings = ApiSettings.model_construct(data_dir=str(root))

    assert await meta.list_doctrines(settings) == [
        {"name": "card", "category": ".note.replay-auth-extra", "display_name": "Header"},
        {"name": "card", "category": "b", "display_name": "Other"},
        {"name": "card", "category": "terrain_cache", "display_name": "Cache label"},
    ]
    schools = [entry.model_dump() for entry in await meta.list_schools(settings)]
    assert schools == [
        {"school_id": ".index", "display_name": "Index", "description": "", "ooda_multiplier": 1.0,
         "risk_tolerance": ""},
        {"school_id": "malformed", "display_name": "", "description": "", "ooda_multiplier": 1.0,
         "risk_tolerance": ""},
    ]
    assert [entry.model_dump() for entry in await meta.list_commanders(settings)] == [
        {"profile_id": "card", "display_name": "card", "description": "A label", "traits": {}},
    ]
    assert [entry.model_dump() for entry in await meta.list_weapons(settings)] == [
        {"weapon_id": stem, "display_name": stem, "category": parent, "max_range_m": 0.0, "caliber_mm": 0.0}
        for stem, parent in [("first", "board"), ("last", "board"), ("last", "weapons"),
                             ("index", "terrain_cache"), ("first", "pages"), ("card", "weapons"), ("notice", "pages")]
    ]
    reads.clear()
    reads.update({root / "weapons/board/first.yaml", root / "weapons/last.yaml", root / "eras/z/weapons/pages/notice.yaml"})
    for stem, label in [("first", "Base"), ("last", "Last"), ("notice", "Third")]:
        assert (await meta.get_weapon(stem, settings)).model_dump() == {"weapon_id": stem, "definition": {"label": label}}
    reads.clear()
    with pytest.raises(HTTPException) as missing:
        await meta.get_weapon("absent", settings)
    assert missing.value.status_code == 404


async def test_nonmembers_are_not_opened_or_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Links reference only neutral synthetic public inputs. No contents in private directories.
    root = tmp_path / "catalog"
    schools = root / "schools"
    schools.mkdir(parents=True)
    label = schools / "label.yaml"
    label.write_text("name: Label", encoding="utf-8")
    (schools / "copy.yaml").hardlink_to(label)
    (schools / "link.yaml").symlink_to(label)
    (schools / "directory.yaml").mkdir()
    (root / "commander_profiles").symlink_to(schools, target_is_directory=True)
    (root / "weapons").mkdir()
    (root / "weapons/other").symlink_to(schools, target_is_directory=True)
    reserved = root / ".sample.replay-auth"
    reserved.mkdir()
    closed = {reserved, root / "commander_profiles", root / "weapons/other"}
    _guard_catalog(monkeypatch, root, scans={schools, root / "weapons"}, reads=set(), closed=closed)
    settings = ApiSettings.model_construct(data_dir=str(root))
    assert await meta.list_schools(settings) == []
    assert await meta.list_commanders(settings) == []
    assert await meta.list_weapons(settings) == []

    # A reserved ancestor of the configured root is classified before a child probe.
    guarded = ApiSettings.model_construct(data_dir=str(reserved / "catalog"))
    assert await meta.list_doctrines(guarded) == []
    assert await meta.list_weapons(guarded) == []


async def test_aliases_keep_names_without_reading_outside_the_selection(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "catalog"
    public = [
        root / "doctrine/cards/page.yaml", root / "schools/page.yaml", root / "weapons/tabs/page.yaml",
        root / "eras/a/weapons/tag.yaml",
    ]
    for path in public:
        path.parent.mkdir(parents=True)
        path.write_text("label: Index", encoding="utf-8")
    (root / "doctrine/list").symlink_to("cards", target_is_directory=True)
    (root / "schools/copy.yaml").symlink_to("page.yaml")
    nested = root / "schools/appendix"
    nested.mkdir()
    (nested / "label.yaml").write_text("label: Appendix", encoding="utf-8")
    (root / "schools/appendix.yaml").symlink_to("appendix/label.yaml")
    (root / "weapons/heading.yaml").symlink_to("tabs/page.yaml")
    (root / "weapons/note.yaml").symlink_to("../eras/a/weapons/tag.yaml")
    (root / "weapons/folder").symlink_to("tabs", target_is_directory=True)
    (root / "eras/b").symlink_to("a", target_is_directory=True)
    (root / "eras/c").mkdir()
    (root / "eras/c/weapons").symlink_to("../../weapons", target_is_directory=True)
    scans = {p for member in public for p in member.parents if p != root and p.is_relative_to(root)}
    _guard_catalog(monkeypatch, root, scans=scans, reads=set(public), closed={root / "weapons/folder", nested})
    settings = ApiSettings.model_construct(data_dir=str(root))
    assert [(r["category"], r["name"]) for r in await meta.list_doctrines(settings)] == [
        ("cards", "page"), ("list", "page"),
    ]
    assert [r.school_id for r in await meta.list_schools(settings)] == ["copy", "page"]
    base = [("heading", "weapons"), ("note", "weapons"), ("page", "tabs")]
    assert [(r.weapon_id, r.category) for r in await meta.list_weapons(settings)] == [
        *base, ("tag", "weapons"), ("tag", "weapons"), *base,
    ]
    assert (await meta.get_weapon("heading", settings)).model_dump() == {
        "weapon_id": "heading", "definition": {"label": "Index"},
    }


async def test_detail_filters_names_before_stat_and_keeps_sibling_order(tmp_path: Path, monkeypatch) -> None:
    collection = tmp_path / "weapons"
    for name in ("west", "east"):
        directory = collection / name
        directory.mkdir(parents=True)
        (directory / "page.yaml").write_text(f"label: {name}", encoding="utf-8")
    other = collection / "unmeasured.yaml"
    other.touch()
    first = next(p.name for p in collection.iterdir() if p.is_dir())
    settings = ApiSettings.model_construct(data_dir=str(tmp_path))
    original = Path.lstat
    detail = True

    def checked(path: Path):
        if path == other:
            if detail:
                pytest.fail("detail inspected an unrelated YAML entry")
            raise PermissionError("unmeasured fixture entry")
        return original(path)

    monkeypatch.setattr(Path, "lstat", checked)
    assert (await meta.get_weapon("page", settings)).definition == {"label": first}
    detail = False
    assert [r.weapon_id for r in await meta.list_weapons(settings)] == ["page", "page"]
    with pytest.raises(PermissionError):
        await meta.get_weapon("unmeasured", settings)


@pytest.mark.test_evidence("behavioral_oracle")
async def test_space_catalog_enforces_public_admission_and_fails_closed(tmp_path: Path) -> None:
    import shutil

    # 1. Missing space catalog directory fails closed with 503.
    empty_settings = ApiSettings.model_construct(data_dir=str(tmp_path))
    with pytest.raises(HTTPException) as missing:
        await meta.list_space_catalog(empty_settings)
    assert missing.value.status_code == 503

    # 2. Valid public copy succeeds and preserves exact IDs/flags.
    real_space = Path("data/space")
    copied_root = tmp_path / "valid_data"
    shutil.copytree(real_space, copied_root / "space")
    valid_settings = ApiSettings.model_construct(data_dir=str(copied_root))
    catalog = await meta.list_space_catalog(valid_settings)
    assert any(c.constellation_id == "worldview3_reference_optical" and c.supports_imint_fusion for c in catalog.constellations)
    assert any(w.weapon_id == "sm3_block_iia" and w.production_supported for w in catalog.asat_weapons)

    # 3. Duplicate constellation_id fails closed with 503.
    dup_root = tmp_path / "dup_data"
    shutil.copytree(real_space, dup_root / "space")
    shutil.copyfile(
        dup_root / "space/constellations/gps_navstar.yaml",
        dup_root / "space/constellations/gps_navstar_copy.yaml",
    )
    with pytest.raises(HTTPException) as dup_exc:
        await meta.list_space_catalog(ApiSettings.model_construct(data_dir=str(dup_root)))
    assert dup_exc.value.status_code == 503

    # 4. Symlinked YAML member is rejected fail-closed with 503.
    sym_root = tmp_path / "sym_data"
    shutil.copytree(real_space, sym_root / "space")
    outside = tmp_path / "outside.yaml"
    outside.write_text((real_space / "constellations/gps_navstar.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (sym_root / "space/constellations/gps_navstar.yaml").unlink()
    (sym_root / "space/constellations/gps_navstar.yaml").symlink_to(outside)
    with pytest.raises(HTTPException) as sym_exc:
        await meta.list_space_catalog(ApiSettings.model_construct(data_dir=str(sym_root)))
    assert sym_exc.value.status_code == 503
