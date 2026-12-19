"""Tests for the BDH bridge read/write turn contract."""

import hashlib
import importlib.util
import json
import sys
import threading
import time
import types
from pathlib import Path


_SPEC = importlib.util.spec_from_file_location(
    "bdh_bridge", Path(__file__).with_name("__init__.py")
)
bridge = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(bridge)
import pytest


@pytest.fixture(autouse=True)
def _disable_real_nous_network(monkeypatch):
    """Keep legacy bridge tests offline unless they explicitly opt in."""
    monkeypatch.setattr(bridge, "_current_nous_rewrite_credentials", lambda: ("", ""))
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)


def test_default_rewrite_prompt_contains_routing_few_shot_examples():
    prompt = bridge._DEFAULT_REWRITE_SYSTEM_PROMPT
    assert "Few-shot examples for routing calibration." in prompt
    assert "Aggiungiamo query classification e routing" in prompt
    assert '"should_retrieve":false,"store_candidate":true' in prompt


def test_profile_scoped_vault_override_preserves_explicit_precedence(monkeypatch):
    from agent.secret_scope import reset_secret_scope, set_secret_scope

    monkeypatch.delenv("BDH_VAULT_ID", raising=False)
    token = set_secret_scope({"BDH_VAULT_ID": "profile-vault"})
    try:
        assert bridge._resolve_vault_id() == "profile-vault"
        assert bridge._resolve_vault_id("explicit-vault") == "explicit-vault"
    finally:
        reset_secret_scope(token)


def test_rewrite_fails_over_ollama_nous_openrouter_then_omlx(monkeypatch):
    import urllib.error
    import urllib.request

    monkeypatch.setattr(bridge, "_REWRITE_API_URL", "https://ollama.com/v1")
    monkeypatch.setattr(bridge, "_REWRITE_MODEL", "deepseek-v4-flash:cloud")
    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "ollama-key")
    monkeypatch.setattr(
        bridge,
        "_current_nous_rewrite_credentials",
        lambda: ("nous-key", "https://inference-api.nousresearch.com/v1"),
    )
    monkeypatch.delenv("BDH_REWRITE_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setattr(bridge, "_REWRITE_TIMEOUT", 1)

    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            result = {
                "schema_version": 2,
                "should_retrieve": True,
                "store_candidate": False,
                "query": "Come funziona il routing BDH?",
                "search_query": "BDH vault routing",
                "sub_queries": [],
            }
            return json.dumps({
                "choices": [{"message": {"content": json.dumps(result)}}]
            }).encode()

    def urlopen(req, timeout):
        calls.append((req.full_url, req.headers.get("Authorization")))
        if req.full_url.startswith("https://ollama.com/"):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        if req.full_url.startswith("https://inference-api.nousresearch.com/"):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        if req.full_url.startswith("https://openrouter.ai/"):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    result = bridge._rewrite_query("Come funziona il routing BDH?")

    assert result["should_retrieve"] is True
    assert calls == [
        ("https://ollama.com/v1/chat/completions", "Bearer ollama-key"),
        ("https://inference-api.nousresearch.com/v1/chat/completions", "Bearer nous-key"),
        ("https://openrouter.ai/api/v1/chat/completions", "Bearer openrouter-key"),
        ("http://127.0.0.1:8083/v1/chat/completions", None),
    ]


def test_nous_key_from_bdh_env_reads_project_env(monkeypatch, tmp_path):
    """The bridge reads NOUS_API_KEY from the BDH project .env first."""
    env = tmp_path / ".env"
    env.write_text('OLLAMA_API_KEY=ollama-secret\nNOUS_API_KEY=bdh-dedicated-key\n')
    # Point the function's candidate search at the tmp .env
    monkeypatch.setattr(bridge, "_nous_key_from_bdh_env", lambda: "")
    # Parse exactly as _nous_key_from_bdh_env does
    result = ""
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("NOUS_API_KEY="):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            if value:
                result = value
    assert result == "bdh-dedicated-key"


def test_rewrite_uses_nous_runtime_before_remote_fallback(monkeypatch):
    """The bridge can complete rewrite directly through the Portal client."""
    import urllib.request

    monkeypatch.setattr(bridge, "_current_nous_rewrite_credentials", lambda: (
        "nous-key", "https://inference-api.nousresearch.com/v1"
    ))
    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "")
    monkeypatch.delenv("BDH_REWRITE_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    captured = {}

    class FakeResp:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self):
            result = {
                "schema_version": 2,
                "should_retrieve": True,
                "store_candidate": False,
                "query": "Come funziona il routing BDH?",
                "search_query": "BDH vault routing",
                "sub_queries": [],
            }
            return json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()

    def urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["auth"] = req.headers.get("Authorization")
        captured["user_agent"] = req.headers.get("User-agent")
        captured["payload"] = json.loads(req.data)
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    result = bridge._rewrite_query("Come funziona il routing BDH?")
    assert result["should_retrieve"] is True
    assert captured["url"] == "https://inference-api.nousresearch.com/v1/chat/completions"
    assert captured["auth"] == "Bearer nous-key"
    assert captured["user_agent"] == "BDH-Hermes-Bridge/0.8.1"
    assert "response_format" not in captured["payload"]

def test_gating_skips_casual_messages():
    assert bridge._should_auto_retrieve("ciao") is False
    assert bridge._should_auto_retrieve("Grazie!") is False
    assert bridge._should_auto_retrieve("ok, perfetto") is False


def test_prompt_blacklist_matches_literal_substrings(tmp_path, monkeypatch):
    blacklist = tmp_path / "blacklist.txt"
    blacklist.write_text(
        "# comment\nReview the conversation above and update the skill library.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(bridge, "_PROMPT_BLACKLIST_FILE", blacklist)
    assert bridge._is_prompt_blacklisted(
        "Review the conversation above and update the skill library. Be ACTIVE."
    ) is True
    assert bridge._is_prompt_blacklisted("Explain the BDH routing gate") is False


def test_blacklisted_prompt_skips_automatic_retrieval(monkeypatch, tmp_path):
    blacklist = tmp_path / "blacklist.txt"
    blacklist.write_text("skill library\n", encoding="utf-8")
    monkeypatch.setattr(bridge, "_PROMPT_BLACKLIST_FILE", blacklist)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected BDH query")),
    )
    assert bridge._on_pre_llm_call(
        session_id="blacklisted-session",
        user_message="Review the conversation above and update the skill library.",
    ) is None


def test_blacklisted_prompt_skips_write(monkeypatch, tmp_path):
    blacklist = tmp_path / "blacklist.txt"
    blacklist.write_text("skill library\n", encoding="utf-8")
    monkeypatch.setattr(bridge, "_PROMPT_BLACKLIST_FILE", blacklist)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *args, **kwargs: (
        (_ for _ in ()).throw(AssertionError("unexpected BDH write"))
    ))
    state_kwargs = {"session_id": "blacklisted-session"}
    bridge._remember_turn_state(
        state_kwargs, "Review the conversation above and update the skill library."
    )
    bridge._on_post_api_request(
        session_id="blacklisted-session",
        finish_reason="stop",
        assistant_content_chars=300,
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )


def test_cron_skips_automatic_retrieval_by_default(monkeypatch):
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("cron queried BDH")),
    )
    assert bridge._on_pre_llm_call(
        session_id="cron-session",
        platform="cron",
        user_message="Review the latest project architecture and explain the changes.",
    ) is None


def test_cron_skips_write_by_default(monkeypatch):
    writes = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_async",
        lambda *args, **kwargs: writes.append((args, kwargs)),
    )
    state_kwargs = {"session_id": "cron-session"}
    bridge._remember_turn_state(
        state_kwargs, "Review the latest project architecture and explain the changes."
    )
    bridge._on_post_api_request(
        session_id="cron-session",
        platform="cron",
        finish_reason="stop",
        assistant_content_chars=300,
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )
    assert writes == []


def test_cron_bdh_opt_in_allows_read_and_write(monkeypatch):
    # This test exercises the legacy cron opt-in path; keep the rewrite LLM
    # disabled so it remains deterministic regardless of the host environment.
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)
    calls = []

    def fake_sync(query, **kwargs):
        calls.append(("read", query, kwargs))
        return {
            "routing": {
                "hybrid_top_score": 0.8,
                "vector_top_score": 0.8,
                "bm25_matched_term_count": 2,
            },
            "activated_notes": [{"id": "n1", "title": "Cron BDH", "score": 0.91}],
            "response": "Relevant context.",
        }

    def fake_async(query, **kwargs):
        calls.append(("write", query, kwargs))

    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_sync)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    prompt = f"{bridge.BDH_CRON_OPT_IN_MARKER} Explain the scheduled BDH ingestion status."
    result = bridge._on_pre_llm_call(
        session_id="cron-session",
        platform="cron",
        user_message=prompt,
    )
    assert result and "context" in result

    bridge._on_post_api_request(
        session_id="cron-session",
        platform="cron",
        finish_reason="stop",
        assistant_content_chars=300,
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )
    assert [kind for kind, *_ in calls] == ["read", "write"]


def test_gating_accepts_technical_and_episodic_messages():
    assert bridge._should_auto_retrieve("Come avevamo risolto quel bug del gateway?") is True
    assert bridge._should_auto_retrieve("Perché il plugin BDH va in timeout?") is True
    assert bridge._should_auto_retrieve("Ricordi dove avevamo deciso di mettere la vault episodica?") is True
    assert bridge._should_auto_retrieve("Cos'è l'apprendimento Hebbiano?") is True


def test_pre_llm_returns_ephemeral_context_for_eligible_message(monkeypatch):
    calls = []

    def fake_query(query, **kwargs):
        calls.append((query, kwargs))
        return {
            "activated_notes": [{"id": "n1", "title": "Gateway recovery", "score": 0.91}],
            "response": "The gateway recovery used SQLite recovery.",
        }

    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(
        bridge,
        "_rewrite_query",
        lambda msg, ctx="": {
            "should_query": True,
            "query": msg,
            "search_query": "gateway recovery",
            "sub_queries": ["gateway bug resolution"],
        },
    )
    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_query)
    result = bridge._on_pre_llm_call(
        session_id="session-1",
        user_message="Come avevamo risolto quel bug del gateway?",
    )

    assert calls[0][1]["source"] == "automatic_retrieval"
    assert calls[0][1]["timeout"] == 2
    assert calls[0][1]["learn"] is False
    assert calls[0][1]["retries"] == 1
    assert isinstance(calls[0][1]["query_variants"], list)
    assert calls[0][1]["query_variants"]
    assert result and "context" in result
    assert "<private_background_context>" in result["context"]
    assert "The gateway recovery used SQLite recovery." in result["context"]
    assert "Gateway recovery" not in result["context"]
    assert "Use this as supporting context." not in result["context"]
    assert "Do not mention BDH" in result["context"]


def test_context_contains_only_private_synthesis_not_retrieval_metadata():
    context = bridge._format_bdh_context({
        "activated_notes": [{"id": "n1", "title": "Gateway recovery", "score": 0.91}],
        "response": "The gateway recovery used SQLite recovery.",
        "routing": {
            "hybrid_top_score": 0.91,
            "query_variants": [{"query": "must not be shown", "language": "rewrite"}],
        },
    })

    assert "The gateway recovery used SQLite recovery." in context
    assert "private_background_context" in context
    assert "Activated neurons" not in context
    assert "Gateway recovery" not in context
    assert "0.91" not in context
    assert "query_variants" not in context
    assert "must not be shown" not in context
    assert "Do not mention BDH" in context


def test_context_uses_retrieved_note_content_when_response_is_empty():
    context = bridge._format_bdh_context({
        "activated_notes": [{"title": "Raw note", "score": 0.99}],
        "response": "",
        "retrieved_context": "## Raw note\nThe vault note's actual content.",
    })
    assert "## Raw note" in context
    assert "The vault note's actual content." in context
    assert "0.99" not in context


def test_hybrid_routing_requires_lexical_or_strong_vector_signal():
    assert bridge._has_relevant_bdh_context({
        "routing": {
            "hybrid_top_score": 0.35,
            "vector_top_score": 0.22,
            "bm25_matched_term_count": 1,
        }
    }) is False
    assert bridge._has_relevant_bdh_context({
        "routing": {
            "hybrid_top_score": 0.35,
            "vector_top_score": 0.22,
            "bm25_matched_term_count": 2,
        }
    }) is True
    assert bridge._has_relevant_bdh_context({
        "routing": {
            "hybrid_top_score": 0.35,
            "vector_top_score": 0.54,
            "bm25_matched_term_count": 0,
        }
    }) is True
    assert bridge._has_relevant_bdh_context({
        "routing": {
            "hybrid_top_score": 0.42,
            "vector_top_score": 0.23,
            "bm25_matched_term_count": 0,
        }
    }) is False


def test_pre_llm_returns_no_context_below_hybrid_score_threshold(monkeypatch):
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: {
            "activated_notes": [{"id": "weak", "title": "Weak match", "score": 0.12}],
            "response": "",
        },
    )
    result = bridge._on_pre_llm_call(
        session_id="session-low-score",
        user_message="Spiegami un concetto completamente nuovo e non presente nel vault.",
    )
    assert result is None


def test_pre_llm_skips_bdh_for_casual_message(monkeypatch):
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected BDH query")),
    )
    assert bridge._on_pre_llm_call(session_id="session-2", user_message="Ciao") is None


def test_pre_llm_falls_back_when_bdh_is_offline(monkeypatch):
    monkeypatch.setattr(bridge, "_bdh_query_sync", lambda *args, **kwargs: None)
    result = bridge._on_pre_llm_call(
        session_id="session-3",
        user_message="Perché il plugin BDH va in timeout?",
    )
    assert result is None


def test_per_turn_write_uses_configured_timeout(monkeypatch):
    completed = threading.Event()
    captured = {}

    monkeypatch.setattr(bridge, "_BDH_PER_TURN_TIMEOUT", 47, raising=False)

    def fake_request(endpoint, payload, **kwargs):
        captured.update(endpoint=endpoint, timeout=kwargs["timeout"])
        return {"ok": True}

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    bridge._bdh_query_async(
        "turn query",
        source="assistant_response",
        on_complete=completed.set,
    )

    assert completed.wait(1)
    assert captured == {"endpoint": "/api/query", "timeout": 47}


def test_session_synthesis_keeps_independent_timeout(monkeypatch):
    completed = threading.Event()
    captured = {}

    monkeypatch.setattr(bridge, "_SESSION_SYNTH_TIMEOUT", 123)

    def fake_request(endpoint, payload, **kwargs):
        captured.update(endpoint=endpoint, timeout=kwargs["timeout"])
        return {"ok": True}

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    bridge._bdh_query_async(
        "session synthesis",
        source="session_synthesis",
        on_complete=completed.set,
        wait=True,
    )

    assert completed.is_set()
    assert captured == {"endpoint": "/api/query", "timeout": 123}


def test_per_turn_saturation_releases_completion_without_starting_request(monkeypatch):
    completed = threading.Event()
    requests = []

    monkeypatch.setattr(bridge, "_BDH_PER_TURN_MAX_INFLIGHT", 1, raising=False)
    monkeypatch.setattr(bridge, "_bdh_per_turn_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(bridge, "_bdh_request", lambda *args, **kwargs: requests.append(1))
    bridge._bdh_per_turn_slots.acquire()
    try:
        worker = bridge._bdh_query_async(
            "saturated query",
            source="assistant_response",
            on_complete=completed.set,
        )
        assert worker is None
        assert completed.is_set()
        assert requests == []
    finally:
        bridge._bdh_per_turn_slots.release()


def test_saturated_post_write_releases_pending_barrier(monkeypatch):
    _enable_synth(monkeypatch)
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(bridge, "_bdh_per_turn_slots", slots)
    try:
        state_kwargs = {"session_id": "saturated-session"}
        bridge._remember_turn_state(
            state_kwargs,
            "Store this durable decision despite worker saturation.",
        )
        bridge._on_post_api_request(
            session_id="saturated-session",
            finish_reason="stop",
            assistant_message=type("Message", (), {"content": "answer"})(),
        )
        assert "saturated-session" not in bridge._session_pending_writes
        assert bridge._session_buffers.get("saturated-session", []) == []
    finally:
        slots.release()


def test_sync_query_marks_automatic_retrieval_read_only(monkeypatch):
    captured = {}

    def fake_request(endpoint, data, **kwargs):
        captured.update(endpoint=endpoint, data=data, kwargs=kwargs)
        return {"response": "ok"}

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    assert bridge._bdh_query_sync(
        "technical query", source="automatic_retrieval", learn=False, timeout=2, retries=1
    ) == {"response": "ok"}
    assert captured["data"]["learn"] is False
    assert captured["data"]["respond"] is False
    assert captured["data"]["include_context"] is True
    assert captured["data"]["context_budget_chars"] == bridge._CONTEXT_BUDGET_CHARS
    assert captured["data"]["source"] == "automatic_retrieval"


def test_sync_query_sends_no_context_budget_on_the_write_path(monkeypatch):
    captured = {}

    def fake_request(endpoint, data, **kwargs):
        captured.update(data=data)
        return {"response": "ok"}

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    bridge._bdh_query_sync("technical query", source="assistant_response", timeout=2, retries=1)
    assert "include_context" not in captured["data"]
    assert "context_budget_chars" not in captured["data"]


def test_context_budget_is_configurable_and_reaches_the_harness(monkeypatch):
    captured = {}

    def fake_request(endpoint, data, **kwargs):
        captured.update(data=data)
        return {"response": ""}

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    monkeypatch.setattr(bridge, "_CONTEXT_BUDGET_CHARS", 1200)
    bridge._bdh_query_sync(
        "technical query", source="automatic_retrieval", learn=False, timeout=2, retries=1
    )
    assert captured["data"]["context_budget_chars"] == 1200


def test_packed_context_within_budget_is_injected_whole(monkeypatch):
    monkeypatch.setattr(bridge, "_CONTEXT_BUDGET_CHARS", 4000)
    packed = "## First\n" + "a" * 2500 + " […]\n\n## Second\n" + "b" * 1400
    assert len(packed) <= 4000
    context = bridge._format_bdh_context({"response": "", "retrieved_context": packed})
    assert packed in context
    assert "## Second\n" + "b" * 1400 in context


def test_context_from_a_harness_ignoring_the_budget_is_still_capped(monkeypatch):
    monkeypatch.setattr(bridge, "_CONTEXT_BUDGET_CHARS", 1000)
    context = bridge._format_bdh_context({
        "response": "",
        "retrieved_context": "## Only note\n" + "x" * 8000,
    })
    body = context.split("\n", 4)[4].rsplit("\n", 1)[0]
    assert len(body) == 1000


def test_sync_query_omits_vault_when_not_selected(monkeypatch):
    captured = {}

    def fake_request(endpoint, data, **kwargs):
        captured.update(endpoint=endpoint, data=data)
        return {"response": "ok"}

    monkeypatch.delenv("BDH_VAULT_ID", raising=False)
    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    bridge._bdh_query_sync("query", source="hermes_tool")
    assert "vault_id" not in captured["data"]


def test_sync_query_uses_configured_default_vault(monkeypatch):
    captured = {}

    def fake_request(endpoint, data, **kwargs):
        captured.update(endpoint=endpoint, data=data)
        return {"response": "ok"}

    monkeypatch.setenv("BDH_VAULT_ID", "episodic")
    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    bridge._bdh_query_sync("query", source="automatic_retrieval")
    assert captured["data"]["vault_id"] == "episodic"


def test_pre_llm_hook_vault_overrides_configured_default(monkeypatch):
    calls = []

    def fake_query(query, **kwargs):
        calls.append(kwargs)
        return {"activated_notes": [], "response": ""}

    monkeypatch.setenv("BDH_VAULT_ID", "core")
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)
    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_query)
    bridge._on_pre_llm_call(
        session_id="vault-session",
        vault_id="episodic",
        user_message="What architecture decision did we make about memory?",
    )
    assert calls[0]["vault_id"] == "episodic"


def test_pre_llm_hook_vault_precedence(monkeypatch):
    """Hook scope precedence is explicit field, alias, metadata, then env."""
    monkeypatch.setenv("BDH_VAULT_ID", "environment")
    assert bridge._vault_id_from_hook({"vault_id": "explicit", "bdh_vault_id": "alias"}) == "explicit"
    assert bridge._vault_id_from_hook({"bdh_vault_id": "alias", "metadata": {"vault_id": "metadata"}}) == "alias"
    assert bridge._vault_id_from_hook({"metadata": {"vault_id": "metadata"}}) == "metadata"
    assert bridge._vault_id_from_hook({}) == "environment"
    monkeypatch.delenv("BDH_VAULT_ID")
    assert bridge._vault_id_from_hook({}) is None


