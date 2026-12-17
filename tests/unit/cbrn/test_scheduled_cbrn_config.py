"""Unit contract tests for Phase 124 / REM-037 typed CBRN schema, catalog, and physics."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from pydantic import ValidationError

from stochastic_warfare.cbrn.agents import AgentCategory
from stochastic_warfare.cbrn.casualties import CBRNCasualtyEngine
from stochastic_warfare.cbrn.catalog import CBRNCatalog
from stochastic_warfare.cbrn.config import CBRNScenarioConfig
from stochastic_warfare.cbrn.dispersal import DispersalEngine, StabilityClass
from stochastic_warfare.cbrn.nuclear import (
    NuclearEffectsEngine,
    apply_unit_cbrn_casualties,
    unit_effective_personnel_count,
)
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.personnel import (
    CrewMember,
    CrewRole,
    InjuryState,
    PersonnelManager,
    SkillLevel,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
TS = datetime(2024, 6, 15, 6, 0, tzinfo=timezone.utc)


def _valid_cbrn_dict() -> dict[str, Any]:
    return {
        "enable_cbrn": True,
        "auto_mopp_response": True,
        "default_mopp_level": 0,
        "delivery_assets": [
            {
                "asset_id": "chem_bty_1",
                "owner_side": "red",
                "owner_unit_id": "red_m109a6_0000",
                "source_equipment_index": 0,
                "weapon_id": "m284_155mm",
                "delivery_method": "artillery",
                "delivery_profile_id": "artillery_chemical_shell",
                "payload_kind": "chemical_biological_radiological",
                "allowed_agent_ids": ["sarin", "anthrax", "cs137"],
                "rounds_available": 6,
                "reload_time_s": 30.0,
            },
            {
                "asset_id": "nuke_bty_1",
                "owner_side": "red",
                "owner_unit_id": "red_m109a6_0000",
                "source_equipment_index": 0,
                "weapon_id": "m284_155mm",
                "delivery_method": "artillery",
                "payload_kind": "nuclear",
                "nuclear_weapon_id": "tactical_10kt",
                "rounds_available": 1,
                "reload_time_s": 120.0,
            },
        ],
        "scheduled_actions": [
            {
                "action_type": "agent_release",
                "action_id": "act_01_sarin",
                "asset_id": "chem_bty_1",
                "agent_id": "sarin",
                "target_position": [5000.0, 5000.0],
                "time_s": 10.0,
                "quantity_kg": 7.0,
                "rounds_required": 2,
                "authorization": {
                    "authorized": True,
                    "level": "theater_command",
                    "authority_id": "red_theater_cmd",
                    "order_reference": "OPORD-1",
                },
            },
            {
                "action_type": "nuclear_detonation",
                "action_id": "act_02_nuke",
                "asset_id": "nuke_bty_1",
                "nuclear_weapon_id": "tactical_10kt",
                "target_position": [5000.0, 5000.0],
                "time_s": 60.0,
                "yield_kt": 10.0,
                "airburst": False,
                "rounds_required": 1,
                "authorization": {
                    "authorized": True,
                    "level": "national_command_authority",
                    "authority_id": "red_nca",
                    "order_reference": "EAP-10KT",
                },
            },
        ],
    }


class TestCBRNScenarioConfigValidation:
    """Strict schema enforcement for CBRNScenarioConfig."""

    def test_valid_typed_schedule_parses(self) -> None:
        cfg = CBRNScenarioConfig.model_validate(_valid_cbrn_dict())
        assert cfg.enable_cbrn is True
        assert len(cfg.delivery_assets) == 2
        assert len(cfg.scheduled_actions) == 2
        assert cfg.scheduled_actions[0].action_type == "agent_release"
        assert cfg.scheduled_actions[1].action_type == "nuclear_detonation"

    @pytest.mark.parametrize(
        "legacy_key,value",
        [
            ("agent_releases", []),
            ("nuclear_detonations", []),
            ("threat_level", "chemical"),
            ("agent_types", ["nerve_persistent"]),
            ("detection_threshold", 0.1),
            ("mopp_level_default", 0),
            ("bogus_key", True),
        ],
    )
    def test_rejects_unknown_and_legacy_keys(self, legacy_key: str, value: Any) -> None:
        data = {"enable_cbrn": True, legacy_key: value}
        with pytest.raises(ValidationError):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_nuclear_without_nca_authorization(self) -> None:
        data = _valid_cbrn_dict()
        data["scheduled_actions"][1]["authorization"]["level"] = "theater_command"
        with pytest.raises(ValidationError, match="national_command_authority"):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_missing_authorization(self) -> None:
        data = _valid_cbrn_dict()
        del data["scheduled_actions"][0]["authorization"]
        with pytest.raises(ValidationError):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_noncanonical_action_order(self) -> None:
        data = _valid_cbrn_dict()
        data["scheduled_actions"] = list(reversed(data["scheduled_actions"]))
        with pytest.raises(ValidationError, match="strictly ordered"):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_duplicate_action_id(self) -> None:
        data = _valid_cbrn_dict()
        data["scheduled_actions"][1]["action_id"] = "act_01_sarin"
        with pytest.raises(ValidationError, match="duplicate"):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_unknown_asset_reference(self) -> None:
        data = _valid_cbrn_dict()
        data["scheduled_actions"][0]["asset_id"] = "nonexistent_asset"
        with pytest.raises(ValidationError, match="unknown delivery asset"):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_payload_kind_mismatch(self) -> None:
        data = _valid_cbrn_dict()
        data["scheduled_actions"][0]["asset_id"] = "nuke_bty_1"
        with pytest.raises(ValidationError, match="cannot use nuclear delivery asset"):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_unlisted_agent_on_asset(self) -> None:
        data = _valid_cbrn_dict()
        data["scheduled_actions"][0]["agent_id"] = "vx"
        with pytest.raises(ValidationError, match="not loaded on asset"):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_nuclear_rounds_required_not_one(self) -> None:
        data = _valid_cbrn_dict()
        data["delivery_assets"][1]["rounds_available"] = 2
        data["scheduled_actions"][1]["rounds_required"] = 2
        with pytest.raises(ValidationError, match="exactly 1"):
            CBRNScenarioConfig.model_validate(data)

    @pytest.mark.parametrize("bad_num", [float("nan"), float("inf"), float("-inf"), True, "10.0"])
    def test_rejects_nonfinite_and_aliased_numbers(self, bad_num: Any) -> None:
        data = _valid_cbrn_dict()
        data["scheduled_actions"][0]["quantity_kg"] = bad_num
        with pytest.raises(ValidationError):
            CBRNScenarioConfig.model_validate(data)

    def test_rejects_bare_cbrn_root_key_and_out_of_bounds_target(self) -> None:
        base: dict[str, Any] = {
            "name": "Root Check",
            "date": "2024-06-15T06:00:00Z",
            "duration_hours": 1.0,
            "terrain": {
                "width_m": 6000.0,
                "height_m": 6000.0,
                "cell_size_m": 100.0,
                "base_elevation_m": 0.0,
                "terrain_type": "flat_desert",
            },
            "sides": [
                {"side": "blue", "units": [{"unit_type": "us_rifle_squad", "count": 1}]},
                {"side": "red", "units": [{"unit_type": "m109a6", "count": 1}]},
            ],
        }
        with pytest.raises(ValidationError, match="bare 'cbrn'"):
            CampaignScenarioConfig.model_validate({**base, "cbrn": {"enable_cbrn": True}})

        bad_target = _valid_cbrn_dict()
        bad_target["scheduled_actions"][0]["target_position"] = [9999.0, 5000.0]
        with pytest.raises(ValidationError, match="outside terrain bounds"):
            CampaignScenarioConfig.model_validate({**base, "cbrn_config": bad_target})

        bad_time = _valid_cbrn_dict()
        bad_time["scheduled_actions"][1]["time_s"] = 4000.0
        with pytest.raises(ValidationError, match="exceeds scenario duration"):
            CampaignScenarioConfig.model_validate({**base, "cbrn_config": bad_time})


class TestCBRNCatalogAndSourcedPhysics:
    """Verify catalog loading and Glasstone & Dolan / Turner / FM 3-11 models."""

    def test_catalog_loads_all_disk_entries_and_fallout(self) -> None:
        catalog = CBRNCatalog.load(DATA_DIR)
        assert {"sarin", "vx", "mustard", "chlorine", "phosgene", "hydrogen_cyanide", "anthrax", "cs137", "nuclear_fallout"} <= set(catalog.agents)
        assert {"tactical_10kt", "intermediate_100kt", "strategic_1mt"} <= set(catalog.nuclear_weapons)
        assert {"artillery_chemical_shell", "aerial_chemical_bomb", "scud_chemical_warhead"} <= set(catalog.delivery_profiles)
        assert catalog.agents["nuclear_fallout"].category == int(AgentCategory.NUCLEAR_FALLOUT)

    def test_glasstone_dolan_surface_vs_airburst_scaling(self) -> None:
        # 1 kt surface burst reference (Glasstone & Dolan 1977 Ch. III Fig. 3.73b):
        # ~12 psi at ~280 m, ~5 psi at ~440 m, ~2 psi at ~690 m.
        assert 11.0 < NuclearEffectsEngine.blast_overpressure_psi(280.0, 1.0, airburst=False) < 13.0
        assert 4.5 < NuclearEffectsEngine.blast_overpressure_psi(440.0, 1.0, airburst=False) < 5.5
        assert 1.8 < NuclearEffectsEngine.blast_overpressure_psi(690.0, 1.0, airburst=False) < 2.2
        # Airburst Mach stem enhances peak overpressure vs surface burst at identical range
        assert NuclearEffectsEngine.blast_overpressure_psi(500.0, 1.0, airburst=True) > NuclearEffectsEngine.blast_overpressure_psi(500.0, 1.0, airburst=False)
        # Surface burst thermal fluence attenuated (~0.23/0.35) vs airburst (Ch. VII §7.102)
        q_air = NuclearEffectsEngine.thermal_fluence_cal_cm2(1000.0, 10.0, airburst=True)
        q_surf = NuclearEffectsEngine.thermal_fluence_cal_cm2(1000.0, 10.0, airburst=False)
        assert q_surf == pytest.approx(q_air * (0.23 / 0.35), rel=1e-6)
        # Prompt radiation at 1 kt: ~623 rem @ 700 m, ~85 rem @ 1000 m (Ch. VIII Figs. 8.33/8.72)
        assert 550.0 < NuclearEffectsEngine.initial_radiation_rem(700.0, 1.0) < 700.0
        assert 60.0 < NuclearEffectsEngine.initial_radiation_rem(1000.0, 1.0) < 120.0

    def test_turner_instantaneous_puff_positive_at_center_and_decays(self) -> None:
        dispersal = DispersalEngine()
        puff = dispersal.create_puff("sarin", 5000.0, 5000.0, 10.0, 0.0, initial_radius_m=50.0)
        c_center = dispersal.compute_puff_concentration(puff, 5000.0, 5000.0, 2.0, StabilityClass.D)
        c_offset = dispersal.compute_puff_concentration(puff, 5050.0, 5000.0, 2.0, StabilityClass.D)
        assert c_center > c_offset > 0.0
        # Aging spreads variance and reduces peak concentration
        dispersal.advect_puff(puff, 60.0, 2.0, 0.0)
        c_aged = dispersal.compute_puff_concentration(puff, puff.center_e, puff.center_n, 2.0, StabilityClass.D)
        assert 0.0 < c_aged < c_center

    def test_biological_ld50_and_radiological_ars_pathways(self) -> None:
        catalog = CBRNCatalog.load(DATA_DIR)
        bus = EventBus()
        cas = CBRNCasualtyEngine(bus, np.random.default_rng(7))
        # Biological anthrax at LD50 (8000 mg) yields ~50% lethality
        anthrax = catalog.agents["anthrax"]
        cas.accumulate_dosage("u_bio", "anthrax", 8000.0, 60.0)
        incap, lethal = cas.assess_casualties("u_bio", anthrax, 100, TS)
        assert 30 <= lethal <= 70
        assert incap + lethal <= 100

        # Radiological Cs-137 accumulates Gy and causes ARS casualties near 4.5 Gy
        cas.accumulate_radiological_exposure("u_rad", int(AgentCategory.RADIOLOGICAL), 500.0, 60.0)
        assert cas.get_radiation_dose_gy("u_rad") == pytest.approx(6.0, rel=1e-6)
        r_incap, r_lethal = cas.assess_radiation_casualties("u_rad", "cs137", 100, TS)
        assert r_lethal > 50
        # Second check at same dose yields 0 (exact conditional hazard)
        assert cas.assess_radiation_casualties("u_rad", "cs137", 100, TS) == (0, 0)

    def test_authoritative_unit_personnel_no_fabricated_ten(self) -> None:
        crew = [
            CrewMember(f"m{i}", CrewRole.RIFLEMAN, SkillLevel.TRAINED, 0.5)
            for i in range(4)
        ]
        unit = Unit(
            entity_id="u_real",
            position=Position(0.0, 0.0, 0.0),
            name="Real Squad",
            unit_type="test",
            side="blue",
            domain=Domain.GROUND,
            personnel=crew,
        )
        assert unit_effective_personnel_count(unit) == 4
        empty_unit = Unit(
            entity_id="u_empty",
            position=Position(0.0, 0.0, 0.0),
            name="Empty",
            unit_type="test",
            side="blue",
            domain=Domain.GROUND,
            personnel=[],
        )
        assert unit_effective_personnel_count(empty_unit) == 0

        bus = EventBus()
        outcome = apply_unit_cbrn_casualties(
            unit,
            lethal=2,
            incapacitated=1,
            cause="cbrn_agent",
            damage_type="cbrn_sarin",
            weapon_id="sarin",
            event_bus=bus,
            timestamp=TS,
            destruction_threshold=0.5,
            disable_threshold=0.3,
        )
        assert outcome["applied"] is True
        assert outcome["killed"] == 2
        assert outcome["incapacitated"] == 1
        # Preserves full roster length (never pops personnel)
        assert len(unit.personnel) == 4
        assert PersonnelManager.effective_count(unit.personnel) == 1
        assert unit.personnel[3].injury == InjuryState.KIA
        assert unit.personnel[2].injury == InjuryState.KIA
        assert unit.personnel[1].injury == InjuryState.SERIOUS_WOUND
        assert unit.personnel[0].injury == InjuryState.HEALTHY
        assert unit.status is UnitStatus.DESTROYED
