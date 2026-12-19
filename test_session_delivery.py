"""Exercise the real bridge worker with isolated storage and a stub HTTP boundary."""
import json
from types import SimpleNamespace

import pytest

import __init__ as bridge
from session_buffer import DurableSessionBuffer


@pytest.fixture
def store(tmp_path, monkeypatch):
    storage = DurableSessionBuffer(tmp_path / "buffer.json")
    for key in ("_session_buffers", "_turn_states", "_session_pending_writes", "_session_scope_bindings"):
        monkeypatch.setattr(bridge, key, {})
    for key in ("_flushed_sessions", "_session_finalize_requested", "_session_idle_requested"):
        monkeypatch.setattr(bridge, key, set())
    monkeypatch.setattr(bridge, "_session_buffer_store", storage)
    monkeypatch.setattr(bridge, "_session_idle_watcher", None)
    monkeypatch.setattr(bridge, "_SESSION_SYNTH_ENABLED", True)
    monkeypatch.setattr(bridge, "_SESSION_SYNTH_MIN_TURNS", 1)
    monkeypatch.setattr(bridge, "_bdh_request", lambda *a, **k: None)
    return storage


def _turn():
    bridge._remember_session_turn("s", "first", "answer", "core")


def _pending(store):
    return json.loads(store.path.read_text()).get("pending", {})


def test_idle_after_profile_scope_exit_keeps_resolved_server_default(store, monkeypatch):
    # The pre hook already looked up the profile; None is a resolved BDH default.
    monkeypatch.setattr(bridge, "_profile_scoped_vault_id", lambda: None)
    bridge._remember_turn_state({"session_id": "s"}, "first")
    bridge._update_turn_state({"session_id": "s"}, "", False, False)
    bridge._on_post_api_request(session_id="s", finish_reason="stop",
                                assistant_message=SimpleNamespace(content="answer"))
    def no_scope():
        raise RuntimeError("no active profile")
    sent = []
    monkeypatch.setattr(bridge, "_profile_scoped_vault_id", no_scope)
    # The lifecycle caller serves a different profile in the same process.
    from agent import secret_scope
    monkeypatch.setattr(secret_scope, "is_multiplex_active", lambda: True)
    monkeypatch.setattr(bridge, "_profile_scoped_vault_resolver_spec", lambda: "other:resolve")
    bridge._session_buffers.clear()
    bridge._session_buffers.update(store.all_sessions())
    monkeypatch.setattr(bridge, "_bdh_request", lambda endpoint, data, **kw: sent.append(data))
    bridge._flush_session_synthesis("s", final=False, wait=True)
    assert len(sent) == 1 and "vault_id" not in sent[0]
    assert sent[0]["source"] == "session_synthesis"


@pytest.mark.parametrize("vault_id", [None, "core"])
@pytest.mark.parametrize("mode", ["resolver", "map", "multiplex-restart", "unchanged"])
def test_scoped_synthesis_recheck_restored_single_vault(store, monkeypatch, caplog, vault_id, mode):
    monkeypatch.setattr(bridge, "_profile_scoped_vault_id", lambda: vault_id)
    bridge._remember_turn_state({"session_id": "s"}, "first")
    bridge._update_turn_state({"session_id": "s"}, "", False, False)
    bridge._on_post_api_request(session_id="s", finish_reason="stop",
                                assistant_message=SimpleNamespace(content="answer"))
    if mode == "map":
        monkeypatch.setenv("BDH_VAULT_SCOPE_MAP_JSON", "{}")
    elif mode == "resolver":
        monkeypatch.setenv("BDH_VAULT_RESOLVER", "example:resolve")
    elif mode == "multiplex-restart":
        from agent import secret_scope
        monkeypatch.setattr(secret_scope, "is_multiplex_active", lambda: True)
    bridge._session_buffers.clear()
    bridge._session_buffers.update(store.all_sessions())
    sent = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: sent.append(kw["vault_id"]))
    bridge._flush_session_synthesis("s", final=False)
    if mode in ("unchanged", "multiplex-restart"):
        assert sent == [vault_id]
    else:
        assert not sent and not _pending(store) and store.snapshot("s")
        assert "missing vault scope" in caplog.text