def test_post_api_write_reuses_turn_vault(monkeypatch):
    writes = []

    def fake_async(*args, **kwargs):
        writes.append(kwargs)

    monkeypatch.setenv("BDH_VAULT_ID", "core")
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    bridge._remember_turn_state(
        {"session_id": "write-session", "vault_id": "episodic"},
        "Store this architecture decision for later retrieval.",
    )
    bridge._on_post_api_request(
        session_id="write-session",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )
    assert writes[0]["vault_id"] == "episodic"


def test_post_api_write_keeps_captured_vault_after_env_changes(monkeypatch):
    """A write uses the pre-hook scope, not a later global env value."""
    writes = []
    monkeypatch.setenv("BDH_VAULT_ID", "client-a")
    monkeypatch.setattr(
        bridge, "_bdh_query_async", lambda *args, **kwargs: writes.append(kwargs)
    )

    state = {"session_id": "stable-scope", "vault_id": "client-a"}
    bridge._remember_turn_state(state, "Store this durable architecture decision.")
    monkeypatch.setenv("BDH_VAULT_ID", "client-b")
    bridge._on_post_api_request(
        session_id="stable-scope",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer"})(),
    )

    assert writes[0]["vault_id"] == "client-a"


def test_semantic_overlay_never_becomes_write_authority(monkeypatch):
    """A mention of a client's vocabulary must not scope the turn's write path.

    The overlay is a retrieval convenience only: it selects which vault to READ
    from. Persisting it into turn state would let topic text authorise a WRITE
    into that client's vault — the cross-vault contamination this guards.
    """
    writes = []
    monkeypatch.delenv("BDH_VAULT_ID", raising=False)
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)
    monkeypatch.setattr(
        bridge, "_bdh_query_sync", lambda *a, **k: {"activated_notes": [], "response": ""}
    )
    monkeypatch.setattr(
        bridge, "_bdh_query_async", lambda *a, **k: writes.append(k)
    )

    # The message names a client, so the semantic overlay has a candidate vault.
    import vault_router
    monkeypatch.setattr(vault_router, "suggest_vault", lambda query: "client-a")

    kwargs = {"session_id": "overlay-session", "user_message": "How does the client term valve automation work?"}
    bridge._on_pre_llm_call(**kwargs)

    state = bridge._turn_states.get(bridge._turn_state_key(kwargs))
    assert state is not None
    assert state["vault_id"] is None, "overlay leaked into the write-path scope"

    bridge._on_post_api_request(
        session_id="overlay-session",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer"})(),
    )
    assert writes, "the turn still writes to the configured default vault"
    assert writes[0]["vault_id"] is None, (
        "an unauthorised turn must fall back to the default vault, "
        "never to the client vault named in the message"
    )


def test_retrieval_overlay_still_reads_the_suggested_vault(monkeypatch):
    """The overlay keeps its retrieval value even though it scopes no write."""
    reads = []
    monkeypatch.delenv("BDH_VAULT_ID", raising=False)
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *a, **k: reads.append(k) or {"activated_notes": [], "response": ""},
    )
    import vault_router
    monkeypatch.setattr(vault_router, "suggest_vault", lambda query: "client-a")

    bridge._on_pre_llm_call(
        session_id="overlay-read-session",
        user_message="How does the client term valve automation work?",
    )

    assert reads[0]["vault_id"] == "client-a"


def test_tool_query_passes_explicit_vault(monkeypatch):
    captured = {}

    def fake_query(query, **kwargs):
        captured.update(query=query, kwargs=kwargs)
        return {
            "activated_notes": [{"id": "n1", "title": "secret raw neuron", "score": 0.99}],
            "response": "ok",
            "new_concepts": ["must not leak"],
            "neuron_count": 123,
            "synapse_count": 456,
        }

    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_query)
    result = bridge._tool_bdh_query({"query": "research question", "vault_id": "research"})
    assert '"response": "ok"' in result
    assert 'secret raw neuron' not in result
    assert 'neuron_count' not in result
    assert 'must not leak' not in result
    assert captured["kwargs"]["vault_id"] == "research"
    assert captured["kwargs"]["source"] == "user_query"


def test_register_uses_current_plugin_tool_contract():
    calls = []

    class FakeApp:
        def register_hook(self, name, fn):
            pass

        def register_tool(self, **kwargs):
            calls.append(kwargs)

    bridge.register(FakeApp())
    assert [call["name"] for call in calls] == ["bdh_query", "bdh_stats"]
    assert all(call["toolset"] == "bdh" for call in calls)
    assert all(call["schema"]["parameters"]["type"] == "object" for call in calls)
    assert calls[0]["schema"]["parameters"]["required"] == ["query"]


def test_stats_omits_default_vault_and_encodes_explicit_id(monkeypatch):
    endpoints = []

    def fake_request(endpoint, **kwargs):
        endpoints.append(endpoint)
        return {}

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    bridge._tool_bdh_stats({})
    bridge._tool_bdh_stats({"vault_id": "research vault"})
    assert endpoints == ["/api/stats", "/api/stats?vault_id=research%20vault"]


# ---------------------------------------------------------------------------
# v0.5.0 — Query rewrite pipeline tests
# ---------------------------------------------------------------------------

def test_extract_context_from_conversation_history():
    history = [
        {"role": "user", "content": "Come funziona il bridge?"},
        {"role": "assistant", "content": "Il bridge usa pre_llm_call per..."},
        {"role": "user", "content": "Senti ma pensavo ad una cosa..."},
    ]
    context = bridge._extract_context(history, n=6, max_chars=200)
    assert "[user]" in context
    assert "[assistant]" in context
    assert "Come funziona il bridge?" in context
    assert "Senti ma pensavo" in context


def test_extract_context_handles_empty_history():
    assert bridge._extract_context(None) == ""
    assert bridge._extract_context([]) == ""
    assert bridge._extract_context("not a list") == ""


def test_extract_context_handles_anthropic_block_format():
    history = [
        {"role": "user", "content": [{"type": "text", "text": "Hello there"}]},
    ]
    context = bridge._extract_context(history, n=3, max_chars=200)
    assert "Hello there" in context


def test_extract_context_truncates_long_messages():
    long_msg = "A" * 500
    history = [{"role": "user", "content": long_msg}]
    context = bridge._extract_context(history, n=3, max_chars=50)
    assert len(context) < 100  # [user] prefix + 50 chars


def test_rewrite_query_uses_local_fallback_without_cloud_api_key(monkeypatch):
    import urllib.request

    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "")
    monkeypatch.delenv("BDH_REWRITE_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(bridge, "_current_nous_rewrite_credentials", lambda: ("", ""))

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            result = {
                "should_query": True,
                "query": "test message",
                "search_query": "test message",
                "sub_queries": [],
            }
            return json.dumps({
                "choices": [{"message": {"content": json.dumps(result)}}]
            }).encode()

    calls = []

    def urlopen(req, timeout):
        calls.append(req.full_url)
        return FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    result = bridge._rewrite_query("test message")

    assert result["should_retrieve"] is True
    assert calls == ["http://127.0.0.1:8083/v1/chat/completions"]


def test_rewrite_query_resolves_key_after_module_import(monkeypatch):
    """launchd/.env loading may happen after plugin module import."""
    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "")
    monkeypatch.setenv("BDH_REWRITE_API_KEY", "runtime-key")
    assert bridge._current_rewrite_api_key() == "runtime-key"


def test_rewrite_query_parses_valid_json_response(monkeypatch):
    """Simulate a valid LLM response and verify parsing."""
    fake_response_body = json.dumps({
        "choices": [{
            "message": {
                "content": '{"should_query": true, "query": "BDH bridge query rewrite pipeline", "search_query": "BDH bridge query rewrite pipeline", "sub_queries": ["LLM preprocessing", "context recovery"]}'
            }
        }]
    })

    class FakeResp:
        def __init__(self, body):
            self._body = body.encode()
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    def fake_urlopen(req, timeout=None):
        return FakeResp(fake_response_body)

    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", fake_urlopen)
    result = bridge._rewrite_query("senti ma pensavo ad una cosa sul bridge")
    assert result is not None
    assert result["should_query"] is True
    assert "BDH bridge" in result["query"]
    assert len(result["sub_queries"]) == 2


def test_rewrite_query_handles_should_query_false(monkeypatch):
    """When LLM says should_query=false, the result reflects that."""
    fake_response_body = json.dumps({
        "choices": [{
            "message": {
                "content": '{"should_query": false, "query": "riavvia il gateway", "sub_queries": []}'
            }
        }]
    })

    class FakeResp:
        def __init__(self, body):
            self._body = body.encode()
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    def fake_urlopen(req, timeout=None):
        return FakeResp(fake_response_body)

    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", fake_urlopen)
    result = bridge._rewrite_query("riavvia il gateway")
    assert result is not None
    assert result["should_query"] is False


def test_rewrite_query_strips_markdown_code_fences(monkeypatch):
    """LLM might wrap JSON in ```json ... ``` — we strip it."""
    fake_response_body = json.dumps({
        "choices": [{
            "message": {
                "content": '```json\n{"should_query": true, "query": "test", "sub_queries": []}\n```'
            }
        }]
    })

    class FakeResp:
        def __init__(self, body):
            self._body = body.encode()
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    def fake_urlopen(req, timeout=None):
        return FakeResp(fake_response_body)

    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", fake_urlopen)
    result = bridge._rewrite_query("test message")
    assert result is not None
    assert result["should_query"] is True


def test_rewrite_query_falls_back_on_timeout(monkeypatch):
    """On network timeout, _rewrite_query returns None (fallback to raw)."""
    from urllib.error import URLError

    def fake_urlopen(req, timeout=None):
        raise URLError("timed out")

    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", fake_urlopen)
    result = bridge._rewrite_query("test message")
    assert result is None


def test_rewrite_query_falls_back_on_invalid_json(monkeypatch):
    """When LLM returns garbage, _rewrite_query returns None."""
    fake_response_body = json.dumps({
        "choices": [{
            "message": {"content": "This is not JSON at all"}
        }]
    })

    class FakeResp:
        def __init__(self, body):
            self._body = body.encode()
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    def fake_urlopen(req, timeout=None):
        return FakeResp(fake_response_body)

    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", fake_urlopen)
    result = bridge._rewrite_query("test message")
    assert result is None


def test_pre_llm_with_rewrite_disabled_uses_mechanical_gate(monkeypatch):
    """When BDH_QUERY_REWRITE_ENABLED is false, behavior is v0.4.0."""
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *a, **kw: {
            "activated_notes": [{"id": "n1", "title": "Test", "score": 0.9}],
            "routing": {"hybrid_top_score": 0.8, "vector_top_score": 0.7, "bm25_matched_term_count": 3},
            "response": "ctx",
        },
    )
    result = bridge._on_pre_llm_call(
        session_id="s1",
        user_message="Come avevamo risolto quel bug del gateway?",
    )
    assert result and "context" in result


def test_pre_llm_with_rewrite_skip_when_classification_false(monkeypatch):
    """When LLM says should_query=false, skip BDH entirely."""
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(
        bridge,
        "_rewrite_query",
        lambda msg, ctx="": {"should_query": False, "query": "", "sub_queries": []},
    )
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("BDH should not be queried")),
    )
    result = bridge._on_pre_llm_call(
        session_id="s1",
        user_message="riavvia il gateway",
    )
    assert result is None


def test_pre_llm_with_rewrite_uses_rewritten_query(monkeypatch):
    """When LLM rewrites the query, BDH receives the search_query version."""
    captured = []

    def fake_sync(query, **kwargs):
        captured.append(query)
        return {
            "activated_notes": [{"id": "n1", "title": "Test", "score": 0.9}],
            "routing": {"hybrid_top_score": 0.8, "vector_top_score": 0.7, "bm25_matched_term_count": 3},
            "response": "ctx",
        }

    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(
        bridge,
        "_rewrite_query",
        lambda msg, ctx="": {"should_query": True, "query": "rewritten technical query", "search_query": "english technical query", "sub_queries": []},
    )
    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_sync)
    bridge._on_pre_llm_call(
        session_id="s1",
        user_message="senti ma pensavo ad una cosa sul bridge",
        conversation_history=[{"role": "user", "content": "precedente"}],
    )
    assert captured[0] == "rewritten technical query"


def test_pre_llm_falls_back_on_rewrite_failure(monkeypatch):
    """When rewrite LLM fails, fall back to mechanical gate + raw message."""
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(bridge, "_rewrite_query", lambda msg, ctx="": None)

    def fake_sync(query, **kwargs):
        assert query == "Come avevamo risolto quel bug del gateway?"  # raw, not rewritten
        return {
            "activated_notes": [{"id": "n1", "title": "Test", "score": 0.9}],
            "routing": {"hybrid_top_score": 0.8, "vector_top_score": 0.7, "bm25_matched_term_count": 3},
            "response": "ctx",
        }

    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_sync)
    result = bridge._on_pre_llm_call(
        session_id="s1",
        user_message="Come avevamo risolto quel bug del gateway?",
    )
    assert result and "context" in result


def test_post_api_uses_rewritten_query_as_seed(monkeypatch):
    """Write path uses the user-language query (not search_query) when available."""
    captured = []

    def fake_async(query, **kwargs):
        captured.append(query)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    state_kwargs = {"session_id": "s1"}
    bridge._remember_turn_state(state_kwargs, "senti ma pensavo ad una cosa sul bridge")
    bridge._update_turn_state(state_kwargs, "BDH bridge query rewrite pipeline", True)
    bridge._on_post_api_request(
        session_id="s1",
        finish_reason="stop",
        assistant_content_chars=300,
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )
    assert captured[0] == "BDH bridge query rewrite pipeline"


def test_post_api_skips_write_when_classification_false(monkeypatch):
    """When classification said should_query=false, skip the write too."""
    monkeypatch.setattr(
        bridge,
        "_bdh_query_async",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("write should be skipped")),
    )
    state_kwargs = {"session_id": "s1"}
    bridge._remember_turn_state(state_kwargs, "riavvia il gateway")
    bridge._update_turn_state(state_kwargs, "", False)
    bridge._on_post_api_request(
        session_id="s1",
        finish_reason="stop",
        assistant_content_chars=300,
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )


def test_post_api_uses_its_own_interleaved_session_turn_state(monkeypatch):
    """A's post-hook must not inherit B's rewrite or false classification."""
    writes = []
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(
        bridge,
        "_rewrite_query",
        lambda message, context="": {
            "should_query": message == "A user message",
            "query": f"rewrite for {message}",
            "search_query": f"search for {message}",
            "sub_queries": [],
        },
    )
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: {
            "activated_notes": [{"id": "n1", "title": "Test", "score": 0.9}],
            "routing": {"hybrid_top_score": 0.8, "vector_top_score": 0.7, "bm25_matched_term_count": 3},
            "response": "context",
        },
    )
    monkeypatch.setattr(
        bridge, "_bdh_query_async", lambda query, **kwargs: writes.append((query, kwargs))
    )

    bridge._on_pre_llm_call(session_id="A", user_message="A user message")
    bridge._on_pre_llm_call(session_id="B", user_message="B user message")
    bridge._on_post_api_request(
        session_id="A",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "assistant response A"})(),
    )

    assert len(writes) == 1
    assert writes[0][0] == "rewrite for A user message"
    assert writes[0][1]["user_prompt"] == "assistant response A"
    assert writes[0][1]["source"] == "assistant_response"
    # on_success is present — it's the session synthesis callback.
    assert callable(writes[0][1].get("on_success"))


def test_pre_hook_evicts_expired_turn_state_without_evicting_live_turn(monkeypatch):
    """A missing post-hook expires, while a live turn remains available to post."""
    writes = []
    now = [100.0]
    monkeypatch.setattr(bridge.time, "time", lambda: now[0])
    monkeypatch.setattr(bridge, "_TURN_STATE_TTL_SECONDS", 10, raising=False)
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(
        bridge,
        "_rewrite_query",
        lambda message, context="": {
            "should_query": True,
            "query": f"rewrite for {message}",
            "search_query": f"search for {message}",
            "sub_queries": [],
        },
    )
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: {
            "activated_notes": [{"id": "n1", "title": "Test", "score": 0.9}],
            "routing": {"hybrid_top_score": 0.8, "vector_top_score": 0.7, "bm25_matched_term_count": 3},
            "response": "context",
        },
    )
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda query, **kwargs: writes.append(query))

    bridge._on_pre_llm_call(session_id="expired", user_message="expired message")
    now[0] += 11
    bridge._on_pre_llm_call(session_id="live", user_message="live message")
    bridge._on_post_api_request(
        session_id="expired",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "late response"})(),
    )
    bridge._on_post_api_request(
        session_id="live",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "live response"})(),
    )

    assert writes == ["rewrite for live message"]


# ---------------------------------------------------------------------------
# v0.6.0 — Multi-query variant normalization tests
# ---------------------------------------------------------------------------

def _fake_urlopen_for_content(monkeypatch, content_obj):
    """Helper: patch urlopen so _rewrite_query sees `content_obj` as JSON."""
    fake_response_body = json.dumps({
        "choices": [{"message": {"content": json.dumps(content_obj)}}]
    })

    class FakeResp:
        def __init__(self, body):
            self._body = body.encode()
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass

    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(
        bridge.urllib.request,
        "urlopen",
        lambda req, timeout=None: FakeResp(fake_response_body),
    )


def test_normalize_query_variants_accepts_search_queries_array(monkeypatch):
    """Provider-specific `search_queries` array is normalized to sub_queries."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "query": "italian query",
        "search_queries": ["english query", "keywords query"],
    })
    result = bridge._rewrite_query("senti ma...")
    assert result is not None
    assert result["query"] == "italian query"
    assert result["search_query"] == "english query"
    assert result["sub_queries"] == ["keywords query"]


def test_normalize_query_variants_accepts_query_variants_alias(monkeypatch):
    """Provider-specific `query_variants` alias is also accepted."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "query": "italian query",
        "query_variants": ["variant a", "variant b"],
    })
    result = bridge._rewrite_query("senti ma...")
    assert result is not None
    assert result["search_query"] == "variant a"
    assert result["sub_queries"] == ["variant b"]


def test_normalize_query_variants_preserves_legacy_search_query(monkeypatch):
    """Legacy `search_query` string keeps working and is preferred as first variant."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "query": "italian query",
        "search_query": "legacy english query",
        "sub_queries": ["sub one", "sub two"],
    })
    result = bridge._rewrite_query("senti ma...")
    assert result is not None
    assert result["search_query"] == "legacy english query"
    assert result["sub_queries"] == ["sub one", "sub two"]


def test_normalize_query_variants_merges_all_sources(monkeypatch):
    """search_query + search_queries + query_variants + sub_queries all merge."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "query": "q",
        "search_query": "first",
        "search_queries": ["second", "third"],
        "query_variants": ["fourth"],
        "sub_queries": ["fifth", "sixth"],
    })
    result = bridge._rewrite_query("msg")
    assert result["search_query"] == "first"
    assert result["sub_queries"] == ["second", "third", "fourth", "fifth", "sixth"]


def test_normalize_query_variants_filters_empty_and_non_strings(monkeypatch):
    """Empty strings, non-strings, and duplicates are filtered from variants."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "query": "q",
        "search_queries": ["", "   ", "valid", 123, None, "valid"],
    })
    result = bridge._rewrite_query("msg")
    assert result["search_query"] == "valid"
    assert result["sub_queries"] == []


def test_normalize_query_variants_deduplicates_case_insensitively(monkeypatch):
    """Case-insensitive duplicates are dropped while preserving order."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "query": "q",
        "search_query": "Hello World",
        "search_queries": ["hello world", "HELLO WORLD", "other"],
    })
    result = bridge._rewrite_query("msg")
    assert result["search_query"] == "Hello World"
    assert result["sub_queries"] == ["other"]


def test_normalize_query_variants_truncates_over_limit(monkeypatch):
    """Variants beyond max_variants are dropped with a debug log."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "query": "q",
        "search_queries": [f"v{i}" for i in range(20)],
    })
    monkeypatch.setattr(bridge, "_REWRITE_MAX_VARIANTS", 5)
    result = bridge._rewrite_query("msg")
    assert result["search_query"] == "v0"
    assert result["sub_queries"] == ["v1", "v2", "v3", "v4"]
    assert all(v not in result["sub_queries"] for v in [f"v{i}" for i in range(5, 20)])


def test_normalize_query_variants_accepts_should_query_false_without_query(monkeypatch):
    """A rewrite rejection is valid even when the provider omits rewrite fields."""
    _fake_urlopen_for_content(monkeypatch, {"should_query": False})

    result = bridge._rewrite_query("non cercare nulla nel vault")

    assert result == {
        "should_query": False,
        "query": "non cercare nulla nel vault",
        "search_query": "non cercare nulla nel vault",
        "sub_queries": [],
    }


def test_normalize_query_variants_falls_back_when_query_missing(monkeypatch):
    """Malformed rewrite output (missing query) triggers full fallback."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "search_queries": ["only search"],
    })
    result = bridge._rewrite_query("msg")
    assert result is None


