"""Nuclear weapon effects engine.

Models nuclear detonation effects grounded in Samuel Glasstone and Philip J.
Dolan, *The Effects of Nuclear Weapons*, 3rd ed. (U.S. DoD / ERDA, 1977):

- **Blast overpressure (Ch. III, §§3.60–3.73, Figs. 3.73a–3.73b; Ch. VI):**
  Hopkinson-Cranz cube-root scaling ``Z = R / W^(1/3)``, ``DP = K * Z^(-2)``.
  Surface burst ``K = 9.5e5 psi·m²/kt^(2/3)`` (1 kt: 12 psi @ 281 m, 5 psi @
  436 m, 2 psi @ 689 m); airburst Mach-stem ``K = 2.4e6`` (1 kt: 5 psi @
  693 m, 2 psi @ 1095 m).
- **Thermal radiation (Ch. VII, §§7.88–7.102, Fig. 7.101; Ch. XII, Table 12.65):**
  Inverse-square fluence ``Q = eta * W / (4 * pi * R^2)`` with clear-air
  partition ``eta = 0.35`` (airburst) or ``eta = 0.23`` (surface burst).
- **Initial ionizing radiation (Ch. VIII, §§8.33–8.72; Ch. XII, §12.108):**
  ``D = D0 * (W / W0) * exp(-R / lambda) / R^2`` with ``D0 = 6.0e9 rem·m²/kt``,
  ``lambda = 235.0 m`` (1 kt: ~623 rem @ 700 m, ~85 rem @ 1000 m).
- **EMP (Ch. XI, §§11.61–11.73):**
  Tactical surface/low-altitude source-region EMP radius ``5000 * W^(1/3) m``
  (high-altitude HEMP is explicitly out of scope).
- **Fallout (Ch. IX, §§9.16–9.22):**
  Wind-driven radiological plume via dispersal engine (ground burst only).
- **Crater (Ch. VI, §§6.70–6.72):**
  Apparent crater radius ``12 * W^(1/3) m`` (dry rock/hard soil, ground burst).
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, field_validator

from stochastic_warfare.cbrn.config import _require_finite_number, _require_strict_bool
from stochastic_warfare.cbrn.events import (
    EMPEvent,
    FalloutPlumeEvent,
    NuclearDetonationEvent,
)
from stochastic_warfare.combat.events import DamageEvent
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.entities.equipment import EquipmentCategory
from stochastic_warfare.entities.events import (
    PersonnelCasualtyEvent,
    UnitDestroyedEvent,
    UnitDisabledEvent,
)
from stochastic_warfare.entities.personnel import InjuryState, PersonnelManager

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Physical constants for nuclear effects (Glasstone & Dolan, 1977)
# ---------------------------------------------------------------------------

# Hopkinson-Cranz blast constants (Ch. III Figs. 3.73a-3.73b, Ch. VI):
# Surface burst: 1 kt -> 12 psi @ 281 m (ref ~275 m), 5 psi @ 436 m (ref ~455 m),
# 2 psi @ 689 m (ref ~715 m).
_BLAST_K = 9.5e5  # Surface-burst scaling constant (psi * m^2 / kt^(2/3))
# Optimum airburst Mach-stem enhancement: 1 kt -> 5 psi @ 693 m (ref ~700-750 m).
_BLAST_K_AIRBURST = 2.4e6  # Airburst scaling constant (psi * m^2 / kt^(2/3))
_BLAST_EXPONENT = 2.0  # Shock overpressure inverse-square regime exponent

# Thermal partition fractions (Ch. VII §§7.88, 7.102)
_THERMAL_ETA = 0.35  # Airburst clear-air thermal partition fraction
_THERMAL_ETA_SURFACE = 0.23  # Surface-burst partition (~2/3 of airburst)

# Thermal unit conversions: 1 kt = 4.184e12 J; 1 cal/cm^2 = 41868 J/m^2
_KT_TO_JOULES = 4.184e12
_CAL_CM2_TO_J_M2 = 41868.0

# Prompt initial radiation constants (Ch. VIII Figs. 8.33, 8.72):
# 1 kt -> ~623 rem @ 700 m, ~85 rem @ 1000 m; 20 kt -> ~1700 rem @ 1000 m.
_RAD_D0 = 6.0e9  # Reference dose constant (rem * m^2 / kt)
_RAD_W0 = 1.0  # Reference yield (kt)
_RAD_LAMBDA = 235.0  # Composite sea-level air relaxation length (meters)

# Source-region EMP radius scaling factor (meters per kt^(1/3), Ch. XI)
_EMP_RADIUS_FACTOR = 5000.0

# Surface-burst apparent crater radius factor (meters per kt^(1/3), Ch. VI §6.72)
_CRATER_RADIUS_FACTOR = 12.0

# Blast thresholds (psi, Ch. III & Ch. XII)
_BLAST_LETHAL_PSI = 12.0
_BLAST_INJURY_PSI = 5.0
_BLAST_LIGHT_DAMAGE_PSI = 2.0

# Thermal burn thresholds (cal/cm^2, Ch. XII Table 12.65)
_THERMAL_LETHAL_CAL = 12.0
_THERMAL_SEVERE_BURN_CAL = 6.0
_THERMAL_SECOND_DEGREE_CAL = 3.0

# Prompt radiation thresholds (rem, Ch. XII §12.108)
_RAD_LETHAL_REM = 600.0
_RAD_INJURY_REM = 200.0

# Fallout debris mass scaling (kg of dispersed radioactive debris per kt, Ch. IX)
_FALLOUT_MASS_PER_KT = 50.0

# Electronic equipment categories vulnerable to nuclear EMP
_EMP_ELECTRONIC_CATEGORIES = frozenset(
    {
        EquipmentCategory.SENSOR,
        EquipmentCategory.COMMUNICATION,
        EquipmentCategory.NAVIGATION,
        EquipmentCategory.POWER,
    },
)


def unit_effective_personnel_count(unit: Any) -> int:
    """Return authoritative effective personnel count for *unit*.

    Real :class:`Unit` instances own ``unit.personnel``; never fabricate a
    default count of 10. Standalone unit-test doubles without ``personnel``
    may expose ``personnel_count``.
    """
    if hasattr(unit, "personnel"):
        personnel = unit.personnel
        if isinstance(personnel, list):
            return PersonnelManager.effective_count(personnel)
        return 0
    if hasattr(unit, "personnel_count"):
        return max(0, int(unit.personnel_count))
    return 0


def apply_unit_cbrn_casualties(
    unit: Any,
    *,
    lethal: int,
    incapacitated: int,
    light: int = 0,
    cause: str,
    damage_type: str,
    weapon_id: str,
    event_bus: EventBus,
    timestamp: Any,
    destruction_threshold: float = 0.5,
    disable_threshold: float = 0.3,
    morale_runtime: Any = None,
) -> dict[str, Any]:
    """Apply deterministic casualties to a real unit's ``personnel`` and ``status``.

    Selects affected effective crew deterministically from the tail of
    ``unit.personnel`` (never mutating list length via ``pop()``) so unit
    health, status transitions, API frame ``hp``, and victory evaluation remain
    authoritative and synchronized.
    """
    if not hasattr(unit, "personnel") or not isinstance(unit.personnel, list) or not unit.personnel:
        return {
            "applied": False,
            "killed": 0,
            "incapacitated": 0,
            "light": 0,
            "status_changed": False,
            "status_after": None,
            "member_ids": [],
        }

    status_before = getattr(unit, "status", None)
    if status_before is UnitStatus.DESTROYED:
        return {
            "applied": False,
            "killed": 0,
            "incapacitated": 0,
            "light": 0,
            "status_changed": False,
            "status_after": status_before.name,
            "member_ids": [],
        }

    effective_indices = [i for i, m in enumerate(unit.personnel) if m.is_effective()]
    if not effective_indices or (lethal <= 0 and incapacitated <= 0 and light <= 0):
        return {
            "applied": False,
            "killed": 0,
            "incapacitated": 0,
            "light": 0,
            "status_changed": False,
            "status_after": status_before.name if isinstance(status_before, UnitStatus) else None,
            "member_ids": [],
        }

    # Select from tail of effective personnel (junior crew first) deterministically.
    ordered_effective = list(reversed(effective_indices))
    n_lethal = min(max(0, lethal), len(ordered_effective))
    lethal_indices = ordered_effective[:n_lethal]
    remaining = ordered_effective[n_lethal:]

    n_incap = min(max(0, incapacitated), len(remaining))
    incap_indices = remaining[:n_incap]
    remaining_after_incap = remaining[n_incap:]

    healthy_remaining = [
        idx for idx in remaining_after_incap if unit.personnel[idx].injury == InjuryState.HEALTHY
    ]
    n_light = min(max(0, light), len(healthy_remaining))
    light_indices = healthy_remaining[:n_light]

    applied_members: list[tuple[str, InjuryState]] = []
    for idx in lethal_indices:
        member = unit.personnel[idx]
        PersonnelManager.apply_casualty(unit.personnel, member.member_id, InjuryState.KIA)
        applied_members.append((member.member_id, InjuryState.KIA))
    for idx in incap_indices:
        member = unit.personnel[idx]
        PersonnelManager.apply_casualty(
            unit.personnel,
            member.member_id,
            InjuryState.SERIOUS_WOUND,
        )
        applied_members.append((member.member_id, InjuryState.SERIOUS_WOUND))
    for idx in light_indices:
        member = unit.personnel[idx]
        PersonnelManager.apply_casualty(
            unit.personnel,
            member.member_id,
            InjuryState.MINOR_WOUND,
        )
        applied_members.append((member.member_id, InjuryState.MINOR_WOUND))

    if not applied_members:
        return {
            "applied": False,
            "killed": 0,
            "incapacitated": 0,
            "light": 0,
            "status_changed": False,
            "status_after": status_before.name if isinstance(status_before, UnitStatus) else None,
            "member_ids": [],
        }

    total_personnel = len(unit.personnel)
    effective_after = PersonnelManager.effective_count(unit.personnel)
    loss_fraction = (total_personnel - effective_after) / total_personnel

    next_status = status_before
    if isinstance(status_before, UnitStatus):
        if effective_after == 0 or loss_fraction >= destruction_threshold:
            next_status = UnitStatus.DESTROYED
        elif loss_fraction >= disable_threshold and status_before is not UnitStatus.DISABLED:
            next_status = UnitStatus.DISABLED

        if next_status is not status_before:
            unit.status = next_status
            if hasattr(unit, "speed"):
                unit.speed = 0.0
            if morale_runtime is not None and hasattr(morale_runtime, "rout_engine"):
                morale_runtime.rout_engine._remove_active_rout(unit.entity_id)

    if timestamp is not None:
        for member_id, severity in applied_members:
            event_bus.publish(
                PersonnelCasualtyEvent(
                    timestamp=timestamp,
                    source=ModuleId.ENTITIES,
                    unit_id=unit.entity_id,
                    member_id=member_id,
                    severity=severity,
                ),
            )
        event_bus.publish(
            DamageEvent(
                timestamp=timestamp,
                source=ModuleId.CBRN,
                target_id=unit.entity_id,
                damage_amount=float(len(applied_members)),
                damage_type=damage_type,
                location="personnel",
            ),
        )
        if isinstance(status_before, UnitStatus) and next_status is not status_before:
            side_str = unit.side.value if hasattr(unit.side, "value") else str(unit.side)
            if next_status is UnitStatus.DESTROYED:
                event_bus.publish(
                    UnitDestroyedEvent(
                        timestamp=timestamp,
                        source=ModuleId.CBRN,
                        unit_id=unit.entity_id,
                        cause=cause,
                        side=side_str,
                        weapon_id=weapon_id,
                    ),
                )
            elif next_status is UnitStatus.DISABLED:
                event_bus.publish(
                    UnitDisabledEvent(
                        timestamp=timestamp,
                        source=ModuleId.CBRN,
                        unit_id=unit.entity_id,
                        cause=cause,
                        side=side_str,
                        weapon_id=weapon_id,
                    ),
                )

    return {
        "applied": True,
        "killed": len(lethal_indices),
        "incapacitated": len(incap_indices),
        "light": len(light_indices),
        "status_changed": next_status is not status_before,
        "status_after": next_status.name if isinstance(next_status, UnitStatus) else None,
        "member_ids": [member_id for member_id, _ in applied_members],
    }


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class NuclearConfig(BaseModel):
    """Configuration for the nuclear effects engine."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    emp_electronics_disable_prob: float = 0.95
    hardened_electronics_survive_prob: float = 0.8
    terrain_modification_enabled: bool = True

    @field_validator(
        "emp_electronics_disable_prob",
        "hardened_electronics_survive_prob",
        mode="before",
    )
    @classmethod
    def _validate_probs(cls, value: Any, info: Any) -> float:
        prob = _require_finite_number(value, info.field_name)
        if not 0.0 <= prob <= 1.0:
            raise ValueError(f"{info.field_name} must be in [0.0, 1.0]")
        return prob

    @field_validator("terrain_modification_enabled", mode="before")
    @classmethod
    def _validate_bool(cls, value: Any) -> bool:
        return _require_strict_bool(value, "terrain_modification_enabled")


