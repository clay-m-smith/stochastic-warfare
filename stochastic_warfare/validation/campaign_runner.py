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

from pydantic import BaseModel, ConfigDict, Field, model_validator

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
    PreparedScenario,
    RuntimeProvenance,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import CampaignScenarioConfig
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

    model_config = ConfigDict(extra="forbid")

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
        if not self.runtime_provenance.authoritative:
            raise ValueError("cannot save a campaign summary from non-authoritative runtime provenance")
        if self.run_result is not None and not self.run_result.authoritative:
            raise ValueError("cannot save a campaign summary from a non-authoritative run result")
        era = self.runtime_provenance.era_provenance
        projection = self.projection_provenance
        if (
            projection.authored_registry_id != era.authored_registry_id
            or projection.selected_registry_id != era.selected_registry_id
            or projection.resolved_era != era.resolved_era
        ):
            raise ValueError("projection provenance era identity disagrees with runtime provenance")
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

    @property
    def variant_id(self) -> Literal["campaign-validation", "campaign-regression"]:
        """Return the factory variant ID bound to this runner's purpose."""
        return "campaign-regression" if self._config.purpose == "regression" else "campaign-validation"

    def _prepare_scenario_config(
        self,
        scenario_config: CampaignScenarioConfig,
        *,
        campaign_name: str,
    ) -> PreparedScenario:
        if self._config.purpose != "regression" and "era" not in scenario_config.model_fields_set:
            raise ValueError("Historical campaign validation requires an explicit source era")
        variant = AnalysisVariant(variant_id=self.variant_id)
        return SimulationRuntimeFactory().prepare_config(
            scenario_config,
            self._config.data_dir,
            (variant,),
            source_label=f"<campaign:{campaign_name}>",
        )

    def prepare(self, campaign: HistoricalCampaign) -> PreparedScenario:
        """Project *campaign* and resolve era exclusively through :class:`SimulationRuntimeFactory`."""
        scenario_config = CampaignDataLoader.to_scenario_config(campaign)
        return self._prepare_scenario_config(scenario_config, campaign_name=campaign.name)

    def build_session(
        self,
        campaign: HistoricalCampaign,
        seed: int | None = None,
    ) -> RuntimeSession:
        """Build a strict production :class:`RuntimeSession` for *campaign*."""
        scenario_config = CampaignDataLoader.to_scenario_config(campaign)
        resolved_seed = scenario_config.resolve_run_seed(seed)
        prepared = self._prepare_scenario_config(scenario_config, campaign_name=campaign.name)
        engine_config = self._config.engine_config
        if self._config.snapshot_interval_ticks != engine_config.snapshot_interval_ticks:
            raise ValueError("runner and engine snapshot_interval_ticks disagree")
        return prepared.build(
            self.variant_id,
            seed=resolved_seed,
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

    @staticmethod
    def collect_result(
        session: RuntimeSession,
        run_result: SimulationRunResult,
    ) -> CampaignRunResult:
        """Package a completed strict :class:`RuntimeSession` into :class:`CampaignRunResult`."""
        if not run_result.authoritative:
            raise RuntimeError(
                "Campaign validation requires strict execution without "
                "suppressed subsystem failures",
            )
        if session.variant_id not in {"campaign-validation", "campaign-regression"}:
            raise ValueError(f"unsupported campaign runner variant_id {session.variant_id!r}")
        provenance = session.provenance()
        if not provenance.authoritative:
            raise RuntimeError(
                "Campaign validation requires authoritative runtime provenance",
            )
        ctx = session.context
        era = provenance.era_provenance
        terminated_by = run_result.victory_result.condition_type or "completed"

        return CampaignRunResult(
            seed=session.seed,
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
        session = self.build_session(campaign, seed=seed)
        run_result = session.run_to_completion()
        return self.collect_result(session, run_result)
