"""Sensor definitions, loading, and runtime sensor management.

Each sensor type is defined in a YAML file under ``data/sensors/``.
:class:`SensorInstance` wraps a definition with runtime state (operational
status from equipment condition).  :class:`SensorSuite` groups all sensors
on a single unit.
"""

from __future__ import annotations

import enum
import math
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.strict_yaml import load_yaml_unique
from stochastic_warfare.core.types import Domain
from stochastic_warfare.detection.signatures import SignatureDomain
from stochastic_warfare.entities.equipment import EquipmentItem

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class SensorType(enum.IntEnum):
    """Sensor technology classification."""

    VISUAL = 0
    THERMAL = 1
    RADAR = 2
    PASSIVE_ACOUSTIC = 3
    ACTIVE_SONAR = 4
    PASSIVE_SONAR = 5
    ESM = 6
    SEISMIC = 7
    MAD = 8
    NVG = 9


# Production-supported mapping from sensor type to the signature domain it reads.
_SENSOR_TO_SIGNATURE_DICT: dict[SensorType, SignatureDomain] = {
    SensorType.VISUAL: SignatureDomain.VISUAL,
    SensorType.NVG: SignatureDomain.VISUAL,
    SensorType.THERMAL: SignatureDomain.THERMAL,
    SensorType.RADAR: SignatureDomain.RADAR,
    SensorType.PASSIVE_ACOUSTIC: SignatureDomain.ACOUSTIC,
    SensorType.ACTIVE_SONAR: SignatureDomain.ACOUSTIC,
    SensorType.PASSIVE_SONAR: SignatureDomain.ACOUSTIC,
    SensorType.ESM: SignatureDomain.ELECTROMAGNETIC,
}
_SENSOR_TO_SIGNATURE: Mapping[SensorType, SignatureDomain] = MappingProxyType(
    _SENSOR_TO_SIGNATURE_DICT,
)


def signature_domain_for_sensor_type(
    sensor_type: SensorType,
) -> SignatureDomain:
    """Return the production detection domain for *sensor_type*.

    Enum members without an implemented production detection path are rejected
    explicitly rather than being treated as a sensor that can never detect.
    """
    if type(sensor_type) is SensorType:
        domain = _SENSOR_TO_SIGNATURE_DICT.get(sensor_type)
        if domain is not None:
            return domain
        raise ValueError(
            f"SensorType {sensor_type.name} has no production detection domain",
        )
    if not isinstance(sensor_type, SensorType):
        raise TypeError(
            f"sensor_type must be a SensorType, got {type(sensor_type).__name__}",
        )
    try:
        return _SENSOR_TO_SIGNATURE_DICT[sensor_type]
    except KeyError as exc:
        raise ValueError(
            f"SensorType {sensor_type.name} has no production detection domain",
        ) from exc


# ---------------------------------------------------------------------------
# Measurement-error & covariance model schemas (Phase 131 / REM-044)
# ---------------------------------------------------------------------------


class MeasurementModelKind(str, enum.Enum):
    """Closed classification of sensor positional-covariance models."""

    POLAR_RANGE_BEARING = "polar_range_bearing"
    BEARING_ONLY = "bearing_only"
    EXACT_NOISE_FREE = "exact_noise_free"
    UNSUPPORTED_POSITIONAL_FUSION = "unsupported_positional_fusion"


class MeasurementSourceTier(str, enum.Enum):
    """Authoritative source classification per repository research policy."""

    TIER_1 = "tier_1"
    TIER_2 = "tier_2"
    TIER_1_2_SYNTHESIS = "tier_1_2_synthesis"


