"""Durable bridge-owned storage for eligible session synthesis buffers."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback keeps tests/imports usable.
    fcntl = None


class DurableSessionBuffer:
    """Atomic, profile-local buffer ledger; raw turns never enter the vault."""

    VERSION = 1

    def __init__(self, path: str | os.PathLike[str], *, home: Path | None = None) -> None:
        self.path = Path(path)
        self.home = home or self.path.parent
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def _locked(self):
        handle = self.lock_path.open("a+", encoding="utf-8")
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return handle

    @staticmethod
    def _read_unlocked(path: Path, *, strict: bool = True) -> dict[str, Any]:
        # Never turn an unreadable file into an empty ledger on a write.
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("version") != DurableSessionBuffer.VERSION
                    or not isinstance(data.get("sessions"), dict)
                    or not isinstance(data.setdefault("pending", {}), dict)):
                raise ValueError("invalid session buffer")
            return data
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            if strict:
                raise
        return {"version": DurableSessionBuffer.VERSION, "sessions": {}, "pending": {}}

    def claim(self, session_id: str, turns: list[dict], metadata: dict) -> str | None:
        """Atomically isolate exactly this epoch; never automatically resend it."""
        with self._locked():
            data = self._read_unlocked(self.path)
            if data["sessions"].get(session_id, {}).get("turns") != turns:
                return None
            token = uuid.uuid4().hex
            data["pending"][token] = {**data["sessions"].pop(session_id), "metadata": metadata}
            self._write_unlocked(data)
            return token

    def acknowledge(self, token: str) -> None:
        with self._locked():
            data = self._read_unlocked(self.path)
            if token in data["pending"]:
                del data["pending"][token]
                self._write_unlocked(data)

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass

    def append(self, session_id: str, turn: dict[str, Any], *, max_turns: int = 200) -> None:
        with self._locked():
            data = self._read_unlocked(self.path)
            sessions = data["sessions"]
            turns = list(sessions.get(session_id, {}).get("turns", []))
            turns.append(dict(turn))
            sessions[session_id] = {"turns": turns[-max_turns:]}
            self._write_unlocked(data)

    def snapshot(self, session_id: str) -> list[dict[str, Any]]:
        with self._locked():
            data = self._read_unlocked(self.path, strict=False)
            return [dict(turn) for turn in data["sessions"].get(session_id, {}).get("turns", [])]

    def all_sessions(self) -> dict[str, list[dict[str, Any]]]:
        with self._locked():
            data = self._read_unlocked(self.path)
            return {
                str(session_id): [dict(turn) for turn in record.get("turns", [])]
                for session_id, record in data["sessions"].items()
                if isinstance(record, dict) and isinstance(record.get("turns"), list)
            }

    def remove(self, session_id: str, *, expected: list[dict] | None = None) -> bool:
        with self._locked():
            data = self._read_unlocked(self.path)
            if expected is not None and data["sessions"].get(session_id, {}).get("turns", []) != expected:
                return False
            if session_id in data["sessions"]:
                data["sessions"].pop(session_id, None)
                self._write_unlocked(data)
            return True


class SessionAttempts:
    """One cross-process fence for hooks, standalone backlog and closed repair.

    This is distinct from the watcher success ledger: a lost response must
    prevent a second POST without ever being counted as a success.
    """

    def __init__(self, home: Path):
        self.path = home / "bdh-session-attempts" / "state.sqlite"

    @staticmethod
    def _key(session_id):
        return hashlib.sha256(session_id.encode()).hexdigest()

    def contains(self, session_id):
        if not self.path.exists():
            return False
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return bool(db.execute("SELECT 1 FROM attempts WHERE sid=? LIMIT 1",
                                   (self._key(session_id),)).fetchone())

    def confirm(self, metadata):
        # Release only the exclusive closed-repair fence. Keep the digest
        # dedupe record so reopening can submit new, never identical, text.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE attempts SET closed=0 WHERE sid=? AND digest=? AND closed=1",
                       (self._key(metadata["session_id"]), metadata["transcript_sha256"]))

    def reserve(self, metadata, vault_id, closed_guard=None, live_guard=None):
        """None means reserved. A prior attempt is evidence, not a retry permit."""
        sid = self._key(metadata["session_id"])
        digest = metadata["transcript_sha256"]
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                sid TEXT, digest TEXT, vault TEXT, queued TEXT, closed INTEGER,
                PRIMARY KEY (sid, digest))""")
            row = db.execute("""SELECT digest, vault, queued FROM attempts
                                WHERE sid=? AND (digest=? OR closed=1 OR ?=1) LIMIT 1""",
                             (sid, digest, int(closed_guard is not None))).fetchone()
            if row:
                return {"sha": row[0], "vault": row[1], "queued_at": row[2]}
            if closed_guard is not None:
                closed_guard()
            elif live_guard is not None:
                live_guard()
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,?)",
                       (sid, digest, vault_id, str(metadata["queued_at"]), int(closed_guard is not None)))
        return None
