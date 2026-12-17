"""Probit dose-response model for CBRN casualties.

Accumulates per-unit dosage over time and evaluates casualty probability
using the probit model: ``Y = a + b·ln(D)``, ``P(effect) = Φ(Y - 5)``
where Φ is the standard normal CDF.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from pydantic import BaseModel
from scipy.special import ndtr

from stochastic_warfare.cbrn.agents import AgentCategory
from stochastic_warfare.cbrn.events import CBRNCasualtyEvent
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId

logger = get_logger(__name__)

# Sourced radiological dose-rate conversion factors (Gy/s per mg/m^3 airborne)
# - Cs-137 (EPA FGR-12 air submersion + ground-shine DCF; specific activity
#   3.215e9 Bq/mg): ~2.0e-4 Gy/s per mg/m^3.
# - Nuclear fallout (Glasstone & Dolan 1977, Ch. IX fresh fission product mix):
#   ~1.0e-3 Gy/s per mg/m^3.
_RADIOLOGICAL_DOSE_RATE_GY_PER_S_PER_MG_M3 = 2.0e-4
_FALLOUT_DOSE_RATE_GY_PER_S_PER_MG_M3 = 1.0e-3

# Acute Radiation Syndrome (ARS) probit parameters (Glasstone & Dolan 1977
# Ch. XII §12.108, NATO AMedP-8(C)): LD50/60 = 4.5 Gy, ID50 = 2.0 Gy, slope = 3.0.
_ARS_LD50_GY = 4.5
_ARS_ID50_GY = 2.0
_ARS_PROBIT_SLOPE = 3.0
_ARS_MIN_DOSE_GY = 0.25


# ---------------------------------------------------------------------------
# Dosage records
# ---------------------------------------------------------------------------


@dataclass
class DosageRecord:
    """Per-unit cumulative dosage tracking."""

    unit_id: str
    agent_dosages: dict[str, float] = field(default_factory=dict)  # agent_id -> Ct
    assessed_dosages: dict[str, float] = field(default_factory=dict)  # agent_id -> last assessed Ct
    radiation_dose_gy: float = 0.0
    assessed_radiation_gy: float = 0.0


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class CasualtyConfig(BaseModel):
    """Configuration for the CBRN casualty engine."""

    exposure_check_interval_s: float = 10.0
    min_dosage_for_check: float = 0.1


# ---------------------------------------------------------------------------
# Casualty engine
# ---------------------------------------------------------------------------


class CBRNCasualtyEngine:
    """Evaluates CBRN casualties via probit dose-response model."""

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        config: CasualtyConfig | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._rng = rng
        self._config = config or CasualtyConfig()
        self._dosages: dict[str, DosageRecord] = {}

    def _get_record(self, unit_id: str) -> DosageRecord:
        if unit_id not in self._dosages:
            self._dosages[unit_id] = DosageRecord(unit_id=unit_id)
        return self._dosages[unit_id]

    def accumulate_dosage(
        self,
        unit_id: str,
        agent_id: str,
        concentration_mg_m3: float,
        exposure_time_s: float,
        protection_factor: float = 0.0,
    ) -> float:
        """Accumulate chemical dosage Ct (mg·min/m³) for a unit.

        Parameters
        ----------
        protection_factor:
            0-1, fraction of exposure blocked by MOPP gear.

        Returns the new cumulative dosage.
        """
        rec = self._get_record(unit_id)
        # Ct = concentration × time_in_minutes × (1 - protection)
        effective_conc = concentration_mg_m3 * (1.0 - protection_factor)
        ct = effective_conc * (exposure_time_s / 60.0)
        rec.agent_dosages[agent_id] = rec.agent_dosages.get(agent_id, 0.0) + ct
        return rec.agent_dosages[agent_id]

    def accumulate_radiation(
        self,
        unit_id: str,
        dose_rate_gy_per_s: float,
        exposure_time_s: float,
        protection_factor: float = 0.0,
    ) -> float:
        """Accumulate radiation dose (Gy) for a unit.

        Returns the new cumulative dose.
        """
        rec = self._get_record(unit_id)
        effective_rate = dose_rate_gy_per_s * (1.0 - protection_factor)
        rec.radiation_dose_gy += effective_rate * exposure_time_s
        return rec.radiation_dose_gy

    def accumulate_radiological_exposure(
        self,
        unit_id: str,
        agent_category: int,
        concentration_mg_m3: float,
        exposure_time_s: float,
        protection_factor: float = 0.0,
    ) -> float:
        """Convert airborne radiological/fallout concentration to Gy and accumulate."""
        factor = (
            _FALLOUT_DOSE_RATE_GY_PER_S_PER_MG_M3
            if agent_category == int(AgentCategory.NUCLEAR_FALLOUT)
            else _RADIOLOGICAL_DOSE_RATE_GY_PER_S_PER_MG_M3
        )
        dose_rate = concentration_mg_m3 * factor
        return self.accumulate_radiation(
            unit_id,
            dose_rate,
            exposure_time_s,
            protection_factor=protection_factor,
        )

    def add_prompt_radiation_gy(
        self,
        unit_id: str,
        dose_gy: float,
    ) -> float:
        """Record prompt ionizing radiation dose (Gy) already assessed at detonation."""
        rec = self._get_record(unit_id)
        if dose_gy > 0.0:
            rec.radiation_dose_gy += dose_gy
            rec.assessed_radiation_gy = max(
                rec.assessed_radiation_gy,
                rec.radiation_dose_gy,
            )
        return rec.radiation_dose_gy

    @staticmethod
    def _conditional_step_prob(p_curr: float, p_prev: float) -> float:
        """Exact conditional hazard given survival to prior cumulative dose."""
        if p_curr <= p_prev:
            return 0.0
        if p_prev >= 1.0 - 1e-12:
            return 0.0
        return min(1.0, max(0.0, (p_curr - p_prev) / (1.0 - p_prev)))

    @staticmethod
    def probit_probability(dosage: float, probit_a: float, probit_b: float) -> float:
        """Compute probability of effect from probit model.

        ``Y = a + b·ln(D)``, ``P = Φ(Y - 5)`` where Φ is standard normal CDF.
        """
        if dosage <= 0:
            return 0.0
        y = probit_a + probit_b * math.log(max(dosage, 1e-20))
        # P = Φ(Y - 5) using scipy ndtr
        return float(ndtr(y - 5.0))

    def _agent_probit_probs(
        self,
        dosage: float,
        agent_defn: Any,
    ) -> tuple[float, float]:
        """Return cumulative ``(p_lethal, p_incap)`` for *dosage* and *agent_defn*."""
        if dosage <= 0.0:
            return 0.0, 0.0
        category = int(getattr(agent_defn, "category", 0))
        lct50 = float(getattr(agent_defn, "lct50_mg_min_m3", 0.0))
        ict50 = float(getattr(agent_defn, "ict50_mg_min_m3", 0.0))
        ld50 = float(getattr(agent_defn, "ld50_mg", 0.0))
        probit_a = float(getattr(agent_defn, "probit_a", -14.0))
        probit_b = float(getattr(agent_defn, "probit_b", 1.0))

        if category == int(AgentCategory.BIOLOGICAL) and lct50 <= 0.0 and ld50 > 0.0:
            # FM 3-11.9 / NATO AMedP-8(C): biological LD50 pathway
            a_lethal = 5.0 - probit_b * math.log(max(ld50, 1e-20))
            a_incap = 5.0 - probit_b * math.log(max(0.5 * ld50, 1e-20))
            p_lethal = self.probit_probability(dosage, a_lethal, probit_b)
            p_incap = max(p_lethal, self.probit_probability(dosage, a_incap, probit_b))
            return p_lethal, p_incap

        p_lethal = self.probit_probability(dosage, probit_a, probit_b)
        if ict50 > 0 and lct50 > 0:
            ratio = math.log(ict50 / max(lct50, 1e-20))
            incap_a = probit_a - probit_b * ratio
            p_incap = max(p_lethal, self.probit_probability(dosage, incap_a, probit_b))
        else:
            p_incap = min(1.0, p_lethal * 2.0)
        return p_lethal, p_incap

    def assess_radiation_casualties(
        self,
        unit_id: str,
        agent_id: str,
        personnel_count: int,
        timestamp: Any = None,
    ) -> tuple[int, int]:
        """Assess ARS casualties from accumulated radiological/fallout dose (Gy)."""
        if personnel_count <= 0:
            return 0, 0
        rec = self._get_record(unit_id)
        dose_gy = rec.radiation_dose_gy
        prev_gy = rec.assessed_radiation_gy
        if dose_gy < _ARS_MIN_DOSE_GY or dose_gy <= prev_gy:
            return 0, 0

        a_lethal = 5.0 - _ARS_PROBIT_SLOPE * math.log(_ARS_LD50_GY)
        a_incap = 5.0 - _ARS_PROBIT_SLOPE * math.log(_ARS_ID50_GY)
        p_lethal_curr = self.probit_probability(dose_gy, a_lethal, _ARS_PROBIT_SLOPE)
        p_lethal_prev = self.probit_probability(prev_gy, a_lethal, _ARS_PROBIT_SLOPE)
        p_incap_curr = max(
            p_lethal_curr,
            self.probit_probability(dose_gy, a_incap, _ARS_PROBIT_SLOPE),
        )
        p_incap_prev = max(
            p_lethal_prev,
            self.probit_probability(prev_gy, a_incap, _ARS_PROBIT_SLOPE),
        )
        p_lethal = self._conditional_step_prob(p_lethal_curr, p_lethal_prev)
        p_incap = max(p_lethal, self._conditional_step_prob(p_incap_curr, p_incap_prev))

        rec.assessed_radiation_gy = dose_gy

        lethal = 0
        incapacitated = 0
        for _ in range(personnel_count):
            roll = float(self._rng.random())
            if roll < p_lethal:
                lethal += 1
            elif roll < p_incap:
                incapacitated += 1

        if (lethal > 0 or incapacitated > 0) and timestamp is not None:
            self._event_bus.publish(CBRNCasualtyEvent(
                timestamp=timestamp,
                source=ModuleId.CBRN,
                unit_id=unit_id,
                agent_id=agent_id,
                casualties_incapacitated=incapacitated,
                casualties_lethal=lethal,
                dosage_ct=dose_gy,
            ))

        return incapacitated, lethal

    def assess_casualties(
        self,
        unit_id: str,
        agent_defn: Any,
        personnel_count: int,
        timestamp: Any = None,
    ) -> tuple[int, int]:
        """Assess incapacitated and lethal casualties for a unit.

        Uses exact conditional incremental survival probability across ticks so
        cumulative casualty probability matches the FM 3-11.9 probit CDF
        independently of tick resolution.

        Returns (incapacitated, lethal) counts.
        """
        if personnel_count <= 0:
            return 0, 0
        rec = self._get_record(unit_id)
        agent_id = getattr(agent_defn, "agent_id", "unknown")
        dosage = rec.agent_dosages.get(agent_id, 0.0)
        prev_dosage = rec.assessed_dosages.get(agent_id, 0.0)

        if dosage < self._config.min_dosage_for_check or dosage <= prev_dosage:
            return 0, 0

        p_lethal_curr, p_incap_curr = self._agent_probit_probs(dosage, agent_defn)
        p_lethal_prev, p_incap_prev = self._agent_probit_probs(prev_dosage, agent_defn)

        p_lethal = self._conditional_step_prob(p_lethal_curr, p_lethal_prev)
        p_incap = max(p_lethal, self._conditional_step_prob(p_incap_curr, p_incap_prev))

        rec.assessed_dosages[agent_id] = dosage

        # Stochastic casualties
        lethal = 0
        incapacitated = 0
        for _ in range(personnel_count):
            roll = float(self._rng.random())
            if roll < p_lethal:
                lethal += 1
            elif roll < p_incap:
                incapacitated += 1

        if (lethal > 0 or incapacitated > 0) and timestamp is not None:
            self._event_bus.publish(CBRNCasualtyEvent(
                timestamp=timestamp,
                source=ModuleId.CBRN,
                unit_id=unit_id,
                agent_id=agent_id,
                casualties_incapacitated=incapacitated,
                casualties_lethal=lethal,
                dosage_ct=dosage,
            ))

        return incapacitated, lethal

    @staticmethod
    def get_triage_priority(dosage_fraction: float) -> int:
        """Map dosage fraction (dosage/LCt50) to triage priority.

        Returns 1=IMMEDIATE, 2=DELAYED, 3=MINIMAL, 4=EXPECTANT.
        """
        if dosage_fraction >= 2.0:
            return 4  # EXPECTANT
        elif dosage_fraction >= 1.0:
            return 1  # IMMEDIATE
        elif dosage_fraction >= 0.5:
            return 2  # DELAYED
        else:
            return 3  # MINIMAL

    def get_dosage(self, unit_id: str, agent_id: str) -> float:
        """Get current cumulative dosage for a unit and agent."""
        rec = self._dosages.get(unit_id)
        if rec is None:
            return 0.0
        return rec.agent_dosages.get(agent_id, 0.0)

    def get_radiation_dose_gy(self, unit_id: str) -> float:
        """Get current cumulative radiation dose (Gy) for a unit."""
        rec = self._dosages.get(unit_id)
        if rec is None:
            return 0.0
        return rec.radiation_dose_gy

    # ── State persistence ────────────────────────────────────────────

    def get_state(self) -> dict[str, Any]:
        return {
            "dosages": {
                uid: {
                    "agent_dosages": {
                        aid: float(val) for aid, val in sorted(rec.agent_dosages.items())
                    },
                    "assessed_dosages": {
                        aid: float(val) for aid, val in sorted(rec.assessed_dosages.items())
                    },
                    "radiation_dose_gy": float(rec.radiation_dose_gy),
                    "assessed_radiation_gy": float(rec.assessed_radiation_gy),
                }
                for uid, rec in sorted(self._dosages.items())
            },
        }

    def set_state(self, state: dict[str, Any]) -> None:
        self._dosages.clear()
        for uid, data in state.get("dosages", {}).items():
            rec = DosageRecord(unit_id=uid)
            rec.agent_dosages = {
                aid: float(val) for aid, val in data.get("agent_dosages", {}).items()
            }
            rec.assessed_dosages = {
                aid: float(val) for aid, val in data.get("assessed_dosages", {}).items()
            }
            rec.radiation_dose_gy = float(data.get("radiation_dose_gy", 0.0))
            rec.assessed_radiation_gy = float(data.get("assessed_radiation_gy", 0.0))
            self._dosages[uid] = rec