def _strict_nonempty_text(value: Any, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    return value


def _strict_finite_float(
    value: Any,
    field_name: str,
    *,
    positive: bool = False,
    non_negative: bool = False,
    upper_bound: float | None = None,
    strict_upper: bool = False,
    lower_bound: float | None = None,
    strict_lower: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{field_name} must be a finite number")
    if positive and normalized <= 0.0:
        raise ValueError(f"{field_name} must be positive")
    if non_negative and normalized < 0.0:
        raise ValueError(f"{field_name} must be non-negative")
    if lower_bound is not None:
        if strict_lower and normalized <= lower_bound:
            raise ValueError(f"{field_name} must be greater than {lower_bound}")
        if not strict_lower and normalized < lower_bound:
            raise ValueError(f"{field_name} must be at least {lower_bound}")
    if upper_bound is not None:
        if strict_upper and normalized >= upper_bound:
            raise ValueError(f"{field_name} must be less than {upper_bound}")
        if not strict_upper and normalized > upper_bound:
            raise ValueError(f"{field_name} must be at most {upper_bound}")
    return normalized


class MeasurementModelProvenance(BaseModel):
    """Traceable authoritative provenance for one sensor measurement model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_tier: MeasurementSourceTier
    citation: str
    model_basis: str
    assumptions: str
    source_urls: tuple[str, ...] = ()

    @field_validator("citation", "model_basis", "assumptions", mode="before")
    @classmethod
    def _validate_text(cls, value: Any, info: Any) -> str:
        return _strict_nonempty_text(value, info.field_name)

    @field_validator("source_urls", mode="before")
    @classmethod
    def _validate_urls(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise ValueError("source_urls must be a sequence of non-empty strings")
        return tuple(
            _strict_nonempty_text(item, f"source_urls[{index}]")
            for index, item in enumerate(value)
        )


class MeasurementOperatingEnvelope(BaseModel):
    """Physical range validity envelope (SI meters) for measurement covariance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_range_m: float = 0.0
    max_range_m: float
    range_basis: Literal["slant_3d", "horizontal_enu"] = "slant_3d"

    @field_validator("min_range_m", mode="before")
    @classmethod
    def _validate_min_range(cls, value: Any) -> float:
        return _strict_finite_float(value, "min_range_m", non_negative=True)

    @field_validator("max_range_m", mode="before")
    @classmethod
    def _validate_max_range(cls, value: Any) -> float:
        return _strict_finite_float(value, "max_range_m", positive=True)

    @model_validator(mode="after")
    def _validate_bounds(self) -> MeasurementOperatingEnvelope:
        if self.min_range_m > self.max_range_m:
            raise ValueError("operating_envelope min_range_m must not exceed max_range_m")
        return self


class PolarRangeBearingMeasurementModel(BaseModel):
    """Sourced 1-sigma polar range & bearing error model in SI meters and degrees.

    Combined radial 1-sigma is ``hypot(range_sigma_floor_m, range_sigma_fraction * r)``.
    Polar covariance ``[[sigma_r^2, rho*sigma_r*sigma_theta], [rho*sigma_r*sigma_theta, sigma_theta^2]]``
    is mapped into horizontal ENU via exact unbiased converted measurement (UCM)
    propagation (Longbin et al., IEEE TAES 1998; Duan et al., IEEE TAES 2004;
    Bar-Shalom et al., 2001).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[MeasurementModelKind.POLAR_RANGE_BEARING] = (
        MeasurementModelKind.POLAR_RANGE_BEARING
    )
    range_sigma_floor_m: float
    range_sigma_fraction: float = 0.0
    bearing_sigma_deg: float
    range_bearing_correlation: float = 0.0
    operating_envelope: MeasurementOperatingEnvelope
    provenance: MeasurementModelProvenance

    @field_validator("range_sigma_floor_m", mode="before")
    @classmethod
    def _validate_range_floor(cls, value: Any) -> float:
        return _strict_finite_float(value, "range_sigma_floor_m", positive=True)

    @field_validator("range_sigma_fraction", mode="before")
    @classmethod
    def _validate_range_fraction(cls, value: Any) -> float:
        return _strict_finite_float(
            value,
            "range_sigma_fraction",
            non_negative=True,
            upper_bound=1.0,
        )

    @field_validator("bearing_sigma_deg", mode="before")
    @classmethod
    def _validate_bearing_sigma(cls, value: Any) -> float:
        return _strict_finite_float(
            value,
            "bearing_sigma_deg",
            positive=True,
            upper_bound=90.0,
        )

    @field_validator("range_bearing_correlation", mode="before")
    @classmethod
    def _validate_correlation(cls, value: Any) -> float:
        return _strict_finite_float(
            value,
            "range_bearing_correlation",
            lower_bound=-1.0,
            strict_lower=True,
            upper_bound=1.0,
            strict_upper=True,
        )


class BearingOnlyMeasurementModel(BaseModel):
    """Explicit classification for passive angle-of-arrival / bearing-only sensors.

    Single-sensor observations measure bearing (1-sigma ``bearing_sigma_deg``)
    and do not measure range.  Positional fusion uses uniform range support
    over the active operating range envelope ``[min_range_m, max_range_m]``
    (Blackman & Popoli, 1999, Sec. 5.2.3), leaking zero ground-truth range.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[MeasurementModelKind.BEARING_ONLY] = (
        MeasurementModelKind.BEARING_ONLY
    )
    bearing_sigma_deg: float
    range_support: Literal["uniform_operating_envelope"] = "uniform_operating_envelope"
    operating_envelope: MeasurementOperatingEnvelope
    provenance: MeasurementModelProvenance

    @field_validator("bearing_sigma_deg", mode="before")
    @classmethod
    def _validate_bearing_sigma(cls, value: Any) -> float:
        return _strict_finite_float(
            value,
            "bearing_sigma_deg",
            positive=True,
            upper_bound=90.0,
        )

    @model_validator(mode="after")
    def _validate_nondegenerate_envelope(self) -> BearingOnlyMeasurementModel:
        if self.operating_envelope.max_range_m <= self.operating_envelope.min_range_m:
            raise ValueError(
                "bearing_only operating_envelope requires max_range_m > min_range_m",
            )
        return self


class ExactNoiseFreeMeasurementModel(BaseModel):
    """Explicit noise-free observation model (zero covariance, constrained update).

    Reserved for declared noise-free controls; catalog sensor files cannot use
    this classification to evade sourced error envelopes.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[MeasurementModelKind.EXACT_NOISE_FREE] = (
        MeasurementModelKind.EXACT_NOISE_FREE
    )
    operating_envelope: MeasurementOperatingEnvelope
    provenance: MeasurementModelProvenance


class UnsupportedPositionalMeasurementModel(BaseModel):
    """Explicit fail-closed classification for sensors incapable of positional fusion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[MeasurementModelKind.UNSUPPORTED_POSITIONAL_FUSION] = (
        MeasurementModelKind.UNSUPPORTED_POSITIONAL_FUSION
    )
    unsupported_reason: str
    provenance: MeasurementModelProvenance

    @field_validator("unsupported_reason", mode="before")
    @classmethod
    def _validate_reason(cls, value: Any) -> str:
        return _strict_nonempty_text(value, "unsupported_reason")


SensorMeasurementModel = Annotated[
    PolarRangeBearingMeasurementModel
    | BearingOnlyMeasurementModel
    | ExactNoiseFreeMeasurementModel
    | UnsupportedPositionalMeasurementModel,
    Field(discriminator="kind"),
]


# ---------------------------------------------------------------------------
# Pydantic definition
# ---------------------------------------------------------------------------


class SensorDefinition(BaseModel):
    """Pydantic model validated from YAML sensor files."""

    model_config = ConfigDict(extra="forbid")

    sensor_id: str
    sensor_type: str  # "VISUAL", "THERMAL", "RADAR", etc.
    display_name: str
    max_range_m: float
    detection_threshold: float  # minimum SNR for detection (dB)
    false_alarm_rate: float = 1e-6
    scan_time_s: float = 1.0
    scan_interval_ticks: int = Field(default=1, ge=1)

    # Radar-specific
    frequency_mhz: float | None = None
    peak_power_w: float | None = None
    antenna_gain_dbi: float | None = None
    antenna_height_m: float = 2.0

    # Sonar-specific
    source_level_db: float | None = None  # active sonar only
    directivity_index_db: float = 0.0

    # General
    min_range_m: float = 0.0
    fov_deg: float = 360.0
    boresight_offset_deg: float = 0.0  # sensor boresight offset from unit heading
    requires_los: bool = True
    detects_domain: list[str] = Field(default_factory=list)
    target_domains: list[str] = Field(default_factory=list)
    measurement_model: SensorMeasurementModel | None = None

    @model_validator(mode="after")
    def _validate_measurement_model_contract(self) -> SensorDefinition:
        model = self.measurement_model
        if model is None:
            return self
        sensor_type = self.parsed_sensor_type()
        if (
            sensor_type in {SensorType.ESM, SensorType.PASSIVE_SONAR}
            and model.kind is MeasurementModelKind.POLAR_RANGE_BEARING
        ):
            raise ValueError(
                f"Passive {sensor_type.name} sensor {self.sensor_id!r} cannot declare "
                "polar_range_bearing; classify as bearing_only or unsupported_positional_fusion",
            )
        envelope = getattr(model, "operating_envelope", None)
        if envelope is not None:
            if self.min_range_m < envelope.min_range_m - 1e-9:
                raise ValueError(
                    f"Sensor {self.sensor_id!r} min_range_m ({self.min_range_m}) is below "
                    f"measurement_model operating_envelope.min_range_m ({envelope.min_range_m})",
                )
            if self.max_range_m > envelope.max_range_m + 1e-9:
                raise ValueError(
                    f"Sensor {self.sensor_id!r} max_range_m ({self.max_range_m}) exceeds "
                    f"measurement_model operating_envelope.max_range_m ({envelope.max_range_m})",
                )
        return self

    def parsed_sensor_type(self) -> SensorType:
        """Return the enum value for this definition's sensor_type string."""
        return SensorType[self.sensor_type.upper()]

    def effective_target_domains(self) -> set[str]:
        """Return the unit domains this sensor attachment may detect.

        Empty catalog metadata preserves the legacy unconstrained definition.
        The production loadout boundary publishes a non-empty, mapping-owned
        domain envelope for every live authored sensor.
        """
        if self.target_domains:
            return {domain.upper() for domain in self.target_domains}
        return {domain.name for domain in Domain}


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


class SensorLoader:
    """Load and cache :class:`SensorDefinition` instances from YAML files."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._definitions: dict[str, SensorDefinition] = {}

    def load_definition(self, path: Path) -> SensorDefinition:
        """Load and validate a single YAML sensor definition."""
        with open(path, encoding="utf-8") as definition_file:
            raw = load_yaml_unique(definition_file)
        defn = SensorDefinition.model_validate(raw)
        if defn.measurement_model is None:
            raise ValueError(
                f"{path}: catalog sensor {defn.sensor_id!r} must declare a sourced measurement_model",
            )
        if defn.measurement_model.kind is MeasurementModelKind.EXACT_NOISE_FREE:
            raise ValueError(
                f"{path}: catalog sensor {defn.sensor_id!r} cannot declare exact_noise_free",
            )
        if defn.sensor_id in self._definitions:
            raise ValueError(
                f"Duplicate sensor_id {defn.sensor_id!r} while loading {path}",
            )
        self._definitions[defn.sensor_id] = defn
        return defn

    def load_all(self) -> None:
        """Recursively load all ``*.yaml`` files under *data_dir*."""
        for yaml_path in sorted(self._data_dir.rglob("*.yaml")):
            self.load_definition(yaml_path)
        logger.info("Loaded %d sensor definitions", len(self._definitions))

    def get_definition(self, sensor_id: str) -> SensorDefinition:
        """Return a loaded definition.  Raises ``KeyError`` if not found."""
        return self._definitions[sensor_id]

    def available_sensors(self) -> list[str]:
        """Return sorted list of loaded sensor identifiers."""
        return sorted(self._definitions.keys())

    def definitions(self) -> Mapping[str, SensorDefinition]:
        """Return a read-only snapshot of loaded sensor definitions."""
        return MappingProxyType(dict(self._definitions))


# ---------------------------------------------------------------------------
# Runtime sensor instance
# ---------------------------------------------------------------------------


_ALL_DOMAIN_NAMES: frozenset[str] = frozenset(domain.name for domain in Domain)
_DOMAIN_NAME_TO_ENUM: dict[str, Domain] = {domain.name: domain for domain in Domain}


class SensorInstance:
    """Runtime sensor on a specific unit — wraps definition + operational state.

    Parameters
    ----------
    definition:
        The sensor's YAML-loaded specification.
    equipment:
        Optional link to an :class:`EquipmentItem` for condition tracking.
    """

    def __init__(
        self,
        definition: SensorDefinition,
        equipment: EquipmentItem | None = None,
    ) -> None:
        self.definition = definition
        self.equipment = equipment
        self._sensor_type = definition.parsed_sensor_type()
        self._cached_domains_defn: SensorDefinition | None = None
        self._cached_target_domains_list: list[str] | None = None
        self._cached_single_domain_str: str | None = None
        self._cached_supported_domains: frozenset[Domain] = frozenset()
        self._cached_supported_domain_names: frozenset[str] = frozenset()
        self._prime_target_domains_cache(definition)

    def _prime_target_domains_cache(self, defn: SensorDefinition) -> None:
        if type(defn) is not SensorDefinition:
            return
        raw_domains = defn.target_domains
        if not raw_domains:
            return
        if type(raw_domains) is list and all(type(item) is str for item in raw_domains):
            supported_names = frozenset(item.upper() for item in raw_domains)
            supported_domains = frozenset(
                _DOMAIN_NAME_TO_ENUM[name]
                for name in supported_names
                if name in _DOMAIN_NAME_TO_ENUM
            )
            self._cached_domains_defn = defn
            self._cached_target_domains_list = list(raw_domains)
            self._cached_single_domain_str = raw_domains[0] if len(raw_domains) == 1 else None
            self._cached_supported_domains = supported_domains
            self._cached_supported_domain_names = supported_names

    def _fast_supported_domains(self) -> tuple[bool, frozenset[Domain] | None]:
        """Return ``(ok, domains)`` where ``None`` means unconstrained, for hot-path hoisting."""
        defn = self.definition
        if type(defn) is not SensorDefinition:
            return False, None
        raw_domains = defn.target_domains
        if not raw_domains:
            return True, None
        if defn is self._cached_domains_defn:
            single = self._cached_single_domain_str
            if single is not None and type(raw_domains) is list and len(raw_domains) == 1 and raw_domains[0] is single:
                return True, self._cached_supported_domains
            if raw_domains == self._cached_target_domains_list:
                return True, self._cached_supported_domains
        if type(raw_domains) is list and all(type(item) is str for item in raw_domains):
            self._prime_target_domains_cache(defn)
            return True, self._cached_supported_domains
        return False, None

    @property
    def sensor_id(self) -> str:
        return self.definition.sensor_id

    @property
    def sensor_type(self) -> SensorType:
        return self._sensor_type

    @property
    def operational(self) -> bool:
        """True if the sensor is functional (equipment condition > 0)."""
        equip = self.equipment
        if equip is None:
            return True
        return equip.operational and equip.condition > 0.0

    @property
    def effective_range(self) -> float:
        """Max detection range degraded by equipment condition."""
        equip = self.equipment
        if equip is None:
            return self.definition.max_range_m
        return self.definition.max_range_m * equip.condition

    def supports_target_domain(self, domain: Domain | str) -> bool:
        """Return whether the live mapping permits detection of *domain*."""
        if type(domain) is Domain:
            defn = self.definition
            if type(defn) is SensorDefinition:
                raw_domains = defn.target_domains
                if not raw_domains:
                    return True
                if defn is self._cached_domains_defn:
                    single = self._cached_single_domain_str
                    if (
                        single is not None
                        and type(raw_domains) is list
                        and len(raw_domains) == 1
                        and raw_domains[0] is single
                    ):
                        return domain in self._cached_supported_domains
                    if raw_domains == self._cached_target_domains_list:
                        return domain in self._cached_supported_domains
                if type(raw_domains) is list and all(type(item) is str for item in raw_domains):
                    self._prime_target_domains_cache(defn)
                    return domain in self._cached_supported_domains
            return domain.name in defn.effective_target_domains()
        if isinstance(domain, Domain):
            domain_name = domain.name
        elif isinstance(domain, str) and domain and domain == domain.strip():
            domain_name = domain.upper()
        else:
            raise TypeError("target domain must be a Domain or non-empty string")
        if domain_name not in _DOMAIN_NAME_TO_ENUM:
            raise ValueError(f"Unknown target domain {domain_name!r}")
        defn = self.definition
        if type(defn) is SensorDefinition:
            raw_domains = defn.target_domains
            if not raw_domains:
                return True
            if defn is self._cached_domains_defn:
                single = self._cached_single_domain_str
                if (
                    single is not None
                    and type(raw_domains) is list
                    and len(raw_domains) == 1
                    and raw_domains[0] is single
                ):
                    return domain_name in self._cached_supported_domain_names
                if raw_domains == self._cached_target_domains_list:
                    return domain_name in self._cached_supported_domain_names
            if type(raw_domains) is list and all(type(item) is str for item in raw_domains):
                self._prime_target_domains_cache(defn)
                return domain_name in self._cached_supported_domain_names
        return domain_name in defn.effective_target_domains()

    def get_state(self) -> dict[str, Any]:
        return {
            "sensor_id": self.definition.sensor_id,
            "equipment_condition": (
                self.equipment.condition if self.equipment else 1.0
            ),
            "equipment_operational": (
                self.equipment.operational if self.equipment else True
            ),
        }

    def set_state(self, state: dict[str, Any]) -> None:
        if self.equipment is not None:
            self.equipment.condition = state["equipment_condition"]
            self.equipment.operational = state["equipment_operational"]


# ---------------------------------------------------------------------------
# Sensor suite — all sensors on a unit
# ---------------------------------------------------------------------------


class SensorSuite:
    """Collection of all sensors on a single unit."""

    def __init__(self, sensors: list[SensorInstance] | None = None) -> None:
        self._sensors: list[SensorInstance] = sensors or []

    @property
    def sensors(self) -> list[SensorInstance]:
        return list(self._sensors)

    def add_sensor(self, sensor: SensorInstance) -> None:
        self._sensors.append(sensor)

    def sensors_of_type(self, sensor_type: SensorType) -> list[SensorInstance]:
        """Return all sensors of the given type."""
        return [s for s in self._sensors if s.sensor_type == sensor_type]

    def operational_sensors(self) -> list[SensorInstance]:
        """Return all currently operational sensors."""
        return [s for s in self._sensors if s.operational]

    def best_sensor_for(self, sig_domain: SignatureDomain) -> SensorInstance | None:
        """Return the operational sensor with the longest range for *sig_domain*.

        Returns ``None`` if no operational sensor can detect in that domain.
        """
        candidates = [
            s for s in self._sensors
            if (
                s.operational
                and signature_domain_for_sensor_type(s.sensor_type)
                is sig_domain
            )
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda s: s.effective_range)

    def get_state(self) -> dict[str, Any]:
        return {
            "sensors": [s.get_state() for s in self._sensors],
        }

    def set_state(self, state: dict[str, Any]) -> None:
        for i, ss in enumerate(state["sensors"]):
            if i < len(self._sensors):
                self._sensors[i].set_state(ss)