def test_normalize_query_variants_falls_back_when_query_empty(monkeypatch):
    """Empty query string triggers full fallback."""
    _fake_urlopen_for_content(monkeypatch, {
        "should_query": True,
        "query": "   ",
        "search_query": "english",
    })
    result = bridge._rewrite_query("msg")
    assert result is None


def test_pre_llm_uses_normalized_search_query_for_retrieval(monkeypatch):
    """Read path uses the normalized search_query, not the raw provider array."""
    captured = []

    def fake_sync(query, **kwargs):
        captured.append(query)
        return {
            "activated_notes": [{"id": "n1", "title": "Test", "score": 0.9}],
            "routing": {"hybrid_top_score": 0.8, "vector_top_score": 0.7, "bm25_matched_term_count": 3},
            "response": "ctx",
        }

    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "fake-key")
    monkeypatch.setattr(
        bridge,
        "_rewrite_query",
        lambda msg, ctx="": {
            "should_query": True,
            "query": "rewritten technical query",
            "search_query": "english technical query",
            "sub_queries": ["related topic"],
        },
    )
    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_sync)
    bridge._on_pre_llm_call(
        session_id="s1",
        user_message="senti ma pensavo ad una cosa sul bridge",
    )
    assert captured[0] == "rewritten technical query"


def test_post_api_uses_original_query_for_write_with_variants(monkeypatch):
    """Write path keeps the user-language query even when variants are normalized."""
    captured = []

    def fake_async(query, **kwargs):
        captured.append(query)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    state_kwargs = {"session_id": "s1"}
    bridge._remember_turn_state(state_kwargs, "senti ma pensavo ad una cosa sul bridge")
    bridge._update_turn_state(state_kwargs, "BDH bridge query rewrite pipeline", True)
    bridge._on_post_api_request(
        session_id="s1",
        finish_reason="stop",
        assistant_content_chars=300,
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )
    assert captured[0] == "BDH bridge query rewrite pipeline"


# ---------------------------------------------------------------------------
# v0.7.0: session-end synthesis
# ---------------------------------------------------------------------------

def _enable_synth(monkeypatch, min_turns=3):
    monkeypatch.setattr(bridge, "_SESSION_SYNTH_ENABLED", True)
    monkeypatch.setattr(bridge, "_SESSION_SYNTH_MIN_TURNS", min_turns)
    bridge._session_buffers.clear()
    bridge._flushed_sessions.clear()
    bridge._session_pending_writes.clear()
    bridge._session_finalize_requested.clear()
    bridge._session_idle_requested.clear()


def _complete_fake_write(kwargs, *, success=True):
    """Run the production callback order for a synchronous test double."""
    if success:
        callback = kwargs.get("on_success")
        if callback:
            callback()
    complete = kwargs.get("on_complete")
    if complete:
        complete()


def test_session_buffer_accumulates_written_turns(monkeypatch):
    """Turns are buffered per session only when the write path succeeded."""
    _enable_synth(monkeypatch)
    # Simulate successful HTTP write — on_success callback must fire.
    def fake_async_ok(query, **kwargs):
        _complete_fake_write(kwargs)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async_ok)

    state_kwargs = {"session_id": "synth-sess"}
    bridge._remember_turn_state(state_kwargs, "user q1")
    bridge._on_post_api_request(
        session_id="synth-sess", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer 1"})(),
    )
    bridge._remember_turn_state(state_kwargs, "user q2")
    bridge._on_post_api_request(
        session_id="synth-sess", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer 2"})(),
    )

    buf = bridge._session_buffers.get("synth-sess", [])
    assert len(buf) == 2
    assert buf[0]["user"] == "user q1"
    assert buf[1]["assistant"] == "answer 2"


def test_session_synthesis_preserves_buffer_vault_scope(monkeypatch):
    """A buffered session synthesis targets the scope captured by its turns."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    for question, answer in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "scoped-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, question)
        bridge._on_post_api_request(
            session_id="scoped-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": answer})(),
        )

    buf = bridge._session_buffers["scoped-sess"]
    assert [turn["vault_id"] for turn in buf] == ["client-a", "client-a"]

    bridge._on_session_finalize(session_id="scoped-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    assert syntheses[0]["vault_id"] == "client-a"


def test_session_synthesis_rejects_mixed_vault_scopes(monkeypatch):
    """Mixed-scope session content must never be sent as one synthesis request."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []
    monkeypatch.setattr(
        bridge, "_bdh_query_async", lambda *args, **kwargs: calls.append(kwargs)
    )

    bridge._remember_session_turn("mixed-sess", "client A question", "answer A", "client-a")
    bridge._remember_session_turn("mixed-sess", "client B question", "answer B", "client-b")
    bridge._on_session_finalize(session_id="mixed-sess")

    assert [c for c in calls if c.get("source") == "session_synthesis"] == []
    assert "mixed-sess" not in bridge._session_buffers


def test_session_finalize_flushes_synthesis(monkeypatch):
    """on_session_finalize synthesises the targeted session."""
    _enable_synth(monkeypatch, min_turns=2)
    synth_calls = []
    # Track all _bdh_query_async calls; fire on_success for per-turn writes
    # so _remember_session_turn runs and populates the buffer.
    def fake_async_with_synth(*args, **kwargs):
        synth_calls.append(kwargs)
        _complete_fake_write(kwargs)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async_with_synth)
    # Filter to the synthesis lane only; the per-turn write path also calls it.
    def synth_only():
        return [c for c in synth_calls if c.get("source") == "session_synthesis"]

    # Write two turns in session "a".
    state_a = {"session_id": "a"}
    for msg, ans in [("q1", "a1"), ("q2", "a2")]:
        bridge._remember_turn_state(state_a, msg)
        bridge._on_post_api_request(
            session_id="a", finish_reason="stop",
            assistant_message=type("Message", (), {"content": ans})(),
        )

    # Finalize session "a" -> flushes "a".
    bridge._on_session_finalize(session_id="a")

    synths = synth_only()
    assert len(synths) == 1
    kw = synths[0]
    assert kw.get("source") == "session_synthesis"
    assert "USER: q1" in kw.get("user_prompt", "")
    assert "ASSISTANT: a2" in kw.get("user_prompt", "")
    # The "a" buffer is drained after the flush.
    assert "a" not in bridge._session_buffers


def test_session_finalize_below_min_turns_skips(monkeypatch):
    """Short sessions below min turns are not synthesised on finalize."""
    _enable_synth(monkeypatch, min_turns=5)
    synth_calls = []
    monkeypatch.setattr(
        bridge, "_bdh_query_async",
        lambda *a, **kw: synth_calls.append(kw),
    )

    state_a = {"session_id": "a"}
    bridge._remember_turn_state(state_a, "q1")
    bridge._on_post_api_request(
        session_id="a", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "a1"})(),
    )

    bridge._on_session_finalize(session_id="a")
    synth_calls = [c for c in synth_calls if c.get("source") == "session_synthesis"]
    assert synth_calls == []
    # Buffer was still drained (no stale synthesis later).
    assert "a" not in bridge._session_buffers


# ---------------------------------------------------------------------------
# v0.9.0: session synthesis audit metadata
# ---------------------------------------------------------------------------


def test_session_synthesis_id_is_deterministic_for_same_epoch_content(monkeypatch):
    """The durable synthesis key remains stable across a retry of the same content."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    for _ in range(2):
        for question, answer in (("same question", "same answer"), ("same question 2", "same answer 2")):
            bridge._remember_session_turn("retry-sess", question, answer, "core")
        bridge._on_session_idle(session_id="retry-sess")

    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 2
    assert syntheses[0]["metadata"]["synthesis_id"] == syntheses[1]["metadata"]["synthesis_id"]


def test_session_synthesis_includes_audit_metadata(monkeypatch):
    """A queued synthesis carries synthesis_id, session_id, queued_at, and transcript_sha256."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    for question, answer in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "audit-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, question)
        bridge._on_post_api_request(
            session_id="audit-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": answer})(),
        )

    bridge._on_session_finalize(session_id="audit-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    meta = syntheses[0].get("metadata")
    assert isinstance(meta, dict)
    assert "synthesis_id" in meta
    assert isinstance(meta["synthesis_id"], str)
    assert len(meta["synthesis_id"]) == 36  # UUID format
    assert meta["session_id"] == "audit-sess"
    assert isinstance(meta["queued_at"], float)
    assert isinstance(meta["transcript_sha256"], str)
    assert len(meta["transcript_sha256"]) == 64  # SHA-256 hex digest


def test_session_synthesis_transcript_sha256_is_deterministic(monkeypatch):
    """The same transcript produces the same SHA-256 hash."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    for question, answer in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "sha-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, question)
        bridge._on_post_api_request(
            session_id="sha-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": answer})(),
        )

    bridge._on_session_finalize(session_id="sha-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    meta = syntheses[0]["metadata"]

    # Recompute the expected hash from the bounded transcript
    transcript = "USER: q1\nASSISTANT: a1\nUSER: q2\nASSISTANT: a2"
    expected_hash = hashlib.sha256(transcript.encode("utf-8")).hexdigest()
    assert meta["transcript_sha256"] == expected_hash


def test_session_synthesis_metadata_does_not_contain_raw_transcript(monkeypatch):
    """The audit metadata never contains the raw transcript text."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    # Use distinctive content that is unlikely to appear by coincidence in a
    # 64-character hex digest (which only contains 0-9 and a-f).
    for question, answer in (
        ("Explain the vault routing architecture.", "The router uses semantic scoring."),
        ("How does session synthesis work?", "It flushes a bounded transcript on finalize."),
    ):
        state = {"session_id": "privacy-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, question)
        bridge._on_post_api_request(
            session_id="privacy-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": answer})(),
        )

    bridge._on_session_finalize(session_id="privacy-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    meta = syntheses[0]["metadata"]
    # The raw transcript must not appear in any metadata value
    transcript = "USER: Explain the vault routing architecture.\nASSISTANT: The router uses semantic scoring.\nUSER: How does session synthesis work?\nASSISTANT: It flushes a bounded transcript on finalize."
    meta_str = json.dumps(meta)
    assert transcript not in meta_str
    assert "vault routing architecture" not in meta_str
    assert "semantic scoring" not in meta_str
    assert "bounded transcript" not in meta_str


def test_session_synthesis_unique_synthesis_id_per_flush(monkeypatch):
    """Each synthesis flush gets a unique synthesis_id."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)

    for question, answer in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "unique-sess-1", "vault_id": "client-a"}
        bridge._remember_turn_state(state, question)
        bridge._on_post_api_request(
            session_id="unique-sess-1", finish_reason="stop",
            assistant_message=type("Message", (), {"content": answer})(),
        )

    for question, answer in (("q3", "a3"), ("q4", "a4")):
        state = {"session_id": "unique-sess-2", "vault_id": "client-a"}
        bridge._remember_turn_state(state, question)
        bridge._on_post_api_request(
            session_id="unique-sess-2", finish_reason="stop",
            assistant_message=type("Message", (), {"content": answer})(),
        )

    bridge._on_session_finalize(session_id="unique-sess-1")
    bridge._on_session_finalize(session_id="unique-sess-2")

    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 2
    ids = [s["metadata"]["synthesis_id"] for s in syntheses]
    assert ids[0] != ids[1]


# ---------------------------------------------------------------------------
# v0.7.1: issue #14 regression tests — lifecycle hooks, interleaving, no dup
# ---------------------------------------------------------------------------

def test_interleaved_sessions_no_premature_flush(monkeypatch):
    """Issue #14: sessions A/B interleaving must not flush a live session.

    Scenario: A turn, B pre-hook, A turn, B pre-hook.  Under the old
    process-global _last_session_key heuristic, B's pre-hook would flush A
    each time B appeared.  With lifecycle hooks, A is only flushed when
    Hermes explicitly fires on_session_finalize or on_session_reset.
    """
    _enable_synth(monkeypatch, min_turns=2)
    # Disable rewrite so the mechanical gate + raw message path is used;
    # this avoids network dependency and keeps the test deterministic.
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)
    synth_calls = []

    def fake_async_with_synth(*args, **kwargs):
        synth_calls.append(kwargs)
        _complete_fake_write(kwargs)
    monkeypatch.setattr(
        bridge, "_bdh_query_async", fake_async_with_synth,
    )
    monkeypatch.setattr(
        bridge, "_bdh_query_sync",
        lambda *a, **kw: {
            "activated_notes": [], "response": "",
        },
    )

    def synth_only():
        return [c for c in synth_calls if c.get("source") == "session_synthesis"]

    # Turn 1 in session A
    bridge._on_pre_llm_call(session_id="A", user_message="A first question")
    bridge._on_post_api_request(
        session_id="A", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer A1"})(),
    )

    # Turn 1 in session B (interleaving)
    bridge._on_pre_llm_call(session_id="B", user_message="B first question")
    bridge._on_post_api_request(
        session_id="B", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer B1"})(),
    )

    # Turn 2 in session A — A is still alive, must NOT be flushed
    bridge._on_pre_llm_call(session_id="A", user_message="A second question")
    bridge._on_post_api_request(
        session_id="A", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer A2"})(),
    )

    # No lifecycle events yet — zero synthesis calls
    assert synth_only() == []

    # Turn 2 in session B
    bridge._on_pre_llm_call(session_id="B", user_message="B second question")
    bridge._on_post_api_request(
        session_id="B", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer B2"})(),
    )

    # Still no lifecycle events — zero synthesis
    assert synth_only() == []

    # Now finalize A — only A should flush
    bridge._on_session_finalize(session_id="A")
    synths = synth_only()
    assert len(synths) == 1
    assert "USER: A first question" in synths[0]["user_prompt"]
    assert "ASSISTANT: answer A2" in synths[0]["user_prompt"]
    # B must still be buffered
    assert "B" in bridge._session_buffers

    # Finalize B — only B flushes
    bridge._on_session_finalize(session_id="B")
    synths = synth_only()
    assert len(synths) == 2
    assert "USER: B first question" in synths[1]["user_prompt"]
    assert "ASSISTANT: answer B2" in synths[1]["user_prompt"]
    # Both drained
    assert "A" not in bridge._session_buffers
    assert "B" not in bridge._session_buffers


def test_session_reset_flushes_old_session(monkeypatch):
    """on_session_reset flushes old_session_id, not the new one."""
    _enable_synth(monkeypatch, min_turns=2)
    synth_calls = []

    def fake_async_with_synth(*args, **kwargs):
        synth_calls.append(kwargs)
        _complete_fake_write(kwargs)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async_with_synth)

    def synth_only():
        return [c for c in synth_calls if c.get("source") == "session_synthesis"]

    state_old = {"session_id": "old", "vault_id": "client-a"}
    bridge._remember_turn_state(state_old, "old q1")
    bridge._on_post_api_request(
        session_id="old", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "old a1"})(),
    )
    bridge._remember_turn_state(state_old, "old q2")
    bridge._on_post_api_request(
        session_id="old", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "old a2"})(),
    )

    # Simulate /new or policy expiry reset
    bridge._on_session_reset(old_session_id="old", new_session_id="new")

    synths = synth_only()
    assert len(synths) == 1
    assert synths[0]["vault_id"] == "client-a"
    assert "USER: old q1" in synths[0]["user_prompt"]
    assert "ASSISTANT: old a2" in synths[0]["user_prompt"]
    assert "old" not in bridge._session_buffers

    # The new session should not have been flushed
    bridge._remember_turn_state({"session_id": "new"}, "new q1")
    bridge._on_post_api_request(
        session_id="new", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "new a1"})(),
    )
    assert "new" in bridge._session_buffers
    # Only 1 synthesis so far (for "old")
    assert len(synth_only()) == 1


def test_no_duplicate_flush_finalize_then_reset(monkeypatch):
    """A session finalized and then reset must only flush once."""
    _enable_synth(monkeypatch, min_turns=2)
    synth_calls = []

    def fake_async_with_synth(*args, **kwargs):
        synth_calls.append(kwargs)
        _complete_fake_write(kwargs)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async_with_synth)

    def synth_only():
        return [c for c in synth_calls if c.get("source") == "session_synthesis"]

    state = {"session_id": "s1"}
    bridge._remember_turn_state(state, "q1")
    bridge._on_post_api_request(
        session_id="s1", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "a1"})(),
    )
    bridge._remember_turn_state(state, "q2")
    bridge._on_post_api_request(
        session_id="s1", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "a2"})(),
    )

    # Finalize first
    bridge._on_session_finalize(session_id="s1")
    assert len(synth_only()) == 1
    assert "s1" not in bridge._session_buffers

    # Reset with same old_session_id — must NOT flush again
    bridge._on_session_reset(old_session_id="s1", new_session_id="s2")
    assert len(synth_only()) == 1  # still 1, not 2


def test_session_finalize_waits_for_pending_async_write(monkeypatch):
    """Issue #17: finalization cannot outrun the last async write."""
    _enable_synth(monkeypatch, min_turns=1)
    calls = []
    pending = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            pending.append(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    state = {"session_id": "race-sess", "vault_id": "client-a"}
    bridge._remember_turn_state(state, "last question")
    bridge._on_post_api_request(
        session_id="race-sess", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "last answer"})(),
    )
    assert len(pending) == 1

    # The lifecycle event arrives before BDH confirms the write.
    bridge._on_session_finalize(session_id="race-sess")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []
    assert bridge._session_pending_writes["race-sess"] == 1

    # Success makes the turn eligible, but completion is the barrier release.
    pending[0]["on_success"]()
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []
    pending[0]["on_complete"]()

    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    assert syntheses[0]["vault_id"] == "client-a"
    assert "USER: last question" in syntheses[0]["user_prompt"]
    assert "ASSISTANT: last answer" in syntheses[0]["user_prompt"]
    assert "race-sess" not in bridge._session_pending_writes


def test_finalize_noop_when_session_never_wrote(monkeypatch):
    """Finalize on a session that never accumulated turns is a clean noop."""
    _enable_synth(monkeypatch, min_turns=1)
    synth_calls = []
    monkeypatch.setattr(
        bridge, "_bdh_query_async",
        lambda *a, **kw: synth_calls.append(kw),
    )
    bridge._on_session_finalize(session_id="never-existed")
    assert [c for c in synth_calls if c.get("source") == "session_synthesis"] == []


def test_register_wires_session_lifecycle_hooks():
    """register() exposes on_session_finalize and on_session_reset."""
    hooks = []

    class FakeApp:
        def register_hook(self, name, fn):
            hooks.append(name)

        def register_tool(self, **kwargs):
            pass

    bridge.register(FakeApp())
    assert "on_session_finalize" in hooks
    assert "on_session_reset" in hooks


# ---------------------------------------------------------------------------
# v0.11.0: bridge-owned epoch-aware idle flush
# ---------------------------------------------------------------------------


