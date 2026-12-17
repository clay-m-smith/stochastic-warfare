"""Target signature profiles and effective-signature computation.

Each unit type has a :class:`SignatureProfile` (loaded from YAML) describing
what it looks like across visual, thermal, radar, acoustic, and EM domains.
:class:`SignatureResolver` computes the *effective* signature given the unit's
current state and environmental conditions.
"""

from __future__ import annotations

import enum
import math
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from stochastic_warfare.core.logging import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class SignatureDomain(enum.IntEnum):
    """Physical domain in which a target can be observed."""

    VISUAL = 0
    THERMAL = 1
    RADAR = 2
    ACOUSTIC = 3
    ELECTROMAGNETIC = 4


# ---------------------------------------------------------------------------
# Pydantic sub-models
# ---------------------------------------------------------------------------


class VisualSignature(BaseModel):
    """Visual-spectrum observable characteristics."""

    model_config = ConfigDict(frozen=True)

    height_m: float = 0.0
    cross_section_m2: float = 1.0
    camouflage_factor: float = 1.0  # 0–1, lower = better camo


class ThermalSignature(BaseModel):
    """Thermal/IR observable characteristics."""

    model_config = ConfigDict(frozen=True)

    emissivity: float = 0.9
    heat_output_kw: float = 0.0
    contrast_modifier: float = 1.0


class RadarSignature(BaseModel):
    """Radar-cross-section (RCS) characteristics by aspect."""

    model_config = ConfigDict(frozen=True)

    rcs_frontal_m2: float = 1.0
    rcs_side_m2: float = 1.0
    rcs_rear_m2: float = 1.0


class AcousticSignature(BaseModel):
    """Acoustic noise characteristics."""

    model_config = ConfigDict(frozen=True)

    noise_db: float = 60.0  # baseline dB at reference speed
    speed_coefficient: float = 3.0  # dB per m/s above idle


class EMSignature(BaseModel):
    """Electromagnetic emission characteristics."""

    model_config = ConfigDict(frozen=True)

    emitting: bool = False
    power_dbm: float = 0.0
    frequency_ghz: float = 0.0


# ---------------------------------------------------------------------------
# Composite profile
# ---------------------------------------------------------------------------

_SIGNATURE_PROFILE_KEYS: frozenset[str] = frozenset({
    "profile_id",
    "unit_type",
    "visual",
    "thermal",
    "radar",
    "acoustic",
    "electromagnetic",
})
_VISUAL_SIGNATURE_KEYS: frozenset[str] = frozenset({
    "height_m",
    "cross_section_m2",
    "camouflage_factor",
})
_THERMAL_SIGNATURE_KEYS: frozenset[str] = frozenset({
    "emissivity",
    "heat_output_kw",
    "contrast_modifier",
})
_RADAR_SIGNATURE_KEYS: frozenset[str] = frozenset({
    "rcs_frontal_m2",
    "rcs_side_m2",
    "rcs_rear_m2",
})
_ACOUSTIC_SIGNATURE_KEYS: frozenset[str] = frozenset({
    "noise_db",
    "speed_coefficient",
})
_EM_SIGNATURE_KEYS: frozenset[str] = frozenset({
    "emitting",
    "power_dbm",
    "frequency_ghz",
})