@pytest.mark.parametrize("vault_id", [None, "core"])
@pytest.mark.parametrize("mode", ["multiplex", "map", "resolver"])
def test_scoped_synthesis_does_not_guess_legacy_provenance(store, monkeypatch, vault_id, mode):
    old = {"user": "legacy", "assistant": "text", "vault_id": vault_id}
    if vault_id is None:
        old["resolved_default"] = True  # Also emitted on resolver abstention before upgrade.
    if mode == "map":
        monkeypatch.setenv("BDH_VAULT_SCOPE_MAP_JSON", '{"client:a":"vault-a"}')
    elif mode == "resolver":
        monkeypatch.setenv("BDH_VAULT_RESOLVER", "example:resolve")
    else:
        from agent import secret_scope
        monkeypatch.setattr(secret_scope, "is_multiplex_active", lambda: True)
        monkeypatch.setattr(bridge, "_profile_scoped_vault_resolver_spec", lambda: None)
    store.append("s", old)
    bridge._session_buffers.update(store.all_sessions())
    sent = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: sent.append(kw))
    bridge._flush_session_synthesis("s", final=False)
    assert not sent and not _pending(store)
    assert store.snapshot("s") == [old]


@pytest.mark.parametrize("vault_id", [None, "core"])
def test_scoped_synthesis_multiplex_legacy_drain(store, monkeypatch, vault_id):
    # Single-vault upgrade: replay the same file with one verified owner, not
    # the resolver settings of whichever profile triggered the idle callback.
    from agent import secret_scope
    old = {"user": "legacy", "assistant": "text", "vault_id": vault_id,
           "resolved_default": vault_id is None}
    store.append("s", old)
    sent = []
    monkeypatch.setattr(bridge, "_bdh_request", lambda endpoint, data, **kw: sent.append(data))
    monkeypatch.setattr(secret_scope, "is_multiplex_active", lambda: True)
    bridge._session_buffers.update(store.all_sessions())
    bridge._flush_session_synthesis("s", final=False, wait=True)
    assert not sent and not _pending(store) and store.snapshot("s") == [old]
    monkeypatch.setattr(secret_scope, "is_multiplex_active", lambda: False)
    recovered = DurableSessionBuffer(store.path)
    monkeypatch.setattr(bridge, "_session_buffer_store", recovered)
    monkeypatch.setattr(bridge, "_session_buffers", recovered.all_sessions())
    bridge._flush_session_synthesis("s", final=False, wait=True)
    assert len(sent) == 1 and sent[0].get("vault_id") == vault_id
    assert "legacy" in sent[0]["user_prompt"]


@pytest.mark.parametrize("final", [False, True])
@pytest.mark.parametrize("owner,worker,send", [
    (None, None, False), ("/profiles/a", "/profiles/a", False),
    ("/profiles/a", "/profiles/b", True), ("/profiles/a", None, False),
])
def test_scoped_synthesis_multiplex_resolver_change(store, monkeypatch, final, owner, worker, send):
    from agent import secret_scope
    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", True)
    monkeypatch.setattr(secret_scope, "current_secret_scope_home", lambda: owner, raising=False)
    token = secret_scope.set_secret_scope({})
    try:
        bridge._remember_turn_state({"session_id": "s"}, "first")
        bridge._update_turn_state({"session_id": "s"}, "", False, False)
        bridge._on_post_api_request(session_id="s", finish_reason="stop",
                                    assistant_message=SimpleNamespace(content="answer"))
    finally:
        secret_scope.reset_secret_scope(token)
    bridge._session_buffers.clear()
    bridge._session_buffers.update(store.all_sessions())
    assert store.snapshot("s")[0]["write_scope"] == "single_vault"
    assert "/profiles/" not in store.path.read_text()
    monkeypatch.setattr(secret_scope, "current_secret_scope_home", lambda: worker)
    sent = []
    monkeypatch.setattr(bridge, "_bdh_request", lambda endpoint, data, **kw: sent.append(data))
    token = secret_scope.set_secret_scope({"BDH_VAULT_RESOLVER": "example:resolve"})
    try:
        bridge._flush_session_synthesis("s", final=final, wait=True)
    finally:
        secret_scope.reset_secret_scope(token)
    if send:
        assert len(sent) == 1 and "vault_id" not in sent[0]
    else:
        assert not sent and not _pending(store) and store.snapshot("s")


@pytest.mark.parametrize("vault_id", [None, "core"])
@pytest.mark.parametrize("continued", [False, True])
def test_scoped_synthesis_single_profile_upgrade(store, monkeypatch, vault_id, continued):
    old = {"user": "legacy", "assistant": "text", "vault_id": vault_id}
    if vault_id is None:
        old["resolved_default"] = True
    store.append("s", old)
    bridge._session_buffers.update(store.all_sessions())
    if continued:
        monkeypatch.setattr(bridge, "_profile_scoped_vault_id", lambda: vault_id)
        bridge._remember_turn_state({"session_id": "s"}, "continued")
        bridge._update_turn_state({"session_id": "s"}, "", False, False)
        bridge._on_post_api_request(session_id="s", finish_reason="stop",
                                    assistant_message=SimpleNamespace(content="answer"))
    sent = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: sent.append(kw))
    bridge._flush_session_synthesis("s", final=False)
    [request] = sent
    assert request["vault_id"] == vault_id
    assert "legacy" in request["user_prompt"]
    assert ("continued" in request["user_prompt"]) == continued


