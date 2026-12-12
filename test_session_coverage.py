"""Offline watchdog / single-session operator recovery."""
import json
import sqlite3

import pytest

import __init__ as bridge
import session_synthesis_watcher as watcher
from test_session_synthesis_watcher import _db


@pytest.fixture
def setup(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _db(db_path, source="local", profile_name="default")
    with sqlite3.connect(db_path) as db:
        db.execute("ALTER TABLE sessions ADD COLUMN created_source TEXT DEFAULT 'desktop'")
        db.execute("UPDATE sessions SET ended_at=1100")
    policy = tmp_path / "policy.json"
    policy.write_text('{"allow_default_core_sessions":true}')
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("BDH_SYNTHESIS_POLICY_FILE", str(policy))
    monkeypatch.delenv("BDH_SESSION_SYNTH_BUFFER_FILE", raising=False)
    monkeypatch.delenv(watcher.LEDGER_ENV, raising=False)
    monkeypatch.setattr(bridge, "_SESSION_SYNTH_MIN_TURNS", 1)
    monkeypatch.setattr(bridge, "_SESSION_SYNTH_ENABLED", True)
    monkeypatch.setattr(bridge, "_session_buffer_store", None)
    monkeypatch.setattr(bridge, "_session_buffers", {})
    monkeypatch.setattr(bridge, "_flushed_sessions", set())
    monkeypatch.setattr(watcher.time, "time", lambda: 2000.)
    audit = {v: {"vault_id": v, "count": 0, "activities": []} for v in ("core", "team")}
    def request(endpoint, data=None, **kw):
        assert data is None
        if endpoint == "/api/vaults":
            return {"vaults": [{"id": v} for v in audit]}
        return audit[endpoint.split("=")[-1]]
    monkeypatch.setattr(bridge, "_bdh_request", request)
    return audit


def test_watchdog_warns_on_stale_session_without_reconstructing_text(setup, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(watcher.TranscriptIdleWatcher, "rebuild_turns", lambda *a: pytest.fail("read transcript"))
    before = set(tmp_path.iterdir())
    assert watcher.main(["--check-coverage"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["unaudited"] == 1 and "s1" not in str(report)
    assert before == set(tmp_path.iterdir())
    setup["team"].update(count=1, activities=[{"source": "session_synthesis", "session_id": "s1",
                                             "vault": "team", "outcome": "staged", "staged_count": 2}])
    assert watcher.main(["--check-coverage"]) == 0
    setup["team"]["activities"][0]["outcome"] = "failed"
    assert watcher.main(["--check-coverage"]) == 1
    setup["team"]["count"] = 2
    assert watcher.main(["--check-coverage"]) == 2


def test_watchdog_does_not_alert_on_recent_or_incomplete_sessions(setup, tmp_path):
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("update sessions set last_activity_at=1980, ended_at=NULL")
    assert watcher.main(["--check-coverage"]) == 0
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("update sessions set last_activity_at=1000")
        db.execute("update messages set finish_reason='tool_calls' where role='assistant'")
    assert watcher.main(["--check-coverage"]) == 0


@pytest.mark.parametrize("block", ["audit", "failed", "incomplete", "active", "secondary", "buffer",
                                   "pending", "ledger", "unknown", "profile", "cron", "policy"])
def test_closed_plan_fails_closed(setup, tmp_path, block, capsys):
    if block in ("audit", "failed"):
        setup["team"].update(count=1, activities=[{"source": "session_synthesis", "session_id": "s1",
                                                 "vault": "team", "outcome": block}])
    elif block == "incomplete":
        setup["team"]["count"] = 1
    elif block == "secondary":
        other = tmp_path / "profiles" / "other" / "state.db"
        other.parent.mkdir(parents=True)
        _db(other, profile_name="other")
    elif block in ("buffer", "pending"):
        data = {"version": 1, "sessions": {"s1": {"turns": []}}} if block == "buffer" else {
            "version": 1, "sessions": {}, "pending": {"token": {"metadata": {"session_id": "s1"}}}}
        (tmp_path / "bdh-session-synthesis-buffer.json").write_text(json.dumps(data))
    elif block == "ledger":
        (tmp_path / watcher.DEFAULT_LEDGER).write_text('{"version":1,"targets":{"s1":{}}}')
    elif block == "policy":
        (tmp_path / "policy.json").write_text('{}')
    else:
        with sqlite3.connect(tmp_path / "state.db") as db:
            db.execute({"active": "update sessions set ended_at=null",
                        "profile": "update sessions set profile_name='client'",
                        "cron": "update sessions set source='cron'",
                        "unknown": "update messages set content='ask @unknown' where role='user'"}[block])
    assert watcher.main(["--plan-closed", "s1"]) == 2
    assert "answer one" not in capsys.readouterr().out


def test_recovery_requires_reviewed_digest_and_never_blindly_reposts(setup, monkeypatch, capsys, tmp_path):
    sent = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: sent.append(kw))
    assert watcher.main(["--plan-closed", "s1"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert not sent and plan["vault_id"] == "core" and plan["turns"] == 3
    assert "answer one" not in str(plan)
    args = ["--submit-closed", "s1", "--expect-sha256"]
    assert watcher.main(args + ["0" * 64]) == 2
    assert not sent
    # An ambiguous POST cannot unlock a retry, even from a new invocation.
    assert watcher.main(args + [plan["sha256"]]) == 2
    assert watcher.main(args + [plan["sha256"]]) == 2
    assert len(sent) == 1 and sent[0]["metadata"]["transcript_sha256"] == plan["sha256"]


def test_confirmed_recovery_not_repeated_with_stale_audit(setup, monkeypatch, capsys):
    sent = []
    def deliver(**kw):
        sent.append(kw)
        kw["on_success"]()
    monkeypatch.setattr(bridge, "_bdh_query_async", deliver)
    assert watcher.main(["--plan-closed", "s1"]) == 0
    sha = json.loads(capsys.readouterr().out)["sha256"]
    args = ["--submit-closed", "s1", "--expect-sha256", sha]
    assert watcher.main(args) == 0
    assert watcher.main(args) == 2
    assert len(sent) == 1


@pytest.mark.parametrize("unanswered", [False, True])
def test_actor_gate_precedes_caps_and_answer_filtering(setup, tmp_path, unanswered):
    with sqlite3.connect(tmp_path / "state.db") as db:
        if unanswered:
            db.execute("INSERT INTO messages(session_id,role,content,active) VALUES ('s1','user','@unknown',1)")
        else:
            db.execute("UPDATE messages SET content=? WHERE role='user'", ("x " * 6500 + "@unknown",))
    assert watcher.main(["--plan-closed", "s1"]) == 2


def test_latest_audit_beats_old_success_even_in_another_vault(setup):
    for i, vault in enumerate(["core", "team"]):
        row = {"session_id": "s1", "source": "session_synthesis", "vault": vault, "staged_count": 1,
               "outcome": "failed" if i else "staged", "synthesis_id": str(i), "queued_at": str(1100 + i),
               "transcript_sha256": str(i) * 64}
        setup[vault].update(count=1, activities=[row])
    assert watcher.main(["--check-coverage"]) == 1
    setup["team"]["activities"][0].pop("queued_at")
    assert watcher.main(["--check-coverage"]) == 2


def test_closed_plan_honors_daemon_ledger_override(setup, tmp_path):
    path = tmp_path / "custom-ledger.json"
    path.write_text('{"version":1,"targets":{"s1":{}}}')
    assert watcher.main(["--plan-closed", "s1", "--ledger-path", str(path)]) == 2


def test_live_claim_excludes_closed_repair_and_restart_reconciles_original_audit(setup, tmp_path, monkeypatch):
    live = watcher.TranscriptIdleWatcher(db_path=tmp_path / "state.db", state_path=tmp_path / "idle.json")
    requests = []
    original = bridge._bdh_request
    def http(endpoint, data=None, **kw):
        if data:
            requests.append(data)
            return None  # POST accepted but response lost
        return original(endpoint, **kw)
    monkeypatch.setattr(bridge, "_bdh_request", http)
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("update sessions set ended_at=null")
    live._on_idle("s1")
    assert len(requests) == 1
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("update sessions set ended_at=1100")
    assert watcher.main(["--plan-closed", "s1"]) == 2
    from synthesis_ledger import SynthesisLedger
    ledger = SynthesisLedger(tmp_path / "ledger.json")
    live = watcher.TranscriptIdleWatcher(db_path=tmp_path / "state.db", state_path=tmp_path / "idle.json", ledger=ledger)
    meta = requests[0]["metadata"]
    row = dict(meta, queued_at=str(meta["queued_at"]), outcome="staged", staged_count=1,
               source="session_synthesis", vault="core")
    setup["core"].update(count=1, activities=[row])
    live._on_idle("s1")
    assert len(requests) == 1
    assert ledger.unchanged("s1", meta["transcript_sha256"])


def test_confirmed_closed_attempt_does_not_block_a_reopened_new_epoch(setup, tmp_path, monkeypatch, capsys):
    calls = []
    def deliver(**kw):
        calls.append(kw)
        kw["on_success"]()
    monkeypatch.setattr(bridge, "_bdh_query_async", deliver)
    assert watcher.main(["--plan-closed", "s1"]) == 0
    digest = json.loads(capsys.readouterr().out)["sha256"]
    assert watcher.main(["--submit-closed", "s1", "--expect-sha256", digest]) == 0
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("UPDATE sessions SET ended_at=NULL")
        db.execute("UPDATE messages SET content='changed' WHERE id=2")
    live = watcher.TranscriptIdleWatcher(db_path=tmp_path / "state.db", state_path=tmp_path / "idle.json")
    live._on_idle("s1")
    assert len(calls) == 2


def test_collision_is_not_implicit_permission_to_read_the_primary_database(setup, tmp_path):
    other = tmp_path / "profiles" / "other" / "state.db"
    other.parent.mkdir(parents=True)
    _db(other, profile_name="other")
    live = watcher.TranscriptIdleWatcher(db_path=tmp_path / "state.db", state_path=tmp_path / "idle.json")
    assert not live.rebuild_turns("s1")


def test_stale_live_snapshot_is_rechecked_under_reservation(setup, tmp_path, monkeypatch):
    with sqlite3.connect(tmp_path / "state.db") as db:
        db.execute("UPDATE sessions SET ended_at=NULL")
    live = watcher.TranscriptIdleWatcher(db_path=tmp_path / "state.db", state_path=tmp_path / "idle.json")
    reserve = bridge.SessionAttempts.reserve
    def close_at_reserve(self, *args, **kwargs):
        with sqlite3.connect(tmp_path / "state.db") as db:
            db.execute("UPDATE sessions SET ended_at=1100")
        return reserve(self, *args, **kwargs)
    sent = []
    monkeypatch.setattr(bridge.SessionAttempts, "reserve", close_at_reserve)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: sent.append(kw))
    live._on_idle("s1")
    assert not sent


def test_secondary_hook_and_root_watcher_share_claim_home(setup, tmp_path, monkeypatch):
    secondary = tmp_path / "profiles" / "other"
    secondary.mkdir(parents=True)
    _db(secondary / "state.db", session_id="second", profile_name="other", user_text="@client")
    (tmp_path / "policy.json").write_text('{"mention_prefixes":{"client":"team"}}')
    live = watcher.TranscriptIdleWatcher(db_path=tmp_path / "state.db", state_path=tmp_path / "idle.json")
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: calls.append(kw))
    live._on_idle("second")
    assert len(calls) == 1
    assert bridge.SessionAttempts(secondary).contains("second")
    assert not bridge.SessionAttempts(tmp_path).contains("second")
