"""Default-profile audit watchdog and explicit, one-shot closed session recovery."""
from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

from session_buffer import SessionAttempts
from synthesis_scope import load_policy


def _audits(bridge):
    """Missing evidence is not permission to replay. Check *all* vaults."""
    vaults = bridge._bdh_request("/api/vaults", retries=1)["vaults"]
    ids = {v["id"] for v in vaults}
    if "core" not in ids or len(ids) != len(vaults) or not all(ids):
        raise ValueError("incomplete vault registry")
    attempts = {}
    for vault in sorted(ids):
        url = "/api/synthesis-activity?" + urlencode({"vault_id": vault})
        page = bridge._bdh_request(url, retries=1)
        rows = page["activities"]
        if page["vault_id"] != vault or not isinstance(rows, list) or len(rows) != page["count"]:
            raise ValueError("incomplete activity")
        for row in rows:
            if row["source"] != "session_synthesis":
                continue
            if row["vault"] != vault:
                raise ValueError("mismatched activity")
            attempts.setdefault(row["session_id"], []).append(row)
    return attempts


def _latest(rows):
    if len(rows) == 1:
        return rows[0]
    times = [float(row["queued_at"]) for row in rows]
    if not all(math.isfinite(value) for value in times) or times.count(max(times)) != 1:
        raise ValueError("ambiguous attempt order")
    return rows[times.index(max(times))]


def _state(path, key):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {key: {}}
    if data["version"] != 1 or not isinstance(data[key], dict):
        raise ValueError("invalid state")
    return data


def _guard(watcher, ledger, session_id):
    home = watcher.db_path.parent
    for path in watcher.extra_db_paths:
        with closing(watcher._db(path)) as db:
            if db.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone():
                raise ValueError("ambiguous ownership")
    buffer_path = Path(os.environ.get("BDH_SESSION_SYNTH_BUFFER_FILE",
                                      home / "bdh-session-synthesis-buffer.json"))
    buffer = _state(buffer_path, "sessions")
    if (session_id in buffer["sessions"] or session_id in _state(ledger, "targets")["targets"]
            or any(c["metadata"]["session_id"] == session_id for c in buffer.get("pending", {}).values())):
        raise ValueError("already owned by live delivery")


def _recover(watcher, bridge, ledger, session_id, expected):
    home = watcher.db_path.resolve().parent
    if SessionAttempts(home).contains(session_id):
        raise ValueError("already attempted")
    _guard(watcher, ledger, session_id)
    turns = watcher._eligible(session_id)
    if not turns or turns[0]["vault_id"] != "core":
        raise ValueError("not an authorised Core session")
    digest = watcher._digest_for(turns)
    if not digest:
        raise ValueError("empty transcript")
    report = {"vault_id": "core", "turns": len(turns), "sha256": digest}
    if expected is not None:
        if expected != digest or not bridge._SESSION_SYNTH_ENABLED:
            raise ValueError("digest changed or synthesis disabled")
        def check_ownership():
            # Invoked under the shared attempt lock immediately before reserve.
            _guard(watcher, ledger, session_id)
            if not watcher.recent_default_sessions().get(session_id):
                raise ValueError("not closed")

        with bridge._bdh_state_lock:
            bridge._session_buffers[session_id] = turns
        accepted = []
        bridge._flush_session_synthesis(session_id, final=False, wait=True, on_success=accepted.append,
                                         claim_home=home, closed_guard=check_ownership)
        if accepted != [digest]:
            raise ValueError("unconfirmed; inspect audit before further action")
        report["acknowledged"] = True
    print(json.dumps(report, sort_keys=True))
    return 0


def run_coverage(watcher, ledger, session_id=None, expected=None):
    """0 = covered/planned/confirmed; 1 = gap; 2 = unknown or refused."""
    try:
        home = watcher.db_path.resolve().parent
        if home.parent.name == "profiles" or not load_policy().allow_default_core_sessions:
            raise ValueError("requires opted-in default profile")
        bridge = watcher._ensure_bridge()
        seen = _audits(bridge)
        sessions = watcher.recent_default_sessions()
        if session_id is not None:
            if not sessions.get(session_id) or session_id in seen:
                raise ValueError("not a closed unaudited session")
            return _recover(watcher, bridge, ledger, session_id, expected)
        gaps = sessions.keys() - seen
        failed = {sid for sid in sessions.keys() & seen.keys()
                  if not bridge._successful_synthesis_row(_latest(seen[sid]))}
        print(json.dumps({"observed": len(sessions), "unaudited": len(gaps),
                          "unconfirmed": len(failed), "closed_unaudited": sum(sessions[k] for k in gaps)}))
        return int(bool(gaps or failed))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
        # No session text, private paths or raw API replies in watchdog output.
        print(json.dumps({"status": "refused_or_unavailable", "error": type(exc).__name__}))
        return 2