@pytest.mark.parametrize("mapped", [False, True])
def test_scoped_synthesis_named_fallback_and_same_explicit_vault(store, monkeypatch, mapped):
    monkeypatch.setattr(bridge, "_profile_scoped_vault_id", lambda: "core")
    for fields in ({}, {"vault_id": "core"}):
        bridge._remember_turn_state({"session_id": "s", **fields}, "question")
        bridge._update_turn_state({"session_id": "s"}, "", False, False)
        bridge._on_post_api_request(session_id="s", finish_reason="stop",
                                    assistant_message=SimpleNamespace(content="answer"))
    assert [t["write_scope"] for t in store.snapshot("s")] == ["single_vault", "scoped"]
    if mapped:
        monkeypatch.setenv("BDH_VAULT_SCOPE_MAP_JSON", '{"client:a":"vault-a"}')
    sent = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: sent.append(kw["vault_id"]))
    bridge._flush_session_synthesis("s", final=False)
    assert sent == ([] if mapped else ["core"])


def test_legacy_unresolved_turn_never_borrows_a_worker_profile(store, monkeypatch):
    old = {"user": "legacy", "assistant": "text", "vault_id": None}
    store.append("s", old)
    bridge._session_buffers.update(store.all_sessions())
    sent = []
    monkeypatch.setattr(bridge, "_profile_scoped_vault_id", lambda: "unrelated")
    monkeypatch.setattr(bridge, "_bdh_request", lambda *a, **kw: sent.append(a))
    bridge._flush_session_synthesis("s", wait=True)
    assert sent == []
    assert store.snapshot("s") == [old]


@pytest.mark.parametrize("failure", ["start", "transport", "error", "wrong_vault", "bad_receipt"])
def test_uncertain_delivery_survives_restart_without_auto_repost(store, monkeypatch, failure):
    _turn()
    accepted = []
    def send(*a, **kw):
        if failure == "start":
            raise RuntimeError("spawn failed")
        if failure == "transport":
            return None
        if failure == "error":
            return {"error": "failed"}
        if failure == "wrong_vault":
            return {"vault_id": "other"}
        return {"vault_id": "core", "synthesis_ack": {"state": "staged", "synthesis_id": "wrong"}}
    monkeypatch.setattr(bridge, "_bdh_query_async" if failure == "start" else "_bdh_request", send)
    bridge._flush_session_synthesis("s", wait=True, on_success=accepted.append)
    assert accepted == []
    assert not DurableSessionBuffer(store.path).all_sessions()
    [claim] = _pending(store).values()
    assert claim["turns"][0]["user"] == "first"
    assert claim["metadata"]["session_id"] == "s"


def test_late_ack_can_only_remove_its_epoch(store, monkeypatch):
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: calls.append(kw))
    _turn()
    bridge._flush_session_synthesis("s", final=False)
    assert len(_pending(store)) == 1
    bridge._remember_session_turn("s", "second", "answer", "core")
    bridge._flush_session_synthesis("s", final=False)
    bridge._remember_session_turn("s", "third", "answer", "core")
    calls[0]["on_success"]()
    calls[0]["on_success"]()
    assert [c["turns"][0]["user"] for c in _pending(store).values()] == ["second"]
    calls[1]["on_success"]()
    assert not _pending(store)
    assert [t["user"] for t in store.snapshot("s")] == ["third"]


def test_changed_durable_epoch_aborts_dispatch_without_dropping_data(store, monkeypatch):
    _turn()
    store.append("s", {"user": "concurrent"})
    sent = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: sent.append(kw))
    bridge._flush_session_synthesis("s", final=False)
    assert not sent
    assert [t["user"] for t in store.snapshot("s")] == ["first", "concurrent"]


@pytest.mark.parametrize("override,ok", [
    ({}, True), ({"outcome": "noop", "reason": "extractor produced no concepts"}, True),
    ({"outcome": "noop", "reason": "staging ValueError"}, False),
    ({"outcome": "failed"}, False), ({"session_id": "other"}, False),
    ({"source": "room_synthesis"}, False), ({"vault": "other"}, False),
    ({"transcript_sha256": "0" * 64}, False), ({"queued_at": "0"}, False),
])
def test_legacy_harness_needs_matching_audit_not_just_http_200(store, monkeypatch, override, ok):
    _turn()
    sent, accepted = [], []
    def request(endpoint, data=None, **kw):
        if data:
            sent.append(data)
            return {"vault_id": "core", "response": "text"}
        if endpoint != "/api/synthesis-activity?vault_id=core":
            return None
        meta = sent[0]["metadata"]
        row = dict(meta, queued_at=str(meta["queued_at"]), outcome="staged", staged_count=1,
                   source="session_synthesis", vault="core")
        row.update(override)
        return {"vault_id": "core", "activities": [row], "count": 1}
    monkeypatch.setattr(bridge, "_bdh_request", request)
    bridge._flush_session_synthesis("s", wait=True, on_success=accepted.append)
    assert len(sent) == 1
    assert bool(accepted) == ok
    assert bool(_pending(store)) != ok
    assert store.snapshot("s") == []