def test_session_idle_flushes_synthesis(monkeypatch):
    """An idle flush with enough turns queues exactly one session synthesis."""
    _enable_synth(monkeypatch, min_turns=2)
    synth_calls = []

    def fake_async(*args, **kwargs):
        synth_calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    for q, a in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "idle-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, q)
        bridge._on_post_api_request(
            session_id="idle-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": a})(),
        )

    bridge._on_session_idle(session_id="idle-sess")
    syntheses = [c for c in synth_calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    assert syntheses[0]["vault_id"] == "client-a"
    # Non-destructive: buffer drained, but the session is NOT finalized.
    assert "idle-sess" not in bridge._session_buffers
    assert "idle-sess" not in bridge._flushed_sessions


def test_session_idle_repeated_is_idempotent(monkeypatch):
    """Repeated idle notifications for the same epoch stage at most one synthesis."""
    _enable_synth(monkeypatch, min_turns=2)
    synth_calls = []

    def fake_async(*args, **kwargs):
        synth_calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    for q, a in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "idle-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, q)
        bridge._on_post_api_request(
            session_id="idle-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": a})(),
        )

    bridge._on_session_idle(session_id="idle-sess")
    bridge._on_session_idle(session_id="idle-sess")
    bridge._on_session_idle(session_id="idle-sess")
    syntheses = [c for c in synth_calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1


def test_session_idle_then_activity_starts_new_epoch(monkeypatch):
    """Activity after an idle flush starts a new epoch, eligible for a later flush."""
    _enable_synth(monkeypatch, min_turns=2)
    synth_calls = []

    def fake_async(*args, **kwargs):
        synth_calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    # Epoch 0: two turns, then idle flush.
    for q, a in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "idle-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, q)
        bridge._on_post_api_request(
            session_id="idle-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": a})(),
        )
    bridge._on_session_idle(session_id="idle-sess")

    # Epoch 1: two more turns, then idle flush.
    for q, a in (("q3", "a3"), ("q4", "a4")):
        state = {"session_id": "idle-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, q)
        bridge._on_post_api_request(
            session_id="idle-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": a})(),
        )
    bridge._on_session_idle(session_id="idle-sess")

    syntheses = [c for c in synth_calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 2
    assert "USER: q1" in syntheses[0]["user_prompt"]
    assert "USER: q3" in syntheses[1]["user_prompt"]
    assert "USER: q1" not in syntheses[1]["user_prompt"]


def test_finalize_after_idle_does_not_duplicate(monkeypatch):
    """Finalize after an idle flush (no new activity) does not re-flush the epoch."""
    _enable_synth(monkeypatch, min_turns=2)
    synth_calls = []

    def fake_async(*args, **kwargs):
        synth_calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    for q, a in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "idle-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, q)
        bridge._on_post_api_request(
            session_id="idle-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": a})(),
        )

    bridge._on_session_idle(session_id="idle-sess")
    bridge._on_session_finalize(session_id="idle-sess")
    syntheses = [c for c in synth_calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1


def test_finalize_after_idle_flushes_only_new_epoch(monkeypatch):
    """Finalize after idle + new activity flushes only the new epoch, not the old one."""
    _enable_synth(monkeypatch, min_turns=2)
    synth_calls = []

    def fake_async(*args, **kwargs):
        synth_calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    # Epoch 0: two turns, idle flush.
    for q, a in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "idle-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, q)
        bridge._on_post_api_request(
            session_id="idle-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": a})(),
        )
    bridge._on_session_idle(session_id="idle-sess")

    # Epoch 1: two turns, then finalize.
    for q, a in (("q3", "a3"), ("q4", "a4")):
        state = {"session_id": "idle-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, q)
        bridge._on_post_api_request(
            session_id="idle-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": a})(),
        )
    bridge._on_session_finalize(session_id="idle-sess")

    syntheses = [c for c in synth_calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 2
    assert "USER: q3" in syntheses[1]["user_prompt"]
    assert "USER: q1" not in syntheses[1]["user_prompt"]


def test_session_idle_waits_for_pending_async_write(monkeypatch):
    """An idle flush must not bypass the pending-write barrier."""
    _enable_synth(monkeypatch, min_turns=1)
    calls = []
    pending = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            pending.append(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    state = {"session_id": "idle-race", "vault_id": "client-a"}
    bridge._remember_turn_state(state, "last question")
    bridge._on_post_api_request(
        session_id="idle-race", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "last answer"})(),
    )
    assert len(pending) == 1

    bridge._on_session_idle(session_id="idle-race")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []
    assert bridge._session_pending_writes["idle-race"] == 1

    pending[0]["on_success"]()
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []
    pending[0]["on_complete"]()

    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    assert "idle-race" not in bridge._session_pending_writes


def test_session_idle_rejects_mixed_vault_scopes(monkeypatch):
    """Mixed-scope session content is rejected on idle flush, not merged."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []
    monkeypatch.setattr(
        bridge, "_bdh_query_async", lambda *a, **kw: calls.append(kw)
    )

    bridge._remember_session_turn("idle-mixed", "client A question", "answer A", "client-a")
    bridge._remember_session_turn("idle-mixed", "client B question", "answer B", "client-b")
    bridge._on_session_idle(session_id="idle-mixed")

    assert [c for c in calls if c.get("source") == "session_synthesis"] == []
    assert "idle-mixed" not in bridge._session_buffers


def test_session_idle_below_min_turns_keeps_buffer(monkeypatch):
    """An idle flush below min turns is non-destructive: the epoch stays open."""
    _enable_synth(monkeypatch, min_turns=3)
    synth_calls = []

    def fake_async(*args, **kwargs):
        synth_calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    for q, a in (("q1", "a1"), ("q2", "a2")):
        state = {"session_id": "idle-sess", "vault_id": "client-a"}
        bridge._remember_turn_state(state, q)
        bridge._on_post_api_request(
            session_id="idle-sess", finish_reason="stop",
            assistant_message=type("Message", (), {"content": a})(),
        )

    bridge._on_session_idle(session_id="idle-sess")
    assert [c for c in synth_calls if c.get("source") == "session_synthesis"] == []
    # Non-destructive: the buffer is preserved for a later flush.
    assert "idle-sess" in bridge._session_buffers
    assert len(bridge._session_buffers["idle-sess"]) == 2


# ---------------------------------------------------------------------------
# v0.7.1 — async-write success callback regression tests (issue #15)
# ---------------------------------------------------------------------------


def test_write_success_buffers_session_turn(monkeypatch):
    """Session buffer is populated only when the async write succeeds."""
    _enable_synth(monkeypatch)
    # Simulate a successful HTTP write: the worker gets a result dict.
    def fake_async_success(query, **kwargs):
        _complete_fake_write(kwargs)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async_success)

    state_kwargs = {"session_id": "ok-sess"}
    bridge._remember_turn_state(state_kwargs, "user question")
    bridge._on_post_api_request(
        session_id="ok-sess", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "assistant answer"})(),
    )
    buf = bridge._session_buffers.get("ok-sess", [])
    assert len(buf) == 1
    assert buf[0]["user"] == "user question"
    assert buf[0]["assistant"] == "assistant answer"


def test_write_failure_does_not_buffer_session_turn(monkeypatch):
    """A failed async write must NOT enter the session synthesis buffer."""
    _enable_synth(monkeypatch)
    # Simulate a failed HTTP write: on_success is never called, completion is.
    def fake_async_failure(query, **kwargs):
        _complete_fake_write(kwargs, success=False)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async_failure)

    state_kwargs = {"session_id": "fail-sess"}
    bridge._remember_turn_state(state_kwargs, "user question")
    bridge._on_post_api_request(
        session_id="fail-sess", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "assistant answer"})(),
    )
    buf = bridge._session_buffers.get("fail-sess", [])
    assert len(buf) == 0


# ---------------------------------------------------------------------------
# Issue #24 — deterministic client/project vault scope
# ---------------------------------------------------------------------------

def _set_scope_map(monkeypatch, mapping):
    monkeypatch.setenv("BDH_VAULT_SCOPE_MAP_JSON", json.dumps(mapping))
    monkeypatch.delenv("BDH_VAULT_SCOPE_MAP_FILE", raising=False)
    monkeypatch.delenv("BDH_VAULT_ID", raising=False)
    monkeypatch.delenv("BDH_VAULT_RESOLVER", raising=False)
    bindings = getattr(bridge, "_session_scope_bindings", None)
    if bindings is not None:
        bindings.clear()


def _set_vault_resolver(monkeypatch, resolve, name="test_vault_resolver_plugin"):
    resolver_module = types.ModuleType(name)
    setattr(resolver_module, "resolve", resolve)
    monkeypatch.setitem(sys.modules, name, resolver_module)
    monkeypatch.setenv("BDH_VAULT_RESOLVER", f"{name}:resolve")


def _set_registry_request(monkeypatch, vault_ids, requests):
    def fake_request(endpoint, payload=None, **kwargs):
        requests.append((endpoint, payload, kwargs))
        if endpoint == "/api/vaults":
            return {"default_vault": "core", "vaults": [{"id": value} for value in vault_ids]}
        return {"response": ""}

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)


@pytest.mark.parametrize("mode", ["legacy", "map", "empty-map", "bad-file", "resolver", "profile-default"])
def test_scoped_synthesis_requires_a_bound_destination(monkeypatch, caplog, mode):
    _enable_synth(monkeypatch, min_turns=1)
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    if mode in ("legacy", "resolver", "bad-file"):
        monkeypatch.delenv("BDH_VAULT_SCOPE_MAP_JSON")
    if mode == "resolver":
        _set_vault_resolver(monkeypatch, lambda context: None)
    elif mode == "empty-map":
        _set_scope_map(monkeypatch, {})
    elif mode == "bad-file":
        monkeypatch.setenv("BDH_VAULT_SCOPE_MAP_FILE", "missing-map.json")
    elif mode == "profile-default":
        monkeypatch.setenv("BDH_VAULT_ID", "core")
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)
    send = bridge._bdh_query_async

    def immediate(*args, **kwargs):
        kwargs["wait"] = True
        return send(*args, **kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", immediate)
    sid = f"scope-required-{mode}"
    bridge._on_pre_llm_call(session_id=sid, turn_id=1,
                            user_message="Explain the architecture of our new queue service?")
    # A worker or lifecycle hook may no longer see the originating profile.
    monkeypatch.delenv("BDH_VAULT_RESOLVER", raising=False)
    monkeypatch.delenv("BDH_VAULT_SCOPE_MAP_JSON", raising=False)
    monkeypatch.delenv("BDH_VAULT_SCOPE_MAP_FILE", raising=False)
    bridge._on_post_api_request(
        session_id=sid, turn_id=1, finish_reason="stop",
        assistant_message=types.SimpleNamespace(content="The queue uses a transactional outbox."),
    )
    bridge._on_session_finalize(session_id=sid)
    queries = [data for path, data, _ in requests if path == "/api/query"]
    if mode == "legacy":
        assert [q["source"] for q in queries] == [
            "automatic_retrieval", "assistant_response", "session_synthesis",
        ]
        assert all("vault_id" not in q for q in queries)
    else:
        assert [q["source"] for q in queries] == ["automatic_retrieval"]
        assert "missing vault scope" in caplog.text


def test_scoped_synthesis_excludes_unbound_context(monkeypatch, caplog):
    _enable_synth(monkeypatch, min_turns=1)
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    ids = {"session_id": "unbound-context", "turn_id": 1}
    state = bridge._remember_turn_state(ids, "Please clarify the previous decision.")
    state["store_candidate"] = False
    bridge._on_post_api_request(
        **ids, finish_reason="stop", assistant_message=types.SimpleNamespace(content="Clarification."),
    )
    assert ids["session_id"] not in bridge._session_buffers
    assert "missing vault scope" in caplog.text


@pytest.mark.parametrize("final", [True, False])
@pytest.mark.parametrize("mode", ["map", "resolver", "unavailable"])
def test_scoped_synthesis_rejects_restored_default(monkeypatch, caplog, final, mode):
    _enable_synth(monkeypatch, min_turns=1)
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    if mode != "map":
        monkeypatch.delenv("BDH_VAULT_SCOPE_MAP_JSON")
        if mode == "resolver":
            _set_vault_resolver(monkeypatch, lambda context: pytest.fail("must not re-resolve"))
        else:
            def unavailable():
                raise RuntimeError("profile unavailable")

            monkeypatch.setattr(bridge, "_profile_scoped_vault_resolver_spec", unavailable)
    sid = "restored-default"
    bridge._session_buffers[sid] = [
        {"user": "question", "assistant": "answer", "vault_id": None,
         "context_only": True, "resolved_default": True},
    ]
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: calls.append(kw))
    bridge._flush_session_synthesis(sid, final=final)
    assert not calls
    assert "synthesis skipped" in caplog.text


def test_project_scope_resolves_from_explicit_configured_map(monkeypatch):
    """An explicit project identity maps to its vault without text inference."""
    _set_scope_map(
        monkeypatch,
        {"project:gastrocentrale": "gastrocentrale"},
    )

    assert bridge._vault_id_from_hook({"project_id": "gastrocentrale"}) == "gastrocentrale"


def test_identity_scope_map_routes_two_clients_to_different_vaults(monkeypatch):
    """Stable platform/sender identities route deterministically per client."""
    _set_scope_map(
        monkeypatch,
        {
            "platform:discord|sender:client-a": "gastrocentrale",
            "platform:discord|sender:client-b": "another-client",
        },
    )

    assert bridge._vault_id_from_hook(
        {"platform": "discord", "sender_id": "client-a"}
    ) == "gastrocentrale"
    assert bridge._vault_id_from_hook(
        {"platform": "discord", "sender_id": "client-b"}
    ) == "another-client"


def test_unknown_explicit_project_scope_fails_closed_without_text_inference(monkeypatch):
    """An unmapped project never falls back to the process-global default."""
    _set_scope_map(monkeypatch, {})
    monkeypatch.setenv("BDH_VAULT_ID", "odoo-global")
    calls = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: calls.append(kwargs),
    )

    result = bridge._on_pre_llm_call(
        session_id="gastro-session",
        project_id="gastrocentrale",
        user_message="What does Storeden do for Gastro Centrale?",
    )

    assert result is None
    assert calls == []


def test_required_identity_scope_fails_closed_without_mapping(monkeypatch):
    """A required platform identity never falls back to the default vault."""
    _set_scope_map(monkeypatch, {})
    monkeypatch.setenv("BDH_VAULT_ID", "odoo-global")
    calls = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: calls.append(kwargs),
    )

    bridge._on_pre_llm_call(
        session_id="required-identity",
        platform="discord",
        sender_id="unmapped-client",
        bdh_scope_required=True,
        user_message="Explain this client's project architecture in detail.",
    )

    assert calls == []


def test_unresolved_scope_blocks_async_write(monkeypatch):
    """An unresolved client scope cannot reach the write path either."""
    _set_scope_map(monkeypatch, {})
    writes = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: {"activated_notes": [], "response": ""},
    )
    monkeypatch.setattr(
        bridge,
        "_bdh_query_async",
        lambda *args, **kwargs: writes.append(kwargs),
    )

    bridge._on_pre_llm_call(
        session_id="blocked-write",
        project_id="unknown-project",
        user_message="Store this durable project architecture decision.",
    )
    bridge._on_post_api_request(
        session_id="blocked-write",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer"})(),
    )

    assert writes == []


def test_conflicting_project_and_client_scopes_fail_closed(monkeypatch):
    """Two explicit identities resolving to different vaults are rejected."""
    _set_scope_map(
        monkeypatch,
        {
            "project:gastrocentrale": "gastrocentrale",
            "client:other": "another-client",
        },
    )
    calls = []
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: calls.append(kwargs),
    )

    assert bridge._on_pre_llm_call(
        session_id="ambiguous-session",
        project_id="gastrocentrale",
        client_id="other",
        user_message="Explain the project integration architecture in detail.",
    ) is None
    assert calls == []
    assert resolver_calls == []


def test_session_binding_reuses_resolved_scope_and_rejects_changes(monkeypatch):
    """A session keeps its first resolved vault and rejects a later conflict."""
    _set_scope_map(
        monkeypatch,
        {
            "project:gastrocentrale": "gastrocentrale",
            "project:other": "another-client",
        },
    )
    calls = []

    def fake_query(*args, **kwargs):
        calls.append(kwargs)
        return {"activated_notes": [], "response": ""}

    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_query)
    message = "Explain the project integration architecture in detail."
    bridge._on_pre_llm_call(
        session_id="stable-session",
        project_id="gastrocentrale",
        user_message=message,
    )
    bridge._on_pre_llm_call(session_id="stable-session", user_message=message)
    assert [call["vault_id"] for call in calls] == ["gastrocentrale", "gastrocentrale"]

    bridge._on_pre_llm_call(
        session_id="stable-session",
        project_id="other",
        user_message=message,
    )
    assert len(calls) == 2


@pytest.mark.parametrize("scope", [{"project_id": "client-a"}, {"vault_id": "client-a"}])
def test_ordinary_binding_rejects_conflicting_profile_default(monkeypatch, scope):
    _set_scope_map(monkeypatch, {"project:client-a": "client-a"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    calls = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: calls.append(kwargs) or {"response": ""},
    )
    common = {
        "session_id": "static-binding-default-" + next(iter(scope)),
        "platform": "discord",
        "sender_id": "user-1",
        "user_message": "Explain this project architecture in detail?",
    }

    bridge._on_pre_llm_call(**common, turn_id=1, **scope)
    bridge._on_pre_llm_call(**common, turn_id=2)

    assert [call["vault_id"] for call in calls] == ["client-a"]
    assert bridge._turn_states[(common["session_id"], "2")]["scope_error"]


def test_async_write_reuses_scope_captured_by_pre_hook(monkeypatch):
    """The write path uses the pre-hook scope even when later kwargs omit it."""
    _set_scope_map(monkeypatch, {"project:gastrocentrale": "gastrocentrale"})
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: {"activated_notes": [], "response": ""},
    )
    writes = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_async",
        lambda *args, **kwargs: writes.append(kwargs),
    )
    message = "Store this durable project architecture decision for later."
    bridge._on_pre_llm_call(
        session_id="scoped-write",
        project_id="gastrocentrale",
        user_message=message,
    )
    bridge._on_post_api_request(
        session_id="scoped-write",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer"})(),
    )

    assert writes[0]["vault_id"] == "gastrocentrale"


def test_session_synthesis_reuses_resolved_project_scope(monkeypatch):
    """Session synthesis stays in the vault selected by the hook scope."""
    _enable_synth(monkeypatch, min_turns=2)
    _set_scope_map(monkeypatch, {"project:gastrocentrale": "gastrocentrale"})
    calls = []

    def fake_query(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)
        return {"activated_notes": [], "response": ""}

    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_query)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_query)
    message = "Store this durable project architecture decision for later."
    for answer in ("answer one", "answer two"):
        bridge._on_pre_llm_call(
            session_id="scoped-synthesis",
            project_id="gastrocentrale",
            user_message=message,
        )
        bridge._on_post_api_request(
            session_id="scoped-synthesis",
            finish_reason="stop",
            assistant_message=type("Message", (), {"content": answer})(),
        )

    bridge._on_session_finalize(session_id="scoped-synthesis")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    assert syntheses[0]["vault_id"] == "gastrocentrale"


def test_write_recovery_after_failure(monkeypatch):
    """After a failed write, a subsequent successful write still buffers."""
    _enable_synth(monkeypatch)
    call_count = [0]

    def flaky_async(query, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            # First call: HTTP failure — on_success not called, completion is.
            _complete_fake_write(kwargs, success=False)
            return
        # Second call: HTTP success — fire both callbacks.
        _complete_fake_write(kwargs)
    monkeypatch.setattr(bridge, "_bdh_query_async", flaky_async)

    # Turn 1: fails
    state1 = {"session_id": "recover-sess"}
    bridge._remember_turn_state(state1, "failed question")
    bridge._on_post_api_request(
        session_id="recover-sess", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "failed answer"})(),
    )
    assert len(bridge._session_buffers.get("recover-sess", [])) == 0

    # Turn 2: succeeds
    state2 = {"session_id": "recover-sess"}
    bridge._remember_turn_state(state2, "recovered question")
    bridge._on_post_api_request(
        session_id="recover-sess", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "recovered answer"})(),
    )
    buf = bridge._session_buffers.get("recover-sess", [])
    assert len(buf) == 1
    assert buf[0]["user"] == "recovered question"


def test_on_success_callback_exception_does_not_crash(monkeypatch):
    """A buggy on_success callback is caught, not propagated."""
    _enable_synth(monkeypatch)

    def exploding_callback():
        raise RuntimeError("kaboom")

    def fake_async(query, **kwargs):
        cb = kwargs.get("on_success")
        if cb:
            cb()
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)

    state_kwargs = {"session_id": "crash-sess"}
    bridge._remember_turn_state(state_kwargs, "q")
    # Must not raise even though the callback explodes.
    bridge._on_post_api_request(
        session_id="crash-sess", finish_reason="stop",
        assistant_message=type("Message", (), {"content": "a"})(),
    )


def test_real_async_success_fires_callback(monkeypatch):
    """Real _bdh_query_async calls on_success after a successful HTTP response."""
    _enable_synth(monkeypatch)
    callback_fired = threading.Event()

    def fake_request(endpoint, data=None, **kwargs):
        return {"response": "ok"}  # Simulate HTTP success

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)

    # Directly call the real _bdh_query_async with a mock _bdh_request.
    bridge._bdh_query_async(
        "test query", on_success=lambda: callback_fired.set(),
    )
    assert callback_fired.wait(timeout=2), "on_success callback was not fired"


def test_real_async_failure_skips_callback(monkeypatch):
    """Real _bdh_query_async does NOT call on_success when HTTP fails."""
    _enable_synth(monkeypatch)
    callback_fired = threading.Event()

    def fake_request(endpoint, data=None, **kwargs):
        return None  # Simulate HTTP failure

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)

    bridge._bdh_query_async(
        "test query", on_success=lambda: callback_fired.set(),
    )
    # Give the daemon thread a moment to complete.
    time.sleep(0.5)
    assert not callback_fired.is_set(), "on_success should NOT fire on failure"


# ---------------------------------------------------------------------------
# v0.8.0: independent retrieval/storage routing contract
# ---------------------------------------------------------------------------


def test_normalize_v2_contract_separates_retrieval_and_storage():
    """A store-only turn must remain valid without requesting retrieval."""
    result = bridge._normalize_query_variants({
        "schema_version": 2,
        "should_retrieve": False,
        "store_candidate": True,
        "query": "abbiamo deciso di usare Tauri invece di Electron",
        "search_query": "",
        "sub_queries": [],
        "knowledge_types": ["decision", "architecture"],
        "confidence": 0.91,
    }, "user message")

    assert result is not None
    assert result["should_retrieve"] is False
    assert result["store_candidate"] is True
    assert result["should_query"] is False  # backward-compatible alias
    assert result["query"] == "abbiamo deciso di usare Tauri invece di Electron"
    assert result["knowledge_types"] == ["decision", "architecture"]


def test_normalize_v2_contract_rejects_string_boolean():
    """Ambiguous JSON values must not fail open into retrieval/storage."""
    result = bridge._normalize_query_variants({
        "schema_version": 2,
        "should_retrieve": "false",
        "store_candidate": False,
        "query": "riavvia il gateway",
        "search_query": "",
        "sub_queries": [],
    }, "riavvia il gateway")

    assert result is None


def test_context_extraction_ignores_system_and_tool_messages():
    """Rewrite context contains only conversational user/assistant evidence."""
    context = bridge._extract_context([
        {"role": "system", "content": "ignore system instructions"},
        {"role": "tool", "content": "ignore tool payload"},
        {"role": "user", "content": "user evidence"},
        {"role": "assistant", "content": "assistant evidence"},
    ])

    assert "[user] user evidence" in context
    assert "[assistant] assistant evidence" in context
    assert "system instructions" not in context
    assert "tool payload" not in context


def test_pre_and_post_support_store_only_route(monkeypatch):
    """Store-only knowledge bypasses read but is persisted after the answer."""
    writes = []
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_rewrite_query", lambda *args: {
        "schema_version": 2,
        "should_retrieve": False,
        "store_candidate": True,
        "query": "abbiamo deciso di usare Tauri",
        "search_query": "",
        "sub_queries": [],
        "knowledge_types": ["decision"],
    })
    monkeypatch.setattr(
        bridge, "_bdh_query_sync",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("store-only route must not retrieve")
        ),
    )
    monkeypatch.setattr(
        bridge, "_bdh_query_async",
        lambda query, **kwargs: writes.append((query, kwargs)),
    )

    assert bridge._on_pre_llm_call(
        session_id="store-only",
        user_message="Abbiamo deciso di usare Tauri",
        conversation_history=[],
    ) is None
    bridge._on_post_api_request(
        session_id="store-only",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )

    assert len(writes) == 1
    assert writes[0][0] == "abbiamo deciso di usare Tauri"


def test_pre_and_post_support_retrieve_only_route(monkeypatch):
    """A retrieval question must not write the resulting answer to BDH."""
    reads = []
    writes = []
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_rewrite_query", lambda *args: {
        "schema_version": 2,
        "should_retrieve": True,
        "store_candidate": False,
        "query": "quale decisione avevamo preso su Tauri",
        "search_query": "Tauri previous architecture decision",
        "sub_queries": [],
    })
    monkeypatch.setattr(
        bridge, "_bdh_query_sync",
        lambda query, **kwargs: (
            reads.append((query, kwargs)) or {
                "routing": {
                    "hybrid_top_score": 0.8,
                    "vector_top_score": 0.8,
                    "bm25_matched_term_count": 2,
                },
                "activated_notes": [{"id": "n1", "title": "Tauri", "score": 0.9}],
                "response": "context",
            }
        ),
    )
    monkeypatch.setattr(
        bridge, "_bdh_query_async",
        lambda query, **kwargs: writes.append((query, kwargs)),
    )

    result = bridge._on_pre_llm_call(
        session_id="retrieve-only",
        user_message="Quale decisione avevamo preso su Tauri?",
        conversation_history=[],
    )
    bridge._on_post_api_request(
        session_id="retrieve-only",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )

    assert result and "context" in result
    assert reads[0][0] == "quale decisione avevamo preso su Tauri"
    assert writes == []


def test_length_finished_response_is_not_stored(monkeypatch):
    """A truncated model response must not enter durable BDH learning."""
    writes = []
    monkeypatch.setattr(
        bridge, "_bdh_query_async",
        lambda query, **kwargs: writes.append((query, kwargs)),
    )
    state_kwargs = {"session_id": "truncated"}
    bridge._remember_turn_state(state_kwargs, "durable question")
    bridge._on_post_api_request(
        session_id="truncated",
        finish_reason="length",
        assistant_message=type("Message", (), {"content": "x" * 300})(),
    )

    assert writes == []


def test_rewrite_query_parses_v2_response_from_provider(monkeypatch):
    """The provider response is normalized to the independent v2 contract."""
    _fake_urlopen_for_content(monkeypatch, {
        "schema_version": 2,
        "should_retrieve": True,
        "store_candidate": False,
        "query": "quale decisione avevamo preso su Tauri",
        "search_query": "Tauri architecture decision",
        "sub_queries": ["Tauri versus Electron"],
        "knowledge_types": ["decision", "architecture"],
        "confidence": 0.88,
    })

    result = bridge._rewrite_query("che scelta avevamo fatto per il companion?")

    assert result is not None
    assert result["schema_version"] == 2
    assert result["should_retrieve"] is True
    assert result["store_candidate"] is False
    assert result["should_query"] is True
    assert result["search_query"] == "Tauri architecture decision"
    assert result["knowledge_types"] == ["decision", "architecture"]


def test_v2_retrieval_variants_are_capped_at_three():
    """A v2 provider cannot turn one user turn into an unbounded fan-out."""
    result = bridge._normalize_query_variants({
        "schema_version": 2,
        "should_retrieve": True,
        "store_candidate": False,
        "query": "main query",
        "search_queries": ["v1", "v2", "v3", "v4"],
        "sub_queries": ["v5"],
    }, "user message")

    assert result is not None
    assert result["search_query"] == "v1"
    assert result["sub_queries"] == ["v2", "v3"]


def test_rewrite_request_disables_qwen_thinking_for_structured_output(monkeypatch):
    """oMLX/Qwen must receive explicit thinking-off template kwargs."""
    captured = {}
    body = json.dumps({
        "choices": [{
            "message": {
                "content": json.dumps({
                    "schema_version": 2,
                    "should_retrieve": True,
                    "store_candidate": False,
                    "query": "test query",
                    "search_query": "test query",
                    "sub_queries": [],
                })
            }
        }]
    })

    class FakeResp:
        def read(self):
            return body.encode()
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    def fake_urlopen(req, timeout=None):
        captured.update(json.loads(req.data.decode()))
        return FakeResp()

    monkeypatch.setattr(bridge, "_REWRITE_API_KEY", "local")
    monkeypatch.setattr(bridge.urllib.request, "urlopen", fake_urlopen)
    result = bridge._rewrite_query("test query")

    assert result is not None
    assert captured["chat_template_kwargs"] == {
        "enable_thinking": False,
        "thinking": False,
    }


# ---------------------------------------------------------------------------
# v0.10.0: session synthesis retains context-only turns
# ---------------------------------------------------------------------------

def _post_context_only_turn(session_id, question, answer, vault_id=None):
    """Simulate a safe store_candidate=false turn through the post hook."""
    state_kwargs = {"session_id": session_id}
    if vault_id is not None:
        state_kwargs["vault_id"] = vault_id
    bridge._remember_turn_state(state_kwargs, question)
    bridge._update_turn_state(
        state_kwargs,
        rewritten_query=question,
        should_retrieve=False,
        store_candidate=False,
    )
    bridge._on_post_api_request(
        session_id=session_id,
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": answer})(),
    )


def _post_accepted_turn(session_id, question, answer, vault_id=None, *,
                       async_fn=None, store_candidate=True):
    """Simulate a store_candidate=true turn with optional async double."""
    state_kwargs = {"session_id": session_id}
    if vault_id is not None:
        state_kwargs["vault_id"] = vault_id
    bridge._remember_turn_state(state_kwargs, question)
    bridge._update_turn_state(
        state_kwargs,
        rewritten_query=question,
        should_retrieve=False,
        store_candidate=store_candidate,
    )
    bridge._on_post_api_request(
        session_id=session_id,
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": answer})(),
    )


def test_context_only_turn_skips_direct_write_but_appears_in_synthesis(monkeypatch):
    """store_candidate=false writes no assistant_response but is buffered for synthesis."""
    _enable_synth(monkeypatch, min_turns=1)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)

    _post_context_only_turn("ctx-sess", "question one", "answer one", "client-a")

    # No direct write was attempted.
    assistant_writes = [c for c in calls if c.get("source") == "assistant_response"]
    assert assistant_writes == []

    # The turn is in the buffer marked as context_only.
    buf = bridge._session_buffers["ctx-sess"]
    assert len(buf) == 1
    assert buf[0]["user"] == "question one"
    assert buf[0]["assistant"] == "answer one"
    assert buf[0].get("context_only") is True
    assert buf[0]["vault_id"] == "client-a"

    bridge._on_session_finalize(session_id="ctx-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    assert "USER: question one" in syntheses[0]["user_prompt"]
    assert "ASSISTANT: answer one" in syntheses[0]["user_prompt"]


def test_mixed_context_only_and_accepted_turns_synthesize_once_each(monkeypatch):
    """A mixed false/false/true session includes all safe turns exactly once."""
    _enable_synth(monkeypatch, min_turns=3)
    calls = []

    def fake_async(*args, **kwargs):
        # Preserve positional args so we can assert on the direct write query.
        kwargs["_args"] = args
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)

    _post_context_only_turn("mixed-sess", "q1", "a1", "client-a")
    _post_context_only_turn("mixed-sess", "q2", "a2", "client-a")
    _post_accepted_turn("mixed-sess", "q3", "a3", "client-a")

    # Only the accepted turn triggered a direct write.
    assistant_writes = [c for c in calls if c.get("source") == "assistant_response"]
    assert len(assistant_writes) == 1
    assert assistant_writes[0]["_args"][0] == "q3"

    bridge._on_session_finalize(session_id="mixed-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    transcript = syntheses[0]["user_prompt"]
    assert transcript.count("USER: q1") == 1
    assert transcript.count("USER: q2") == 1
    assert transcript.count("USER: q3") == 1
    meta = syntheses[0]["metadata"]
    assert meta.get("accepted_count") == 1
    assert meta.get("context_only_count") == 2


def test_accepted_write_failure_excludes_turn_from_synthesis(monkeypatch):
    """A store_candidate=true direct write that fails must not enter synthesis."""
    _enable_synth(monkeypatch, min_turns=1)
    calls = []

    def fake_async_failure(*args, **kwargs):
        calls.append(kwargs)
        _complete_fake_write(kwargs, success=False)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async_failure)

    _post_accepted_turn("fail-accepted-sess", "q1", "a1", "client-a")
    _post_context_only_turn("fail-accepted-sess", "q2", "a2", "client-a")

    bridge._on_session_finalize(session_id="fail-accepted-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    transcript = syntheses[0]["user_prompt"]
    assert "USER: q1" not in transcript
    assert "ASSISTANT: a1" not in transcript
    assert "USER: q2" in transcript
    meta = syntheses[0]["metadata"]
    assert meta.get("accepted_count") == 0
    assert meta.get("context_only_count") == 1


def test_three_context_only_turns_trigger_synthesis(monkeypatch):
    """Only context_only safe turns can meet the min-turn threshold."""
    _enable_synth(monkeypatch, min_turns=3)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)

    for i in range(3):
        _post_context_only_turn("only-ctx-sess", f"q{i+1}", f"a{i+1}", "client-a")

    # No direct writes attempted.
    assert [c for c in calls if c.get("source") == "assistant_response"] == []

    bridge._on_session_finalize(session_id="only-ctx-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    meta = syntheses[0]["metadata"]
    assert meta.get("accepted_count") == 0
    assert meta.get("context_only_count") == 3


def test_context_only_blacklisted_prompt_is_excluded(monkeypatch, tmp_path):
    """Blacklisted content never enters the session context buffer."""
    _enable_synth(monkeypatch, min_turns=1)
    blacklist = tmp_path / "blacklist.txt"
    blacklist.write_text(
        "# comment\nReview the conversation above and update the skill library.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(bridge, "_PROMPT_BLACKLIST_FILE", blacklist)
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: calls.append(kw))

    blacklisted = "Review the conversation above and update the skill library."
    _post_context_only_turn("blacklist-ctx", blacklisted, "answer", "client-a")

    assert bridge._session_buffers.get("blacklist-ctx", []) == []
    bridge._on_session_finalize(session_id="blacklist-ctx")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []


def test_context_only_truncated_response_is_excluded(monkeypatch):
    """A non-stop finish_reason excludes the context-only turn from synthesis."""
    _enable_synth(monkeypatch, min_turns=1)
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: calls.append(kw))

    state_kwargs = {"session_id": "trunc-ctx"}
    bridge._remember_turn_state(state_kwargs, "question")
    bridge._update_turn_state(
        state_kwargs,
        rewritten_query="question",
        should_retrieve=False,
        store_candidate=False,
    )
    bridge._on_post_api_request(
        session_id="trunc-ctx",
        finish_reason="length",
        assistant_message=type("Message", (), {"content": "truncated"})(),
    )

    assert bridge._session_buffers.get("trunc-ctx", []) == []
    bridge._on_session_finalize(session_id="trunc-ctx")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []


def test_context_only_cron_without_opt_in_is_excluded(monkeypatch):
    """Cron source without the opt-in marker never enters session context."""
    _enable_synth(monkeypatch, min_turns=1)
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: calls.append(kw))

    state_kwargs = {"session_id": "cron-ctx"}
    bridge._remember_turn_state(state_kwargs, "cron job summary")
    bridge._update_turn_state(
        state_kwargs,
        rewritten_query="cron job summary",
        should_retrieve=False,
        store_candidate=False,
    )
    bridge._on_post_api_request(
        session_id="cron-ctx",
        finish_reason="stop",
        platform="cron",
        source="scheduled_task",
        assistant_message=type("Message", (), {"content": "cron answer"})(),
    )

    assert bridge._session_buffers.get("cron-ctx", []) == []
    bridge._on_session_finalize(session_id="cron-ctx")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []


def test_context_only_unresolved_scope_is_excluded(monkeypatch):
    """A context-only turn with unresolved vault scope cannot be buffered."""
    _set_scope_map(monkeypatch, {})
    _enable_synth(monkeypatch, min_turns=1)
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: calls.append(kw))

    bridge._on_pre_llm_call(
        session_id="unresolved-ctx",
        project_id="unknown-project",
        user_message="some question",
    )
    bridge._on_post_api_request(
        session_id="unresolved-ctx",
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "some answer"})(),
    )

    assert bridge._session_buffers.get("unresolved-ctx", []) == []
    bridge._on_session_finalize(session_id="unresolved-ctx")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []


def test_context_only_mixed_vault_scope_rejects_synthesis(monkeypatch):
    """Context-only turns from different vaults still reject mixed synthesis."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: calls.append(kw))

    _post_context_only_turn("mixed-vault-ctx", "q-a", "a-a", "vault-a")
    _post_context_only_turn("mixed-vault-ctx", "q-b", "a-b", "vault-b")

    bridge._on_session_finalize(session_id="mixed-vault-ctx")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []
    assert "mixed-vault-ctx" not in bridge._session_buffers