def _require_signature_identifier(value: Any, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    return value


def _require_signature_float(
    value: Any,
    field_name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be a finite number")
    if min_value is not None and normalized < min_value:
        raise ValueError(f"{field_name} must be >= {min_value}")
    if max_value is not None and normalized > max_value:
        raise ValueError(f"{field_name} must be <= {max_value}")
    return normalized


def _require_signature_mapping(
    value: Any,
    expected_keys: frozenset[str],
    field_name: str,
) -> dict[str, Any]:
    if type(value) is not dict or set(value) != expected_keys:
        raise ValueError(f"{field_name} has invalid key topology")
    return value


def signature_profile_to_state(profile: SignatureProfile) -> dict[str, Any]:
    """Serialize one validated :class:`SignatureProfile` into canonical JSON state."""
    validated = validate_signature_profile(profile)
    return {
        "profile_id": validated.profile_id,
        "unit_type": validated.unit_type,
        "visual": {
            "height_m": float(validated.visual.height_m),
            "cross_section_m2": float(validated.visual.cross_section_m2),
            "camouflage_factor": float(validated.visual.camouflage_factor),
        },
        "thermal": {
            "emissivity": float(validated.thermal.emissivity),
            "heat_output_kw": float(validated.thermal.heat_output_kw),
            "contrast_modifier": float(validated.thermal.contrast_modifier),
        },
        "radar": {
            "rcs_frontal_m2": float(validated.radar.rcs_frontal_m2),
            "rcs_side_m2": float(validated.radar.rcs_side_m2),
            "rcs_rear_m2": float(validated.radar.rcs_rear_m2),
        },
        "acoustic": {
            "noise_db": float(validated.acoustic.noise_db),
            "speed_coefficient": float(validated.acoustic.speed_coefficient),
        },
        "electromagnetic": {
            "emitting": bool(validated.electromagnetic.emitting),
            "power_dbm": float(validated.electromagnetic.power_dbm),
            "frequency_ghz": float(validated.electromagnetic.frequency_ghz),
        },
    }


def signature_profile_from_state(
    state: Any,
    *,
    field_name: str = "signature",
) -> SignatureProfile:
    """Strictly parse and validate a complete serialized :class:`SignatureProfile`."""
    raw = _require_signature_mapping(state, _SIGNATURE_PROFILE_KEYS, field_name)
    profile_id = _require_signature_identifier(
        raw["profile_id"],
        f"{field_name}.profile_id",
    )
    unit_type = _require_signature_identifier(
        raw["unit_type"],
        f"{field_name}.unit_type",
    )

    raw_visual = _require_signature_mapping(
        raw["visual"],
        _VISUAL_SIGNATURE_KEYS,
        f"{field_name}.visual",
    )
    visual = VisualSignature(
        height_m=_require_signature_float(
            raw_visual["height_m"],
            f"{field_name}.visual.height_m",
            min_value=0.0,
        ),
        cross_section_m2=_require_signature_float(
            raw_visual["cross_section_m2"],
            f"{field_name}.visual.cross_section_m2",
            min_value=0.0,
        ),
        camouflage_factor=_require_signature_float(
            raw_visual["camouflage_factor"],
            f"{field_name}.visual.camouflage_factor",
            min_value=0.0,
            max_value=1.0,
        ),
    )

    raw_thermal = _require_signature_mapping(
        raw["thermal"],
        _THERMAL_SIGNATURE_KEYS,
        f"{field_name}.thermal",
    )
    thermal = ThermalSignature(
        emissivity=_require_signature_float(
            raw_thermal["emissivity"],
            f"{field_name}.thermal.emissivity",
            min_value=0.0,
            max_value=1.0,
        ),
        heat_output_kw=_require_signature_float(
            raw_thermal["heat_output_kw"],
            f"{field_name}.thermal.heat_output_kw",
            min_value=0.0,
        ),
        contrast_modifier=_require_signature_float(
            raw_thermal["contrast_modifier"],
            f"{field_name}.thermal.contrast_modifier",
            min_value=0.0,
        ),
    )

    raw_radar = _require_signature_mapping(
        raw["radar"],
        _RADAR_SIGNATURE_KEYS,
        f"{field_name}.radar",
    )
    radar = RadarSignature(
        rcs_frontal_m2=_require_signature_float(
            raw_radar["rcs_frontal_m2"],
            f"{field_name}.radar.rcs_frontal_m2",
            min_value=0.0,
        ),
        rcs_side_m2=_require_signature_float(
            raw_radar["rcs_side_m2"],
            f"{field_name}.radar.rcs_side_m2",
            min_value=0.0,
        ),
        rcs_rear_m2=_require_signature_float(
            raw_radar["rcs_rear_m2"],
            f"{field_name}.radar.rcs_rear_m2",
            min_value=0.0,
        ),
    )

    raw_acoustic = _require_signature_mapping(
        raw["acoustic"],
        _ACOUSTIC_SIGNATURE_KEYS,
        f"{field_name}.acoustic",
    )
    acoustic = AcousticSignature(
        noise_db=_require_signature_float(
            raw_acoustic["noise_db"],
            f"{field_name}.acoustic.noise_db",
            min_value=0.0,
        ),
        speed_coefficient=_require_signature_float(
            raw_acoustic["speed_coefficient"],
            f"{field_name}.acoustic.speed_coefficient",
            min_value=0.0,
        ),
    )

    raw_em = _require_signature_mapping(
        raw["electromagnetic"],
        _EM_SIGNATURE_KEYS,
        f"{field_name}.electromagnetic",
    )
    if type(raw_em["emitting"]) is not bool:
        raise ValueError(f"{field_name}.electromagnetic.emitting must be a strict boolean")
    electromagnetic = EMSignature(
        emitting=raw_em["emitting"],
        power_dbm=_require_signature_float(
            raw_em["power_dbm"],
            f"{field_name}.electromagnetic.power_dbm",
        ),
        frequency_ghz=_require_signature_float(
            raw_em["frequency_ghz"],
            f"{field_name}.electromagnetic.frequency_ghz",
            min_value=0.0,
        ),
    )

    return SignatureProfile(
        profile_id=profile_id,
        unit_type=unit_type,
        visual=visual,
        thermal=thermal,
        radar=radar,
        acoustic=acoustic,
        electromagnetic=electromagnetic,
    )


def validate_signature_profile(
    profile: Any,
    *,
    field_name: str = "signature",
) -> SignatureProfile:
    """Validate that *profile* is an exact, complete, physically bounded SignatureProfile."""
    if type(profile) is not SignatureProfile:
        raise ValueError(f"{field_name} must be an exact SignatureProfile instance")
    if type(profile.visual) is not VisualSignature:
        raise ValueError(f"{field_name}.visual must be an exact VisualSignature instance")
    if type(profile.thermal) is not ThermalSignature:
        raise ValueError(f"{field_name}.thermal must be an exact ThermalSignature instance")
    if type(profile.radar) is not RadarSignature:
        raise ValueError(f"{field_name}.radar must be an exact RadarSignature instance")
    if type(profile.acoustic) is not AcousticSignature:
        raise ValueError(f"{field_name}.acoustic must be an exact AcousticSignature instance")
    if type(profile.electromagnetic) is not EMSignature:
        raise ValueError(f"{field_name}.electromagnetic must be an exact EMSignature instance")
    return signature_profile_from_state(
        {
            "profile_id": profile.profile_id,
            "unit_type": profile.unit_type,
            "visual": {
                "height_m": profile.visual.height_m,
                "cross_section_m2": profile.visual.cross_section_m2,
                "camouflage_factor": profile.visual.camouflage_factor,
            },
            "thermal": {
                "emissivity": profile.thermal.emissivity,
                "heat_output_kw": profile.thermal.heat_output_kw,
                "contrast_modifier": profile.thermal.contrast_modifier,
            },
            "radar": {
                "rcs_frontal_m2": profile.radar.rcs_frontal_m2,
                "rcs_side_m2": profile.radar.rcs_side_m2,
                "rcs_rear_m2": profile.radar.rcs_rear_m2,
            },
            "acoustic": {
                "noise_db": profile.acoustic.noise_db,
                "speed_coefficient": profile.acoustic.speed_coefficient,
            },
            "electromagnetic": {
                "emitting": profile.electromagnetic.emitting,
                "power_dbm": profile.electromagnetic.power_dbm,
                "frequency_ghz": profile.electromagnetic.frequency_ghz,
            },
        },
        field_name=field_name,
    )


class SignatureProfile(BaseModel):
    """Complete immutable signature profile for a unit type — loaded from YAML."""

    model_config = ConfigDict(frozen=True)

    profile_id: str
    unit_type: str
    visual: VisualSignature = Field(default_factory=VisualSignature)
    thermal: ThermalSignature = Field(default_factory=ThermalSignature)
    radar: RadarSignature = Field(default_factory=RadarSignature)
    acoustic: AcousticSignature = Field(default_factory=AcousticSignature)
    electromagnetic: EMSignature = Field(default_factory=EMSignature)

    def to_state(self) -> dict[str, Any]:
        """Return canonical JSON-serializable state for this profile."""
        return signature_profile_to_state(self)

    @classmethod
    def from_state(cls, state: Any) -> SignatureProfile:
        """Strictly reconstruct a validated profile from serialized state."""
        return signature_profile_from_state(state)


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


class SignatureLoader:
    """Load and cache :class:`SignatureProfile` instances from YAML files."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._profiles: dict[str, SignatureProfile] = {}

    def load_profile(self, path: Path) -> SignatureProfile:
        """Load and validate a single YAML signature profile."""
        import yaml

        with open(path) as f:
            raw = yaml.safe_load(f)
        profile = SignatureProfile.model_validate(raw)
        self._profiles[profile.profile_id] = profile
        return profile

    def load_all(self) -> None:
        """Recursively load all ``*.yaml`` files under *data_dir*."""
        for yaml_path in sorted(self._data_dir.rglob("*.yaml")):
            self.load_profile(yaml_path)
        logger.info("Loaded %d signature profiles", len(self._profiles))

    def get_profile(self, profile_id: str) -> SignatureProfile:
        """Return a loaded profile.  Raises ``KeyError`` if not found."""
        return self._profiles[profile_id]

    def available_profiles(self) -> list[str]:
        """Return sorted list of loaded profile identifiers."""
        return sorted(self._profiles.keys())


# ---------------------------------------------------------------------------
# Posture modifiers (ground units)
# ---------------------------------------------------------------------------

# Posture enum values (from ground.py): MOVING=0, HALTED=1, DEFENSIVE=2,
# DUG_IN=3, FORTIFIED=4.  Maps to signature reduction factors.
_POSTURE_VISUAL: dict[int, float] = {
    0: 1.0,   # moving — full signature
    1: 0.8,   # halted
    2: 0.5,   # defensive
    3: 0.3,   # dug in
    4: 0.2,   # fortified
}

_POSTURE_THERMAL: dict[int, float] = {
    0: 1.0,
    1: 0.9,
    2: 0.7,
    3: 0.5,
    4: 0.4,
}


# ---------------------------------------------------------------------------
# Resolver: effective signatures given unit state & environment
# ---------------------------------------------------------------------------


class SignatureResolver:
    """Compute effective signature values given unit state and environment."""

    @staticmethod
    def effective_visual(
        profile: SignatureProfile,
        unit: Any,
        concealment: float = 0.0,
        posture: int = 0,
    ) -> float:
        """Return effective visual cross-section (m^2).

        Parameters
        ----------
        profile:
            The unit's signature profile.
        unit:
            The unit entity (used for future extensions).
        concealment:
            Terrain concealment factor 0–1 (1 = fully concealed).
        posture:
            Ground posture integer (0=MOVING .. 4=FORTIFIED).
        """
        vis = profile.visual
        posture_mod = _POSTURE_VISUAL.get(posture, 1.0)
        return vis.cross_section_m2 * vis.camouflage_factor * (1.0 - concealment) * posture_mod

    @staticmethod
    def effective_thermal(
        profile: SignatureProfile,
        unit: Any,
        thermal_contrast: float = 1.0,
        posture: int = 0,
    ) -> float:
        """Return effective thermal signature (kW equivalent).

        Parameters
        ----------
        thermal_contrast:
            Environmental thermal contrast multiplier (from conditions).
        posture:
            Ground posture integer.
        """
        th = profile.thermal
        posture_mod = _POSTURE_THERMAL.get(posture, 1.0)
        return th.heat_output_kw * th.emissivity * th.contrast_modifier * thermal_contrast * posture_mod

    @staticmethod
    def effective_rcs(
        profile: SignatureProfile,
        unit: Any,
        aspect_angle_deg: float = 0.0,
    ) -> float:
        """Return effective radar cross-section (m^2) for the given aspect.

        *aspect_angle_deg* is the relative bearing from the target's nose:
        0 = frontal, 90 = broadside, 180 = rear.  Intermediate values are
        linearly interpolated between the three cardinal aspects.
        """
        radar = profile.radar
        angle = abs(aspect_angle_deg) % 360
        if angle > 180:
            angle = 360 - angle

        if angle <= 90:
            # frontal → side
            t = angle / 90.0
            return radar.rcs_frontal_m2 * (1 - t) + radar.rcs_side_m2 * t
        else:
            # side → rear
            t = (angle - 90.0) / 90.0
            return radar.rcs_side_m2 * (1 - t) + radar.rcs_rear_m2 * t

    @staticmethod
    def effective_acoustic(
        profile: SignatureProfile,
        unit: Any,
    ) -> float:
        """Return effective acoustic source level (dB).

        For ground/aerial: noise_db + speed_coefficient * speed.
        For naval units with ``noise_signature_base``: uses the submarine
        speed-noise curve base + 20*log10(v/v_quiet) from Phase 2.
        """
        acou = profile.acoustic
        speed = getattr(unit, "speed", 0.0)

        # Naval submarine model (has noise_signature_base)
        noise_base = getattr(unit, "noise_signature_base", None)
        if noise_base is not None and noise_base > 0:
            quiet_speed = 5.0  # knots reference
            if speed > quiet_speed:
                return noise_base + 20.0 * math.log10(speed / quiet_speed)
            return noise_base

        # General model
        return acou.noise_db + acou.speed_coefficient * speed

    @staticmethod
    def effective_em(
        profile: SignatureProfile,
        unit: Any,
    ) -> float:
        """Return effective EM emission power (dBm).

        Returns ``-inf`` if not emitting.
        """
        em = profile.electromagnetic
        if not em.emitting:
            return float("-inf")
        return em.power_dbm