@pytest.mark.parametrize("verified", [True, False])
def test_native_receipt_requires_verified_digest(store, monkeypatch, verified):
    _turn()
    sent, accepted = [], []
    def request(endpoint, data, **kw):
        sent.append(data)
        return {"vault_id": "core", "synthesis_ack": {
            "synthesis_id": data["metadata"]["synthesis_id"], "state": "staged",
            "transcript_sha256_verified": verified}}
    monkeypatch.setattr(bridge, "_bdh_request", request)
    bridge._flush_session_synthesis("s", wait=True, on_success=accepted.append)
    assert sent[0]["metadata"]["transcript_sha256_scope"] == "user_prompt_utf8"
    assert bool(accepted) == verified
    assert bool(_pending(store)) != verified


@pytest.mark.parametrize("broken", ["{", '{"version":1,"sessions":{},"pending":null}'])
def test_failed_buffer_read_never_overwrites_claims(store, broken):
    store.path.write_text(broken)
    with pytest.raises(ValueError):
        store.append("s", {"user": "next"})
    assert store.path.read_text() == broken


def test_final_empty_after_idle_never_discards_inflight_epoch(store, monkeypatch):
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: None)
    _turn()
    bridge._flush_session_synthesis("s", final=False)
    bridge._flush_session_synthesis("s", final=True)
    assert len(_pending(store)) == 1


def test_append_failure_at_capacity_retains_accepted_turn_for_flush(store, monkeypatch):
    for i in range(200):
        bridge._remember_session_turn("s", str(i), "answer", "core")
    with monkeypatch.context() as mp:
        mp.setattr(store, "append", lambda *a: (_ for _ in ()).throw(OSError("disk busy")))
        bridge._remember_session_turn("s", "latest", "answer", "core")
    assert len(store.snapshot("s")) == 200
    bridge._flush_session_synthesis("s", wait=True)
    [claim] = _pending(store).values()
    assert len(claim["turns"]) == 200
    assert claim["turns"][-1]["user"] == "latest"


def test_changed_epoch_reloads_snapshot_for_next_flush(store, monkeypatch):
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: calls.append(kw))
    _turn()
    store.append("s", {"user": "concurrent", "assistant": "text", "vault_id": "core",
                       "write_scope": "scoped"})
    bridge._flush_session_synthesis("s", final=False)
    assert not calls
    bridge._flush_session_synthesis("s", final=False)
    assert len(calls) == 1 and "concurrent" in calls[0]["user_prompt"]


def test_two_live_producers_cannot_post_the_same_snapshot(store, monkeypatch):
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: calls.append(kw))
    _turn()
    snapshot = store.snapshot("s")
    bridge._flush_session_synthesis("s", final=False)
    monkeypatch.setattr(bridge, "_session_buffer_store", None)
    bridge._session_buffers["s"] = snapshot
    bridge._flush_session_synthesis("s", final=False, claim_home=store.path.parent, wait=True)
    assert len(calls) == 1
    assert len(_pending(store)) == 1


def test_concurrent_claim_and_closed_repair_have_only_one_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from session_buffer import SessionAttempts
    def claim(n):
        attempts = SessionAttempts(tmp_path)
        meta = {"session_id": "same", "transcript_sha256": "a" * 64, "queued_at": 10.0 + n}
        return attempts.reserve(meta, "core", (lambda: None) if n == 0 else None)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(claim, range(5)))
    assert results.count(None) == 1


def test_finalize_short_snapshot_reloads_if_disk_has_reached_floor(store, monkeypatch):
    monkeypatch.setattr(bridge, "_SESSION_SYNTH_MIN_TURNS", 2)
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda **kw: calls.append(kw))
    _turn()
    store.append("s", {"user": "concurrent", "assistant": "text", "vault_id": "core",
                       "write_scope": "scoped"})
    bridge._flush_session_synthesis("s", final=True)
    bridge._flush_session_synthesis("s", final=True)
    assert len(calls) == 1 and "concurrent" in calls[0]["user_prompt"]