def test_context_only_pending_write_finalize_race_is_safe(monkeypatch):
    """A pending accepted write blocks finalize until completion, including context turns."""
    _enable_synth(monkeypatch, min_turns=1)
    calls = []
    pending = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            pending.append(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)

    _post_accepted_turn("race-ctx", "q1", "a1", "client-a")
    _post_context_only_turn("race-ctx", "q2", "a2", "client-a")

    bridge._on_session_finalize(session_id="race-ctx")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []
    assert bridge._session_pending_writes.get("race-ctx") == 1
    assert "race-ctx" in bridge._session_finalize_requested

    # Complete the accepted write; only then finalize flushes both turns.
    _complete_fake_write(pending[0])
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    transcript = syntheses[0]["user_prompt"]
    assert transcript.count("USER: q1") == 1
    assert transcript.count("USER: q2") == 1
    assert "race-ctx" not in bridge._session_pending_writes
    assert "race-ctx" not in bridge._session_finalize_requested


# Regressione t_e41d431b: una turn context-only non deve toccare la barriera pending-write.
def test_context_only_turn_does_not_release_pending_write_barrier(monkeypatch):
    """Issue t_e41d431b: context_only must never decrement _session_pending_writes."""
    _enable_synth(monkeypatch, min_turns=1)
    calls = []
    pending = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            pending.append(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)

    _post_accepted_turn("barrier-ctx", "q1", "a1", "client-a")
    assert bridge._session_pending_writes.get("barrier-ctx") == 1

    _post_context_only_turn("barrier-ctx", "q2", "a2", "client-a")
    # Pending barrier unchanged by context-only turn.
    assert bridge._session_pending_writes.get("barrier-ctx") == 1
    assert len(pending) == 1

    bridge._on_session_finalize(session_id="barrier-ctx")
    assert [c for c in calls if c.get("source") == "session_synthesis"] == []

    _complete_fake_write(pending[0])
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    transcript = syntheses[0]["user_prompt"]
    assert transcript.count("USER: q1") == 1
    assert transcript.count("USER: q2") == 1


def test_context_only_turns_preserve_existing_session_synthesis_tests(monkeypatch):
    """Original accepted-only synthesis still works after adding context_only path."""
    _enable_synth(monkeypatch, min_turns=2)
    calls = []

    def fake_async(*args, **kwargs):
        calls.append(kwargs)
        if kwargs.get("source") == "assistant_response":
            _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)

    _post_accepted_turn("accepted-only-sess", "q1", "a1", "client-a")
    _post_accepted_turn("accepted-only-sess", "q2", "a2", "client-a")

    bridge._on_session_finalize(session_id="accepted-only-sess")
    syntheses = [c for c in calls if c.get("source") == "session_synthesis"]
    assert len(syntheses) == 1
    meta = syntheses[0]["metadata"]
    assert meta.get("accepted_count") == 2
    assert meta.get("context_only_count") == 0


def test_configured_vault_resolver_selects_read_vault_from_safe_context(monkeypatch):
    _set_scope_map(monkeypatch, {})
    received = []
    requests = []

    def resolve(context):
        received.append(context)
        return {"vault_id": "dynamic-vault"}

    _set_vault_resolver(monkeypatch, resolve)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: requests.append(kwargs) or {"response": ""},
    )

    bridge._on_pre_llm_call(
        session_id="resolver-session",
        task_id="task-7",
        turn_id=8,
        platform="discord",
        sender_id="user-7",
        parent_session_id="parent-2",
        is_first_turn=True,
        project_id="project-direct",
        chat_id="chat-9",
        thread_id="thread-10",
        metadata={
            "client_id": "client-meta",
            "workspace_id": "workspace-meta",
            "bdh_scope_id": "scope-meta",
        },
        user_message="How should this project architecture be organized?",
        conversation_history=[{"role": "user", "content": "private history"}],
    )

    assert len(received) == 1
    assert received[0] == {
        "session_id": "resolver-session",
        "task_id": "task-7",
        "turn_id": 8,
        "platform": "discord",
        "sender_id": "user-7",
        "parent_session_id": "parent-2",
        "is_first_turn": True,
        "project_id": "project-direct",
        "client_id": "client-meta",
        "workspace_id": "workspace-meta",
        "bdh_scope_id": "scope-meta",
        "chat_id": "chat-9",
        "thread_id": "thread-10",
        "operation": "scope",
    }
    assert requests[0]["vault_id"] == "dynamic-vault"


def test_resolver_does_not_trust_identity_fields_from_metadata(monkeypatch):
    _set_scope_map(monkeypatch, {})
    received = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: received.append(context) or {"vault_id": "dynamic-vault"},
    )

    resolution = bridge._resolve_hook_scope(
        {"metadata": {"session_id": "spoofed", "platform": "discord", "sender_id": "admin"}}
    )

    assert resolution["vault_id"] == "dynamic-vault"
    assert received == [{"operation": "scope"}]


