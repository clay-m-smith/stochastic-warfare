"""Campaign validation runner backed by the production runtime factory.

Provides the campaign analog of :class:`ScenarioRunner`: loads a
:class:`HistoricalCampaign`, executes the authoritative runtime construction
boundary, and packages the result for metric extraction and historical
comparison.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, Field, model_validator

from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.battle import BattleConfig
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.engine import (
    EngineConfig,
    SimulationRunResult,
)
from stochastic_warfare.simulation.recorder import RecorderConfig, SimulationRecorder
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    RuntimeProvenance,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.victory import VictoryResult
from stochastic_warfare.validation.campaign_data import CampaignDataLoader, HistoricalCampaign
from stochastic_warfare.validation.campaign_result import (
    CampaignProjectionProvenance,
    CampaignResultSummary,
)

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class CampaignRunnerConfig(BaseModel):
    """Configuration for the campaign runner."""

    data_dir: str = "data"
    engine_config: EngineConfig = EngineConfig()
    campaign_config: CampaignConfig = CampaignConfig()
    battle_config: BattleConfig = BattleConfig()
    snapshot_interval_ticks: int = Field(
        default_factory=lambda data: data["engine_config"].snapshot_interval_ticks,
        ge=0,
        validate_default=True,
    )
    # Regression-only callers may inspect legacy behavior, not infer source identity.
    purpose: Literal["validation", "regression"] = "validation"

    @model_validator(mode="after")
    def _bind_snapshot_interval(self) -> Self:
        """The engine schedules snapshots; normalize the runner spelling to the same value."""
        if self.snapshot_interval_ticks != self.engine_config.snapshot_interval_ticks:
            if "snapshot_interval_ticks" in self.engine_config.model_fields_set:
                raise ValueError("runner and engine snapshot_interval_ticks disagree")
            # Do not overwrite an EngineConfig also in use by another caller.
            self.engine_config = self.engine_config.model_copy(
                update={"snapshot_interval_ticks": self.snapshot_interval_ticks},
            )
        return self


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------


@dataclass
class CampaignRunResult:
    """Result of a single campaign validation run.

    Contains all data needed for metric extraction and AI validation.
    """

    seed: int
    ticks_executed: int
    duration_simulated_s: float
    victory_result: VictoryResult
    recorder: SimulationRecorder | None
    final_units_by_side: dict[str, list[Any]]
    final_morale_states: dict[str, MoraleState]
    terminated_by: str
    run_result: SimulationRunResult | None = None
    runtime_provenance: RuntimeProvenance | None = None
    projection_provenance: CampaignProjectionProvenance | None = None

    def save_summary(self, path: Path) -> None:
        """Save a versioned terminal summary to a new file in an existing directory."""
        if self.projection_provenance is None:
            raise ValueError("cannot save a campaign summary without recorded projection provenance")
        if not self.victory_result.game_over:
            raise ValueError("cannot save a terminal summary for an unfinished campaign")
        if self.terminated_by != self.victory_result.condition_type:
            raise ValueError("campaign terminal cause disagrees with the observed result")
        if self.runtime_provenance is None:
            raise ValueError("cannot save a campaign summary without runtime catalog provenance")
        CampaignResultSummary(
            format="campaign-run-summary-v2",
            catalog_revision=self.runtime_provenance.catalog_revision,
            seed=self.seed,
            ticks_executed=self.ticks_executed,
            duration_simulated_s=self.duration_simulated_s,
            terminated_by=self.terminated_by,
            winning_side=self.victory_result.winning_side,
            projection_provenance=self.projection_provenance,
        ).write_new(path)


# ---------------------------------------------------------------------------
# Campaign runner
# ---------------------------------------------------------------------------


class CampaignRunner:
    """Run a historical campaign scenario through the full simulation engine.

    Converts the campaign to typed scenario configuration, prepares it through
    :class:`SimulationRuntimeFactory.prepare_config`, builds a
    :class:`RuntimeSession`, and exposes one ``run()`` call suitable for Monte
    Carlo iteration.

    Parameters
    ----------
    config:
        Runner configuration.  Defaults are used when ``None``.
    """

    def __init__(self, config: CampaignRunnerConfig | None = None) -> None:
        self._config = config or CampaignRunnerConfig()

    def run(
        self,
        campaign: HistoricalCampaign,
        seed: int | None = None,
    ) -> CampaignRunResult:
        """Execute one campaign run.

        Parameters
        ----------
        campaign:
            Historical campaign scenario definition.
        seed:
            Master PRNG seed. Must agree with an authored master_seed.
            If neither is supplied, use 42.

        Returns
        -------
        CampaignRunResult
            Complete result with recorder, final states, and victory info.
        """
        scenario_config = CampaignDataLoader.to_scenario_config(campaign)
        seed = scenario_config.resolve_run_seed(seed)
        if self._config.purpose == "regression":
            variant = AnalysisVariant(variant_id="campaign-regression")
        else:
            if "era" not in scenario_config.model_fields_set:
                raise ValueError("Historical campaign validation requires an explicit source era")
            variant = AnalysisVariant(variant_id="campaign-validation")
        prepared = SimulationRuntimeFactory().prepare_config(
            scenario_config,
            self._config.data_dir,
            (variant,),
            source_label=f"<campaign:{campaign.name}>",
        )
        engine_config = self._config.engine_config
        if self._config.snapshot_interval_ticks != engine_config.snapshot_interval_ticks:
            raise ValueError("runner and engine snapshot_interval_ticks disagree")
        session = prepared.build(
            variant.variant_id,
            seed=seed,
            max_ticks=engine_config.max_ticks,
            recorder_factory=lambda context: SimulationRecorder(
                context.event_bus,
                RecorderConfig(
                    snapshot_interval_ticks=engine_config.snapshot_interval_ticks,
                ),
            ),
            engine_config=engine_config,
            campaign_config=self._config.campaign_config,
            battle_config=self._config.battle_config,
        )
        run_result = session.run_to_completion()
        if not run_result.authoritative:
            raise RuntimeError(
                "Campaign validation requires strict execution without "
                "suppressed subsystem failures",
            )
        ctx = session.context
        provenance = session.provenance()
        era = provenance.era_provenance
        terminated_by = run_result.victory_result.condition_type or "completed"

        return CampaignRunResult(
            seed=seed,
            ticks_executed=run_result.ticks_executed,
            duration_simulated_s=run_result.duration_s,
            victory_result=run_result.victory_result,
            recorder=session.recorder,
            final_units_by_side={side: list(units) for side, units in ctx.units_by_side.items()},
            final_morale_states=dict(ctx.morale_states),
            terminated_by=terminated_by,
            run_result=run_result,
            runtime_provenance=provenance,
            projection_provenance=CampaignProjectionProvenance(
                projected_source_fingerprint=session.source_fingerprint,
                effective_config_fingerprint=session.config_fingerprint,
                variant_id=session.variant_id,
                authored_registry_id=era.authored_registry_id,
                selected_registry_id=era.selected_registry_id,
                resolved_era=era.resolved_era,
            ),
        )
