"""Tests for meta/health endpoints."""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


async def test_health_endpoint(client):
    resp = await client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert "version" in data
    assert data["scenario_count"] >= 41
    assert data["unit_count"] >= 46


def _use_builtin_era_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the test a built-in-only registry without altering prior registrations."""
    from stochastic_warfare.core import era

    builtins = {member.value: era._ERA_REGISTRY[member.value] for member in era.Era}
    monkeypatch.setattr(era, "_ERA_REGISTRY", builtins)


async def test_eras_endpoint(client, monkeypatch):
    from stochastic_warfare.core.era import get_era_config

    _use_builtin_era_registry(monkeypatch)
    resp = await client.get("/api/meta/eras")
    assert resp.status_code == 200
    data = resp.json()
    assert [(e["name"], e["value"]) for e in data] == [
        ("MODERN", "modern"),
        ("WW2", "ww2"),
        ("WW1", "ww1"),
        ("NAPOLEONIC", "napoleonic"),
        ("ANCIENT_MEDIEVAL", "ancient_medieval"),
    ]
    for e in data:
        assert e["disabled_modules"] == sorted(get_era_config(e["value"]).disabled_modules)


async def test_eras_list_registered_ids(client, monkeypatch):
    from stochastic_warfare.core import era

    async def catalog():
        response = await client.get("/api/meta/eras")
        assert response.status_code == 200
        return response.json()

    original = await catalog()
    with monkeypatch.context() as scoped:
        _use_builtin_era_registry(scoped)
        baseline = await catalog()
        config = era.EraConfig(era=era.Era.WW1)
        era.register_era_config("Archive-Z", config)
        era.register_era_config("ARCHIVE-A", config)
        archive_a = {"name": "archive-a", "value": "archive-a", "disabled_modules": []}
        archive_z = {"name": "archive-z", "value": "archive-z", "disabled_modules": []}
        assert await catalog() == [*baseline, archive_a, archive_z]

        replacement = era.EraConfig(era=era.Era.WW1, disabled_modules={"space", "gps"})
        era.register_era_config("ARCHIVE-Z", replacement)
        assert await catalog() == [
            *baseline, archive_a, {**archive_z, "disabled_modules": ["gps", "space"]},
        ]
    assert await catalog() == original


async def test_eras_have_disabled_modules(client):
    resp = await client.get("/api/meta/eras")
    data = resp.json()
    modern = next(e for e in data if e["name"] == "MODERN")
    assert modern["disabled_modules"] == []

    ww2 = next(e for e in data if e["name"] == "WW2")
    assert len(ww2["disabled_modules"]) > 0
    assert "space" in ww2["disabled_modules"]


async def test_doctrines_endpoint(client):
    resp = await client.get("/api/meta/doctrines")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 21
    for d in data:
        assert "name" in d
        assert "category" in d


async def test_terrain_types_endpoint(client):
    resp = await client.get("/api/meta/terrain-types")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list)
    assert "OPEN" in data
    assert "URBAN_DENSE" in data
    assert "DESERT_SAND" in data
    assert len(data) >= 10


async def test_health_version_matches_package(client):
    from api import __version__

    resp = await client.get("/api/health")
    data = resp.json()
    assert data["version"] == __version__


async def test_doctrines_have_categories(client):
    resp = await client.get("/api/meta/doctrines")
    data = resp.json()
    categories = {d["category"] for d in data}
    assert len(categories) >= 2


# ---------------------------------------------------------------------------
# Phase 92: Schools, Commanders, Weapons metadata
# ---------------------------------------------------------------------------


async def test_schools_endpoint(client):
    resp = await client.get("/api/meta/schools")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 9
    ids = {s["school_id"] for s in data}
    assert "maneuverist" in ids
    assert "clausewitzian" in ids
    assert "sun_tzu" in ids
    for s in data:
        assert s["display_name"]
        assert s["description"]
        assert isinstance(s["ooda_multiplier"], float)


async def test_commanders_endpoint(client):
    resp = await client.get("/api/meta/commanders")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 10
    ids = {c["profile_id"] for c in data}
    assert "aggressive_armor" in ids
    assert "balanced_default" in ids
    for c in data:
        assert c["display_name"]
        assert isinstance(c["traits"], dict)
        if c["profile_id"] == "aggressive_armor":
            assert "aggression" in c["traits"]
            assert c["traits"]["aggression"] == pytest.approx(0.85)


async def test_weapons_endpoint(client):
    resp = await client.get("/api/meta/weapons")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 40
    ids = {w["weapon_id"] for w in data}
    assert "m256_smoothbore" in ids or any("m256" in wid for wid in ids)
    for w in data:
        assert w["weapon_id"]
        assert isinstance(w["max_range_m"], float)


async def test_weapon_detail(client):
    # Find a known weapon first
    resp = await client.get("/api/meta/weapons")
    data = resp.json()
    assert len(data) > 0
    first_id = data[0]["weapon_id"]

    resp2 = await client.get(f"/api/meta/weapons/{first_id}")
    assert resp2.status_code == 200
    detail = resp2.json()
    assert detail["weapon_id"] == first_id
    assert isinstance(detail["definition"], dict)
    assert len(detail["definition"]) > 0


async def test_weapon_detail_not_found(client):
    resp = await client.get("/api/meta/weapons/nonexistent_weapon_xyz")
    assert resp.status_code == 404


async def test_space_catalog_endpoint_exposes_real_constellations_and_asat_weapons(client):
    resp = await client.get("/api/meta/space-catalog")
    assert resp.status_code == 200
    data = resp.json()
    constellations = {c["constellation_id"]: c for c in data["constellations"]}
    assert [c["constellation_id"] for c in data["constellations"]] == sorted(constellations)
    assert "gps_navstar" in constellations
    assert "glonass" in constellations
    assert "worldview3_reference_optical" in constellations
    assert constellations["gps_navstar"]["side"] == "blue"
    assert constellations["gps_navstar"]["supports_imint_fusion"] is False
    assert constellations["glonass"]["side"] == "red"
    assert constellations["worldview3_reference_optical"]["supports_imint_fusion"] is True
    assert constellations["worldview3_reference_optical"]["satellite_ids"] == [
        "worldview3_reference_optical_p0_s0",
    ]
    assert constellations["worldview3_reference_optical"]["min_altitude_km"] > 500.0

    weapons = {w["weapon_id"]: w for w in data["asat_weapons"]}
    assert [w["weapon_id"] for w in data["asat_weapons"]] == sorted(weapons)
    assert weapons["sm3_block_iia"]["production_supported"] is True
    assert weapons["nudol_asat"]["production_supported"] is True
    assert weapons["ground_laser_dazzle"]["production_supported"] is False
