"""Short transport regressions only; not calibration or historical validation."""

import hashlib
import json
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from api.config import ApiSettings
from api.frame_read_access import FrameReadGrant, VerifiedFrameReader
from api.main import create_app
from api.schemas import EventItem
from stochastic_warfare.cli import main
from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
from stochastic_warfare.simulation.targeting_exposure import TargetingExposureScope
from stochastic_warfare.tools.serializers import serialize_to_dict
from tests.api.frame_reader_fixture import frame_reader_client as frame_reader_client
from tests.api.test_runtime_persistence import _wait_for_status

_DATA = Path(__file__).resolve().parents[2] / "data"
_EVENTS = "/events?limit=50000"
_FRAMES = "/frames?scope=PRIVILEGED_ENGINE"


async def _get(client: AsyncClient, path: str) -> dict:
    response = await client.get(path)
    assert response.status_code == 200, response.text
    return response.json()


@pytest_asyncio.fixture
async def published(tmp_path: Path, scenario: str):
    database = tmp_path / "runs.db"
    config = ApiSettings(db_path=str(database), data_dir=str(_DATA), artifact_dir=str(tmp_path / "artifacts"))
    reader = None

    async def current_reader() -> VerifiedFrameReader | None:
        return reader

    writer = create_app(config, frame_read_authority=current_reader)
    async with writer.router.lifespan_context(writer):
        async with AsyncClient(transport=ASGITransport(app=writer), base_url="http://test") as client:
            response = await client.post(
                "/api/runs", json={"scenario": scenario, "seed": 42, "max_ticks": 2, "frame_interval": 1},
            )
            assert response.status_code == 202, response.text
            run_id = response.json()["run_id"]
            path = f"/api/runs/{run_id}"
            detail = await _wait_for_status(client, path, {"completed"}, timeout_s=60)
            assert detail["run_id"] == run_id
            events = await _get(client, path + _EVENTS)
            grant = FrameReadGrant(run_id=run_id, scope=TargetingExposureScope.PRIVILEGED_ENGINE)
            reader = VerifiedFrameReader(subject="test-archive-reader", grants=frozenset({grant}))
            frames = await _get(client, path + _FRAMES)
    assert database.is_file()
    return config, detail, events, frames


@pytest.fixture
def settings(published) -> ApiSettings:
    """Start frame_reader_client only after the writer's lifespan has ended."""
    return published[0]


@pytest.mark.e2e
@pytest.mark.asyncio
@pytest.mark.test_evidence("behavioral_oracle")
@pytest.mark.parametrize("scenario,side", [
    ("test_scenario", "blue"),
    ("test_campaign_reinforce", "blue"),
    ("test_campaign_logistics", "blue"),
    ("test_campaign_multi", "blue"),
    ("agincourt", "english"),
    ("73_easting", "blue"),
])
async def test_cli_http_archive_parity(scenario, side, capsys, published, frame_reader_client) -> None:
    assert main(["run", scenario, "--data-root", str(_DATA), "--seed", "42", "--max-ticks", "2"]) == 0
    cli = json.loads(capsys.readouterr().out)
    _, detail, events, frames = published
    result = detail["result"]
    assert cli["seed"] == detail["seed"] == result["seed"] == 42
    assert cli["max_ticks"] == detail["max_ticks"] == cli["ticks_executed"] == result["ticks_executed"] == 2
    assert cli["duration_s"] == result["duration_s"] > 0
    assert cli["authoritative"] is True
    assert cli["execution_mode"] == result["provenance"]["execution_mode"] == "strict"
    assert result["provenance"]["suppressed_failures"] == []
    assert cli["provenance"] == result["provenance"]
    assert cli["catalog_root"] == result["data_root"] == str(_DATA)
    assert cli["scenario_path"] == detail["scenario_path"]
    source = Path(cli["scenario_path"])
    assert source.parent.name == scenario
    assert result["source_fingerprint"] == hashlib.sha256(source.read_bytes()).hexdigest()

    raw = cli["victory"]["winning_side"]
    assert isinstance(raw, str)
    for victory in (cli["victory"], result["victory"]):
        assert victory["condition_type"] == "max_ticks"
        assert victory["status"] == "censored"
        assert victory["winner"] is None
        assert victory["right_censored"] is True
        assert victory["natural_terminal"] is False
        assert victory["winning_side"] == raw
        assert victory["leader_at_cutoff"] == (raw if raw and raw != "draw" else None)

    client, grant = frame_reader_client
    run_id = detail["run_id"]
    path = f"/api/runs/{run_id}"
    assert await _get(client, path) == detail
    assert await _get(client, path + _EVENTS) == events
    # A quiet two-tick prefix is legitimate. Compare every retained event
    # with a fresh production recorder, not just with a second DB read.
    prepared = SimulationRuntimeFactory().prepare(source, _DATA, (AnalysisVariant(variant_id="control"),))
    control = prepared.build("control", seed=42, max_ticks=2, record_events=True)
    assert control.run_to_completion().victory_summary() == result["victory"] == cli["victory"]
    assert control.recorder is not None
    expected = [
        EventItem.model_validate(serialize_to_dict(event)).model_dump(mode="json")
        for event in control.recorder.events
    ]
    assert events["events"] == expected and events["total"] == len(expected)
    assert (await client.get(path + _FRAMES)).status_code == 401
    grant(run_id, side=side)
    assert (await client.get(path + _FRAMES)).status_code == 403
    # The unmodified sources do not publish a side projection. Never substitute the operator view.
    unavailable = await client.get(path + "/frames", params={"scope": "SIDE_FOW", "side": side})
    assert unavailable.status_code == 409
    assert unavailable.json()["detail"] == "Stored SIDE_FOW frame unavailable"
    grant(run_id, privileged=True)
    assert await _get(client, path + _FRAMES) == frames
    assert frames["scope"] == "PRIVILEGED_ENGINE" and frames["viewer_side"] is None
    assert frames["total_frames"] == len(frames["frames"])
    # Latching the cap may publish the final tick again without advancing the clock.
    assert [frame["tick"] for frame in frames["frames"]] in ([1, 2], [1, 2, 2])
