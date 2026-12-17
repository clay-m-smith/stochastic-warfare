"""Campaign-level historical data models and loader.

Extends the engagement-level :mod:`historical_data` with campaign-specific
structures — multi-day duration, AI expectations, and reinforcement schedules.
:class:`HistoricalCampaign` wraps supported :class:`CampaignScenarioConfig`
fields plus ``documented_outcomes`` and ``ai_expectations`` for validation.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    ModelWrapValidatorHandler,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue, SkipJsonSchema
from pydantic_core import CoreSchema

from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.strict_yaml import load_campaign_yaml
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.campaign_identity import (
    CampaignInputIdentity,
    normalize_campaign_start,
)
from stochastic_warfare.simulation.scenario import (
    NON_RUNTIME_SCENARIO_ROOT_FIELDS,
    CampaignScenarioConfig,
    ObjectiveConfig,
    ReinforcementConfig,
    SideConfig,
    TerrainConfig,
    TickResolutionConfig,
    VictoryConditionConfig,
    parse_campaign_scenario_config,
)
from stochastic_warfare.simulation.scenario_config import _validate_source_values
from stochastic_warfare.validation.contracts import HistoricalMetric

logger = get_logger(__name__)

# Production is authoritative about which source fields are inert. A new
# production field must not be discarded as metadata by this projection.
_METADATA_FIELDS = NON_RUNTIME_SCENARIO_ROOT_FIELDS.difference(CampaignScenarioConfig.model_fields)


def _reject_unsupported_roots(source: Mapping[str, Any]) -> None:
    # Use the same historical projection contract for file input and edited
    # models. model_copy(update=...) does not validate even with extra="forbid".
    unsupported = (source.keys() & CampaignScenarioConfig.model_fields.keys()) - HistoricalCampaign.model_fields.keys()
    if unsupported:
        raise ValidationError.from_exception_data(
            "HistoricalCampaign",
            [{"type": "extra_forbidden", "loc": (k,), "input": source[k]} for k in sorted(unsupported)],
        )


def _check_projectable_sides(sides: list[SideConfig]) -> None:
    """The runtime accepts this legacy input but omits it from normalized configs."""
    for i, side in enumerate(sides):
        if (isinstance(side, SideConfig) and ("roe_level" in side.model_fields_set or side.roe_level is not None)) or (
            isinstance(side, Mapping) and "roe_level" in side
        ):
            raise ValueError(f"sides[{i}].roe_level is input-only in production; it cannot be projected")


def _source_fields(value: Any) -> Any:
    """Unwrap typed children without letting their serializers change values or keys."""
    if isinstance(value, BaseModel):
        value = dict(value)
    if isinstance(value, dict):
        return {key: _source_fields(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_source_fields(child) for child in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError(f"unrepresentable runtime source: {type(value).__name__} is not a scenario source value")


def _parse_typed_runtime(runtime: dict[str, Any]) -> CampaignScenarioConfig:
    """Check a Python model graph without losing its authored-field sets."""
    try:
        canonical = parse_campaign_scenario_config(_source_fields(runtime))
    except (RecursionError, OverflowError) as exc:
        raise ValueError(f"unrepresentable runtime source: {exc}") from exc
    config = CampaignScenarioConfig.model_validate(runtime, strict=True, extra="forbid")
    if config != canonical:
        raise ValueError("typed runtime source does not match its canonical scenario representation")
    return config


# ---------------------------------------------------------------------------
# AI behavior expectations
# ---------------------------------------------------------------------------


class AIExpectation(BaseModel):
    """Expected AI behavior within a time window.

    Used by :class:`AIDecisionValidator` to verify that AI commanders
    make contextually appropriate decisions during campaign validation.
    """

    side: str
    time_range_s: list[float]  # [start_s, end_s]
    expected_posture: str  # "attack", "defend", "withdraw", "culminate"
    description: str = ""
    tolerance: str = "moderate"  # "strict" | "moderate" | "loose"

    @field_validator("time_range_s")
    @classmethod
    def _valid_range(cls, v: list[float]) -> list[float]:
        if len(v) != 2:
            raise ValueError("time_range_s must have exactly [start, end]")
        if v[0] < 0 or v[1] < 0:
            raise ValueError("time_range_s values must be non-negative")
        if v[0] >= v[1]:
            raise ValueError("time_range_s start must be < end")
        return v

    @field_validator("tolerance")
    @classmethod
    def _valid_tolerance(cls, v: str) -> str:
        allowed = {"strict", "moderate", "loose"}
        if v not in allowed:
            raise ValueError(f"tolerance must be one of {allowed}; got {v!r}")
        return v


# ---------------------------------------------------------------------------
# Historical campaign model
# ---------------------------------------------------------------------------


class HistoricalCampaign(CampaignInputIdentity):
    """Complete campaign scenario for validation against historical data.

    Embeds supported fields of :class:`CampaignScenarioConfig` plus
    historical comparison data (``documented_outcomes``, ``sources``,
    ``ai_expectations``).
    """

    model_config = ConfigDict(extra="forbid")

    # --- Supported campaign scenario fields ---
    duration_hours: float
    latitude: float = 0.0
    longitude: float = 0.0
    # None means no authored era. Present values (including YAML null) must
    # pass the production identifier validator; it does not resolve a registry.
    era: Annotated[
        str | SkipJsonSchema[None],
        BeforeValidator(CampaignScenarioConfig._normalized_era_identifier),
    ] = Field(default_factory=lambda: None)
    tick_duration_seconds: Annotated[
        Annotated[float, Field(gt=0)] | None,
        BeforeValidator(CampaignScenarioConfig._positive_uniform_duration),
    ] = None
    tick_resolution: TickResolutionConfig = TickResolutionConfig()
    weather_conditions: dict[str, Any] = {}
    terrain: TerrainConfig
    sides: list[SideConfig]
    objectives: list[ObjectiveConfig] = []
    victory_conditions: list[VictoryConditionConfig] = []
    reinforcements: list[ReinforcementConfig] = []
    calibration_overrides: CalibrationSchema = CalibrationSchema()

    # --- Historical validation fields ---
    documented_outcomes: list[HistoricalMetric] = []
    sources: list[str] = []
    ai_expectations: list[AIExpectation] = []

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        schema = super().__get_pydantic_json_schema__(core_schema, handler)
        properties = handler.resolve_ref_schema(schema)["properties"]
        if handler.mode == "validation":
            # Accepted legacy metadata is input-only, not part of the dump.
            for key in sorted(_METADATA_FIELDS - cls.model_fields.keys()):
                properties[key] = {}
            # Restrict this use of SideConfig, not its shared definition: a
            # combined schema can also contain the ordinary production model.
            side_items = properties["sides"]["items"]
            properties["sides"]["items"] = {**side_items, "not": {"required": ["roe_level"]}}
        return schema

    @model_validator(mode="wrap")
    @classmethod
    def _validate_source(cls, raw: Any, handler: ModelWrapValidatorHandler) -> HistoricalCampaign:
        if not isinstance(raw, Mapping):
            return handler(raw)
        raw = normalize_campaign_start(raw)
        # Keep typed historical evidence; leave unsupported roots for the
        # historical schema to reject even when production knows their names.
        ignored = _METADATA_FIELDS - cls.model_fields.keys()
        source = {k: v for k, v in raw.items() if k not in ignored}
        supported = cls.model_fields.keys() & CampaignScenarioConfig.model_fields.keys()
        _reject_unsupported_roots(source)  # don't let subset validation mask a rejected root
        runtime = {k: v for k, v in source.items() if k in supported}
        try:
            config = parse_campaign_scenario_config(runtime)
        except ValidationError:
            raise
        except (RecursionError, OverflowError) as exc:
            raise ValueError(f"unrepresentable runtime source: {exc}") from exc
        except TypeError:
            # A native caller can supply validated nested model instances,
            # unlike YAML. Require the typed config and its source equivalent
            # to agree; never stringify opaque values or trust a lossy dump.
            config = _parse_typed_runtime(runtime)
        except ValueError:
            # Prefer an existing field error (e.g. a nonfinite uniform clock)
            # to a source-wide JSON error. Never bypass production rejection.
            handler(source)
            raise
        # Reuse parsed children, not their dumps or source-absent defaults.
        _check_projectable_sides(config.sides)
        parsed = {k: getattr(config, k) for k in runtime}
        return handler(source | parsed)

    @property
    def _omitted_source_fields(self) -> set[str]:
        optional = {"era", "tick_duration_seconds"}
        if self.master_seed is None:
            optional.add("master_seed")
        return optional - self.model_fields_set

    def _check_projection_identity_edits(self) -> str | None:
        """Reject unvalidated omission or malformed mutation of era/uniform clock."""
        if self.era is not None and "era" not in self.model_fields_set:
            raise ValueError("HistoricalCampaign cannot omit era while carrying an authored era value")
        normalized_era: str | None = None
        if "era" in self.model_fields_set:
            normalized_era = CampaignScenarioConfig._normalized_era_identifier(self.era)
        if self.tick_duration_seconds is not None and "tick_duration_seconds" not in self.model_fields_set:
            raise ValueError(
                "HistoricalCampaign cannot omit tick_duration_seconds while carrying a duration value",
            )
        if "tick_duration_seconds" in self.model_fields_set:
            CampaignScenarioConfig._positive_uniform_duration(self.tick_duration_seconds)
        return normalized_era

    @model_serializer(mode="wrap")
    def _dump_authored_fields(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo):
        # Leave the serializer return schema inferred from the model's fields.
        self.check_source_identity_edits()
        normalized_era = self._check_projection_identity_edits()
        _reject_unsupported_roots(dict(self))
        _check_projectable_sides(self.sides)
        if info.mode == "json":
            # Pydantic's JSON encoder can turn NaN into null or two distinct
            # mapping keys into the same string. Check before calling it.
            for name in sorted(HistoricalCampaign.model_fields.keys() & CampaignScenarioConfig.model_fields.keys()):
                _validate_source_values(
                    _source_fields(getattr(self, name)),
                    path=f"scenario.{name}",
                    require_string_keys=True,
                )
        data = handler(self)
        # A normal dump/reload must not turn omission into authored null.
        for name in self._omitted_source_fields:
            data.pop(name, None)
        if normalized_era is not None and "era" in data:
            data["era"] = normalized_era
        return data


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


class CampaignDataLoader:
    """Load campaign-level historical scenarios from YAML files."""

    def load(self, path: Path) -> HistoricalCampaign:
        """Load a single campaign definition from *path*.

        Parameters
        ----------
        path:
            Path to the campaign scenario YAML file.

        Returns
        -------
        HistoricalCampaign
            Validated campaign model ready for runner consumption.
        """
        with open(path, encoding="utf-8") as data_file:
            raw = load_campaign_yaml(data_file)
        campaign = HistoricalCampaign.model_validate(raw)
        logger.info("Loaded campaign %r from %s", campaign.name, path)
        return campaign

    @staticmethod
    def to_scenario_config(campaign: HistoricalCampaign) -> CampaignScenarioConfig:
        """Convert a :class:`HistoricalCampaign` to :class:`CampaignScenarioConfig`.

        Strip historical evidence and pass supported fields to the production
        config without materializing an unauthored era or uniform clock.
        """
        if not isinstance(campaign, HistoricalCampaign):
            raise TypeError("campaign must be a HistoricalCampaign")
        campaign.check_source_identity_edits()
        campaign._check_projection_identity_edits()
        _reject_unsupported_roots(dict(campaign))
        omit = _METADATA_FIELDS | campaign._omitted_source_fields
        # Source objects are mutable between ingestion and projection.
        config = _parse_typed_runtime(
            {name: getattr(campaign, name) for name in HistoricalCampaign.model_fields if name not in omit},
        )
        _check_projectable_sides(config.sides)
        return config
