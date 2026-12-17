"""Host-issued replay sessions. Player credentials never enter the singleton operator tables."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
from typing import ClassVar

from api.private_replay_state import private_store_file, replay_state_directory

PAIR_SECONDS = 5 * 60
SESSION_SECONDS = 8 * 60 * 60
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
_TAG = re.compile(r"[0-9a-f]{32}")
_PLAYER = re.compile(r"[a-z][a-z0-9_-]{0,63}")


@dataclass(frozen=True, slots=True)
class ReplayOperator:
    """Nonsecret result of verification; contains no credential or archive grant."""

    subject: ClassVar[str] = "local-replay-operator"
    session_tag: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ReplayPlayer:
    name: str
    session_tag: str
    expires_at: datetime
    sides: frozenset[str]  # Only for the requested archive, in the verification snapshot.

    @property
    def subject(self) -> str:
        return "player:" + self.name


type ReplayPrincipal = ReplayOperator | ReplayPlayer


class _HostInputError(ValueError):
    """A fixed, nonsecret correction for a host-side provisioning command."""


def _player_name(name: str) -> str:
    if not _PLAYER.fullmatch(name):
        raise _HostInputError("Invalid player name: use a lowercase letter followed by up to 63 letters, digits, - or _.")
    return name


def _has_players(db: sqlite3.Connection) -> bool:
    # Issuance is the only operation that creates tables. Old operator-only
    # installations must still verify/redeem/revoke without a migration.
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='player'").fetchone() is not None


def _digest(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("ascii")).digest()


class ReplayIdentity:
    """Lazy per-install credential verifier. No process-global login state."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._directory = replay_state_directory(database_path)
        self._clock = clock

    @contextmanager
    def _transaction(self, *, write: bool = False, create: bool = False) -> Iterator[sqlite3.Connection]:
        if self._directory is None:
            raise FileNotFoundError("No persistent replay identity for an in-memory archive")
        path = private_store_file(self._directory, "identity.sqlite3", create=create)
        # mode=rw also prevents an HTTP request from creating a missing DB.
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2.0)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if create:
                db.execute("""CREATE TABLE IF NOT EXISTS pairing (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    digest BLOB NOT NULL, expires INTEGER NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS session (
                    slot INTEGER PRIMARY KEY CHECK (slot = 1),
                    digest BLOB NOT NULL, tag TEXT NOT NULL, expires INTEGER NOT NULL)""")
            yield db

    def issue_pairing_code(self, player: str | None = None) -> str:
        """Host only. The returned value must not be logged or stored in clear."""
        if player is not None:
            _player_name(player)
        with self._transaction(write=True, create=True) as db:
            code = secrets.token_urlsafe(32)
            pair = (_digest(code), int(self._clock()) + PAIR_SECONDS)
            if player is None:
                db.execute("INSERT OR REPLACE INTO pairing VALUES (1, ?, ?)", pair)
            else:
                db.execute("""CREATE TABLE IF NOT EXISTS player (
                    name TEXT PRIMARY KEY NOT NULL, pair_digest BLOB UNIQUE, pair_expires INTEGER,
                    session_digest BLOB UNIQUE, tag TEXT, expires INTEGER)""")
                db.execute("""CREATE TABLE IF NOT EXISTS side_grant (
                    player TEXT NOT NULL REFERENCES player(name), run_id TEXT NOT NULL, side TEXT NOT NULL,
                    PRIMARY KEY(player, run_id, side))""")
                db.execute("""INSERT INTO player(name, pair_digest, pair_expires) VALUES (?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET pair_digest=excluded.pair_digest,
                    pair_expires=excluded.pair_expires""", (player, *pair))
        return code

    def change_side_grant(self, player: str, run_id: str, side: str, *, remove: bool = False,
                          transfer_to: str | None = None) -> None:
        """Host-only exact grant, withdrawal or atomic transfer. Never consult the run archive."""
        _player_name(player)
        if any(not s or s != s.strip() or not s.isprintable() or len(s) > 200 for s in (run_id, side)):
            raise _HostInputError("Use an exact, nonempty replay ID and side (at most 200 printable characters each).")
        if transfer_to is not None:
            if remove or _player_name(transfer_to) == player:
                raise _HostInputError("Transfer requires two distinct players.")
        with self._transaction(write=True) as db:
            if not _has_players(db):
                raise _HostInputError("Provision the player with pair-player first.")
            recipient = transfer_to or player
            if not remove and db.execute("SELECT 1 FROM player WHERE name=?", (recipient,)).fetchone() is None:
                raise _HostInputError("Provision the receiving player with pair-player first.")
            if remove or transfer_to is not None:
                if db.execute("DELETE FROM side_grant WHERE player=? AND run_id=? AND side=?",
                              (player, run_id, side)).rowcount != 1:
                    raise _HostInputError("The source player has no grant for that replay and side.")
            if not remove:
                db.execute("""INSERT INTO side_grant VALUES (?, ?, ?)
                    ON CONFLICT(player, run_id, side) DO NOTHING""", (recipient, run_id, side))

    def redeem(self, code: str) -> tuple[str, ReplayPrincipal] | None:
        if not _SECRET.fullmatch(code):
            return None
        try:
            with self._transaction(write=True) as db:
                # Sample time AFTER acquiring the write lock. Consumption and
                # session replacement commit together or both are rolled back.
                now = int(self._clock())
                params = (_digest(code), now + 1, now + PAIR_SECONDS)
                used = db.execute(
                    "DELETE FROM pairing WHERE digest = ? AND typeof(expires) = 'integer' AND expires BETWEEN ? AND ?",
                    params,
                )
                player = None
                if used.rowcount != 1:
                    if not _has_players(db):
                        return None
                    row = db.execute("""SELECT name FROM player WHERE pair_digest=? AND
                        typeof(pair_expires)='integer' AND pair_expires BETWEEN ? AND ?""", params).fetchone()
                    if row is None:
                        return None
                    player = _player_name(row[0])
                token, tag = secrets.token_urlsafe(32), secrets.token_hex(16)
                expires = now + SESSION_SECONDS
                if player is not None:
                    db.execute("""UPDATE player SET pair_digest=NULL, pair_expires=NULL, session_digest=?,
                        tag=?, expires=? WHERE name=?""", (_digest(token), tag, expires, player))
                    return token, ReplayPlayer(player, tag, datetime.fromtimestamp(expires, UTC), frozenset())
                db.execute("INSERT OR REPLACE INTO session VALUES (1, ?, ?, ?)", (_digest(token), tag, expires))
                return token, ReplayOperator(tag, datetime.fromtimestamp(expires, UTC))
        except FileNotFoundError:
            return None

    def verify(self, token: str | None, *, run_id: str | None = None) -> ReplayPrincipal | None:
        if not token or not _SECRET.fullmatch(token):
            return None
        try:
            with self._transaction() as db:
                params = (_digest(token),)
                row = db.execute("SELECT tag, expires FROM session WHERE digest = ?", params).fetchone()
                player = None
                if row is None and _has_players(db):
                    found = db.execute("SELECT name, tag, expires FROM player WHERE session_digest=?", params).fetchone()
                    if found is not None:
                        player, row = _player_name(found[0]), found[1:]
                if row is not None:
                    tag, expires = row
                    if not isinstance(tag, str) or not _TAG.fullmatch(tag) or type(expires) is not int:
                        raise ValueError("Invalid replay session record")
                    now = self._clock()
                    if now < expires <= now + SESSION_SECONDS:
                        expiry = datetime.fromtimestamp(expires, UTC)
                        if player is None:
                            return ReplayOperator(tag, expiry)
                        sides = frozenset(r[0] for r in db.execute(
                            "SELECT side FROM side_grant WHERE player=? AND run_id=?", (player, run_id),
                        )) if run_id is not None else frozenset()
                        return ReplayPlayer(player, tag, expiry, sides)
        except FileNotFoundError:
            pass
        return None

    def revoke(self, token: str | None) -> None:
        if token and _SECRET.fullmatch(token):
            with self._transaction(write=True) as db:
                db.execute("DELETE FROM session WHERE digest = ?", (_digest(token),))
                if _has_players(db):
                    db.execute("UPDATE player SET session_digest=NULL, tag=NULL, expires=NULL WHERE session_digest=?",
                               (_digest(token),))

    def revoke_all(self) -> None:
        """Host only. Invalidate all codes, sessions and player grants."""
        with self._transaction(write=True) as db:
            db.execute("DELETE FROM pairing")
            db.execute("DELETE FROM session")
            if _has_players(db):
                db.execute("UPDATE player SET pair_digest=NULL, pair_expires=NULL, session_digest=NULL, tag=NULL, expires=NULL")
                db.execute("DELETE FROM side_grant")