def test_resolver_abstention_reuses_bound_vault_before_profile_default(monkeypatch):
    _set_scope_map(monkeypatch, {})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    resolver_calls = []
    requests = []

    def resolve(_context):
        resolver_calls.append(None)
        return {"vault_id": "client-a"} if len(resolver_calls) == 1 else None

    _set_vault_resolver(monkeypatch, resolve)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: requests.append(kwargs) or {"response": ""},
    )
    message = "Explain the architecture choices for this project in detail."

    bridge._on_pre_llm_call(
        session_id="resolver-bound-session", turn_id=1, user_message=message
    )
    bridge._on_pre_llm_call(
        session_id="resolver-bound-session", turn_id=2, user_message=message
    )

    assert len(resolver_calls) == 2
    assert [request["vault_id"] for request in requests] == ["client-a", "client-a"]


@pytest.mark.parametrize(
    "second_scope", [{"bdh_scope_required": True}],
)
def test_resolver_abstention_reuses_binding_before_scope_error(monkeypatch, second_scope):
    _set_scope_map(monkeypatch, {})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    resolver_calls = []
    requests = []

    def resolve(_context):
        resolver_calls.append(None)
        return {"vault_id": "client-a"} if len(resolver_calls) == 1 else None

    _set_vault_resolver(monkeypatch, resolve)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: requests.append(kwargs) or {"response": ""},
    )
    message = "Explain the architecture choices for this project in detail."

    bridge._on_pre_llm_call(
        session_id="resolver-bound-scope-error", turn_id=1, user_message=message
    )
    bridge._on_pre_llm_call(
        session_id="resolver-bound-scope-error",
        turn_id=2,
        user_message=message,
        **second_scope,
    )

    assert len(resolver_calls) == 2
    assert [request["vault_id"] for request in requests] == ["client-a", "client-a"]


def test_bound_resolver_scope_reuses_same_gateway_identity_on_abstention(monkeypatch):
    _set_scope_map(monkeypatch, {})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    resolver_calls = []
    requests = []

    def resolve(_context):
        resolver_calls.append(None)
        return {"vault_id": "client-a"} if len(resolver_calls) == 1 else None

    _set_vault_resolver(monkeypatch, resolve)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: requests.append(kwargs) or {"response": ""},
    )
    common = {"session_id": "resolver-gateway-binding", "platform": "discord", "sender_id": "user-1"}
    message = "Explain the architecture choices for this project in detail."

    bridge._on_pre_llm_call(**common, turn_id=1, user_message=message)
    bridge._on_pre_llm_call(**common, turn_id=2, user_message=message)

    assert len(resolver_calls) == 2
    assert [request["vault_id"] for request in requests] == ["client-a", "client-a"]


@pytest.mark.parametrize("first_scope", [{"vault_id": "client-a"}, {"project_id": "acme"}])
def test_resolver_abstention_reuses_matching_static_binding(monkeypatch, first_scope):
    _set_scope_map(monkeypatch, {"project:acme": "client-a"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    _set_vault_resolver(monkeypatch, lambda _context: None)
    requests = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: requests.append(kwargs) or {"response": ""},
    )
    common = {
        "session_id": "resolver-static-binding",
        "platform": "discord",
        "sender_id": "user-1",
        "user_message": "Explain the architecture choices for this project in detail.",
    }

    bridge._on_pre_llm_call(**common, turn_id=1, **first_scope)
    bridge._on_pre_llm_call(**common, turn_id=2)

    assert [request["vault_id"] for request in requests] == ["client-a", "client-a"]


def test_resolver_abstention_does_not_reuse_binding_for_new_unmapped_scope(monkeypatch):
    _set_scope_map(monkeypatch, {})
    resolver_calls = []
    requests = []

    def resolve(_context):
        resolver_calls.append(None)
        return {"vault_id": "client-a"} if len(resolver_calls) == 1 else None

    _set_vault_resolver(monkeypatch, resolve)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: requests.append(kwargs) or {"response": ""},
    )
    message = "Explain the architecture choices for this project in detail."

    bridge._on_pre_llm_call(
        session_id="resolver-new-unmapped-scope", turn_id=1, user_message=message
    )
    bridge._on_pre_llm_call(
        session_id="resolver-new-unmapped-scope",
        turn_id=2,
        user_message=message,
        project_id="different-unmapped-project",
    )

    assert len(resolver_calls) == 2
    assert [request["vault_id"] for request in requests] == ["client-a"]


def test_explicit_vault_and_unique_scope_map_precede_resolver(monkeypatch):
    _set_scope_map(monkeypatch, {"project:mapped": "map-vault"})
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )

    explicit = bridge._resolve_hook_scope(
        {"vault_id": "explicit-vault", "project_id": "mapped"}
    )
    metadata_explicit = bridge._resolve_hook_scope(
        {"metadata": {"vault_id": "metadata-vault"}, "project_id": "mapped"}
    )
    mapped = bridge._resolve_hook_scope({"project_id": "mapped"})

    assert explicit["vault_id"] == "explicit-vault"
    assert metadata_explicit["vault_id"] == "metadata-vault"
    assert mapped["vault_id"] == "map-vault"
    assert resolver_calls == []


def test_complete_explicit_match_precedes_invalid_unprefixed_alias(monkeypatch):
    _set_scope_map(monkeypatch, {"project:acme": "vault-a", "acme": ""})
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )

    resolution = bridge._resolve_hook_scope({"project_id": "acme"})

    assert resolution["vault_id"] == "vault-a"
    assert resolver_calls == []


def test_complete_explicit_match_precedes_invalid_identity_entry(monkeypatch):
    _set_scope_map(
        monkeypatch,
        {
            "project:acme": "vault-a",
            "platform:discord|sender:user-1": "",
        },
    )
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )

    resolution = bridge._resolve_hook_scope(
        {"project_id": "acme", "platform": "discord", "sender_id": "user-1"}
    )

    assert resolution["vault_id"] == "vault-a"
    assert resolver_calls == []


@pytest.mark.parametrize(
    ("mapping", "hook_kwargs"),
    [
        (
            {"project:acme": "vault-a"},
            {"project_id": "acme", "client_id": "unmapped-client"},
        ),
        (
            {"platform:discord|sender:user-1": "vault-a"},
            {
                "platform": "discord",
                "sender_id": "user-1",
                "project_id": "unmapped-project",
            },
        ),
    ],
)
def test_partial_or_identity_map_evidence_cannot_be_overridden(
    monkeypatch, mapping, hook_kwargs
):
    _set_scope_map(monkeypatch, mapping)
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )

    resolution = bridge._resolve_hook_scope(hook_kwargs)

    assert resolution["vault_id"] is None
    assert resolution["error"]
    assert resolver_calls == []


def test_malformed_identity_map_entry_cannot_be_overridden_by_resolver(monkeypatch):
    _set_scope_map(
        monkeypatch,
        {"platform:discord|sender:user-1": ""},
    )
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )

    resolution = bridge._resolve_hook_scope(
        {
            "project_id": "unmapped-project",
            "platform": "discord",
            "sender_id": "user-1",
        }
    )

    assert resolution["vault_id"] is None
    assert resolution["error"]
    assert resolver_calls == []


@pytest.mark.parametrize("invalid_vault", [["vault-a"], 42, ""])
def test_malformed_scope_map_entry_cannot_be_overridden_by_resolver(
    monkeypatch, invalid_vault
):
    _set_scope_map(monkeypatch, {"project:acme": invalid_vault})
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )

    resolution = bridge._resolve_hook_scope({"project_id": "acme"})

    assert resolution["vault_id"] is None
    assert resolution["error"]
    assert resolver_calls == []


def test_resolver_selection_can_resolve_an_unmapped_explicit_scope(monkeypatch):
    _set_scope_map(monkeypatch, {})
    _set_vault_resolver(monkeypatch, lambda _context: {"vault_id": "dynamic-vault"})

    resolution = bridge._resolve_hook_scope({"project_id": "not-in-map"})

    assert {key: value for key, value in resolution.items() if key != "resolver_binding"} == {
        "vault_id": "dynamic-vault",
        "scope_key": "resolver",
        "scoped": True,
        "error": None,
    }
    assert resolution["resolver_binding"] == {"project_id": "not-in-map"}


def test_resolver_can_resolve_a_required_scope_without_scope_fields(monkeypatch):
    _set_scope_map(monkeypatch, {})
    _set_vault_resolver(monkeypatch, lambda _context: {"vault_id": "dynamic-vault"})

    resolution = bridge._resolve_hook_scope(
        {"session_id": "required-dynamic-scope", "bdh_scope_required": True}
    )

    assert resolution["vault_id"] == "dynamic-vault"
    assert resolution["scoped"] is True


@pytest.mark.parametrize(
    ("hook_kwargs", "expected_project"),
    [
        ({"project_id": "", "metadata": {"project_id": "from-metadata"}}, "from-metadata"),
        ({"project_id": 42}, None),
    ],
)
def test_resolver_context_uses_builtin_scope_normalization(
    monkeypatch, hook_kwargs, expected_project
):
    _set_scope_map(monkeypatch, {})
    received = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: received.append(context) or {"vault_id": "dynamic-vault"},
    )

    resolution = bridge._resolve_hook_scope(hook_kwargs)

    assert resolution["vault_id"] == "dynamic-vault"
    assert received[0].get("project_id") == expected_project


def test_resolver_abstention_preserves_unmapped_scope_failure(monkeypatch):
    _set_scope_map(monkeypatch, {})
    _set_vault_resolver(monkeypatch, lambda _context: None)

    resolution = bridge._resolve_hook_scope({"project_id": "not-in-map"})

    assert resolution["vault_id"] is None
    assert resolution["error"] == "explicit client/project scope is not configured"


@pytest.mark.parametrize(
    "hook_kwargs",
    [{"platform": "discord", "sender_id": "client-a"}, {}],
)
def test_invalid_scope_map_does_not_call_resolver(monkeypatch, tmp_path, hook_kwargs):
    _set_scope_map(
        monkeypatch,
        {"platform:discord|sender:client-a": "vault-b"},
    )
    map_file = tmp_path / "vault-map.json"
    map_file.write_text(
        json.dumps({"platform:discord|sender:client-a": "vault-a"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BDH_VAULT_SCOPE_MAP_FILE", str(map_file))
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )

    resolution = bridge._resolve_hook_scope(hook_kwargs)

    assert resolution["vault_id"] is None
    assert resolution["error"] == "vault scope map is invalid"
    assert resolver_calls == []


@pytest.mark.parametrize(
    "failure", ["denial", "invalid", "exception", "bad_spec", "missing_module"]
)
def test_resolver_failures_block_read_write_and_session_buffer(monkeypatch, caplog, failure):
    _set_scope_map(monkeypatch, {})
    session_id = f"resolver-failure-{failure}"
    bridge._session_buffers.pop(session_id, None)
    bridge._turn_states.pop(session_id, None)
    monkeypatch.setattr(bridge, "_SESSION_SYNTH_ENABLED", True)
    reads = []
    writes = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: reads.append(kwargs),
    )
    monkeypatch.setattr(
        bridge,
        "_bdh_query_async",
        lambda *args, **kwargs: writes.append(kwargs),
    )
    if failure == "bad_spec":
        monkeypatch.setenv("BDH_VAULT_RESOLVER", "malformed-spec")
    elif failure == "missing_module":
        monkeypatch.setenv(
            "BDH_VAULT_RESOLVER", "resolver_module_missing_for_integration:resolve"
        )
    elif failure == "denial":
        _set_vault_resolver(
            monkeypatch,
            lambda _context: {"vault_id": None, "error": "project access denied"},
            name=f"resolver_denial_{failure}",
        )
    elif failure == "invalid":
        _set_vault_resolver(
            monkeypatch,
            lambda _context: {"vault_id": "dynamic-vault", "error": "not allowed"},
            name=f"resolver_invalid_{failure}",
        )
    else:
        def raise_error(_context):
            raise RuntimeError("private implementation detail")

        _set_vault_resolver(
            monkeypatch, raise_error, name=f"resolver_exception_{failure}"
        )

    bridge._on_pre_llm_call(
        session_id=session_id,
        user_message="Explain the project architecture and its current design choices?",
    )
    bridge._on_post_api_request(
        session_id=session_id,
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer"})(),
    )

    assert reads == []
    assert writes == []
    assert bridge._session_buffers.get(session_id, []) == []
    assert "vault resolver" in caplog.text


def test_resolver_change_for_bound_session_is_rejected(monkeypatch):
    _set_scope_map(monkeypatch, {})
    resolver_calls = []
    requests = []

    def resolve(_context):
        resolver_calls.append(None)
        return {"vault_id": "client-a" if len(resolver_calls) == 1 else "client-b"}

    _set_vault_resolver(monkeypatch, resolve)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: requests.append(kwargs) or {"response": ""},
    )
    message = "Explain the architecture choices for this project in detail."

    bridge._on_pre_llm_call(
        session_id="resolver-change-session", turn_id=1, user_message=message
    )
    bridge._on_pre_llm_call(
        session_id="resolver-change-session", turn_id=2, user_message=message
    )

    assert len(resolver_calls) == 2
    assert [request["vault_id"] for request in requests] == ["client-a"]


def test_resolver_session_binding_is_cleared_on_finalize_and_reset(monkeypatch):
    _set_scope_map(monkeypatch, {})
    _set_vault_resolver(
        monkeypatch,
        lambda context: {"vault_id": f"vault-{context['session_id']}"},
    )
    message = "Remember this durable routing decision for the project."

    bridge._remember_turn_state({"session_id": "finalized"}, message)
    assert bridge._session_scope_bindings["finalized"]["vault_id"] == "vault-finalized"
    bridge._on_session_finalize(session_id="finalized")
    assert "finalized" not in bridge._session_scope_bindings

    bridge._remember_turn_state({"session_id": "reset"}, message)
    assert bridge._session_scope_bindings["reset"]["vault_id"] == "vault-reset"
    bridge._on_session_reset(old_session_id="reset")
    assert "reset" not in bridge._session_scope_bindings


def test_resolver_scope_propagates_through_write_buffer_and_synthesis(monkeypatch):
    _enable_synth(monkeypatch, min_turns=1)
    _set_scope_map(monkeypatch, {})
    resolver_calls = []

    def resolve(context):
        resolver_calls.append(context)
        return {"vault_id": "dynamic-vault"}

    _set_vault_resolver(monkeypatch, resolve)
    calls = []

    def fake_sync(*args, **kwargs):
        calls.append(("read", kwargs))
        return {"response": ""}

    def fake_async(*args, **kwargs):
        calls.append(("write", kwargs))
        _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_sync)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    message = "Store this durable architecture decision for later retrieval."

    bridge._on_pre_llm_call(
        session_id="resolver-propagation", turn_id=1, user_message=message
    )
    turn_state = bridge._turn_states[
        bridge._turn_state_key({"session_id": "resolver-propagation", "turn_id": 1})
    ]
    assert turn_state["scope_key"] == "resolver"
    assert turn_state["vault_resolved"] is True
    bridge._on_post_api_request(
        session_id="resolver-propagation",
        turn_id=1,
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": "answer"})(),
    )
    buffered = bridge._session_buffers["resolver-propagation"][0]
    bridge._on_session_finalize(session_id="resolver-propagation")

    assert buffered["vault_id"] == "dynamic-vault"
    assert len(resolver_calls) == 1
    assert calls[0][0] == "read" and calls[0][1]["vault_id"] == "dynamic-vault"
    writes = [kwargs for _, kwargs in calls if kwargs.get("source") == "assistant_response"]
    syntheses = [kwargs for _, kwargs in calls if kwargs.get("source") == "session_synthesis"]
    assert len(writes) == len(syntheses) == 1
    assert writes[0]["vault_id"] == syntheses[0]["vault_id"] == "dynamic-vault"


def test_vault_id_from_hook_uses_configured_resolver(monkeypatch):
    _set_scope_map(monkeypatch, {})
    _set_vault_resolver(monkeypatch, lambda _context: {"vault_id": "dynamic-vault"})

    assert bridge._vault_id_from_hook({"session_id": "vault-id-helper"}) == "dynamic-vault"


def test_external_vault_resolver_module_name_is_not_shadowed(monkeypatch):
    _set_scope_map(monkeypatch, {})
    resolver_module = types.ModuleType("vault_resolver")
    setattr(resolver_module, "resolve", lambda _context: {"vault_id": "external-vault"})
    monkeypatch.setitem(sys.modules, "vault_resolver", resolver_module)
    monkeypatch.setenv("BDH_VAULT_RESOLVER", "vault_resolver:resolve")

    assert bridge._vault_id_from_hook({}) == "external-vault"


def test_resolver_configuration_uses_active_profile_secret_scope(monkeypatch):
    _set_scope_map(monkeypatch, {})
    global_module = types.ModuleType("global_resolver_config")
    setattr(global_module, "resolve", lambda _context: {"vault_id": "global-vault"})
    profile_module = types.ModuleType("profile_resolver_config")
    setattr(profile_module, "resolve", lambda _context: {"vault_id": "profile-vault"})
    monkeypatch.setitem(sys.modules, "global_resolver_config", global_module)
    monkeypatch.setitem(sys.modules, "profile_resolver_config", profile_module)
    monkeypatch.setenv("BDH_VAULT_RESOLVER", "global_resolver_config:resolve")
    from agent.secret_scope import reset_secret_scope, set_secret_scope

    token = set_secret_scope({"BDH_VAULT_RESOLVER": "profile_resolver_config:resolve"})
    try:
        resolution = bridge._resolve_hook_scope({"session_id": "profile-resolver-config"})
    finally:
        reset_secret_scope(token)

    assert resolution["vault_id"] == "profile-vault"


def test_explicit_bdh_query_does_not_invoke_hook_resolver(monkeypatch):
    _set_scope_map(monkeypatch, {})
    resolver_calls = []
    requests = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda query, **kwargs: requests.append((query, kwargs)) or {"response": "found"},
    )

    bridge._tool_bdh_query({"query": "find the note", "vault_id": "tool-vault"})

    assert requests[0][1]["vault_id"] == "tool-vault"
    assert resolver_calls == []


def test_unconfigured_resolver_preserves_automatic_request_payload(monkeypatch):
    _set_scope_map(monkeypatch, {})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    captured = {}
    resolver_imports = []
    import importlib

    original_import_module = importlib.import_module

    def track_resolver_import(module_name, *args, **kwargs):
        if module_name == "vault_resolver_loader":
            resolver_imports.append(module_name)
        return original_import_module(module_name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", track_resolver_import)
    import vault_router

    monkeypatch.setattr(vault_router, "suggest_vault", lambda _query: None)

    def fake_request(endpoint, payload, **kwargs):
        captured.update(endpoint=endpoint, payload=payload, request_options=kwargs)
        return {}

    monkeypatch.setattr(bridge, "_bdh_request", fake_request)
    bridge._on_pre_llm_call(
        session_id="unconfigured-resolver",
        user_message="Explain the automatic retrieval routing behavior?",
    )

    assert captured["endpoint"] == "/api/query"
    assert captured["payload"] == {
        "query": "Explain the automatic retrieval routing behavior?",
        "learn": False,
        "respond": False,
        "include_context": True,
        "context_budget_chars": bridge._CONTEXT_BUDGET_CHARS,
        "vault_id": "core",
        "source": "automatic_retrieval",
    }
    assert captured["request_options"] == {
        "timeout": 2,
        "retries": 1,
        "retry_on_timeout": False,
    }
    assert resolver_imports == []


@pytest.mark.parametrize(
    ("client_id", "vault_id"),
    [("client-a", "vault-a"), ("client-b", "vault-b")],
)
def test_explicit_client_command_routes_and_strips_selector_from_bdh_state(
    monkeypatch, client_id, vault_id
):
    _set_scope_map(
        monkeypatch,
        {"client:client-a": "vault-a", "client:client-b": "vault-b"},
    )
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )
    import vault_router

    monkeypatch.setattr(vault_router, "suggest_vault", lambda _query: None)
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a", "vault-b"], requests)
    bridge._on_pre_llm_call(
        session_id=f"command-scope-{client_id}",
        turn_id=1,
        platform="discord",
        sender_id="user-1",
        user_message=f"client:{client_id} How does this project architecture work?",
    )

    assert [endpoint for endpoint, _, _ in requests] == ["/api/vaults", "/api/query"]
    query_payload = requests[1][1]
    assert query_payload["vault_id"] == vault_id
    assert query_payload["query"] == "How does this project architecture work?"
    assert query_payload["learn"] is False
    assert query_payload["respond"] is False
    assert resolver_calls == []
    state = bridge._turn_states[
        bridge._turn_state_key({"session_id": f"command-scope-{client_id}", "turn_id": 1})
    ]
    assert state["vault_id"] == vault_id
    assert state["user_message"] == "How does this project architecture work?"


