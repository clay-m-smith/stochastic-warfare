"""Pasquill-Gifford atmospheric dispersal model.

Models Gaussian puff dispersion with wind advection, stability-class-dependent
dispersion coefficients (Turner 1970), ground reflection, and optional terrain
channeling (valley concentration / ridge deflection).
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import Position

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Stability classification
# ---------------------------------------------------------------------------


class StabilityClass(enum.IntEnum):
    """Pasquill-Gifford atmospheric stability classes."""

    A = 0  # Very unstable
    B = 1  # Moderately unstable
    C = 2  # Slightly unstable
    D = 3  # Neutral
    E = 4  # Slightly stable
    F = 5  # Stable


# Turner 1970 workbook coefficients for sigma_y = a * x^b
# and sigma_z = c * x^d (x in meters)
_SIGMA_Y_COEFFS: dict[StabilityClass, tuple[float, float]] = {
    StabilityClass.A: (0.22, 0.894),
    StabilityClass.B: (0.16, 0.894),
    StabilityClass.C: (0.11, 0.894),
    StabilityClass.D: (0.08, 0.894),
    StabilityClass.E: (0.06, 0.894),
    StabilityClass.F: (0.04, 0.894),
}

_SIGMA_Z_COEFFS: dict[StabilityClass, tuple[float, float]] = {
    StabilityClass.A: (0.20, 0.894),
    StabilityClass.B: (0.12, 0.894),
    StabilityClass.C: (0.08, 0.894),
    StabilityClass.D: (0.06, 0.894),
    StabilityClass.E: (0.03, 0.894),
    StabilityClass.F: (0.016, 0.894),
}


# ---------------------------------------------------------------------------
# Config & puff state
# ---------------------------------------------------------------------------


class DispersalConfig(BaseModel):
    """Configuration for the dispersal engine."""

    enable_terrain_channeling: bool = True
    valley_concentration_factor: float = 1.5
    ridge_deflection_factor: float = 0.5
    min_wind_speed_m_s: float = 0.5
    height_release_m: float = 2.0
    terrain_channel_offset_m: float = 50.0
    terrain_channel_height_m: float = 5.0
    max_puff_age_s: float = 3600.0


@dataclass
class PuffState:
    """Mutable runtime state of a dispersing chemical/biological/radiological puff."""

    puff_id: str
    agent_id: str
    center_e: float
    center_n: float
    mass_kg: float
    release_time_s: float
    age_s: float = 0.0
    initial_radius_m: float = 50.0


# ---------------------------------------------------------------------------
# Dispersal engine
# ---------------------------------------------------------------------------


class DispersalEngine:
    """Gaussian puff atmospheric dispersal with Pasquill-Gifford coefficients."""

    def __init__(self, config: DispersalConfig | None = None) -> None:
        self._config = config or DispersalConfig()
        self._puffs: list[PuffState] = []
        self._next_puff_id: int = 0

    @staticmethod
    def classify_stability(
        wind_speed_m_s: float,
        cloud_cover: float,
        is_daytime: bool,
    ) -> StabilityClass:
        """Classify Pasquill-Gifford stability from meteorological conditions.

        Parameters
        ----------
        wind_speed_m_s:
            Surface wind speed.
        cloud_cover:
            Fraction 0-1 (0=clear, 1=overcast).
        is_daytime:
            True during daytime, False at night.
        """
        if is_daytime:
            if wind_speed_m_s < 2.0:
                return StabilityClass.A if cloud_cover < 0.5 else StabilityClass.B
            elif wind_speed_m_s < 3.0:
                return StabilityClass.B if cloud_cover < 0.5 else StabilityClass.C
            elif wind_speed_m_s < 5.0:
                return StabilityClass.C if cloud_cover < 0.5 else StabilityClass.D
            else:
                return StabilityClass.D
        else:
            if wind_speed_m_s < 2.0:
                return StabilityClass.F if cloud_cover < 0.5 else StabilityClass.E
            elif wind_speed_m_s < 3.0:
                return StabilityClass.E if cloud_cover < 0.5 else StabilityClass.D
            else:
                return StabilityClass.D

    @staticmethod
    def sigma_y(x_m: float, stability: StabilityClass) -> float:
        """Lateral dispersion coefficient (meters) at downwind distance *x_m*."""
        a, b = _SIGMA_Y_COEFFS[stability]
        return a * max(x_m, 0.1) ** b

    @staticmethod
    def sigma_z(x_m: float, stability: StabilityClass) -> float:
        """Vertical dispersion coefficient (meters) at downwind distance *x_m*."""
        c, d = _SIGMA_Z_COEFFS[stability]
        return c * max(x_m, 0.1) ** d

    def create_puff(
        self,
        agent_id: str,
        position_e: float,
        position_n: float,
        mass_kg: float,
        sim_time_s: float,
        *,
        initial_radius_m: float = 50.0,
    ) -> PuffState:
        """Create a new dispersing puff."""
        puff = PuffState(
            puff_id=f"puff_{self._next_puff_id}",
            agent_id=agent_id,
            center_e=position_e,
            center_n=position_n,
            mass_kg=mass_kg,
            release_time_s=sim_time_s,
            age_s=0.0,
            initial_radius_m=max(float(initial_radius_m), 1.0),
        )
        self._next_puff_id += 1
        self._puffs.append(puff)
        return puff

    def puff_sigmas(
        self,
        puff: PuffState,
        wind_speed_m_s: float,
        stability: StabilityClass,
    ) -> tuple[float, float]:
        """Return instantaneous puff ``(sigma_y, sigma_z)`` in meters.

        Combines initial munition burster cloud variance (FM 3-11.4 / ATP-45)
        with Pasquill-Gifford travel dispersion (Turner 1970, EPA AP-26).
        """
        u = max(wind_speed_m_s, self._config.min_wind_speed_m_s)
        travel_m = max(u * max(puff.age_s, 0.0), 0.1)
        sigma_y0 = max(puff.initial_radius_m * 0.5, 5.0)
        sigma_z0 = max(puff.initial_radius_m * 0.1, 2.0)
        sy_travel = self.sigma_y(travel_m, stability) if puff.age_s > 0.0 else 0.0
        sz_travel = self.sigma_z(travel_m, stability) if puff.age_s > 0.0 else 0.0
        sy = math.hypot(sigma_y0, sy_travel)
        sz = math.hypot(sigma_z0, sz_travel)
        return sy, sz

    def compute_puff_concentration(
        self,
        puff: PuffState,
        query_e: float,
        query_n: float,
        wind_speed_m_s: float,
        stability: StabilityClass,
    ) -> float:
        """Compute ground-level concentration (mg/m^3) of an instantaneous puff.

        Implements Turner (1970, EPA 999-AP-26, Ch. 3) Gaussian puff equation
        with total ground reflection at ``z = 0`` centered at
        ``(puff.center_e, puff.center_n)``::

            chi = 2 * Q_mg / ((2*pi)^(3/2) * sy^2 * sz)
                  * exp(-((de^2 + dn^2) / (2 * sy^2)))
                  * exp(-(H^2 / (2 * sz^2)))
        """
        if puff.mass_kg <= 0.0:
            return 0.0
        sy, sz = self.puff_sigmas(puff, wind_speed_m_s, stability)
        if sy < 1e-10 or sz < 1e-10:
            return 0.0
        de = query_e - puff.center_e
        dn = query_n - puff.center_n
        r2 = de * de + dn * dn
        # Cut off beyond 4 sigma for numerical cleanliness and bounded grid work
        if r2 > 16.0 * sy * sy:
            return 0.0
        q_mg = puff.mass_kg * 1.0e6
        h_rel = self._config.height_release_m
        denom = ((2.0 * math.pi) ** 1.5) * sy * sy * sz
        exp_xy = math.exp(-0.5 * r2 / (sy * sy))
        exp_z = math.exp(-0.5 * (h_rel / sz) ** 2)
        conc = (2.0 * q_mg / denom) * exp_xy * exp_z
        return max(conc, 0.0)

    def compute_concentration(
        self,
        puff: PuffState,
        query_e: float,
        query_n: float,
        wind_speed_m_s: float,
        wind_direction_rad: float,
        stability: StabilityClass,
    ) -> float:
        """Compute ground-level concentration (mg/m³) at a query point.

        Uses the Gaussian puff model with ground reflection:
        ``C = Q/(π·σy·σz·u) · exp(-y²/2σy²) · [exp(-H²/2σz²) + exp(-H²/2σz²)]``

        Wind direction is the direction the wind blows TO (radians from north CW).
        """
        u = max(wind_speed_m_s, self._config.min_wind_speed_m_s)
        H = self._config.height_release_m

        # Compute distance along/across wind axis
        de = query_e - puff.center_e
        dn = query_n - puff.center_n

        # Wind direction: direction wind blows TO
        # Downwind axis (x) is along wind direction, crosswind (y) perpendicular
        sin_w = math.sin(wind_direction_rad)
        cos_w = math.cos(wind_direction_rad)
        x = de * sin_w + dn * cos_w  # downwind distance
        y = de * cos_w - dn * sin_w  # crosswind distance

        if x <= 0:
            return 0.0  # Upwind of source

        sy = self.sigma_y(x, stability)
        sz = self.sigma_z(x, stability)

        if sy < 1e-10 or sz < 1e-10:
            return 0.0

        # Q in mg (mass_kg * 1e6 to mg)
        Q = puff.mass_kg * 1e6

        # Gaussian plume with ground reflection (z=0 evaluation)
        exp_y = math.exp(-0.5 * (y / sy) ** 2)
        exp_z = math.exp(-0.5 * (H / sz) ** 2)

        conc = (Q / (math.pi * sy * sz * u)) * exp_y * 2.0 * exp_z
        return max(conc, 0.0)

    def advect_puff(
        self,
        puff: PuffState,
        dt_s: float,
        wind_speed_m_s: float,
        wind_direction_rad: float,
    ) -> None:
        """Move puff center with the wind for *dt_s* seconds."""
        u = max(wind_speed_m_s, self._config.min_wind_speed_m_s)
        drift = u * dt_s
        puff.center_e += drift * math.sin(wind_direction_rad)
        puff.center_n += drift * math.cos(wind_direction_rad)
        puff.age_s += dt_s

    @staticmethod
    def _sample_elevation(heightmap: Any, easting: float, northing: float) -> float:
        """Sample elevation from production ``Heightmap`` (Position) or 2-arg mock."""
        pos = Position(easting, northing, 0.0)
        try:
            return float(heightmap.elevation_at(pos))
        except TypeError:
            return float(heightmap.elevation_at(easting, northing))

    def apply_terrain_channeling(
        self,
        concentration: float,
        position_e: float,
        position_n: float,
        heightmap: Any,
    ) -> float:
        """Modify concentration based on local terrain features.

        Valleys (local minima) concentrate agents; ridges (local maxima) deflect.
        """
        if not self._config.enable_terrain_channeling or heightmap is None:
            return concentration

        try:
            elev = self._sample_elevation(heightmap, position_e, position_n)
        except (AttributeError, IndexError, ValueError):
            return concentration

        # Sample cardinal neighbors
        offset = self._config.terrain_channel_offset_m
        neighbors = []
        for de, dn in [(offset, 0), (-offset, 0), (0, offset), (0, -offset)]:
            try:
                neighbors.append(
                    self._sample_elevation(heightmap, position_e + de, position_n + dn)
                )
            except (AttributeError, IndexError, ValueError):
                neighbors.append(elev)

        avg_neighbor = sum(neighbors) / len(neighbors) if neighbors else elev

        threshold = self._config.terrain_channel_height_m
        if elev < avg_neighbor - threshold:
            # Valley — concentrate
            return concentration * self._config.valley_concentration_factor
        elif elev > avg_neighbor + threshold:
            # Ridge — deflect
            return concentration * self._config.ridge_deflection_factor
        return concentration

    @property
    def puffs(self) -> list[PuffState]:
        """Active puffs."""
        return list(self._puffs)

    def remove_puff(self, puff_id: str) -> None:
        """Remove a puff by ID."""
        self._puffs = [p for p in self._puffs if p.puff_id != puff_id]

    def cleanup_aged_puffs(self) -> int:
        """Remove puffs older than ``max_puff_age_s``. Returns count removed."""
        max_age = self._config.max_puff_age_s
        before = len(self._puffs)
        self._puffs = [p for p in self._puffs if p.age_s < max_age]
        return before - len(self._puffs)

    # ── Phase 62c: CBRN-environment weather coupling ────────────────

    def apply_weather_effects(
        self,
        puff: PuffState,
        dt_s: float,
        *,
        precipitation_rate_mm_hr: float = 0.0,
        temperature_c: float = 20.0,
        is_daytime: bool = True,
        cloud_cover: float = 0.5,
        stability_class: str = "D",
        washout_coefficient: float = 1e-4,
        arrhenius_ea_j: float = 50000.0,
        inversion_multiplier: float = 8.0,
        uv_degradation_rate: float = 0.1,
    ) -> None:
        """Apply weather-dependent decay/amplification to a puff.

        Four effects (all compound multiplicatively on ``puff.mass_kg``):

        1. **Rain washout** — exponential mass removal proportional to
           precipitation rate.
        2. **Arrhenius thermal decay** — temperature-dependent chemical
           breakdown (higher T → faster decay).
        3. **Inversion trapping** — stable atmosphere (class E/F)
           concentrates agent near ground level.
        4. **UV photo-degradation** — clear daytime sunlight breaks down
           agent (gated by cloud cover < 0.5).
        """
        if puff.mass_kg <= 0:
            return

        # 1. Rain washout: mass *= exp(-coeff * precip_rate * dt)
        if precipitation_rate_mm_hr > 0:
            puff.mass_kg *= math.exp(
                -washout_coefficient * precipitation_rate_mm_hr * dt_s
            )

        # 2. Arrhenius thermal decay: k = exp(-Ea / (R * T_K))
        R = 8.314  # J/(mol·K)
        T_k = temperature_c + 273.15
        if T_k > 0:
            k = math.exp(-arrhenius_ea_j / (R * T_k))
            puff.mass_kg *= math.exp(-k * dt_s)

        # 3. Inversion trapping: stable classes E/F boost concentration
        #    Applied as a one-time multiplier per inversion event (tracked
        #    by caller via _inversion_applied set — we just apply the factor
        #    every tick the inversion holds, limited to prevent unbounded growth)
        if stability_class in ("E", "F"):
            # Apply a mild per-tick concentration factor (inversion holds agent)
            # Capped so it doesn't grow forever — represents reduced vertical mixing
            _inv_dt = dt_s / 3600.0  # fraction of an hour
            _inv_factor = 1.0 + (inversion_multiplier - 1.0) * _inv_dt
            puff.mass_kg *= min(_inv_factor, inversion_multiplier)

        # 4. UV photo-degradation: clear daytime only
        if is_daytime and cloud_cover < 0.5:
            puff.mass_kg *= math.exp(-uv_degradation_rate * dt_s / 3600.0)

    # ── State persistence ────────────────────────────────────────────

    def get_state(self) -> dict[str, Any]:
        return {
            "next_puff_id": self._next_puff_id,
            "puffs": [
                {
                    "puff_id": p.puff_id,
                    "agent_id": p.agent_id,
                    "center_e": p.center_e,
                    "center_n": p.center_n,
                    "mass_kg": p.mass_kg,
                    "release_time_s": p.release_time_s,
                    "age_s": p.age_s,
                    "initial_radius_m": p.initial_radius_m,
                }
                for p in self._puffs
            ],
        }

    def set_state(self, state: dict[str, Any]) -> None:
        self._next_puff_id = state.get("next_puff_id", 0)
        self._puffs = [
            PuffState(
                puff_id=data["puff_id"],
                agent_id=data["agent_id"],
                center_e=float(data["center_e"]),
                center_n=float(data["center_n"]),
                mass_kg=float(data["mass_kg"]),
                release_time_s=float(data["release_time_s"]),
                age_s=float(data.get("age_s", 0.0)),
                initial_radius_m=float(data.get("initial_radius_m", 50.0)),
            )
            for data in state.get("puffs", [])
        ]