# ---------------------------------------------------------------------------
# Nuclear effects engine
# ---------------------------------------------------------------------------


class NuclearEffectsEngine:
    """Computes and applies nuclear weapon detonation effects.

    Orchestrates blast, thermal, initial radiation, EMP, fallout, and terrain
    modification for a nuclear detonation. All stochastic decisions (EMP
    electronics survival rolls) use the injected ``ModuleId.CBRN`` RNG stream.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        dispersal_engine: Any,
        config: NuclearConfig | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._rng = rng
        self._dispersal_engine = dispersal_engine
        self._config = config or NuclearConfig()
        self._detonation_count: int = 0
        self._crater_records: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Static physics calculations
    # ------------------------------------------------------------------

    @staticmethod
    def blast_overpressure_psi(
        range_m: float,
        yield_kt: float,
        *,
        airburst: bool = False,
    ) -> float:
        """Compute peak overpressure at *range_m* from a *yield_kt* detonation.

        Uses Hopkinson-Cranz cube-root scaling (Glasstone & Dolan 1977, Ch. III)::

            DP = K * (R / W^(1/3))^(-2)
        """
        if yield_kt <= 0.0:
            return 0.0
        r = max(range_m, 1.0)
        scaled_range = r / (yield_kt ** (1.0 / 3.0))
        k = _BLAST_K_AIRBURST if airburst else _BLAST_K
        return k * scaled_range ** (-_BLAST_EXPONENT)

    @staticmethod
    def thermal_fluence_cal_cm2(
        range_m: float,
        yield_kt: float,
        *,
        airburst: bool = True,
    ) -> float:
        """Compute thermal fluence at *range_m* from a *yield_kt* detonation.

        Uses inverse-square fluence with Glasstone & Dolan (1977, Ch. VII)
        clear-air thermal partition fraction (0.35 airburst, 0.23 surface burst)::

            Q = eta * W_joules / (4 * pi * R^2)  -> convert to cal/cm^2
        """
        if yield_kt <= 0.0:
            return 0.0
        r = max(range_m, 1.0)
        eta = _THERMAL_ETA if airburst else _THERMAL_ETA_SURFACE
        energy_j = eta * yield_kt * _KT_TO_JOULES
        fluence_j_m2 = energy_j / (4.0 * math.pi * r * r)
        return fluence_j_m2 / _CAL_CM2_TO_J_M2

    @staticmethod
    def initial_radiation_rem(range_m: float, yield_kt: float) -> float:
        """Compute initial (prompt) radiation dose at *range_m* in rem.

        Combines inverse-square geometric spreading with exponential sea-level
        air attenuation (Glasstone & Dolan 1977, Ch. VIII)::

            D = D0 * (W / W0) * exp(-R / lambda) / R^2
        """
        if yield_kt <= 0.0:
            return 0.0
        r = max(range_m, 1.0)
        return _RAD_D0 * (yield_kt / _RAD_W0) * math.exp(-r / _RAD_LAMBDA) / (r * r)

    @staticmethod
    def emp_radius_m(yield_kt: float) -> float:
        """Compute tactical source-region EMP effect radius in meters."""
        if yield_kt <= 0.0:
            return 0.0
        return _EMP_RADIUS_FACTOR * (yield_kt ** (1.0 / 3.0))

    # ------------------------------------------------------------------
    # Casualty computation
    # ------------------------------------------------------------------

    def compute_blast_casualties(
        self,
        units: list[Any],
        detonation_pos: Position,
        yield_kt: float,
        *,
        airburst: bool = False,
    ) -> dict[str, tuple[int, int, int]]:
        """Compute blast casualties per unit: ``(killed, injured, light)``."""
        results: dict[str, tuple[int, int, int]] = {}

        for unit in units:
            uid = unit.entity_id
            pos = unit.position
            dist = math.hypot(
                pos.easting - detonation_pos.easting,
                pos.northing - detonation_pos.northing,
            )
            overpressure = self.blast_overpressure_psi(dist, yield_kt, airburst=airburst)
            personnel = unit_effective_personnel_count(unit)

            if overpressure >= _BLAST_LETHAL_PSI:
                killed = personnel
                injured = 0
                light = 0
            elif overpressure >= _BLAST_INJURY_PSI:
                kill_frac = (overpressure - _BLAST_INJURY_PSI) / (
                    _BLAST_LETHAL_PSI - _BLAST_INJURY_PSI
                )
                killed = int(personnel * kill_frac)
                injured = personnel - killed
                light = 0
            elif overpressure >= _BLAST_LIGHT_DAMAGE_PSI:
                killed = 0
                inj_frac = (overpressure - _BLAST_LIGHT_DAMAGE_PSI) / (
                    _BLAST_INJURY_PSI - _BLAST_LIGHT_DAMAGE_PSI
                )
                injured = int(personnel * inj_frac)
                light = personnel - injured
            else:
                killed = 0
                injured = 0
                light = 0

            results[uid] = (killed, injured, light)

        return results

    def compute_thermal_casualties(
        self,
        units: list[Any],
        detonation_pos: Position,
        yield_kt: float,
        *,
        airburst: bool = True,
    ) -> dict[str, tuple[int, int]]:
        """Compute thermal burn casualties per unit: ``(lethal_burns, severe_burns)``."""
        results: dict[str, tuple[int, int]] = {}

        for unit in units:
            uid = unit.entity_id
            pos = unit.position
            dist = math.hypot(
                pos.easting - detonation_pos.easting,
                pos.northing - detonation_pos.northing,
            )
            fluence = self.thermal_fluence_cal_cm2(dist, yield_kt, airburst=airburst)
            personnel = unit_effective_personnel_count(unit)

            if fluence >= _THERMAL_LETHAL_CAL:
                lethal = personnel
                severe = 0
            elif fluence >= _THERMAL_SEVERE_BURN_CAL:
                lethal_frac = (fluence - _THERMAL_SEVERE_BURN_CAL) / (
                    _THERMAL_LETHAL_CAL - _THERMAL_SEVERE_BURN_CAL
                )
                lethal = int(personnel * lethal_frac)
                severe = personnel - lethal
            elif fluence >= _THERMAL_SECOND_DEGREE_CAL:
                lethal = 0
                severe_frac = (fluence - _THERMAL_SECOND_DEGREE_CAL) / (
                    _THERMAL_SEVERE_BURN_CAL - _THERMAL_SECOND_DEGREE_CAL
                )
                severe = int(personnel * severe_frac)
            else:
                lethal = 0
                severe = 0

            results[uid] = (lethal, severe)

        return results

    def compute_radiation_casualties(
        self,
        units: list[Any],
        detonation_pos: Position,
        yield_kt: float,
    ) -> dict[str, tuple[int, int, float]]:
        """Compute prompt radiation casualties: ``(lethal, injured, dose_rem)``."""
        results: dict[str, tuple[int, int, float]] = {}

        for unit in units:
            uid = unit.entity_id
            pos = unit.position
            dist = math.hypot(
                pos.easting - detonation_pos.easting,
                pos.northing - detonation_pos.northing,
            )
            dose_rem = self.initial_radiation_rem(dist, yield_kt)
            personnel = unit_effective_personnel_count(unit)

            if dose_rem >= _RAD_LETHAL_REM:
                lethal = personnel
                injured = 0
            elif dose_rem >= _RAD_INJURY_REM:
                lethal_frac = (dose_rem - _RAD_INJURY_REM) / (
                    _RAD_LETHAL_REM - _RAD_INJURY_REM
                )
                lethal = int(personnel * lethal_frac)
                injured = personnel - lethal
            else:
                lethal = 0
                injured = 0

            results[uid] = (lethal, injured, dose_rem)

        return results

    # ------------------------------------------------------------------
    # EMP effects
    # ------------------------------------------------------------------

    def apply_emp(
        self,
        units: list[Any],
        detonation_pos: Position,
        yield_kt: float,
        timestamp: Any,
    ) -> list[str]:
        """Apply EMP effects to units within the EMP radius.

        Unshielded electronics are disabled with probability
        ``emp_electronics_disable_prob``; hardened electronics survive with
        probability ``hardened_electronics_survive_prob``. On live ``Unit``
        instances with ``equipment``, affected electronic items (sensors,
        communications, navigation, power) are marked non-operational.
        """
        emp_r = self.emp_radius_m(yield_kt)
        affected: list[str] = []

        for unit in units:
            if getattr(unit, "status", None) is UnitStatus.DESTROYED:
                continue
            pos = unit.position
            dist = math.hypot(
                pos.easting - detonation_pos.easting,
                pos.northing - detonation_pos.northing,
            )
            if dist > emp_r:
                continue

            is_hardened = bool(getattr(unit, "hardened_electronics", False))

            if is_hardened:
                roll = float(self._rng.random())
                if roll < self._config.hardened_electronics_survive_prob:
                    continue
            else:
                roll = float(self._rng.random())
                if roll >= self._config.emp_electronics_disable_prob:
                    continue

            affected.append(unit.entity_id)

            # Mutate real unit electronic equipment state when present
            equipment = getattr(unit, "equipment", None)
            if isinstance(equipment, list):
                for item in equipment:
                    if getattr(item, "category", None) in _EMP_ELECTRONIC_CATEGORIES:
                        item.operational = False
                        item.condition = 0.0

        return affected

    # ------------------------------------------------------------------
    # Fallout
    # ------------------------------------------------------------------

    def generate_fallout_plume(
        self,
        detonation_pos: Position,
        yield_kt: float,
        wind_speed: float,
        wind_direction: float,
        contamination_manager: Any,
        agent_registry: Any,
        timestamp: Any,
        *,
        sim_time_s: float = 0.0,
    ) -> str:
        """Generate a radioactive fallout plume for a ground burst."""
        fallout_mass_kg = _FALLOUT_MASS_PER_KT * yield_kt

        puff = self._dispersal_engine.create_puff(
            "nuclear_fallout",
            detonation_pos.easting,
            detonation_pos.northing,
            fallout_mass_kg,
            sim_time_s,
        )

        puff_id = getattr(puff, "puff_id", str(puff))

        logger.info(
            "Generated fallout plume %s: yield=%.1f kt, mass=%.1f kg, "
            "wind=%.1f m/s @ %.2f rad",
            puff_id,
            yield_kt,
            fallout_mass_kg,
            wind_speed,
            wind_direction,
        )

        return puff_id

    # ------------------------------------------------------------------
    # Terrain modification
    # ------------------------------------------------------------------

    def modify_terrain(
        self,
        detonation_pos: Position,
        yield_kt: float,
        heightmap: Any,
        classification: Any,
    ) -> None:
        """Create a crater at ground zero for ground burst detonations."""
        if not self._config.terrain_modification_enabled:
            return

        crater_radius = _CRATER_RADIUS_FACTOR * (yield_kt ** (1.0 / 3.0))
        crater_depth = crater_radius * 0.3
        heightmap_cells: list[list[Any]] = []
        classification_cells: list[list[int]] = []

        if heightmap is not None:
            cell_size = getattr(heightmap, "cell_size", None)
            data = getattr(heightmap, "_data", None)
            origin_e = getattr(heightmap, "_config", None)

            if cell_size is not None and data is not None and origin_e is not None:
                config = origin_e
                origin_easting = getattr(config, "origin_easting", 0.0)
                origin_northing = getattr(config, "origin_northing", 0.0)

                cells_radius = int(math.ceil(crater_radius / cell_size))
                center_col = int(
                    (detonation_pos.easting - origin_easting) / cell_size,
                )
                center_row = int(
                    (detonation_pos.northing - origin_northing) / cell_size,
                )

                nrows, ncols = data.shape
                for dr in range(-cells_radius, cells_radius + 1):
                    for dc in range(-cells_radius, cells_radius + 1):
                        r = center_row + dr
                        c = center_col + dc
                        if 0 <= r < nrows and 0 <= c < ncols:
                            dist = math.hypot(dr * cell_size, dc * cell_size)
                            if dist <= crater_radius:
                                depth_frac = 1.0 - (dist / crater_radius)
                                before_elev = float(data[r, c])
                                after_elev = float(before_elev - crater_depth * depth_frac)
                                data[r, c] = after_elev
                                heightmap_cells.append([int(r), int(c), before_elev, after_elev])
                if heightmap_cells:
                    if hasattr(heightmap, "_slope_grid"):
                        heightmap._slope_grid = None
                    if hasattr(heightmap, "_aspect_grid"):
                        heightmap._aspect_grid = None

        if classification is not None and hasattr(classification, "set_classification"):
            cell_size_cls = getattr(classification, "cell_size", None)
            if cell_size_cls is not None:
                cells_radius_cls = int(math.ceil(crater_radius / cell_size_cls))

                origin_e_cls = getattr(classification, "_config", None)
                if origin_e_cls is not None:
                    origin_easting_cls = getattr(origin_e_cls, "origin_easting", 0.0)
                    origin_northing_cls = getattr(
                        origin_e_cls, "origin_northing", 0.0,
                    )
                    center_col_cls = int(
                        (detonation_pos.easting - origin_easting_cls) / cell_size_cls,
                    )
                    center_row_cls = int(
                        (detonation_pos.northing - origin_northing_cls) / cell_size_cls,
                    )
                    shape = getattr(classification, "shape", None)
                    if shape is not None:
                        nrows_cls, ncols_cls = shape
                        get_cls = getattr(classification, "get_classification", None)
                        for dr in range(-cells_radius_cls, cells_radius_cls + 1):
                            for dc in range(-cells_radius_cls, cells_radius_cls + 1):
                                r = center_row_cls + dr
                                c = center_col_cls + dc
                                if 0 <= r < nrows_cls and 0 <= c < ncols_cls:
                                    dist = math.hypot(
                                        dr * cell_size_cls,
                                        dc * cell_size_cls,
                                    )
                                    if dist <= crater_radius:
                                        prev_cls = int(get_cls(r, c)) if callable(get_cls) else 0
                                        classification.set_classification(r, c, 0)
                                        classification_cells.append([int(r), int(c), prev_cls, 0])

        if heightmap_cells or classification_cells:
            self._crater_records.append(
                {
                    "heightmap_cells": heightmap_cells,
                    "classification_cells": classification_cells,
                },
            )

        logger.info(
            "Crater created at (%.1f, %.1f): radius=%.1f m, depth=%.1f m",
            detonation_pos.easting,
            detonation_pos.northing,
            crater_radius,
            crater_depth,
        )

    # ------------------------------------------------------------------
    # Full detonation orchestration
    # ------------------------------------------------------------------

    def detonate(
        self,
        weapon_id: str,
        position: Position,
        yield_kt: float,
        airburst: bool,
        units_by_side: dict[str, list[Any]],
        weather_conditions: Any,
        contamination_manager: Any,
        agent_registry: Any,
        heightmap: Any,
        classification: Any,
        timestamp: Any,
        *,
        sim_time_s: float = 0.0,
        casualty_engine: Any = None,
        morale_runtime: Any = None,
        destruction_threshold: float = 0.5,
        disable_threshold: float = 0.3,
    ) -> dict[str, Any]:
        """Orchestrate a full nuclear detonation with deterministic unit ordering."""
        self._detonation_count += 1

        # Deterministic sorted unit traversal across sides and entity_ids
        all_units: list[Any] = []
        for side in sorted(units_by_side):
            side_units = sorted(units_by_side[side], key=lambda u: str(u.entity_id))
            all_units.extend(side_units)

        # 1. Blast casualties
        blast_results = self.compute_blast_casualties(
            all_units, position, yield_kt, airburst=airburst,
        )

        # 2. Thermal casualties
        thermal_results = self.compute_thermal_casualties(
            all_units, position, yield_kt, airburst=airburst,
        )

        # 3. Initial (prompt) radiation casualties
        radiation_results = self.compute_radiation_casualties(
            all_units, position, yield_kt,
        )

        # 4. EMP (before unit status transitions may destroy units, or skipping already-destroyed)
        emp_affected = self.apply_emp(all_units, position, yield_kt, timestamp)

        # 5. Apply combined casualties to authoritative Unit.personnel & UnitStatus
        unit_outcomes: dict[str, dict[str, Any]] = {}
        for unit in all_units:
            uid = unit.entity_id
            b_k, b_i, b_l = blast_results.get(uid, (0, 0, 0))
            t_k, t_s = thermal_results.get(uid, (0, 0))
            r_k, r_i, dose_rem = radiation_results.get(uid, (0, 0, 0.0))

            if casualty_engine is not None and dose_rem > 0.0 and hasattr(casualty_engine, "add_prompt_radiation_gy"):
                casualty_engine.add_prompt_radiation_gy(uid, dose_rem / 100.0)

            eff = unit_effective_personnel_count(unit)
            if eff <= 0:
                continue
            # Combined synergistic lethality (independent hazard survival, Glasstone & Dolan Ch. XII)
            p_surv_k = (
                (1.0 - min(1.0, b_k / eff))
                * (1.0 - min(1.0, t_k / eff))
                * (1.0 - min(1.0, r_k / eff))
            )
            combined_killed = min(
                eff,
                max(b_k, t_k, r_k, int(round(eff * (1.0 - p_surv_k)))),
            )
            rem_after_k = eff - combined_killed
            combined_incap = min(rem_after_k, max(b_i, t_s, r_i))
            rem_after_i = rem_after_k - combined_incap
            combined_light = min(rem_after_i, b_l)

            if combined_killed > 0 or combined_incap > 0 or combined_light > 0:
                outcome = apply_unit_cbrn_casualties(
                    unit,
                    lethal=combined_killed,
                    incapacitated=combined_incap,
                    light=combined_light,
                    cause="nuclear_detonation",
                    damage_type="nuclear_detonation",
                    weapon_id=weapon_id,
                    event_bus=self._event_bus,
                    timestamp=timestamp,
                    destruction_threshold=destruction_threshold,
                    disable_threshold=disable_threshold,
                    morale_runtime=morale_runtime,
                )
                if outcome["applied"]:
                    unit_outcomes[uid] = outcome

        # 6. Fallout (ground burst only)
        fallout_puff_id: str | None = None
        wind_speed = getattr(weather_conditions, "wind_speed_m_s", 5.0)
        wind_direction = getattr(weather_conditions, "wind_direction_rad", 0.0)

        if not airburst and self._dispersal_engine is not None:
            fallout_puff_id = self.generate_fallout_plume(
                position,
                yield_kt,
                wind_speed,
                wind_direction,
                contamination_manager,
                agent_registry,
                timestamp,
                sim_time_s=sim_time_s,
            )

        # 7. Terrain modification (ground burst only)
        if not airburst:
            self.modify_terrain(position, yield_kt, heightmap, classification)

        # 8. Publish events
        self._event_bus.publish(
            NuclearDetonationEvent(
                timestamp=timestamp,
                source=ModuleId.CBRN,
                weapon_id=weapon_id,
                position_easting=position.easting,
                position_northing=position.northing,
                yield_kt=yield_kt,
                airburst=airburst,
            ),
        )

        emp_radius = self.emp_radius_m(yield_kt)
        self._event_bus.publish(
            EMPEvent(
                timestamp=timestamp,
                source=ModuleId.CBRN,
                center_easting=position.easting,
                center_northing=position.northing,
                radius_m=emp_radius,
                affected_unit_ids=tuple(emp_affected),
            ),
        )

        if fallout_puff_id is not None:
            plume_length = wind_speed * 3600.0
            self._event_bus.publish(
                FalloutPlumeEvent(
                    timestamp=timestamp,
                    source=ModuleId.CBRN,
                    detonation_id=weapon_id,
                    initial_center_easting=position.easting,
                    initial_center_northing=position.northing,
                    wind_direction_rad=wind_direction,
                    estimated_plume_length_m=plume_length,
                ),
            )

        logger.info(
            "Nuclear detonation #%d: %s @ (%.0f, %.0f), %.1f kt, %s",
            self._detonation_count,
            weapon_id,
            position.easting,
            position.northing,
            yield_kt,
            "airburst" if airburst else "ground burst",
        )

        return {
            "weapon_id": weapon_id,
            "position": position,
            "yield_kt": yield_kt,
            "airburst": airburst,
            "blast_casualties": blast_results,
            "thermal_casualties": thermal_results,
            "radiation_casualties": radiation_results,
            "emp_affected": emp_affected,
            "fallout_puff_id": fallout_puff_id,
            "unit_outcomes": unit_outcomes,
            "detonation_index": self._detonation_count,
        }

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------

    def sync_terrain_from_records(
        self,
        target_records: list[dict[str, Any]],
        heightmap: Any,
        classification: Any,
    ) -> None:
        """Undo live crater edits in reverse order and apply *target_records* cleanly."""
        hm_data = getattr(heightmap, "_data", None) if heightmap is not None else None
        set_cls = (
            getattr(classification, "set_classification", None)
            if classification is not None
            else None
        )
        hm_changed = False

        # 1. Undo currently applied craters in reverse order (exact IEEE-754 before_elev)
        for rec in reversed(self._crater_records):
            if hm_data is not None:
                nrows, ncols = hm_data.shape
                for r, c, before_elev, _after_elev in reversed(rec.get("heightmap_cells", [])):
                    if 0 <= r < nrows and 0 <= c < ncols:
                        hm_data[r, c] = float(before_elev)
                        hm_changed = True
            if callable(set_cls):
                for r, c, prev_cls, _new_cls in reversed(rec.get("classification_cells", [])):
                    set_cls(int(r), int(c), int(prev_cls))

        # 2. Apply target craters in forward order (exact IEEE-754 after_elev)
        for rec in target_records:
            if hm_data is not None:
                nrows, ncols = hm_data.shape
                for r, c, _before_elev, after_elev in rec.get("heightmap_cells", []):
                    if 0 <= r < nrows and 0 <= c < ncols:
                        hm_data[r, c] = float(after_elev)
                        hm_changed = True
            if callable(set_cls):
                for r, c, _prev_cls, new_cls in rec.get("classification_cells", []):
                    set_cls(int(r), int(c), int(new_cls))

        if hm_changed and heightmap is not None:
            if hasattr(heightmap, "_slope_grid"):
                heightmap._slope_grid = None
            if hasattr(heightmap, "_aspect_grid"):
                heightmap._aspect_grid = None

    def get_state(self) -> dict[str, Any]:
        """Return serializable engine state for checkpoint/restore."""
        return {
            "detonation_count": self._detonation_count,
            "config": self._config.model_dump(mode="json"),
            "crater_records": [
                {
                    "heightmap_cells": [list(cell) for cell in rec.get("heightmap_cells", [])],
                    "classification_cells": [
                        list(cell) for cell in rec.get("classification_cells", [])
                    ],
                }
                for rec in self._crater_records
            ],
        }

    def set_state(self, state: dict[str, Any]) -> None:
        """Restore engine state from a checkpoint."""
        self._detonation_count = int(state.get("detonation_count", 0))
        config_data = state.get("config")
        if config_data is not None:
            self._config = NuclearConfig.model_validate(config_data)
        self._crater_records = [
            {
                "heightmap_cells": [
                    [int(c[0]), int(c[1]), float(c[2]), float(c[3])]
                    for c in rec.get("heightmap_cells", [])
                ],
                "classification_cells": [
                    [int(c[0]), int(c[1]), int(c[2]), int(c[3])]
                    for c in rec.get("classification_cells", [])
                ],
            }
            for rec in state.get("crater_records", [])
        ]
