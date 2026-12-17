"""Only generated credentials and isolated, throwaway state. No run DB or jobs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import time
from typing import Iterator

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from api.replay_identity import PAIR_SECONDS, ReplayIdentity, SESSION_SECONDS
from api.routers.replay_auth import authenticated_replay_operator, install_local_replay_auth

pytestmark = pytest.mark.api
_SESSION = "/api/replay-auth/session"
_ORIGIN = "http://sw-replay.localhost:8000"
_SIGNED_OUT = {"authenticated": False}


@pytest.fixture
def database(tmp_path) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(dir=tmp_path) as private:
        yield Path(private) / "fixture.db"


def _app(database: Path) -> FastAPI:
    app = FastAPI()
    install_local_replay_auth(app, database)

    @app.get("/api/fixture-principal")
    async def fixture_principal(request: Request) -> dict[str, bool]:
        # Exercise the public request-scoped verification seam, not a substitute issuer.
        return {"verified": await authenticated_replay_operator(request) is not None}

    return app


@contextmanager
def _client(app: FastAPI, *, origin: str = _ORIGIN, peer: str = "127.0.0.1") -> Iterator[TestClient]:
    with TestClient(app, base_url=origin, client=(peer, 12345), headers={"Origin": origin}) as client:
        yield client


def _cli(database: Path, command: str, *args: str, expected: int = 0, error: str | None = None) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("SW_API_", "STOCHASTIC_WARFARE_"))}
    env.update(SW_API_DB_PATH=str(database), PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [sys.executable, "-m", "api.replay_identity", command, *args],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        timeout=15,
        capture_output=True,
        text=True,
    )
    # Never include subprocess output in assertion diagnostics.
    if result.returncode != expected:
        pytest.fail("Unexpected exit status from replay identity CLI")
    if (expected == 0 and result.stderr) or (expected != 0 and result.stdout):
        pytest.fail("Unexpected CLI output channel")
    if error is not None and result.stderr.strip() != error:
        pytest.fail("Unexpected host command diagnostic")
    return result.stdout.strip()


def _assert_absent(value: str, haystack: str | bytes) -> None:
    found = value in haystack if isinstance(haystack, str) else value.encode("ascii") in haystack
    if found:
        pytest.fail("Secret appeared outside its intended channel")


def _assert_state(client: TestClient, *, signed_in: bool) -> None:
    status = client.get(_SESSION)
    assert status.status_code == 200
    assert status.headers["cache-control"] == "no-store"
    assert status.json()["authenticated"] is signed_in
    assert client.get("/api/fixture-principal").json()["verified"] is signed_in


@pytest.mark.test_evidence("behavioral_oracle")
def test_cli_to_http_restart_isolation_and_logout(database: Path) -> None:
    with _client(_app(database)) as client:
        assert client.get(_SESSION).json() == _SIGNED_OUT
        assert client.post(_SESSION, json={"code": "not paired"}).status_code == 401
        assert list(database.parent.iterdir()) == []
        code = _cli(database, "pair")
        response = client.post(_SESSION, json={"code": code})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        state = response.json()
        assert state["authenticated"] is True
        assert set(state) == {"authenticated", "session_tag", "expires_at", "role", "sides"}
        assert (state["role"], state["sides"]) == ("operator", [])
        expiry = datetime.fromisoformat(state["expires_at"])
        assert expiry.utcoffset() == timedelta(0)
        assert time.time() < expiry.timestamp() <= time.time() + SESSION_SECONDS
        parsed = SimpleCookie()
        parsed.load(response.headers["set-cookie"])
        cookie = next(iter(parsed.values()))
        assert cookie["httponly"] and cookie["samesite"].lower() == "strict"
        assert cookie["max-age"] == str(SESSION_SECONDS) and cookie["expires"]
        assert not cookie["domain"] and not cookie["secure"] and cookie["path"] == "/api"
        # The actual jar must not select this host-only cookie for general
        # localhost. Inspect a constructed request without dispatch or output.
        if "cookie" in client.build_request("GET", "http://localhost:8000/api/fixture").headers:
            pytest.fail("Replay cookie was not isolated to its dedicated hostname")
        _assert_absent(code, response.text)
        _assert_absent(cookie.value, response.text)
        assert client.post(_SESSION, json={"code": code}).status_code == 401
        _assert_state(client, signed_in=True)
        browser_jar = client.cookies

    # A reconstructed app consults durable state. The adjacent run DB is not
    # created, and neither the opaque code nor the bearer is kept in cleartext.
    assert not database.exists()
    (private,) = database.parent.iterdir()
    assert private.stat().st_mode & 0o077 == 0
    for item in private.iterdir():
        assert item.stat().st_mode & 0o077 == 0
        _assert_absent(code, item.read_bytes())
        _assert_absent(cookie.value, item.read_bytes())

    with _client(_app(database)) as restarted, _client(_app(database.with_name("other.db"))) as other:
        for client in (restarted, other):
            client.cookies.update(browser_jar)
        assert restarted.get(_SESSION).json() == state
        _assert_state(other, signed_in=False)
        result = restarted.delete(_SESSION)
        assert result.status_code == 204 and result.content == b""
        assert result.headers["cache-control"] == "no-store"
        assert "max-age=0" in result.headers["set-cookie"].lower()
        assert cookie.key not in restarted.cookies
    with _client(_app(database)) as restarted:
        restarted.cookies.set(cookie.key, cookie.value)
        _assert_state(restarted, signed_in=False)


def test_tag_replacement_and_terminal_revoke_all(database: Path) -> None:
    app = _app(database)
    with _client(app) as first, _client(app) as second:
        one = first.post(_SESSION, json={"code": _cli(database, "pair")})
        assert one.status_code == 200
        tag = one.json()["session_tag"]
        second.cookies.set(next(iter(first.cookies)), tag)
        _assert_state(second, signed_in=False)
        second.cookies.clear()
        two = second.post(_SESSION, json={"code": _cli(database, "pair")})
        assert two.status_code == 200 and two.json()["session_tag"] != tag
        _assert_state(first, signed_in=False)
        _assert_state(second, signed_in=True)
        outstanding = _cli(database, "pair")
        assert not _cli(database, "revoke-all")
        _assert_state(second, signed_in=False)
        assert second.post(_SESSION, json={"code": outstanding}).status_code == 401


def test_player_credentials_have_independent_lifetimes_and_no_operator_privilege(database: Path) -> None:
    now = int(time.time())
    store = ReplayIdentity(database, clock=lambda: now)
    operator = store.redeem(store.issue_pairing_code())
    assert operator is not None
    a_code = store.issue_pairing_code("a")
    b_code = store.issue_pairing_code("b")
    a, b = store.redeem(a_code), store.redeem(b_code)
    assert a is not None and b is not None and store.redeem(a_code) is None
    assert (a[1].subject, b[1].subject) == ("player:a", "player:b")
    assert store.verify(operator[0]) == operator[1]
    app = _app(database)
    app.state.replay_identity = store
    with _client(app) as client:
        client.cookies.set("sw_replay_session", a[0])
        assert client.get(_SESSION).json()["authenticated"]
        assert not client.get("/api/fixture-principal").json()["verified"]
    store.change_side_grant("a", "filing", "Desk")
    replacement = store.redeem(store.issue_pairing_code("a"))
    assert replacement and store.verify(a[0]) is None and store.verify(b[0]) == b[1]
    assert store.verify(replacement[0], run_id="filing").sides == {"Desk"}
    store.revoke(b[0])
    assert store.verify(b[0]) is None and store.verify(replacement[0]) is not None
    b_code = store.issue_pairing_code("b")
    now += PAIR_SECONDS
    assert store.redeem(b_code) is None
    now += SESSION_SECONDS
    assert store.verify(replacement[0]) is None
    outstanding = store.issue_pairing_code("a")
    signed_in = store.redeem(store.issue_pairing_code("b"))
    store.revoke_all()
    assert signed_in and store.verify(signed_in[0]) is None and store.redeem(outstanding) is None
    fresh = store.redeem(store.issue_pairing_code("a"))
    assert fresh and not store.verify(fresh[0], run_id="filing").sides


def test_code_is_atomic_and_expiry_is_server_checked(database: Path) -> None:
    now = int(time.time())
    store = ReplayIdentity(database, clock=lambda: now)
    app = _app(database)
    app.state.replay_identity = store
    with _client(app) as client:
        stale = store.issue_pairing_code()
        fresh = store.issue_pairing_code()
        assert client.post(_SESSION, json={"code": stale}).status_code == 401
        now += PAIR_SECONDS
        assert client.post(_SESSION, json={"code": fresh}).status_code == 401
        code = store.issue_pairing_code()
    barrier = Barrier(2)

    def exchange(_: int) -> int:
        with _client(app) as client:
            barrier.wait(timeout=5)
            return client.post(_SESSION, json={"code": code}).status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(exchange, range(2))) == [200, 401]
    with _client(app) as client:
        assert client.post(_SESSION, json={"code": store.issue_pairing_code()}).status_code == 200
        now += SESSION_SECONDS - 1
        _assert_state(client, signed_in=True)
        now += 1
        _assert_state(client, signed_in=False)


def test_memory_and_unsafe_or_unavailable_state_fail_closed(database: Path) -> None:
    code = _cli(database, "pair")
    with _client(_app(Path(":memory:"))) as memory:
        assert memory.post(_SESSION, json={"code": code}).status_code == 401
        _assert_state(memory, signed_in=False)
    assert not _cli(Path(":memory:"), "pair", expected=1)
    (private,) = database.parent.iterdir()
    with _client(_app(database)) as client:
        assert client.post(_SESSION, json={"code": code}).status_code == 200
        private.chmod(0o755)
        try:
            assert client.get("/api/fixture-principal").json() == {"verified": False}
            assert client.get(_SESSION).status_code == 503
            failed = client.delete(_SESSION)
            assert failed.status_code == 503 and failed.headers["cache-control"] == "no-store"
            assert not _cli(database, "pair", expected=1)
        finally:
            private.chmod(0o700)
        assert client.delete(_SESSION).status_code == 204


def test_missing_authority_does_not_confirm_revocation(database: Path) -> None:
    with _client(_app(database)) as client:
        assert client.post(_SESSION, json={"code": _cli(database, "pair")}).status_code == 200
        (private,) = database.parent.iterdir()
        offline = private.rename(database.parent / "offline")
        try:
            failed = client.delete(_SESSION)
            assert failed.status_code == 503 and failed.headers["cache-control"] == "no-store"
            assert "set-cookie" not in failed.headers
            assert not _cli(database, "revoke-all", expected=1)
        finally:
            offline.rename(private)
        assert client.delete(_SESSION).status_code == 204
        _assert_state(client, signed_in=False)


def test_mutation_channel_and_strict_non_echoing_json(database: Path) -> None:
    app = _app(database)
    code = app.state.replay_identity.issue_pairing_code()
    with _client(app) as client:
        for body in ({"code": code, "role": "operator"}, {"code": 1}):
            invalid = client.post(_SESSION, json=body)
            assert invalid.status_code == 400 and invalid.headers["cache-control"] == "no-store"
            _assert_absent(code, invalid.text)
        assert client.post(_SESSION, data={"code": code}).status_code == 400
        del client.headers["origin"]
        assert client.post(_SESSION, json={"code": code}).status_code == 403
        assert client.delete(_SESSION, headers={"origin": "null"}).status_code == 403
        client.headers["origin"] = "http://sw-replay.localhost:5173"
        assert client.post(_SESSION, json={"code": code}).status_code == 403
        client.headers["origin"] = _ORIGIN
        assert client.post(_SESSION, json={"code": code}).status_code == 200
        client.headers["origin"] = "http://other.invalid"
        assert client.delete(_SESSION).status_code == 403
        del client.headers["origin"]  # Typical same-origin browser GET.
        _assert_state(client, signed_in=True)


def test_dedicated_browser_host_and_direct_transport(database: Path) -> None:
    app = _app(database)
    code = app.state.replay_identity.issue_pairing_code()
    for host in ("http://localhost", "http://127.0.0.1", "https://remote.invalid"):
        with _client(app, origin=host) as client:
            assert client.post(_SESSION, json={"code": code}).status_code == 403
    for peer in ("192.0.2.8", "172.17.0.1"):
        with _client(app, peer=peer) as client:
            assert client.post(_SESSION, json={"code": code}).status_code == 403
    with _client(app, origin="https://sw-replay.localhost", peer="192.0.2.8") as tls:
        assert tls.post(_SESSION, json={"code": code}, headers={"X-Forwarded-Proto": "https"}).status_code == 403
        response = tls.post(_SESSION, json={"code": code})
        assert response.status_code == 200 and "secure" in response.headers["set-cookie"].lower()
        _assert_state(tls, signed_in=True)
    code = app.state.replay_identity.issue_pairing_code()
    with _client(app, origin="http://sw-replay.localhost:5173") as vite:
        assert vite.post(_SESSION, json={"code": code}).status_code == 200
        del vite.headers["origin"]
        _assert_state(vite, signed_in=True)
