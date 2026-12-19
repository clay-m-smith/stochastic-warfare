"""Focused Phase 115 proofs for typed runtime loadout bindings."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
from pydantic import ValidationError
import pytest

from stochastic_warfare.combat.ammunition import (
    AmmoDefinition,
    AmmoLoader,
    WeaponCategory,
    WeaponDefinition,
    WeaponLoader,
)
from stochastic_warfare.core.era import EraConfig, get_era_config
from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.detection.sensors import (
    SensorDefinition,
    SensorLoader,
    SensorType,
)
from stochastic_warfare.detection.signatures import SignatureDomain
from stochastic_warfare.entities.base import Unit
from stochastic_warfare.entities.equipment import (
    EquipmentCategory,
    EquipmentItem,
)
from stochastic_warfare.entities.loader import (
    EquipmentEntry,
    SensorPolicy,
    UnitDefinition,
    UnitLoader,
)
from stochastic_warfare.simulation.equipment_mappings import (
    EQUIPMENT_MAPPING_RECORDS,
    EQUIPMENT_MAPPING_REGISTRY,
)
from stochastic_warfare.simulation.loadouts import (
    EquipmentMappingError,
    EquipmentMappingRegistry,
    ReferenceKind,
    ResolutionDisposition,
    RuntimeLoadoutBuilder,
    RuntimeLoadouts,
    SensorAttachmentMapping,
    SensorModeledRole,
    SensorNonRuntimeMapping,
    SensorTargetingClass,
    WeaponAttachmentMapping,
    WeaponModeledRole,
    WeaponNonRuntimeMapping,
    WeaponStandoffClass,
    WeaponStoreMapping,
    allowed_shooter_domains_for_sensor_role,
    compatible_sensor_roles_for_weapon_role,
    required_domains_for_sensor_role,
    required_domains_for_weapon_role,
    sensor_targeting_class,
    weapon_standoff_class,
)
from stochastic_warfare.simulation.scenario_loader import ScenarioLoader
from stochastic_warfare.simulation.tactical_targeting import (
    fire_control_attachment_directs_weapon,
)


def _duplicate_binding_builder() -> tuple[RuntimeLoadoutBuilder, Unit]:
    weapon = WeaponDefinition(
        weapon_id="direct-gun",
        display_name="Direct gun",
        category="CANNON",
        caliber_mm=20.0,
        max_range_m=1_000.0,
        effective_range_m=800.0,
        rate_of_fire_rpm=10.0,
        magazine_capacity=5,
        compatible_ammo=["direct-round"],
        target_domains=["GROUND"],
    )
    ammunition = AmmoDefinition(
        ammo_id="direct-round",
        display_name="Direct round",
        ammo_type="HE",
    )
    sensor = SensorDefinition(
        sensor_id="ground-sight",
        sensor_type="VISUAL",
        display_name="Ground sight",
        max_range_m=900.0,
        detection_threshold=1.0,
        fov_deg=30.0,
        detects_domain=["VISUAL"],
        target_domains=["GROUND"],
    )

    weapon_loader = WeaponLoader(Path("."))
    ammunition_loader = AmmoLoader(Path("."))
    sensor_loader = SensorLoader(Path("."))
    weapon_loader._definitions[weapon.weapon_id] = weapon
    ammunition_loader._definitions[ammunition.ammo_id] = ammunition
    sensor_loader._definitions[sensor.sensor_id] = sensor

    definition = UnitDefinition(
        unit_type="duplicate-bindings",
        domain="ground",
        ground_type="LIGHT_INFANTRY",
        display_name="Duplicate bindings",
        max_speed=1.0,
        crew=[],
        equipment=[
            EquipmentEntry(name="Twin Gun", category="WEAPON", mount_id="left_gun"),
            EquipmentEntry(
                name="Shared Sight",
                category="SENSOR",
                director_id="left_sight",
                directed_mount_ids=["left_gun"],
            ),
            EquipmentEntry(name="Twin Gun", category="WEAPON", mount_id="right_gun"),
            EquipmentEntry(
                name="Shared Sight",
                category="SENSOR",
                director_id="right_sight",
                directed_mount_ids=["right_gun"],
            ),
        ],
        sensor_policy=SensorPolicy.REQUIRED,
    )
    unit = Unit(
        entity_id="duplicate-unit",
        position=Position(0.0, 0.0),
        unit_type=definition.unit_type,
        equipment=[
            EquipmentItem(
                equipment_id=f"duplicate-equipment-{index}",
                name=entry.name,
                category=EquipmentCategory[entry.category],
            )
            for index, entry in enumerate(definition.equipment)
        ],
    )
    registry = EquipmentMappingRegistry(
        (
            WeaponAttachmentMapping(
                equipment_name="Twin Gun",
                weapon_id=weapon.weapon_id,
                expected_weapon_category=WeaponCategory.CANNON,
                modeled_role=WeaponModeledRole.GROUND_DIRECT_FIRE,
                required_target_domains=(Domain.GROUND,),
            ),
            SensorAttachmentMapping(
                equipment_name="Shared Sight",
                sensor_id=sensor.sensor_id,
                expected_sensor_type=SensorType.VISUAL,
                expected_signature_domain=SignatureDomain.VISUAL,
                modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT,
                compatible_weapon_roles=(WeaponModeledRole.GROUND_DIRECT_FIRE,),
                required_target_domains=required_domains_for_sensor_role(
                    SensorModeledRole.GROUND_VISUAL_SIGHT,
                ),
            ),
        )
    )
    builder = RuntimeLoadoutBuilder(
        weapon_loader=weapon_loader,
        ammo_loader=ammunition_loader,
        sensor_loader=sensor_loader,
        unit_definitions={definition.unit_type: definition},
        era_config=EraConfig(),
        assignment_overrides=(),
        reachable_unit_types=(definition.unit_type,),
        registry=registry,
    )
    return builder, unit


def test_targeting_policies_are_total_and_fail_closed() -> None:
    assert len(WeaponModeledRole) == 35
    assert len(SensorModeledRole) == 38
    assert {weapon_standoff_class(role) for role in WeaponModeledRole} == set(WeaponStandoffClass)
    assert {sensor_targeting_class(role) for role in SensorModeledRole} == set(SensorTargetingClass)

    for role in WeaponModeledRole:
        compatible = compatible_sensor_roles_for_weapon_role(role)
        assert isinstance(compatible, tuple)
        assert len(compatible) == len(set(compatible))
        if weapon_standoff_class(role) is WeaponStandoffClass.UNSUPPORTED:
            assert compatible == ()

    for role in SensorModeledRole:
        shooter_domains = allowed_shooter_domains_for_sensor_role(role)
        assert shooter_domains
        assert len(shooter_domains) == len(set(shooter_domains))

    with pytest.raises(EquipmentMappingError, match="WeaponModeledRole"):
        weapon_standoff_class("ground_direct_fire")  # type: ignore[arg-type]
    with pytest.raises(EquipmentMappingError, match="SensorModeledRole"):
        sensor_targeting_class("visual_observation")  # type: ignore[arg-type]


def test_targeting_policy_oracle_is_exact_and_cartesian() -> None:
    organic_roles = frozenset(
        {
            WeaponModeledRole.GROUND_DIRECT_FIRE,
            WeaponModeledRole.ASSAULT_RIFLE,
            WeaponModeledRole.MUZZLE_LOADING_MUSKET,
            WeaponModeledRole.BOLT_ACTION_RIFLE,
            WeaponModeledRole.SEMI_AUTOMATIC_RIFLE,
            WeaponModeledRole.SNIPER_RIFLE,
            WeaponModeledRole.ANTI_MATERIEL_RIFLE,
            WeaponModeledRole.SUBMACHINE_GUN,
            WeaponModeledRole.LIGHT_MACHINE_GUN,
            WeaponModeledRole.GENERAL_PURPOSE_MACHINE_GUN,
            WeaponModeledRole.HEAVY_MACHINE_GUN,
            WeaponModeledRole.INDIVIDUAL_GRENADE_LAUNCHER,
            WeaponModeledRole.AUTOMATIC_GRENADE_LAUNCHER,
            WeaponModeledRole.ANCIENT_PROJECTILE,
            WeaponModeledRole.ANTI_ARMOR,
            WeaponModeledRole.INCENDIARY_PROJECTOR,
        }
    )
    unsupported_roles = frozenset(
        {
            WeaponModeledRole.FIELD_ARTILLERY,
            WeaponModeledRole.MORTAR_FIRE,
            WeaponModeledRole.ROCKET_ARTILLERY,
            WeaponModeledRole.HAND_GRENADE,
            WeaponModeledRole.MELEE,
            WeaponModeledRole.BOMB_DELIVERY,
            WeaponModeledRole.TORPEDO,
            WeaponModeledRole.ANTI_SUBMARINE,
        }
    )
    director_roles = frozenset(
        {
            WeaponModeledRole.AIR_DEFENSE_GUN,
            WeaponModeledRole.NAVAL_GUNFIRE,
            WeaponModeledRole.NAVAL_AIR_DEFENSE_GUN,
            WeaponModeledRole.AIR_DEFENSE_MISSILE,
            WeaponModeledRole.AIR_TO_AIR_MISSILE,
            WeaponModeledRole.AIR_TO_GROUND_MISSILE,
            WeaponModeledRole.ANTI_SHIP_MISSILE,
            WeaponModeledRole.MULTI_ROLE_VLS,
            WeaponModeledRole.AIRCRAFT_GUN,
            WeaponModeledRole.CLOSE_IN_DEFENSE,
            WeaponModeledRole.DIRECTED_ENERGY,
        }
    )
    assert organic_roles | unsupported_roles | director_roles == set(
        WeaponModeledRole,
    )
    assert not (
        organic_roles & unsupported_roles or organic_roles & director_roles or unsupported_roles & director_roles
    )
    for role in organic_roles:
        assert weapon_standoff_class(role) is (WeaponStandoffClass.ORGANIC_DIRECT_AIM)
    for role in director_roles:
        assert weapon_standoff_class(role) is (WeaponStandoffClass.COMPATIBLE_DIRECTOR_REQUIRED)
    for role in unsupported_roles:
        assert weapon_standoff_class(role) is WeaponStandoffClass.UNSUPPORTED

    local_fire_control_roles = frozenset(
        {
            SensorModeledRole.THERMAL_TARGETING,
            SensorModeledRole.AIRBORNE_FIRE_CONTROL_RADAR,
            SensorModeledRole.AIRBORNE_GROUND_FIRE_CONTROL_RADAR,
            SensorModeledRole.AIRBORNE_MULTI_DOMAIN_FIRE_CONTROL_RADAR,
            SensorModeledRole.FIRE_CONTROL_RADAR,
            SensorModeledRole.GROUND_AIR_DEFENSE_FIRE_CONTROL_RADAR,
            SensorModeledRole.NAVAL_FIRE_CONTROL_RADAR,
            SensorModeledRole.NAVAL_AIR_DEFENSE_FIRE_CONTROL_RADAR,
            SensorModeledRole.GROUND_VISUAL_SIGHT,
            SensorModeledRole.GROUND_AIR_DEFENSE_OPTICAL_SIGHT,
            SensorModeledRole.AIRBORNE_VISUAL_SIGHT,
            SensorModeledRole.AIRBORNE_GROUND_VISUAL_TARGETING,
            SensorModeledRole.AIRBORNE_GROUND_BOMBSIGHT,
            SensorModeledRole.NAVAL_VISUAL_DIRECTOR,
            SensorModeledRole.NAVAL_AIR_DEFENSE_OPTICAL_DIRECTOR,
            SensorModeledRole.GROUND_NIGHT_SIGHT,
            SensorModeledRole.GROUND_ACTIVE_IR_SIGHT,
            SensorModeledRole.GROUND_THERMAL_TARGETING,
            SensorModeledRole.AIRBORNE_GROUND_THERMAL_TARGETING,
        }
    )
    assert set(SensorModeledRole) - local_fire_control_roles == {
        role for role in SensorModeledRole if sensor_targeting_class(role) is SensorTargetingClass.CONTACT_SEARCH_ONLY
    }
    for role in local_fire_control_roles:
        assert sensor_targeting_class(role) is (SensorTargetingClass.LOCAL_FIRE_CONTROL)

    organic_sensors = (
        SensorModeledRole.THERMAL_TARGETING,
        SensorModeledRole.FIRE_CONTROL_RADAR,
        SensorModeledRole.GROUND_VISUAL_SIGHT,
        SensorModeledRole.GROUND_NIGHT_SIGHT,
        SensorModeledRole.GROUND_ACTIVE_IR_SIGHT,
        SensorModeledRole.GROUND_THERMAL_TARGETING,
    )
    ground_air_defense_sensors = (
        SensorModeledRole.GROUND_AIR_DEFENSE_OPTICAL_SIGHT,
        SensorModeledRole.GROUND_AIR_DEFENSE_FIRE_CONTROL_RADAR,
        SensorModeledRole.FIRE_CONTROL_RADAR,
    )
    naval_gun_sensors = (
        SensorModeledRole.NAVAL_VISUAL_DIRECTOR,
        SensorModeledRole.NAVAL_FIRE_CONTROL_RADAR,
    )
    naval_air_defense_sensors = (
        SensorModeledRole.NAVAL_AIR_DEFENSE_OPTICAL_DIRECTOR,
        SensorModeledRole.NAVAL_AIR_DEFENSE_FIRE_CONTROL_RADAR,
        SensorModeledRole.NAVAL_FIRE_CONTROL_RADAR,
    )
    air_to_air_sensors = (
        SensorModeledRole.AIRBORNE_VISUAL_SIGHT,
        SensorModeledRole.AIRBORNE_FIRE_CONTROL_RADAR,
        SensorModeledRole.AIRBORNE_MULTI_DOMAIN_FIRE_CONTROL_RADAR,
    )
    air_to_ground_sensors = (
        SensorModeledRole.AIRBORNE_GROUND_VISUAL_TARGETING,
        SensorModeledRole.AIRBORNE_GROUND_THERMAL_TARGETING,
        SensorModeledRole.AIRBORNE_GROUND_FIRE_CONTROL_RADAR,
        SensorModeledRole.AIRBORNE_MULTI_DOMAIN_FIRE_CONTROL_RADAR,
    )
    aircraft_gun_sensors = (
        *air_to_air_sensors,
        SensorModeledRole.AIRBORNE_GROUND_VISUAL_TARGETING,
        SensorModeledRole.AIRBORNE_GROUND_THERMAL_TARGETING,
        SensorModeledRole.AIRBORNE_GROUND_FIRE_CONTROL_RADAR,
    )
    expected_compatibility = {
        **{role: organic_sensors for role in organic_roles},
        **{role: () for role in unsupported_roles},
        WeaponModeledRole.AIR_DEFENSE_GUN: ground_air_defense_sensors,
        WeaponModeledRole.NAVAL_GUNFIRE: naval_gun_sensors,
        WeaponModeledRole.NAVAL_AIR_DEFENSE_GUN: naval_air_defense_sensors,
        WeaponModeledRole.AIR_DEFENSE_MISSILE: ground_air_defense_sensors,
        WeaponModeledRole.AIR_TO_AIR_MISSILE: air_to_air_sensors,
        WeaponModeledRole.AIR_TO_GROUND_MISSILE: air_to_ground_sensors,
        WeaponModeledRole.ANTI_SHIP_MISSILE: (
            SensorModeledRole.NAVAL_FIRE_CONTROL_RADAR,
            SensorModeledRole.AIRBORNE_MULTI_DOMAIN_FIRE_CONTROL_RADAR,
            SensorModeledRole.FIRE_CONTROL_RADAR,
        ),
        WeaponModeledRole.MULTI_ROLE_VLS: (
            SensorModeledRole.FIRE_CONTROL_RADAR,
            SensorModeledRole.GROUND_AIR_DEFENSE_FIRE_CONTROL_RADAR,
            SensorModeledRole.NAVAL_FIRE_CONTROL_RADAR,
            SensorModeledRole.NAVAL_AIR_DEFENSE_FIRE_CONTROL_RADAR,
        ),
        WeaponModeledRole.AIRCRAFT_GUN: aircraft_gun_sensors,
        WeaponModeledRole.CLOSE_IN_DEFENSE: naval_air_defense_sensors,
        WeaponModeledRole.DIRECTED_ENERGY: (
            SensorModeledRole.FIRE_CONTROL_RADAR,
            SensorModeledRole.GROUND_AIR_DEFENSE_FIRE_CONTROL_RADAR,
            SensorModeledRole.NAVAL_FIRE_CONTROL_RADAR,
            SensorModeledRole.NAVAL_AIR_DEFENSE_FIRE_CONTROL_RADAR,
            SensorModeledRole.GROUND_AIR_DEFENSE_OPTICAL_SIGHT,
            SensorModeledRole.NAVAL_AIR_DEFENSE_OPTICAL_DIRECTOR,
        ),
    }
    assert set(expected_compatibility) == set(WeaponModeledRole)
    for weapon_role, sensor_roles in expected_compatibility.items():
        assert (
            compatible_sensor_roles_for_weapon_role(
                weapon_role,
            )
            == sensor_roles
        )
        for sensor_role in SensorModeledRole:
            assert (
                sensor_role
                in compatible_sensor_roles_for_weapon_role(
                    weapon_role,
                )
            ) is (sensor_role in sensor_roles)


def test_ww1_optics_have_exact_roles_bindings_and_source_provenance() -> None:
    expected = {
        "Field Binoculars": (
            SensorModeledRole.VISUAL_OBSERVATION,
            (),
            "history.army.mil",
        ),
        "Barr & Stroud Rangefinder": (
            SensorModeledRole.NAVAL_VISUAL_DIRECTOR,
            (WeaponModeledRole.NAVAL_GUNFIRE,),
            "dreadnoughtproject.org",
        ),
        "Zeiss Entfernungsmesser Rangefinder": (
            SensorModeledRole.NAVAL_VISUAL_DIRECTOR,
            (WeaponModeledRole.NAVAL_GUNFIRE,),
            "zeiss.de",
        ),
        "No. 7 Dial Sight": (
            SensorModeledRole.GROUND_VISUAL_SIGHT,
            (WeaponModeledRole.FIELD_ARTILLERY,),
            "collectionswa.net.au",
        ),
        "Panoramic Sight": (
            SensorModeledRole.GROUND_VISUAL_SIGHT,
            (WeaponModeledRole.FIELD_ARTILLERY,),
            "awm.gov.au",
        ),
    }

    for equipment_name, (role, compatible_roles, source_fragment) in expected.items():
        record = EQUIPMENT_MAPPING_REGISTRY.require(
            EquipmentCategory.SENSOR,
            equipment_name,
        )
        assert isinstance(record, SensorAttachmentMapping)
        assert record.sensor_id == "binoculars_ww1"
        assert record.modeled_role is role
        assert record.compatible_weapon_roles == compatible_roles
        assert record.modeled_max_range_m == pytest.approx(3_000.0)
        assert record.reference_kind is ReferenceKind.FUNCTIONAL_ANALOGUE
        assert record.source is not None
        assert source_fragment in record.source
        assert record.rationale is not None
        assert "not asserted as a source-measured historical value" in (record.rationale)


def test_mapping_bindings_reject_search_promotion_and_unrelated_roles() -> None:
    common = {
        "equipment_name": "Invalid sensor",
        "sensor_id": "sensor",
        "expected_sensor_type": SensorType.VISUAL,
        "expected_signature_domain": SignatureDomain.VISUAL,
        "required_target_domains": required_domains_for_sensor_role(
            SensorModeledRole.VISUAL_OBSERVATION,
        ),
    }
    with pytest.raises(EquipmentMappingError, match="Contact/search-only"):
        SensorAttachmentMapping(
            **common,
            modeled_role=SensorModeledRole.VISUAL_OBSERVATION,
            compatible_weapon_roles=(WeaponModeledRole.GROUND_DIRECT_FIRE,),
        )

    with pytest.raises(EquipmentMappingError, match="cannot bind"):
        SensorAttachmentMapping(
            equipment_name="Invalid director",
            sensor_id="sensor",
            expected_sensor_type=SensorType.VISUAL,
            expected_signature_domain=SignatureDomain.VISUAL,
            modeled_role=SensorModeledRole.NAVAL_VISUAL_DIRECTOR,
            compatible_weapon_roles=(WeaponModeledRole.ASSAULT_RIFLE,),
            required_target_domains=required_domains_for_sensor_role(
                SensorModeledRole.NAVAL_VISUAL_DIRECTOR,
            ),
        )


def test_mapping_fire_control_bindings_share_a_target_domain() -> None:
    attachment_records = tuple(
        record for record in EQUIPMENT_MAPPING_RECORDS if isinstance(record, SensorAttachmentMapping)
    )
    assert attachment_records

    for record in attachment_records:
        sensor_domains = set(
            required_domains_for_sensor_role(
                record.modeled_role,
            )
        )
        for weapon_role in record.compatible_weapon_roles:
            assert sensor_domains & set(
                required_domains_for_weapon_role(
                    weapon_role,
                )
            ), (
                record.equipment_name,
                record.modeled_role,
                weapon_role,
            )

    for equipment_name in ("AN/APG-73 Radar", "AN/APG-79 AESA Radar"):
        record = EQUIPMENT_MAPPING_REGISTRY.require(
            EquipmentCategory.SENSOR,
            equipment_name,
        )
        assert isinstance(record, SensorAttachmentMapping)
        assert Domain.NAVAL in record.required_target_domains
        assert WeaponModeledRole.ANTI_SHIP_MISSILE in record.compatible_weapon_roles


def test_builder_resolves_duplicate_names_by_exact_source_identity() -> None:
    builder, unit = _duplicate_binding_builder()
    loadouts = builder.build((unit,))

    weapons = loadouts.unit_weapons[unit.entity_id]
    sensors = loadouts.unit_sensor_attachments[unit.entity_id]
    projection = loadouts.unit_sensors[unit.entity_id]

    assert tuple(item.source_equipment_index for item in weapons) == (0, 2)
    assert tuple(item.mount_id for item in weapons) == ("left_gun", "right_gun")
    assert tuple(item.source_equipment_index for item in sensors) == (1, 3)
    assert tuple(item.director_id for item in sensors) == ("left_sight", "right_sight")
    assert all(item.modeled_role is WeaponModeledRole.GROUND_DIRECT_FIRE for item in weapons)
    assert all(item.modeled_role is SensorModeledRole.GROUND_VISUAL_SIGHT for item in sensors)
    assert sensors[0].directed_mount_ids == ("left_gun",)
    assert sensors[0].compatible_weapon_source_indexes == (0,)
    assert sensors[0].directed_weapon_source_indexes == (0,)
    assert sensors[1].directed_mount_ids == ("right_gun",)
    assert sensors[1].compatible_weapon_source_indexes == (2,)
    assert sensors[1].directed_weapon_source_indexes == (2,)
    assert sensors[0].directs_weapon(weapons[0]) is True
    assert sensors[0].directs_weapon(weapons[1]) is False
    assert sensors[1].directs_weapon(weapons[0]) is False
    assert sensors[1].directs_weapon(weapons[1]) is True
    assert all(item.source_equipment is unit.equipment[item.source_equipment_index] for item in (*weapons, *sensors))
    assert len({id(item.weapon) for item in weapons}) == 2
    assert len({id(item.sensor) for item in sensors}) == 2
    assert len(projection) == len(sensors)
    assert all(projected is attachment.sensor for projected, attachment in zip(projection, sensors, strict=True))


def test_runtime_loadouts_rejects_forged_resolved_source_indexes() -> None:
    builder, unit = _duplicate_binding_builder()
    loadouts = builder.build((unit,))
    exact = loadouts.unit_sensor_attachments[unit.entity_id]

    with pytest.raises(ValueError, match="cardinality must match directed_mount_ids"):
        replace(exact[0], compatible_weapon_source_indexes=(0, 2))

    forged_wrong_index = (
        replace(exact[0], compatible_weapon_source_indexes=(2,)),
        exact[1],
    )
    with pytest.raises(ValueError, match=r"declares resolved weapon indexes"):
        RuntimeLoadouts(
            unit_weapons=loadouts.unit_weapons,
            unit_sensor_attachments={unit.entity_id: forged_wrong_index},
            equipment_resolutions=loadouts.equipment_resolutions,
        )

    forged_mounts = (
        replace(exact[0], directed_mount_ids=("right_gun",)),
        exact[1],
    )
    with pytest.raises(ValueError, match=r"declares resolved weapon indexes"):
        RuntimeLoadouts(
            unit_weapons=loadouts.unit_weapons,
            unit_sensor_attachments={unit.entity_id: forged_mounts},
            equipment_resolutions=loadouts.equipment_resolutions,
        )


def test_runtime_loadouts_rejects_reordered_weapon_attachments() -> None:
    builder, unit = _duplicate_binding_builder()
    loadouts = builder.build((unit,))
    reversed_weapons = tuple(reversed(loadouts.unit_weapons[unit.entity_id]))
    assert len(reversed_weapons) > 1

    with pytest.raises(ValueError, match="canonical range/source/ID order"):
        RuntimeLoadouts(
            unit_weapons={unit.entity_id: reversed_weapons},
            unit_sensor_attachments=loadouts.unit_sensor_attachments,
            equipment_resolutions=loadouts.equipment_resolutions,
        )


def test_runtime_loadouts_rejects_reordered_equipment_resolutions() -> None:
    builder, unit = _duplicate_binding_builder()
    loadouts = builder.build((unit,))
    reversed_resolutions = tuple(
        reversed(loadouts.equipment_resolutions[unit.entity_id]),
    )
    assert len(reversed_resolutions) > 1

    with pytest.raises(ValueError, match="retain source equipment order"):
        RuntimeLoadouts(
            unit_weapons=loadouts.unit_weapons,
            unit_sensor_attachments=loadouts.unit_sensor_attachments,
            equipment_resolutions={unit.entity_id: reversed_resolutions},
        )


def test_runtime_loadouts_rejects_dangling_attachment_resolution() -> None:
    builder, unit = _duplicate_binding_builder()
    loadouts = builder.build((unit,))
    sensors = loadouts.unit_sensor_attachments[unit.entity_id]
    assert len(sensors) > 1

    with pytest.raises(ValueError, match="has no exact live attachment"):
        RuntimeLoadouts(
            unit_weapons=loadouts.unit_weapons,
            unit_sensor_attachments={unit.entity_id: sensors[:-1]},
            equipment_resolutions=loadouts.equipment_resolutions,
        )


def test_equipment_resolution_rejects_forged_source_category() -> None:
    builder, unit = _duplicate_binding_builder()
    resolution = builder.build((unit,)).equipment_resolutions[unit.entity_id][0]

    with pytest.raises(ValueError, match="match the exact source equipment"):
        replace(resolution, category=EquipmentCategory.SENSOR)


@pytest.mark.parametrize("binding", ("weapon", "sensor", "resolution"))
def test_loadout_bindings_reject_boolean_source_indexes(binding: str) -> None:
    builder, unit = _duplicate_binding_builder()
    loadouts = builder.build((unit,))
    value = {
        "weapon": loadouts.unit_weapons[unit.entity_id][0],
        "sensor": loadouts.unit_sensor_attachments[unit.entity_id][0],
        "resolution": loadouts.equipment_resolutions[unit.entity_id][0],
    }[binding]

    with pytest.raises(ValueError, match="non-negative non-bool integer"):
        replace(value, source_equipment_index=True)


def test_store_resolution_rejects_boolean_attachment_index() -> None:
    builder, unit = _duplicate_binding_builder()
    resolution = builder.build((unit,)).equipment_resolutions[unit.entity_id][0]

    with pytest.raises(ValueError, match="non-negative non-bool integer"):
        replace(
            resolution,
            disposition=ResolutionDisposition.STORE,
            modeled_role=None,
            target_id="direct-round",
            attached_to_equipment_index=True,
            attached_to_target_id=resolution.target_id,
            source_system_count=None,
            target_system_count=None,
            runtime_system_multiplier=None,
        )


def _synthetic_topology_builder(
    *,
    equipment: list[EquipmentEntry],
    weapons: tuple[WeaponDefinition, ...] = (),
    ammunition: tuple[AmmoDefinition, ...] = (),
    sensors: tuple[SensorDefinition, ...] = (),
    records: tuple[object, ...] = (),
    unit_domain: str = "ground",
) -> tuple[RuntimeLoadoutBuilder, Unit]:
    weapon_loader = WeaponLoader(Path("."))
    ammo_loader = AmmoLoader(Path("."))
    sensor_loader = SensorLoader(Path("."))
    for weapon in weapons:
        weapon_loader._definitions[weapon.weapon_id] = weapon
    for ammo in ammunition:
        ammo_loader._definitions[ammo.ammo_id] = ammo
    for sensor in sensors:
        sensor_loader._definitions[sensor.sensor_id] = sensor

    unit_kwargs: dict[str, object] = {
        "unit_type": "topology-unit",
        "domain": unit_domain,
        "display_name": "Topology unit",
        "max_speed": 1.0,
        "crew": [],
        "equipment": equipment,
        "sensor_policy": SensorPolicy.REQUIRED,
    }
    if unit_domain == "ground":
        unit_kwargs["ground_type"] = "LIGHT_INFANTRY"
    elif unit_domain == "naval":
        unit_kwargs["naval_type"] = "DESTROYER"
    elif unit_domain == "aerial":
        unit_kwargs["aerial_type"] = "FIGHTER"
    definition = UnitDefinition(**unit_kwargs)
    unit = Unit(
        entity_id="topology-unit-1",
        position=Position(0.0, 0.0),
        unit_type=definition.unit_type,
        equipment=[
            EquipmentItem(
                equipment_id=f"topology-eq-{idx}",
                name=entry.name,
                category=EquipmentCategory[entry.category],
            )
            for idx, entry in enumerate(definition.equipment)
        ],
    )
    builder = RuntimeLoadoutBuilder(
        weapon_loader=weapon_loader,
        ammo_loader=ammo_loader,
        sensor_loader=sensor_loader,
        unit_definitions={definition.unit_type: definition},
        era_config=EraConfig(),
        assignment_overrides=(),
        reachable_unit_types=(definition.unit_type,),
        registry=EquipmentMappingRegistry(records),  # type: ignore[arg-type]
    )
    return builder, unit


def test_equipment_entry_and_unit_definition_reject_malformed_mount_director_topology() -> None:
    with pytest.raises(ValidationError, match="must match"):
        EquipmentEntry(name="Gun", category="WEAPON", mount_id="Invalid-Mount!")
    with pytest.raises(ValidationError, match="must match"):
        EquipmentEntry(
            name="Sight",
            category="SENSOR",
            director_id="Bad Sight",
            directed_mount_ids=[],
            director_binding_reason="Non-directing sight.",
        )
    with pytest.raises(ValidationError, match="only valid for WEAPON"):
        EquipmentEntry(name="Sight", category="SENSOR", mount_id="wrong_cat")
    with pytest.raises(ValidationError, match="only valid for SENSOR"):
        EquipmentEntry(
            name="Gun",
            category="WEAPON",
            director_id="wrong_dir",
            directed_mount_ids=[],
            director_binding_reason="Invalid weapon director.",
        )
    with pytest.raises(ValidationError, match="must be declared together"):
        EquipmentEntry(name="Sight", category="SENSOR", director_id="orphan_dir")
    with pytest.raises(ValidationError, match="must be declared together"):
        EquipmentEntry(
            name="Sight",
            category="SENSOR",
            directed_mount_ids=["gun_a"],
        )
    with pytest.raises(ValidationError, match="empty directed_mount_ids requires"):
        EquipmentEntry(
            name="Sight",
            category="SENSOR",
            director_id="empty_dir",
            directed_mount_ids=[],
        )
    with pytest.raises(ValidationError, match="only valid when directed_mount_ids is empty"):
        EquipmentEntry(
            name="Sight",
            category="SENSOR",
            director_id="bound_dir",
            directed_mount_ids=["gun_a"],
            director_binding_reason="Should not be set.",
        )
    with pytest.raises(ValidationError, match="duplicate mount_id"):
        EquipmentEntry(
            name="Sight",
            category="SENSOR",
            director_id="dup_ref",
            directed_mount_ids=["gun_a", "gun_a"],
        )

    base_unit = dict(
        unit_type="bad-topology",
        domain="ground",
        ground_type="LIGHT_INFANTRY",
        display_name="Bad topology",
        max_speed=1.0,
        crew=[],
        sensor_policy=SensorPolicy.REQUIRED,
    )
    with pytest.raises(ValidationError, match="duplicate mount_id"):
        UnitDefinition(
            **base_unit,
            equipment=[
                EquipmentEntry(name="Gun A", category="WEAPON", mount_id="dup_mount"),
                EquipmentEntry(name="Gun B", category="WEAPON", mount_id="dup_mount"),
                EquipmentEntry(name="Optic", category="SENSOR"),
            ],
        )
    with pytest.raises(ValidationError, match="duplicate director_id"):
        UnitDefinition(
            **base_unit,
            equipment=[
                EquipmentEntry(name="Gun", category="WEAPON", mount_id="gun_a"),
                EquipmentEntry(
                    name="Sight A",
                    category="SENSOR",
                    director_id="dup_dir",
                    directed_mount_ids=["gun_a"],
                ),
                EquipmentEntry(
                    name="Sight B",
                    category="SENSOR",
                    director_id="dup_dir",
                    directed_mount_ids=["gun_a"],
                ),
            ],
        )
    with pytest.raises(ValidationError, match="namespaces collide"):
        UnitDefinition(
            **base_unit,
            equipment=[
                EquipmentEntry(name="Gun", category="WEAPON", mount_id="shared_id"),
                EquipmentEntry(
                    name="Sight",
                    category="SENSOR",
                    director_id="shared_id",
                    directed_mount_ids=["shared_id"],
                ),
            ],
        )
    with pytest.raises(ValidationError, match="unknown mount_id 'missing_mount'"):
        UnitDefinition(
            **base_unit,
            equipment=[
                EquipmentEntry(name="Gun", category="WEAPON", mount_id="gun_a"),
                EquipmentEntry(
                    name="Sight",
                    category="SENSOR",
                    director_id="sight_a",
                    directed_mount_ids=["missing_mount"],
                ),
            ],
        )


def test_builder_preflight_rejects_missing_or_mismatched_mount_director_bindings() -> None:
    ground_gun = WeaponDefinition(
        weapon_id="direct-gun",
        display_name="Direct gun",
        category="CANNON",
        caliber_mm=20.0,
        max_range_m=1_000.0,
        effective_range_m=800.0,
        rate_of_fire_rpm=10.0,
        magazine_capacity=5,
        compatible_ammo=["direct-round"],
        target_domains=["GROUND"],
    )
    aa_gun = WeaponDefinition(
        weapon_id="aa-gun",
        display_name="AA gun",
        category="CANNON",
        caliber_mm=30.0,
        max_range_m=2_000.0,
        effective_range_m=1_500.0,
        rate_of_fire_rpm=100.0,
        magazine_capacity=50,
        compatible_ammo=["direct-round"],
        target_domains=["AERIAL"],
    )
    ammo = AmmoDefinition(
        ammo_id="direct-round",
        display_name="Direct round",
        ammo_type="HE",
    )
    fc_sensor = SensorDefinition(
        sensor_id="ground-sight",
        sensor_type="VISUAL",
        display_name="Ground sight",
        max_range_m=900.0,
        detection_threshold=1.0,
        fov_deg=30.0,
        detects_domain=["VISUAL"],
        target_domains=["GROUND"],
    )
    search_sensor = SensorDefinition(
        sensor_id="search-optic",
        sensor_type="VISUAL",
        display_name="Search optic",
        max_range_m=2_000.0,
        detection_threshold=1.0,
        fov_deg=90.0,
        detects_domain=["VISUAL"],
        target_domains=[
            domain.name
            for domain in required_domains_for_sensor_role(
                SensorModeledRole.VISUAL_OBSERVATION,
            )
        ],
    )
    records = (
        WeaponAttachmentMapping(
            equipment_name="Direct Gun",
            weapon_id="direct-gun",
            expected_weapon_category=WeaponCategory.CANNON,
            modeled_role=WeaponModeledRole.GROUND_DIRECT_FIRE,
            required_target_domains=(Domain.GROUND,),
        ),
        WeaponAttachmentMapping(
            equipment_name="AA Gun",
            weapon_id="aa-gun",
            expected_weapon_category=WeaponCategory.CANNON,
            modeled_role=WeaponModeledRole.AIR_DEFENSE_GUN,
            required_target_domains=(Domain.AERIAL,),
        ),
        WeaponStoreMapping(
            equipment_name="Ammo Crate",
            ammo_id="direct-round",
            compatible_weapon_ids=("direct-gun",),
            rationale="Synthetic store.",
        ),
        WeaponNonRuntimeMapping(
            equipment_name="Smoke Discharger",
            reason="Synthetic non-runtime weapon.",
        ),
        SensorAttachmentMapping(
            equipment_name="Ground Sight",
            sensor_id="ground-sight",
            expected_sensor_type=SensorType.VISUAL,
            expected_signature_domain=SignatureDomain.VISUAL,
            modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT,
            compatible_weapon_roles=(WeaponModeledRole.GROUND_DIRECT_FIRE,),
            required_target_domains=required_domains_for_sensor_role(
                SensorModeledRole.GROUND_VISUAL_SIGHT,
            ),
        ),
        SensorAttachmentMapping(
            equipment_name="Search Optic",
            sensor_id="search-optic",
            expected_sensor_type=SensorType.VISUAL,
            expected_signature_domain=SignatureDomain.VISUAL,
            modeled_role=SensorModeledRole.VISUAL_OBSERVATION,
            compatible_weapon_roles=(),
            required_target_domains=required_domains_for_sensor_role(
                SensorModeledRole.VISUAL_OBSERVATION,
            ),
        ),
        SensorNonRuntimeMapping(
            equipment_name="Radio Receiver",
            reason="Synthetic non-runtime sensor.",
        ),
    )
    common = dict(
        weapons=(ground_gun, aa_gun),
        ammunition=(ammo,),
        sensors=(fc_sensor, search_sensor),
        records=records,
    )

    # 1. LOCAL_FIRE_CONTROL sensor missing director_id / directed_mount_ids
    with pytest.raises(EquipmentMappingError, match="requires explicit authored director_id"):
        _synthetic_topology_builder(
            equipment=[
                EquipmentEntry(name="Direct Gun", category="WEAPON", mount_id="main_gun"),
                EquipmentEntry(name="Ground Sight", category="SENSOR"),
            ],
            **common,
        )

    # 2. Live weapon missing mount_id on unit carrying a LOCAL_FIRE_CONTROL sensor
    with pytest.raises(EquipmentMappingError, match="requires an explicit mount_id"):
        _synthetic_topology_builder(
            equipment=[
                EquipmentEntry(name="Direct Gun", category="WEAPON"),
                EquipmentEntry(
                    name="Ground Sight",
                    category="SENSOR",
                    director_id="sight_main",
                    directed_mount_ids=[],
                    director_binding_reason="No weapon mount bound.",
                ),
            ],
            **common,
        )

    # 3. Store weapon declaring mount_id rejected
    with pytest.raises(EquipmentMappingError, match="carried store cannot declare weapon mount_id"):
        _synthetic_topology_builder(
            equipment=[
                EquipmentEntry(name="Direct Gun", category="WEAPON", mount_id="main_gun"),
                EquipmentEntry(name="Ammo Crate", category="WEAPON", mount_id="crate_mount"),
                EquipmentEntry(
                    name="Ground Sight",
                    category="SENSOR",
                    director_id="sight_main",
                    directed_mount_ids=["main_gun"],
                ),
            ],
            **common,
        )

    # 4. Non-runtime weapon declaring mount_id rejected
    with pytest.raises(
        EquipmentMappingError,
        match="non-runtime weapon equipment cannot declare mount_id",
    ):
        _synthetic_topology_builder(
            equipment=[
                EquipmentEntry(name="Smoke Discharger", category="WEAPON", mount_id="smoke_mount"),
                EquipmentEntry(name="Search Optic", category="SENSOR"),
            ],
            **common,
        )

    # 5. Contact/search-only sensor declaring director_id rejected
    with pytest.raises(
        EquipmentMappingError,
        match="contact/search-only sensor role .* cannot declare fire-control director topology",
    ):
        _synthetic_topology_builder(
            equipment=[
                EquipmentEntry(name="Direct Gun", category="WEAPON", mount_id="main_gun"),
                EquipmentEntry(
                    name="Search Optic",
                    category="SENSOR",
                    director_id="bad_search_dir",
                    directed_mount_ids=["main_gun"],
                ),
            ],
            **common,
        )

    # 6. Non-runtime sensor declaring director_id rejected
    with pytest.raises(
        EquipmentMappingError,
        match="non-runtime sensor equipment cannot declare fire-control director topology",
    ):
        _synthetic_topology_builder(
            equipment=[
                EquipmentEntry(name="Direct Gun", category="WEAPON", mount_id="main_gun"),
                EquipmentEntry(name="Search Optic", category="SENSOR"),
                EquipmentEntry(
                    name="Radio Receiver",
                    category="SENSOR",
                    director_id="bad_nr_dir",
                    directed_mount_ids=[],
                    director_binding_reason="Invalid.",
                ),
            ],
            **common,
        )

    # 7. Role-incompatible mount binding rejected
    with pytest.raises(EquipmentMappingError, match="cannot direct mount 'aa_mount'"):
        _synthetic_topology_builder(
            equipment=[
                EquipmentEntry(name="AA Gun", category="WEAPON", mount_id="aa_mount"),
                EquipmentEntry(
                    name="Ground Sight",
                    category="SENSOR",
                    director_id="ground_dir",
                    directed_mount_ids=["aa_mount"],
                ),
            ],
            **common,
        )

    # 8. Target-domain-disjoint mount binding rejected even when weapon role is compatible
    naval_musket = WeaponDefinition(
        weapon_id="naval-musket",
        display_name="Naval boarding musket",
        category="RIFLE",
        caliber_mm=17.5,
        max_range_m=200.0,
        effective_range_m=100.0,
        rate_of_fire_rpm=3.0,
        magazine_capacity=1,
        compatible_ammo=["direct-round"],
        target_domains=["NAVAL"],
    )
    with pytest.raises(EquipmentMappingError, match="shares no target domain with mount"):
        _synthetic_topology_builder(
            unit_domain="ground",
            equipment=[
                EquipmentEntry(name="Boarding Musket", category="WEAPON", mount_id="naval_musket_mount"),
                EquipmentEntry(
                    name="Ground Sight",
                    category="SENSOR",
                    director_id="ground_sight_dir",
                    directed_mount_ids=["naval_musket_mount"],
                ),
            ],
            weapons=(naval_musket,),
            ammunition=(ammo,),
            sensors=(fc_sensor,),
            records=(
                WeaponAttachmentMapping(
                    equipment_name="Boarding Musket",
                    weapon_id="naval-musket",
                    expected_weapon_category=WeaponCategory.RIFLE,
                    modeled_role=WeaponModeledRole.MUZZLE_LOADING_MUSKET,
                    required_target_domains=(Domain.NAVAL,),
                ),
                SensorAttachmentMapping(
                    equipment_name="Ground Sight",
                    sensor_id="ground-sight",
                    expected_sensor_type=SensorType.VISUAL,
                    expected_signature_domain=SignatureDomain.VISUAL,
                    modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT,
                    compatible_weapon_roles=(WeaponModeledRole.MUZZLE_LOADING_MUSKET,),
                    required_target_domains=required_domains_for_sensor_role(
                        SensorModeledRole.GROUND_VISUAL_SIGHT,
                    ),
                ),
            ),
        )

    # 9. Explicitly non-directing LOCAL_FIRE_CONTROL sensor with reason succeeds cleanly
    builder, unit = _synthetic_topology_builder(
        equipment=[
            EquipmentEntry(name="Direct Gun", category="WEAPON", mount_id="main_gun"),
            EquipmentEntry(
                name="Ground Sight",
                category="SENSOR",
                director_id="handheld_viewer",
                directed_mount_ids=[],
                director_binding_reason="Handheld recon viewer does not direct mounted gun.",
            ),
        ],
        **common,
    )
    loadouts = builder.build((unit,))
    sensor = loadouts.unit_sensor_attachments[unit.entity_id][0]
    weapon = loadouts.unit_weapons[unit.entity_id][0]
    assert sensor.director_id == "handheld_viewer"
    assert sensor.directed_mount_ids == ()
    assert sensor.directed_weapon_source_indexes == ()
    assert sensor.director_binding_reason == "Handheld recon viewer does not direct mounted gun."
    assert sensor.directs_weapon(weapon) is False
    assert (
        fire_control_attachment_directs_weapon(
            sensor_attachment=sensor,
            weapon_attachment=weapon,
            shooter_domain=Domain.GROUND,
            target_domain=Domain.GROUND,
        )
        is False
    )


def test_mount_director_resolution_is_invariant_to_equipment_list_order() -> None:
    """Reordering equipment entries never infers bindings from names or list positions."""
    gun = WeaponDefinition(
        weapon_id="direct-gun",
        display_name="Direct gun",
        category="CANNON",
        caliber_mm=20.0,
        max_range_m=1_000.0,
        effective_range_m=800.0,
        rate_of_fire_rpm=10.0,
        magazine_capacity=5,
        compatible_ammo=["direct-round"],
        target_domains=["GROUND"],
    )
    ammo = AmmoDefinition(ammo_id="direct-round", display_name="Direct round", ammo_type="HE")
    sight = SensorDefinition(
        sensor_id="ground-sight",
        sensor_type="VISUAL",
        display_name="Ground sight",
        max_range_m=900.0,
        detection_threshold=1.0,
        fov_deg=30.0,
        detects_domain=["VISUAL"],
        target_domains=["GROUND"],
    )
    records = (
        WeaponAttachmentMapping(
            equipment_name="Twin Gun",
            weapon_id="direct-gun",
            expected_weapon_category=WeaponCategory.CANNON,
            modeled_role=WeaponModeledRole.GROUND_DIRECT_FIRE,
            required_target_domains=(Domain.GROUND,),
        ),
        SensorAttachmentMapping(
            equipment_name="Shared Sight",
            sensor_id="ground-sight",
            expected_sensor_type=SensorType.VISUAL,
            expected_signature_domain=SignatureDomain.VISUAL,
            modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT,
            compatible_weapon_roles=(WeaponModeledRole.GROUND_DIRECT_FIRE,),
            required_target_domains=required_domains_for_sensor_role(
                SensorModeledRole.GROUND_VISUAL_SIGHT,
            ),
        ),
    )
    reordered = [
        EquipmentEntry(
            name="Shared Sight",
            category="SENSOR",
            director_id="right_sight",
            directed_mount_ids=["right_gun"],
        ),
        EquipmentEntry(name="Twin Gun", category="WEAPON", mount_id="left_gun"),
        EquipmentEntry(
            name="Shared Sight",
            category="SENSOR",
            director_id="left_sight",
            directed_mount_ids=["left_gun"],
        ),
        EquipmentEntry(name="Twin Gun", category="WEAPON", mount_id="right_gun"),
    ]
    builder, unit = _synthetic_topology_builder(
        equipment=reordered,
        weapons=(gun,),
        ammunition=(ammo,),
        sensors=(sight,),
        records=records,
    )
    loadouts = builder.build((unit,))
    weapons_by_mount = {w.mount_id: w for w in loadouts.unit_weapons[unit.entity_id]}
    sensors_by_dir = {s.director_id: s for s in loadouts.unit_sensor_attachments[unit.entity_id]}

    assert weapons_by_mount["left_gun"].source_equipment_index == 1
    assert weapons_by_mount["right_gun"].source_equipment_index == 3
    assert sensors_by_dir["right_sight"].directed_weapon_source_indexes == (3,)
    assert sensors_by_dir["left_sight"].directed_weapon_source_indexes == (1,)
    assert (
        fire_control_attachment_directs_weapon(
            sensor_attachment=sensors_by_dir["right_sight"],
            weapon_attachment=weapons_by_mount["right_gun"],
            shooter_domain=Domain.GROUND,
            target_domain=Domain.GROUND,
        )
        is True
    )
    assert (
        fire_control_attachment_directs_weapon(
            sensor_attachment=sensors_by_dir["right_sight"],
            weapon_attachment=weapons_by_mount["left_gun"],
            shooter_domain=Domain.GROUND,
            target_domain=Domain.GROUND,
        )
        is False
    )
    assert (
        fire_control_attachment_directs_weapon(
            sensor_attachment=sensors_by_dir["left_sight"],
            weapon_attachment=weapons_by_mount["left_gun"],
            shooter_domain=Domain.GROUND,
            target_domain=Domain.GROUND,
        )
        is True
    )
    assert (
        fire_control_attachment_directs_weapon(
            sensor_attachment=sensors_by_dir["left_sight"],
            weapon_attachment=weapons_by_mount["right_gun"],
            shooter_domain=Domain.GROUND,
            target_domain=Domain.GROUND,
        )
        is False
    )
    # Disjoint target domain is also rejected even for an authored binding
    assert (
        fire_control_attachment_directs_weapon(
            sensor_attachment=sensors_by_dir["left_sight"],
            weapon_attachment=weapons_by_mount["left_gun"],
            shooter_domain=Domain.GROUND,
            target_domain=Domain.AERIAL,
        )
        is False
    )


def test_production_catalog_mount_director_topology_is_complete_and_isolated() -> None:
    """Verify every era in data/ resolves authored mount/director topology cleanly."""
    data_dir = Path("data")
    era_dirs: list[tuple[str, Path]] = [("modern", data_dir)]
    for era_path in sorted((data_dir / "eras").iterdir()):
        if era_path.is_dir():
            era_dirs.append((era_path.name, era_path))

    total_fc_units = 0
    resolved_by_era: dict[tuple[str, str], dict[str, tuple[str, ...]]] = {}

    for era_name, root in era_dirs:
        loaders = ScenarioLoader(data_dir)._create_loaders(era=era_name)
        unit_loader = UnitLoader(root / "units")
        unit_loader.load_all()

        definitions = {
            ut: unit_loader.get_definition(ut)
            for ut in unit_loader.available_types()
        }
        builder = RuntimeLoadoutBuilder(
            weapon_loader=loaders["weapon_loader"],
            ammo_loader=loaders["ammo_loader"],
            sensor_loader=loaders["sensor_loader"],
            unit_definitions=definitions,
            era_config=get_era_config(era_name),
            assignment_overrides=(),
            reachable_unit_types=tuple(sorted(definitions)),
            registry=EQUIPMENT_MAPPING_REGISTRY,
        )
        rng = np.random.default_rng(129)
        units = tuple(
            unit_loader.create_unit(
                ut,
                entity_id=f"{era_name}-{ut}",
                side="blue",
                position=Position(0.0, 0.0),
                rng=rng,
            )
            for ut in sorted(definitions)
        )
        loadouts = builder.build(units)
        for unit in units:
            fc_sensors = [
                attachment
                for attachment in loadouts.unit_sensor_attachments[unit.entity_id]
                if sensor_targeting_class(attachment.modeled_role)
                is SensorTargetingClass.LOCAL_FIRE_CONTROL
            ]
            if not fc_sensors:
                continue
            total_fc_units += 1
            for weapon in loadouts.unit_weapons[unit.entity_id]:
                assert weapon.mount_id is not None, (era_name, unit.unit_type, weapon.weapon_id)
            director_map: dict[str, tuple[str, ...]] = {}
            for attachment in fc_sensors:
                assert attachment.director_id is not None
                if not attachment.directed_mount_ids:
                    assert attachment.director_binding_reason is not None
                director_map[attachment.director_id] = attachment.directed_mount_ids
            resolved_by_era[(era_name, unit.unit_type)] = director_map

    assert total_fc_units == 78
    assert resolved_by_era[("modern", "type42_destroyer")] == {
        "type909_fc_radar": ("sam_sea_dart",),
    }
    assert resolved_by_era[("modern", "type22_frigate")] == {
        "type910_fc_radar": ("sam_sea_wolf",),
    }
    assert resolved_by_era[("modern", "ddg51")] == {
        "spy1d_aegis_radar": ("main_gun_5in", "vls_mk41"),
    }
    assert resolved_by_era[("modern", "idf_saar5")] == {
        "elm2221_stgr_radar": ("sam_barak1_vls",),
    }
    assert resolved_by_era[("modern", "sovremenny")] == {
        "mr184m_lev_radar": ("main_gun_ak130",),
    }
    assert resolved_by_era[("modern", "sea_harrier")] == {
        "blue_fox_radar": ("aam_aim9l", "gun_aden_30mm"),
    }
    assert resolved_by_era[("modern", "super_etendard")] == {
        "agave_radar": ("ashm_am39_exocet", "gun_defa553_30mm"),
    }
    assert resolved_by_era[("modern", "m1a1")] == {
        "gps_tis_gunner_sight": ("main_gun_120mm",),
    }
    assert resolved_by_era[("modern", "m3a2_bradley")] == {
        "isu_gunner_sight": ("atgm_tow2_launcher", "main_autocannon_25mm"),
    }
    assert resolved_by_era[("modern", "iowa_bb")] == {
        "mk38_gfcs": ("main_battery_16in",),
        "mk37_gfcs": ("secondary_battery_5in",),
    }
    assert resolved_by_era[("ww2", "iowa_bb")] == {
        "mk38_optical_director": ("main_battery_16in",),
        "mk13_fc_radar": ("main_battery_16in",),
    }
    assert resolved_by_era[("ww2", "shokaku_cv")] == {
        "type94_ha_director": ("heavy_aa_127mm",),
    }
    assert resolved_by_era[("modern", "us_m2a3_bradley")] == {
        "ibas_gunner_sight": ("atgm_tow2_launcher", "main_autocannon_25mm"),
        "civ_commander_sight": ("main_autocannon_25mm",),
    }
    assert resolved_by_era[("modern", "bmp2")] == {
        "sight_bpk2_42": ("main_autocannon_30mm",),
    }
    assert resolved_by_era[("modern", "idf_egoz_team")] == {
        "javelin_clu_sight": ("javelin_clu",),
        "mars_thermal_viewer": (),
    }
    assert resolved_by_era[("modern", "iraqi_mtlb")] == {
        "tnpo170a_driver_periscope": (),
    }
    assert resolved_by_era[("modern", "f15e")] == {
        "apg70_radar": ("aam_aim7m", "aam_aim9l", "agm_agm65", "gun_m61a1_20mm"),
        "aaq14_lantirn": ("agm_agm65",),
    }
    assert resolved_by_era[("ww2", "b17g")] == {
        "norden_m9b_bombsight": (),
    }
    assert resolved_by_era[("ww1", "iron_duke_bb")] == {
        "main_battery_rangefinder": ("main_battery_13_5in",),
    }
    assert resolved_by_era[("ww1", "invincible_bc")] == {
        "main_battery_rangefinder": ("main_battery_12in",),
    }
    assert resolved_by_era[("ww1", "konig_bb")] == {
        "main_battery_rangefinder": ("main_battery_305mm",),
    }