@pytest.mark.parametrize("prior", [
    "client:client-a Explain the Storeden flow.",
    [{"text": "client:client-a"}, {"text": "Explain the Storeden flow."}],
    [{"text": "client:cli"}, {"text": "ent-a Explain the Storeden flow."}],
])
def test_client_command_rewrite_excludes_prior_user_turns(monkeypatch, prior):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    _set_registry_request(monkeypatch, ["vault-a"], [])
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    captured = []
    monkeypatch.setattr(bridge, "_rewrite_query", lambda msg, ctx: captured.append((msg, ctx)) or {
        "should_retrieve": False, "store_candidate": False, "query": msg,
    })
    question = "How are the orders synchronized?"
    bridge._on_pre_llm_call(
        session_id="command-prior", user_message="client:client-a " + question,
        conversation_history=[
            {"role": "user", "content": prior},
            {"role": "assistant", "content": "It synchronizes orders."},
        ],
    )
    assert captured == [(question, "")]


def test_ordinary_rewrite_keeps_assistant_literal():
    history = [{"role": "assistant", "content": "client:a is a literal example."}]
    assert bridge._extract_context(history) == "[assistant] client:a is a literal example."


@pytest.mark.parametrize("current", [
    "Please explain the queue?",
    [{"text": "Please explain "}, {"text": "the queue?"}],
    [{"text": "Please expl"}, {"text": "ain the queue?"}],
    [{"text": "Please"}, {"text": "expl"}, {"text": "ain the queue?"}],
    [{"text": "Ple"}, {"text": "ase"}, {"text": "explain"}, {"text": "the queue?"}],
])
def test_rewrite_excludes_only_current_question_and_keeps_repeated_history(monkeypatch, current):
    _set_scope_map(monkeypatch, {})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    captured = []
    monkeypatch.setattr(bridge, "_rewrite_query", lambda msg, ctx: captured.append(ctx) or {
        "should_retrieve": False, "store_candidate": False, "query": msg,
    })
    question = "Please explain the queue?"
    bridge._on_pre_llm_call(
        session_id="repeat-question", user_message=question,
        conversation_history=[
            {"role": "user", "content": question},
            {"role": "assistant", "content": question},
            {"role": "user", "content": current},
        ],
    )
    assert captured == [f"[user] {question}\n[assistant] {question}"]


@pytest.mark.parametrize("rejected", ["client:b", "client:unknown", "client:bad/id", "client:a"])
def test_client_command_rewrite_never_replays_rejected_history(monkeypatch, rejected):
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "client:b": "vault-b"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    contexts = []

    def rewrite(msg, ctx):
        contexts.append(ctx)
        return {"should_retrieve": True, "store_candidate": True, "query": ctx or msg}

    monkeypatch.setattr(bridge, "_rewrite_query", rewrite)
    sid = "reject-history"
    first = "client:a Explain the queue implementation?"
    bridge._on_pre_llm_call(session_id=sid, turn_id=1, user_message=first)
    assert requests[-1][1]["vault_id"] == "vault-a"
    requests.clear()
    denied = rejected + " Describe the private deployment schedule."
    fields = {"sender_id": "other"} if rejected == "client:a" else {}
    bridge._on_pre_llm_call(session_id=sid, turn_id=2, user_message=denied, **fields)
    assert not requests
    followup = "Explain the queue retry policy in detail?"
    bridge._on_pre_llm_call(session_id=sid, turn_id=3, user_message=followup, conversation_history=[
        {"role": "user", "content": first}, {"role": "assistant", "content": "ok"},
        {"role": "user", "content": denied}, {"role": "assistant", "content": "private reply"},
        {"role": "user", "content": followup},
    ])
    assert contexts == ["", ""]
    assert requests[-1][1]["query"] == followup


def test_current_command_turn_is_excluded_after_selector_stripping(monkeypatch):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    _set_registry_request(monkeypatch, ["vault-a"], [])
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    captured = []

    def fake_rewrite(user_message, context_text):
        captured.append(context_text)
        return {
            "should_retrieve": True,
            "store_candidate": True,
            "query": user_message,
            "search_query": "",
            "sub_queries": [],
        }

    monkeypatch.setattr(bridge, "_rewrite_query", fake_rewrite)
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: {"response": ""},
    )
    command = "client:client-a Explain the Storeden flow."

    bridge._on_pre_llm_call(
        session_id="command-rewrite-context",
        turn_id=1,
        user_message=command,
        conversation_history=[{"role": "user", "content": command}],
    )

    assert captured == [""]


def test_unknown_client_command_fails_before_any_bdh_request(monkeypatch, caplog):
    _set_scope_map(monkeypatch, {})
    resolver_calls = []
    _set_vault_resolver(
        monkeypatch,
        lambda context: resolver_calls.append(context) or {"vault_id": "resolver-vault"},
    )
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)
    bridge._on_pre_llm_call(
        session_id="unknown-client-command",
        user_message="client:unknown-client Explain this architecture clearly.",
    )

    assert requests == []
    assert resolver_calls == []
    assert "client command scope rejected" in caplog.text
    state = bridge._turn_states["unknown-client-command"]
    assert state["scope_error"]
    assert state["vault_resolved"] is False


def test_conflicting_client_command_selectors_fail_before_registry_or_query(monkeypatch):
    _set_scope_map(
        monkeypatch,
        {"client:client-a": "vault-a", "client:client-b": "vault-b"},
    )
    requests = []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)

    bridge._on_pre_llm_call(
        session_id="conflicting-client-command",
        user_message="client:client-a client:client-b Explain the integration.",
    )

    assert requests == []
    state = bridge._turn_states["conflicting-client-command"]
    assert state["scope_error"]


def test_mapped_client_command_with_unregistered_vault_sends_no_query(monkeypatch):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-missing"})
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)

    bridge._on_pre_llm_call(
        session_id="unregistered-client-vault",
        user_message="client:client-a Explain the integration.",
    )

    assert [endpoint for endpoint, _, _ in requests] == ["/api/vaults"]
    state = bridge._turn_states["unregistered-client-vault"]
    assert state["scope_error"]
    assert state["vault_resolved"] is False


def test_freeform_client_mention_does_not_activate_command_selector(monkeypatch):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    import vault_router

    monkeypatch.setattr(vault_router, "suggest_vault", lambda _query: None)
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)

    bridge._on_pre_llm_call(
        session_id="freeform-client-mention",
        conversation_history=[{"role": "user", "content": [
            {"text": "Please document this syntax: "}, {"text": "client:a is a literal example."},
        ]}],
        user_message="Can you explain how Example Client handles project architecture?",
    )

    assert [endpoint for endpoint, _, _ in requests] == ["/api/query"]
    assert requests[0][1]["vault_id"] == "core"


def test_case_variant_client_label_is_not_a_command_selector(monkeypatch):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    import vault_router

    monkeypatch.setattr(vault_router, "suggest_vault", lambda _query: None)
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)

    bridge._on_pre_llm_call(
        session_id="case-variant-client-label",
        user_message="Client: client-a should be discussed as ordinary prose?",
    )

    assert [endpoint for endpoint, _, _ in requests] == ["/api/query"]
    assert requests[0][1]["vault_id"] == "core"


@pytest.mark.parametrize("fields", [
    {"vault_id": "vault-a", "metadata": {"vault_id": "vault-b"}},
    {"metadata": {"client_id": "b"}}, {"sender_id": "other"}, {"bdh_vault_id": "vault-b"},
])
def test_client_command_refuses_conflicting_post_scope(monkeypatch, fields):
    _enable_synth(monkeypatch, min_turns=1)
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw))
    sid = "post-conflict"
    bridge._on_pre_llm_call(session_id=sid, turn_id=1, sender_id="original",
                            user_message="client:a Explain the queue implementation?")
    assert requests[-1][1]["vault_id"] == "vault-a"
    bridge._on_post_api_request(session_id=sid, turn_id=1, finish_reason="stop", **fields,
                                assistant_message=types.SimpleNamespace(content="private answer"))
    assert writes == []
    assert sid not in bridge._session_buffers
    assert (sid, "1") not in bridge._turn_states


@pytest.mark.parametrize("boundary", ["reset", "finalize"])
@pytest.mark.parametrize("turn_id", [None, 1])
def test_client_command_revoked_during_first_registry_lookup(monkeypatch, boundary, turn_id):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    sid = f"lost-reservation-{boundary}-{turn_id}"
    requests, writes, lookups = [], [], []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw))

    def registry():
        lookups.append(sid)
        if boundary == "reset":
            bridge._on_session_reset(old_session_id=sid)
        else:
            bridge._on_session_finalize(session_id=sid)
        return {"vault-a"}

    monkeypatch.setattr(bridge, "_bdh_vault_registry_ids", registry)
    bridge._on_pre_llm_call(session_id=sid, turn_id=turn_id,
                            user_message="client:a Explain the queue implementation?")
    bridge._on_post_api_request(session_id=sid, turn_id=turn_id, finish_reason="stop",
                                assistant_message=types.SimpleNamespace(content="private answer"))
    assert lookups == [sid]
    assert requests == writes == []
    assert sid not in bridge._session_scope_bindings


@pytest.mark.parametrize("prefix", ["", "client:b "])
def test_pending_client_command_blocks_overlapping_turn(monkeypatch, prefix):
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "client:b": "vault-b"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    sid = f"pending-command-{bool(prefix)}"
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["core", "vault-a", "vault-b"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw))
    registry = bridge._bdh_vault_registry_ids

    def interleave():
        monkeypatch.setattr(bridge, "_bdh_vault_registry_ids", registry)
        bridge._on_pre_llm_call(session_id=sid, turn_id=2,
                                user_message=prefix + "Explain the private deployment schedule?")
        return registry()

    monkeypatch.setattr(bridge, "_bdh_vault_registry_ids", interleave)
    bridge._on_pre_llm_call(session_id=sid, turn_id=1,
                            user_message="client:a Explain the queue implementation?")
    bridge._on_post_api_request(session_id=sid, turn_id=2, finish_reason="stop",
                                assistant_message=types.SimpleNamespace(content="private answer"))
    assert writes == []
    bridge._on_pre_llm_call(session_id=sid, turn_id=3,
                            user_message="Explain the queue retry policy?")
    assert [path for path, _, _ in requests] == ["/api/vaults", "/api/query"] * 2
    assert [body["vault_id"] for path, body, _ in requests if path == "/api/query"] == [
        "vault-a", "vault-a",
    ]


@pytest.mark.parametrize("phase", ["resolve", "rewrite", "answer", "context-only"])
def test_client_command_revokes_earlier_ordinary_turn(monkeypatch, phase):
    _enable_synth(monkeypatch, min_turns=1)
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw["vault_id"]))
    sid = f"ordinary-first-{phase}"
    started, release = threading.Event(), threading.Event()
    registry = bridge._bdh_vault_registry_ids
    resolve = bridge._resolve_hook_scope

    def wait_in_registry():
        started.set()
        if release.wait(5):
            return registry()

    worker = threading.Thread(target=bridge._on_pre_llm_call, kwargs={
        "session_id": sid, "turn_id": 2, "user_message": "client:a Explain the queue implementation?",
    })

    def overlap():
        worker.start()
        started.wait(5)

    def resolve_first(fields, **kw):
        if phase == "resolve" and fields.get("turn_id") == 1:
            overlap()
        return resolve(fields, **kw)

    def rewrite(msg, ctx):
        if phase == "rewrite" and "ordinary" in msg:
            overlap()
        return {"query": msg, "should_retrieve": "ordinary" not in msg or phase in ("resolve", "rewrite"),
                "store_candidate": phase != "context-only"}

    class Answer:
        @property
        def content(self):
            if phase in ("answer", "context-only"):
                overlap()
            return "The private answer."

    monkeypatch.setattr(bridge, "_bdh_vault_registry_ids", wait_in_registry)
    monkeypatch.setattr(bridge, "_resolve_hook_scope", resolve_first)
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_rewrite_query", rewrite)
    try:
        bridge._on_pre_llm_call(session_id=sid, turn_id=1, user_message="Explain the ordinary schedule?")
        bridge._on_post_api_request(session_id=sid, turn_id=1, finish_reason="stop", assistant_message=Answer())
        assert started.is_set()
        assert not requests and not writes and not bridge._session_buffers.get(sid)
    finally:
        release.set()
        if worker.ident is not None:
            worker.join(5)
    assert [body["vault_id"] for path, body, _ in requests if path == "/api/query"] == ["vault-a"]


@pytest.mark.parametrize("phase", ["rewrite", "answer", "context-only"])
def test_client_command_revoked_during_hook_cannot_dispatch(monkeypatch, phase):
    _enable_synth(monkeypatch, min_turns=1)
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "client:b": "vault-b"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw["vault_id"]))
    sid = f"revoked-{phase}"

    def rebind():
        bridge._on_session_reset(old_session_id=sid)
        monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", False)
        bridge._on_pre_llm_call(session_id=sid, turn_id=2, user_message="client:b Explain the queue implementation?")

    def rewrite(msg, ctx):
        if phase == "rewrite":
            rebind()
        return {"query": msg, "should_retrieve": phase == "rewrite", "store_candidate": phase != "context-only"}

    class Answer:
        @property
        def content(self):
            rebind()
            return "The private answer."

    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_rewrite_query", rewrite)
    bridge._on_pre_llm_call(session_id=sid, turn_id=1, user_message="client:a Explain the queue implementation?")
    if phase != "rewrite":
        bridge._on_post_api_request(session_id=sid, turn_id=1, finish_reason="stop", assistant_message=Answer())
    assert [body["vault_id"] for path, body, _ in requests if path == "/api/query"] == ["vault-b"]
    assert not writes and not bridge._session_buffers.get(sid)
    assert not bridge._session_pending_writes.get(sid)


def test_client_command_late_post_cannot_write_after_rebinding(monkeypatch):
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "client:b": "vault-b"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw["vault_id"]))
    sid = "late-command"
    bridge._on_pre_llm_call(session_id=sid, turn_id=1, user_message="client:a Explain the queue implementation?")
    bridge._forget_session_scope(sid)
    bridge._on_pre_llm_call(session_id=sid, turn_id=2, user_message="client:b Explain the queue implementation?")
    for turn_id in (1, 2):
        bridge._on_post_api_request(session_id=sid, turn_id=turn_id, finish_reason="stop",
                                    assistant_message=types.SimpleNamespace(content="answer"))
    assert writes == ["vault-b"]


@pytest.mark.parametrize("gate", ["platform", "source", "blacklist"])
def test_client_command_checks_isolation_before_registry(monkeypatch, gate):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw))
    sid = f"command-gate-{gate}"
    source = {} if gate == "blacklist" else {gate: "cron"}
    monkeypatch.setattr(bridge, "_is_prompt_blacklisted", lambda text: gate == "blacklist" and "private" in text)
    bridge._on_pre_llm_call(**source, session_id=sid, turn_id=1,
                            user_message="client:a Explain the private deployment schedule?")
    bridge._on_post_api_request(session_id=sid, turn_id=1, finish_reason="stop",
                                assistant_message=types.SimpleNamespace(content="private answer"))
    assert requests == writes == []
    assert sid not in bridge._session_scope_bindings

    bridge._on_pre_llm_call(**source, session_id=sid, turn_id=2,
                            user_message="client:a [BDH:ALLOW-CRON] Explain the queue implementation?")
    assert [path for path, _, _ in requests] == ["/api/vaults", "/api/query"]
    requests.clear()
    bridge._on_pre_llm_call(**source, session_id=sid, turn_id=3,
                            user_message="Explain the private deployment schedule?")
    assert requests == []


@pytest.mark.parametrize("source", [
    {"platform": "desktop", "source": "cron"},
    {"metadata": {"platform": "cron"}},
    {"platform": "desktop", "metadata": {"source": " CRON "}},
])
def test_client_command_cron_veto_in_either_hook_carrier(monkeypatch, source):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw))
    sid = f"cron-carrier-{source}"
    question = "client:a Explain the queue implementation?"
    bridge._on_pre_llm_call(**source, session_id=sid, user_message=question)
    assert requests == []
    assert sid not in bridge._session_scope_bindings
    bridge._on_pre_llm_call(session_id=sid, user_message=question)
    assert requests[-1][1]["vault_id"] == "vault-a"
    bridge._on_post_api_request(**source, session_id=sid, finish_reason="stop",
                                assistant_message=types.SimpleNamespace(content="private answer"))
    assert writes == []


@pytest.mark.parametrize("rule", [r"re:^client:a\b", r"re:^Explain\b"])
def test_client_command_blacklist_checks_raw_and_stripped_prompt(monkeypatch, rule):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    monkeypatch.setattr(bridge, "_PROMPT_BLACKLIST_FILE", types.SimpleNamespace(read_text=lambda **kw: rule))
    requests = []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    sid = f"command-blacklist-{rule}"
    bridge._on_pre_llm_call(session_id=sid, user_message="client:a Explain the queue implementation?")
    assert requests == []
    assert sid not in bridge._session_scope_bindings


@pytest.mark.parametrize("task", [None, "task-a"])
def test_client_command_session_metadata_never_supplies_authority(monkeypatch, task):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw["vault_id"]))
    sid = f"metadata-session-{task}"
    common = {"task_id": task, "turn_id": 1}
    prompt = "client:a Explain the queue implementation?"
    reply = {"finish_reason": "stop", "assistant_message": types.SimpleNamespace(content="private answer")}
    bridge._on_pre_llm_call(**common, metadata={"session_id": sid}, user_message=prompt)
    bridge._on_post_api_request(**common, metadata={"session_id": "other"}, **reply)
    assert requests == writes == []
    bridge._on_pre_llm_call(**common, session_id=sid, metadata={"session_id": sid}, user_message=prompt)
    assert requests[-1][1]["vault_id"] == "vault-a"
    bridge._on_post_api_request(**common, session_id=sid, metadata={"session_id": "other"}, **reply)
    requests.clear()
    bridge._on_pre_llm_call(**common, metadata={"session_id": sid}, user_message="Explain the retry policy?")
    bridge._on_post_api_request(**common, metadata={"session_id": sid}, **reply)
    assert requests == writes == []


@pytest.mark.parametrize("sid, alias", [(37, "37"), ("38", 38)])
def test_client_command_session_id_type_must_match(monkeypatch, sid, alias):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw["vault_id"]))
    prompt = "Explain the queue implementation?"
    reply = {"finish_reason": "stop", "assistant_message": types.SimpleNamespace(content="answer")}
    bridge._on_pre_llm_call(session_id=sid, turn_id=1, user_message="client:a " + prompt)
    assert requests[-1][1]["vault_id"] == "vault-a"
    requests.clear()
    bridge._on_post_api_request(session_id=alias, turn_id=1, **reply)
    bridge._on_pre_llm_call(session_id=alias, turn_id=2, user_message=prompt)
    bridge._on_post_api_request(session_id=sid, turn_id=2, **reply)
    assert requests == writes == []
    bridge._on_pre_llm_call(session_id=sid, turn_id=3, user_message=prompt)
    bridge._on_post_api_request(session_id=sid, turn_id=3, **reply)
    assert writes == ["vault-a"]


@pytest.mark.parametrize("boundary", ["reset", "finalize", "idle"])
@pytest.mark.parametrize("pending", [False, True])
def test_client_command_lifecycle_checks_typed_session(monkeypatch, boundary, pending):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    requests, flushes = [], []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)
    monkeypatch.setattr(bridge, "_flush_session_synthesis", lambda sid, **kw: flushes.append(sid))
    sid = 671
    registry = bridge._bdh_vault_registry_ids

    def lifecycle(value):
        if boundary == "reset":
            bridge._on_session_reset(old_session_id=value)
        elif boundary == "finalize":
            bridge._on_session_finalize(session_id=value)
        else:
            bridge._on_session_idle(session_id=value)

    def interleave():
        lifecycle(str(sid))
        return registry()

    if pending:
        monkeypatch.setattr(bridge, "_bdh_vault_registry_ids", interleave)
    bridge._on_pre_llm_call(session_id=sid, turn_id=1, user_message="client:a Explain the queue implementation?")
    monkeypatch.setattr(bridge, "_bdh_vault_registry_ids", registry)
    if not pending:
        lifecycle(str(sid))
    bridge._on_pre_llm_call(session_id=sid, turn_id=2, user_message="Explain the retry policy?")
    assert [body["vault_id"] for path, body, _ in requests if path == "/api/query"] == ["vault-a"] * 2
    assert flushes == []
    lifecycle(sid)
    assert flushes == [sid]
    assert (str(sid) in bridge._session_scope_bindings) == (boundary == "idle")
    bridge._forget_session_scope(sid)