def main() -> int:
    args = sys.argv[1:]
    usage = ("Usage: python -m api.replay_identity {pair | pair-player PLAYER | grant PLAYER RUN SIDE | "
             "revoke-grant PLAYER RUN SIDE | transfer FROM TO RUN SIDE | revoke-all}")
    if args in (["--help"], ["-h"]):
        print(usage)
        return 0
    arity = {"pair": 0, "pair-player": 1, "grant": 3, "transfer": 4, "revoke-grant": 3, "revoke-all": 0}
    if not args or arity.get(args[0]) != len(args) - 1:
        print(usage, file=sys.stderr)
        return 2
    from api.config import ApiSettings

    if os.name != "posix":
        print("Private replay state requires a POSIX filesystem; use the Linux container or WSL.", file=sys.stderr)
        return 1
    try:
        store = ReplayIdentity(ApiSettings().application_paths().database_path)
        if args[0] in ("pair", "pair-player"):
            print(store.issue_pairing_code(*args[1:]))  # Deliberate host-side issuance only.
        elif args[0] in ("grant", "revoke-grant"):
            store.change_side_grant(*args[1:], remove=args[0] == "revoke-grant")
        elif args[0] == "transfer":
            store.change_side_grant(args[1], args[3], args[4], transfer_to=args[2])
        else:
            store.revoke_all()
    except FileNotFoundError:
        if args[0] in ("grant", "transfer", "revoke-grant"):
            print("Replay authority not found; check the database setting and provision players with pair-player.", file=sys.stderr)
        else:
            print("Replay authority not found; no change confirmed.", file=sys.stderr)
        return 1
    except _HostInputError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        print(
            "Replay identity unavailable: check the resolved database path and private state permissions.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
