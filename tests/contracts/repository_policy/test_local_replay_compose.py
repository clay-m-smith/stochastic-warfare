"""Structural guard for the local Docker launch; not a replay login test."""

from pathlib import Path

import pytest
import yaml


@pytest.mark.test_evidence("structural_only")
def test_local_replay_compose_uses_genuine_loopback_and_durable_state() -> None:
    root = Path(__file__).resolve().parents[3]
    model = yaml.safe_load((root / "compose.yaml").read_text(encoding="utf-8"))
    app = model["services"]["app"]
    env = app["environment"]

    # On native Linux the listener itself is on the host's loopback; there
    # must not be a bridge peer, a wildcard listener or a second published port.
    assert app["network_mode"] == "host"
    assert env["SW_API_HOST"] == "127.0.0.1"
    assert not app.get("ports")
    assert "SW_REPLAY_TRUSTED_BRIDGE_PEER" not in env
    assert env["FORWARDED_ALLOW_IPS"] == ""
    assert app["pull_policy"] == "never"

    # Replacing the container must preserve both the database and the
    # issuer's hidden sibling directory, without shadowing the image catalog.
    assert env["SW_API_DB_PATH"] == "/var/lib/stochastic-warfare/api_runs.db"
    assert "replay-state" in model["volumes"]
    assert app["volumes"] == ["replay-state:/var/lib/stochastic-warfare"]