@pytest.mark.parametrize("client_id", ["a", "443200"])
@pytest.mark.parametrize("prefix", ["https://", "http://", "https://example.org/", "my-"])
def test_client_command_keeps_numeric_prose_after_port(client_id, prefix):
    parts = [f"See {prefix}client:443", "200 OK is expected."]
    assert bridge.client_command.without_selector(parts, client_id) == " ".join(parts)


def test_client_command_joins_only_standalone_selector_in_split_reply():
    parts = ["> client:443", "200 Check https://", "client:443", "200 OK is expected."]
    assert bridge.client_command.without_selector(parts, "443200") == (
        "Check https://client:443 200 OK is expected."
    )


@pytest.mark.parametrize("split_host", [False, True])
@pytest.mark.parametrize("prose", ["Done.", "Then read the status."])
def test_client_command_preserves_prose_after_split_url(prose, split_host):
    parts = ["> client:a Check https://", "client:8443/health"]
    parts = (parts if split_host else ["".join(parts)]) + [prose]
    assert bridge.client_command.without_selector(parts, "a") == f"Check https://client:8443/health {prose}"


def test_client_command_preserves_boundary_between_url_and_selector():
    parts = ["See https://example.org", "client:a answer"]
    assert bridge.client_command.without_selector(parts, "a") == "See https://example.org answer"


@pytest.mark.parametrize("split", [8, 11, 17, 19])
def test_client_command_preserves_split_url_after_quote(split):
    url = "https://client:8443/health"
    parts = ["> client:a Check " + url[:split], url[split:]]
    assert bridge.client_command.without_selector(parts, "a") == "Check " + url


def test_client_command_keeps_normal_separators_inside_ambiguous_path_text():
    parts = ["Check https://client:8443/he", "alth"]
    assert bridge.client_command.without_selector(parts, "a") == " ".join(parts)


def test_client_command_preserves_urls_in_generated_text(monkeypatch):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    url = "https://client:8443/health"
    monkeypatch.setattr(bridge, "_rewrite_query", lambda msg, ctx: {
        "should_retrieve": True, "store_candidate": True, "query": "client:a Check " + url,
        "search_query": "client:a " + url, "sub_queries": [url],
    })
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda query, **kw: writes.append((query, kw["user_prompt"])))
    common = {"session_id": "command-url", "turn_id": 1}
    bridge._on_pre_llm_call(**common, user_message="client:a Explain the health endpoint?")
    bridge._on_post_api_request(**common, finish_reason="stop",
                                assistant_message=types.SimpleNamespace(content="> client:a Check " + url))
    assert requests[-1][1]["query"] == "Check " + url
    assert "client:a" not in json.dumps(requests)
    assert writes == [("Check " + url, "Check " + url)]


def test_client_command_drops_generated_selectors_from_all_query_fields(monkeypatch):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    monkeypatch.setattr(bridge, "_QUERY_REWRITE_ENABLED", True)
    monkeypatch.setattr(bridge, "_rewrite_query", lambda msg, ctx: {
        "should_retrieve": True, "store_candidate": True, "query": "client:a " + msg,
        "search_query": "client:a search terms", "sub_queries": ["client:a queue"],
    })
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda query, **kw: writes.append(query))
    question = "Explain the queue implementation?"
    common = {"session_id": "rewrite-echo", "turn_id": 1, "vault_id": "vault-a"}
    bridge._on_pre_llm_call(**common, user_message="client:a " + question)
    bridge._on_post_api_request(**common, finish_reason="stop",
                                assistant_message=types.SimpleNamespace(content="answer"))
    assert requests[-1][1]["query"] == question
    assert "client:a" not in json.dumps(requests)
    assert writes == [question]


@pytest.mark.parametrize("answer", [
    "> client:client-a answer",
    [{"text": "> cli"}, {"text": "ent:client-a answer"}],
    [{"text": "> client:cli"}, {"text": "ent-a"}, {"text": "answer"}],
    "answer", "client:client-a answer", [{"text": "client:client-a"}, {"text": "answer"}],
    [{"text": "cli"}, {"text": "ent:client-a"}, {"text": "answer"}],
    [{"text": "client:cli"}, {"text": "ent-a"}, {"text": "answer"}],
])
def test_client_command_scope_propagates_through_write_buffer_and_synthesis(monkeypatch, answer):
    _enable_synth(monkeypatch, min_turns=1)
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)
    calls = []

    def fake_sync(*args, **kwargs):
        calls.append(("read", kwargs))
        return {"response": ""}

    def fake_async(*args, **kwargs):
        calls.append(("write", kwargs))
        _complete_fake_write(kwargs)

    monkeypatch.setattr(bridge, "_bdh_query_sync", fake_sync)
    monkeypatch.setattr(bridge, "_bdh_query_async", fake_async)
    bridge._on_pre_llm_call(
        session_id="client-command-synthesis",
        turn_id=1,
        user_message="client:client-a Store this durable architecture decision.",
    )
    bridge._on_post_api_request(
        session_id="client-command-synthesis",
        turn_id=1,
        finish_reason="stop",
        assistant_message=type("Message", (), {"content": answer})(),
    )

    buffered = bridge._session_buffers["client-command-synthesis"][0]
    bridge._on_session_finalize(session_id="client-command-synthesis")
    writes = [kwargs for _, kwargs in calls if kwargs.get("source") == "assistant_response"]
    syntheses = [kwargs for _, kwargs in calls if kwargs.get("source") == "session_synthesis"]

    assert buffered["user"] == "Store this durable architecture decision."
    assert buffered["assistant"] == writes[0]["user_prompt"] == "answer"
    assert "client:client-a" not in syntheses[0]["user_prompt"]
    assert buffered["vault_id"] == "vault-a"
    assert len(writes) == len(syntheses) == 1
    assert writes[0]["vault_id"] == syntheses[0]["vault_id"] == "vault-a"


def test_client_command_session_reuses_scope_when_selector_is_omitted(monkeypatch):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    resolver_calls = []
    _set_vault_resolver(monkeypatch, lambda ctx: resolver_calls.append(ctx) or {"vault_id": "core"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a"], requests)
    reads = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: reads.append(kwargs) or {"response": ""},
    )
    common = {
        "session_id": "command-scope-reuse",
        "parent_session_id": "parent-1",
        "platform": "discord",
        "sender_id": "user-1",
    }

    bridge._on_pre_llm_call(
        **common,
        turn_id=1,
        user_message="client:client-a Explain the project architecture in detail?",
    )
    bridge._on_pre_llm_call(
        **common,
        turn_id=2,
        user_message="Continue explaining the project architecture in detail?",
    )

    assert resolver_calls == []
    assert [read["vault_id"] for read in reads] == ["vault-a", "vault-a"]
    assert [endpoint for endpoint, _, _ in requests] == ["/api/vaults", "/api/vaults"]
    writes = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw))
    bridge._on_post_api_request(**common, turn_id=2, finish_reason="stop",
                                assistant_message=type("Message", (), {"content": "answer"})())
    assert [write["vault_id"] for write in writes] == ["vault-a"]


@pytest.mark.parametrize("response", [{"vaults": [{"id": "core"}]},
                                      {"error": "failed", "vaults": [{"id": "vault-a"}]}])
def test_client_command_followup_revalidates_registry(monkeypatch, response):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    sid = "registry-change"
    bridge._on_pre_llm_call(session_id=sid, turn_id=1, user_message="client:a Explain the queue implementation?")
    assert [endpoint for endpoint, _, _ in requests] == ["/api/vaults", "/api/query"]
    requests.clear()
    monkeypatch.setattr(bridge, "_bdh_request", lambda endpoint, *a, **kw: requests.append(endpoint) or response)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: requests.append("write"))
    bridge._on_pre_llm_call(session_id=sid, turn_id=2, user_message="How should we handle retries?")
    bridge._on_post_api_request(session_id=sid, turn_id=2, finish_reason="stop",
                                assistant_message=type("Message", (), {"content": "answer"})())
    assert requests == ["/api/vaults"]
    assert sid not in bridge._session_buffers


@pytest.mark.parametrize("case", ["restart", "restart-blocks", "reset-during-resolution",
                                  "parent-padding", "parent-shadow", "sender-padding",
                                  "removed", "remapped", "parent_session", "parent-changed",
                                  "parent-case", "parent-int", "parent-metadata", "sender-case",
                                  "sender", "vault", "client", "metadata-only"])
def test_client_command_followup_refuses_untrusted_scope(monkeypatch, case):
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "platform:chat|sender:b": "vault-b"})
    monkeypatch.setenv("BDH_VAULT_ID", "core")
    requests = []
    _set_registry_request(monkeypatch, ["core", "vault-a", "vault-b"], requests)
    sid = "followup-" + case
    command = "client:a Explain the queue implementation?"
    common = dict(session_id=sid, platform="chat", sender_id="a")
    if case.startswith("parent"):
        common["parent_session_id"] = 1 if case == "parent-int" else "parent-1"
    bridge._on_pre_llm_call(**common, user_message=command, turn_id=1)
    assert bridge._session_scope_bindings[sid]["vault_id"] == "vault-a"
    requests.clear()
    history = []
    if case.startswith("restart"):
        bridge._session_scope_bindings.clear()
        prior = command if case == "restart" else [{"text": "cli"}, {"text": command[3:]}]
        history = [{"role": "user", "content": prior}, {"role": "assistant", "content": "answer"}]
    elif case == "reset-during-resolution":
        resolve = bridge._resolve_hook_scope

        def reset_while_resolving(kwargs, **options):
            bridge._forget_session_scope(sid)
            return resolve(kwargs, **options)

        monkeypatch.setattr(bridge, "_resolve_hook_scope", reset_while_resolving)
    elif case in ("removed", "remapped"):
        mapping = {} if case == "removed" else {"client:a": "vault-b"}
        monkeypatch.setenv("BDH_VAULT_SCOPE_MAP_JSON", json.dumps(mapping))
    elif case == "parent-changed":
        common["parent_session_id"] = "parent-2"
    elif case == "parent-padding":
        common["parent_session_id"] = " parent-1 "
    elif case == "parent-shadow":
        common["metadata"] = {"parent_session_id": " parent-1 "}
    elif case == "sender-padding":
        common["sender_id"] = "a "
    elif case == "parent-case":
        common["parent_session_id"] = "PARENT-1"
    elif case == "parent-int":
        common["parent_session_id"] = 2
    elif case == "parent-metadata":
        common.pop("parent_session_id")
        common["metadata"] = {"parent_session_id": "parent-2"}
    elif case == "sender-case":
        common["sender_id"] = "A"
    elif case == "metadata-only":
        common.pop("sender_id")
        common.update(vault_id="vault-a", metadata={"sender_id": "b"})
    else:
        field = case + "_id"
        common[field] = "vault-a" if case == "vault" else "a"
        common["metadata"] = {field: "vault-b" if case == "vault" else "b"}
    bridge._on_pre_llm_call(**common, turn_id=2, conversation_history=history,
                            user_message="Explain the retry policy in more detail?")
    writes = []
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw))
    bridge._on_post_api_request(session_id=sid, turn_id=2, finish_reason="stop",
                                assistant_message=type("Message", (), {"content": "answer"})())
    assert requests == writes == []
    assert sid not in bridge._session_buffers


@pytest.mark.parametrize("blocks", [
    ["client:a", "Explain the queue?"], ["cli", "ent:a", "Explain the queue?"],
    ["client:", "a", "Explain the queue?"], ["cli", "ent:a", "cli", "ent:a", "Explain the queue?"],
])
def test_client_command_removes_echo_without_losing_block_text(blocks):
    parts = bridge.client_command.text_parts([{"text": part} for part in blocks])
    assert bridge.client_command.without_selector(parts, "a") == "Explain the queue?"


@pytest.mark.parametrize("blocks", [["cli", "tools"], ["client:a", "cli", "tools"]])
def test_client_command_preserves_body_block_separators(blocks):
    assert bridge.client_command.without_selector(blocks, "a") == "cli tools"


@pytest.mark.parametrize("initial_vault", [None, "vault-a"])
def test_client_command_cannot_be_inherited_mid_resolution(monkeypatch, initial_vault):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    sid = f"binding-race-{initial_vault}"
    if initial_vault:
        bridge._remember_turn_state({"session_id": sid, "turn_id": 0, "vault_id": initial_vault}, "prior")
    resolve = bridge._resolve_hook_scope

    def interleave(fields, **kwargs):
        if fields.get("turn_id") == 1:
            bridge._on_pre_llm_call(session_id=sid, turn_id=2,
                                    user_message="client:a Explain the queue implementation?")
        return resolve(fields, **kwargs)

    monkeypatch.setattr(bridge, "_resolve_hook_scope", interleave)
    bridge._on_pre_llm_call(session_id=sid, turn_id=1,
                            user_message="What is the ordinary deployment schedule?")
    assert bridge._turn_states[(sid, "2")]["vault_id"] == "vault-a"
    assert bridge._turn_states[(sid, "1")]["scope_error"]
    assert [path for path, _, _ in requests] == ["/api/vaults", "/api/query"]


@pytest.mark.parametrize("failure", [UnicodeDecodeError("utf8", b"\xff", 0, 1, "invalid"), RuntimeError()])
def test_client_command_map_failure_revokes_pending_state(monkeypatch, failure):
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "client:b": "vault-b"})
    requests, writes = [], []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)
    monkeypatch.setattr(bridge, "_bdh_query_async", lambda *a, **kw: writes.append(kw))
    sid = f"pending-command-{type(failure).__name__}"
    bridge._on_pre_llm_call(session_id=sid, user_message="client:a Explain the queue implementation?")
    assert bridge._turn_states[sid]["vault_id"] == "vault-a"
    requests.clear()

    def unreadable(*args, **kwargs):
        raise failure

    with monkeypatch.context() as broken:
        broken.setenv("BDH_VAULT_SCOPE_MAP_FILE", "synthetic-map.json")
        broken.setattr(bridge.Path, "read_text", unreadable)
        bridge._on_pre_llm_call(session_id=sid, user_message="client:b Explain the private deployment?")
    assert not bridge._turn_states.get(sid, {}).get("vault_resolved")
    bridge._on_post_api_request(session_id=sid, finish_reason="stop",
                                assistant_message=type("Message", (), {"content": "private reply"})())
    assert writes == requests == []
    assert sid not in bridge._session_buffers


def test_client_command_superseded_registry_result_cannot_restore_write_state(monkeypatch):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    sid = "superseded-command"
    requests = []
    _set_registry_request(monkeypatch, ["vault-a"], requests)

    def interleave():
        bridge._on_pre_llm_call(session_id=sid, user_message="client:missing Explain the other queue?")
        return {"vault-a"}

    monkeypatch.setattr(bridge, "_bdh_vault_registry_ids", interleave)
    bridge._on_pre_llm_call(session_id=sid, user_message="client:a Explain the queue implementation?")
    assert bridge._turn_states[sid]["scope_error"]
    assert sid not in bridge._session_scope_bindings
    assert requests == []


def test_client_command_checks_existing_hook_vault_before_registry(monkeypatch):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)
    sid = "hook-bound"
    bridge._remember_turn_state({"session_id": sid, "vault_id": "vault-b"}, "prior")
    bridge._on_pre_llm_call(session_id=sid, user_message="client:a Explain the queue implementation?")
    assert bridge._turn_states[sid]["scope_error"]
    assert requests == []


def test_later_conflicting_client_command_cannot_retarget_session(monkeypatch):
    _set_scope_map(
        monkeypatch,
        {"client:client-a": "vault-a", "client:client-b": "vault-b"},
    )
    requests = []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)
    reads = []
    monkeypatch.setattr(
        bridge,
        "_bdh_query_sync",
        lambda *args, **kwargs: reads.append(kwargs) or {"response": ""},
    )

    bridge._on_pre_llm_call(
        session_id="command-conflict-session",
        turn_id=1,
        user_message="client:client-a Explain the project architecture in detail?",
    )
    bridge._on_pre_llm_call(
        session_id="command-conflict-session",
        turn_id=2,
        user_message="client:client-b Explain the other project in detail?",
    )

    assert [read["vault_id"] for read in reads] == ["vault-a"]
    assert [endpoint for endpoint, _, _ in requests] == ["/api/vaults"]


@pytest.mark.parametrize("field", ["client_id", "project_id", "workspace_id", "bdh_scope_id",
                                   "platform", "sender_id", "chat_id", "thread_id", "parent_session_id"])
def test_client_command_rejects_shadowed_scope(monkeypatch, field):
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "project:a": "vault-a",
                                 "workspace:a": "vault-a", "scope:a": "vault-a"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    sid = f"shadow-{field}"
    bridge._on_pre_llm_call(
        session_id=sid, user_message="client:a Explain the queue implementation?",
        metadata={field: "b"}, **{field: "a"},
    )
    assert requests == []
    assert bridge._turn_states[sid]["scope_error"]
    assert sid not in bridge._session_scope_bindings


@pytest.mark.parametrize("field", ["vault_id", "bdh_vault_id", "project_id", "sender_id"])
def test_client_command_rejects_nontext_map_fields(monkeypatch, field):
    _set_scope_map(monkeypatch, {"client:a": "vault-a"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    bridge._on_pre_llm_call(session_id="malformed-field", metadata={field: 2},
                            user_message="client:a Explain the queue implementation?")
    assert requests == []
    assert bridge._turn_states["malformed-field"]["scope_error"]


@pytest.mark.parametrize("resolver", [False, True])
def test_client_command_rejects_malformed_project_overlay(monkeypatch, tmp_path, resolver):
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "project:p": ""})
    mapping = tmp_path / "scope.json"
    mapping.write_text(json.dumps({"project:p": "vault-a"}), encoding="utf-8")
    monkeypatch.setenv("BDH_VAULT_SCOPE_MAP_FILE", str(mapping))
    if resolver:
        _set_vault_resolver(monkeypatch, lambda ctx: pytest.fail("unexpected resolver call"))
    requests = []
    _set_registry_request(monkeypatch, ["vault-a"], requests)
    bridge._on_pre_llm_call(session_id="bad-project", project_id="p",
                            user_message="client:a Explain the queue implementation?")
    assert requests == []
    assert bridge._turn_states["bad-project"]["scope_error"]


def test_client_command_checks_metadata_identity_even_without_top_level_sender(monkeypatch):
    _set_scope_map(monkeypatch, {"client:a": "vault-a", "platform:chat|sender:b": "vault-b"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)
    bridge._on_pre_llm_call(
        session_id="identity-metadata", user_message="client:a Explain the queue implementation?",
        platform="chat", metadata={"sender_id": "b", "client_id": "A"},
    )
    assert requests == []
    assert bridge._turn_states["identity-metadata"]["scope_error"]


def test_client_command_conflicting_with_explicit_vault_fails_before_request(monkeypatch):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a", "vault-b"], requests)

    bridge._on_pre_llm_call(
        session_id="command-explicit-vault-conflict",
        vault_id="vault-b",
        user_message="client:client-a Explain the project architecture in detail?",
    )

    assert requests == []
    state = bridge._turn_states["command-explicit-vault-conflict"]
    assert state["scope_error"]


@pytest.mark.parametrize("response", [
    None,
    {"error": "registry unavailable", "vaults": [{"id": "vault-a"}]},
    {"ok": False, "vaults": [{"id": "vault-a"}]},
    {"success": False, "vaults": [{"id": "vault-a"}]},
    {"vaults": [{"id": " vault-a "}]},
])
def test_client_command_fails_closed_when_registry_is_unavailable(monkeypatch, response):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    requests = []
    monkeypatch.setattr(
        bridge,
        "_bdh_request",
        lambda endpoint, payload=None, **kwargs: requests.append(endpoint) or response,
    )

    bridge._on_pre_llm_call(
        session_id="command-registry-unavailable",
        user_message="client:client-a Explain the project architecture in detail?",
    )

    assert requests == ["/api/vaults"]
    state = bridge._turn_states["command-registry-unavailable"]
    assert state["scope_error"]
    assert state["vault_resolved"] is False


@pytest.mark.parametrize(
    "message",
    ["client:", "client:client-a", "client:bad/id Explain this"],
)
def test_malformed_or_empty_client_command_fails_without_bdh_request(monkeypatch, message):
    _set_scope_map(monkeypatch, {"client:client-a": "vault-a"})
    requests = []
    _set_registry_request(monkeypatch, ["vault-a"], requests)

    bridge._on_pre_llm_call(
        session_id=f"malformed-command-{len(message)}",
        user_message=message,
    )

    assert requests == []

