"""
BDH Bridge — Bidirectional Hermes ↔ BDH Graph Harness integration.

Write path: feeds session content to BDH after each API response.
Read path: provides bdh_query and bdh_stats tools.

v0.12.0:
  - Non-idempotent POST /api/query is retried only when the failure proves BDH
    never received it (connect-phase error such as connection refused); every
    timeout shape, reset after send, HTTP error and undecodable body is
    reported once (no double learning).
  - Bounded per-turn writes: BDH_PER_TURN_TIMEOUT (default 60s) and
    BDH_PER_TURN_MAX_INFLIGHT (default 4); saturation drops are counted and
    logged, and every exit path releases its slot (#49, with Davide Davin).

v0.11.0:
  - Epoch-aware idle flush: an explicit on_session_idle hook stages at most one
    candidate synthesis for the current buffered epoch without resetting the
    Hermes session. A later turn starts a new epoch, eligible for its own
    idle/finalize flush. Finalize/reset remain authoritative fallbacks.

v0.10.0:
  - Session synthesis context-only retention: turns where `store_candidate=false`
    are no longer dropped immediately. Safe, complete context-only turns are
    retained in the session buffer so later durable turns keep their causal
    context, while direct writes still only enter the buffer on success.
    Audit metadata now distinguishes accepted_count from context_only_count.

v0.9.0:
  - Session synthesis audit metadata: propagate `metadata` (synthesis_id,
    session_id, queued_at, transcript_sha256) through `_bdh_query_async`
    to BDH, so downstream consumers can correlate synthesis requests
    without storing raw transcript in audit records.

v0.8.1:
  - Deterministic client/project vault scope resolution for automatic hooks
  - Configured identity-to-vault mapping with fail-closed ambiguity handling
  - Stable per-session scope binding across automatic read, write, and synthesis

v0.8.0:
  - Independent retrieval/storage routing contract (schema_version=2)
  - Strict boolean validation prevents string `"false"` from failing open
  - Context recovery filters system/tool messages and deduplicates the current turn
  - v2 retrieval variants capped at three
  - Truncated (`finish_reason=length`) responses are not learned

v0.7.1:
  - Session-end synthesis: accumulate written turns per session and, on
    session identity lifecycle (finalize/reset), flush a single curated
    synthesis so BDH learns the insight that emerges across the whole
    conversation, not just per-turn noise
  - Uses Hermes on_session_finalize / on_session_reset hooks instead of
    process-global session-rotation inference (#14)
  - Each session buffer is flushed at most once via _flushed_sessions guard
  - Opt-in via BDH_SESSION_SYNTH_ENABLED=true (default off)
  - BDH_SESSION_SYNTH_MIN_TURNS (default 1), BDH_SESSION_SYNTH_MAX_CHARS (default 20000)

v0.6.0:
  - Language-agnostic multi-query retrieval bridge normalization (#19)
  - Optional provider-specific arrays `search_queries`/`query_variants` are
    normalized into a provider-neutral `sub_queries` list
  - Original `query` is always preserved for the write path
  - Legacy single `search_query` field still works unchanged
  - Validates variants for emptiness, duplicates, and a configurable max limit
  - Invalid rewrite output still falls back to mechanical gate + raw message

v0.5.0:
  - LLM-based query classification + rewrite before BDH retrieval
  - Semantic gate replaces mechanical eligibility check (knowledge vs operational noise)
  - Context recovery from conversation_history (last N messages, no state.db needed)
  - Write path uses the rewritten query as embedding seed (read/write consistency)
  - Classification=false skips both read AND write (anti-vault-pollution)
  - Feature flag BDH_QUERY_REWRITE_ENABLED (default: false, opt-in)
  - Fallback to mechanical gate + raw query on LLM timeout/parse failure

v0.4.0:
  - Conditional automatic read-only retrieval in pre_llm_call
  - Ephemeral BDH context injection via the Hermes hook contract
  - learn=false/respond=false retrieval path avoids Hebbian updates and synthesis LLM
  - Temporary [BDH] marker when bdh_query is actually used
  - Short timeouts for tool path (30s, 1 retry) — no more 6-min agent block
  - No retry on timeout for POST /api/query (prevents double plasticity/neurogenesis)
  - try/except in all hooks with list-content handling (Anthropic block format)
  - Anti-echo-loop: skip write entirely if no user message captured
  - BDH_API configurable via BDH_API_URL env var
  - Removed dead _write_queue/_queue_lock
"""

import contextvars
import errno
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.request
import urllib.parse
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError

try:
    # Hermes loads standalone plugins as packages; use package-relative imports
    # so sibling modules resolve regardless of the loader's sys.path.
    from . import client_command
    from .session_idle import SessionIdleWatcher
    from .session_buffer import DurableSessionBuffer, SessionAttempts
except ImportError:
    # Some standalone loaders execute ``__init__.py`` as a plain module rather
    # than a package. Add this plugin's directory before using direct imports so
    # sibling modules remain resolvable in both loading modes.
    _plugin_dir = str(Path(__file__).resolve().parent)
    if _plugin_dir not in sys.path:
        sys.path.insert(0, _plugin_dir)
    import client_command
    from session_idle import SessionIdleWatcher
    from session_buffer import DurableSessionBuffer, SessionAttempts

logger = logging.getLogger("bdh-bridge")

# Configurable BDH API URL (env var BDH_API_URL overrides default)
_DEFAULT_BDH_API = "http://localhost:8643"


def _current_bdh_api():
    """Resolve BDH_API_URL at request time after gateway configuration loads."""
    return os.environ.get("BDH_API_URL", _DEFAULT_BDH_API)


def _bounded_int(value, default, minimum=1, maximum=None):
    """Parse an integer setting without allowing import-time config failures."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    parsed = max(parsed, minimum)
    if maximum is not None:
        parsed = min(parsed, maximum)
    return parsed


# ---------------------------------------------------------------------------
# State: capture user message from pre_llm_call for write path
# ---------------------------------------------------------------------------

_TURN_STATE_TTL_SECONDS = min(
    max(int(os.environ.get("BDH_TURN_STATE_TTL_SECONDS", "300")), 1), 300
)
_TURN_STATE_MAX_ENTRIES = max(
    int(os.environ.get("BDH_TURN_STATE_MAX_ENTRIES", "1000")), 1
)
# Session-end synthesis (v0.7.1): accumulate written turns per session and, on
# Hermes session finalization/reset, send a single curated synthesis so the
# vault learns the insight that emerges across the whole conversation, not just
# per-turn noise.
_SESSION_SYNTH_ENABLED = os.environ.get("BDH_SESSION_SYNTH_ENABLED", "").lower() in (
    "1", "true", "yes", "on",
)
# A session is only worth synthesising once it has at least this many written
# turns. One completed exchange is enough: the durable content is the CONCEPT,
# and a well-answered direct question carries one. The original justification for
# 3 ("a 1-turn session is already covered by the per-turn write path") does not
# hold here — that path is gated behind BDH_QUERY_REWRITE_ENABLED, which is
# opt-in and unset, so store_candidate is never decided and nothing is written
# per turn. With the actor gate already filtering which sessions qualify, a low
# floor costs little and a high one silently drops exactly the sessions worth
# keeping.
_SESSION_SYNTH_MIN_TURNS = _bounded_int(
    os.environ.get("BDH_SESSION_SYNTH_MIN_TURNS", "1"), 1, maximum=100
)
# Per-turn text caps for the session transcript buffer. These are the SINGLE
# source of truth for both synthesis paths: the in-process buffer below uses them
# directly, and the standalone watcher (which reconstructs turns from state.db)
# reads them through this module so the two cannot drift.
#
# 1500 truncated an agentic answer mid-sentence: a measured reply was 9858 chars,
# so a 1500-char slice kept the preamble and dropped the findings the vault exists
# to learn. 85% of the content was lost on any turn answered at length.
_SESSION_TURN_USER_MAX_CHARS = _bounded_int(
    os.environ.get("BDH_SESSION_TURN_USER_MAX_CHARS", "4000"), 4000, maximum=100000
)
_SESSION_TURN_ASSISTANT_MAX_CHARS = _bounded_int(
    os.environ.get("BDH_SESSION_TURN_ASSISTANT_MAX_CHARS", "12000"), 12000, maximum=100000
)
# Cap the transcript fed to the synthesis so a long session cannot blow up the
# BDH request / neurogenesis context. Raised from 6000: a single agentic answer
# measured 9858 chars, so a 6000-char budget could not hold even one real
# exchange, and the tail-only truncation then dropped the earlier turns
# entirely. The local oMLX model takes long contexts (131k for the configured
# model), so 20000 keeps several substantive turns without straining it.
_SESSION_SYNTH_MAX_CHARS = _bounded_int(
    os.environ.get("BDH_SESSION_SYNTH_MAX_CHARS", "20000"), 20000, maximum=100000
)
# Synthesising a full session on the local oMLX model is slow (minutes, not
# seconds): the client must wait long enough for the request to complete. The
# shorter per-turn timeout would abort the HTTP read while the server is still
# generating, leaving the worker to log a false 'unreachable' even though the
# write still lands. 300s matches llm_timeout in bdh-config.local.yaml.
_SESSION_SYNTH_TIMEOUT = _bounded_int(
    os.environ.get("BDH_SESSION_SYNTH_TIMEOUT", "300"), 300, minimum=60, maximum=600
)
_BDH_PER_TURN_TIMEOUT = _bounded_int(
    os.environ.get("BDH_PER_TURN_TIMEOUT", "60"), 60, minimum=5, maximum=600
)
_BDH_PER_TURN_MAX_INFLIGHT = _bounded_int(
    os.environ.get("BDH_PER_TURN_MAX_INFLIGHT", "4"), 4, minimum=1, maximum=32
)
_turn_states = {}
_session_buffers = {}  # session_id -> list of {"user": ..., "assistant": ...}
_unsaved_turns = {}  # bounded per-session tail awaiting a successful local append
_flushed_sessions = set()  # session_ids already flushed — never double-flush
_session_pending_writes = {}  # session_id -> number of in-flight per-turn writes
_session_finalize_requested = set()  # sessions waiting for pending writes to settle
_session_idle_requested = set()  # sessions waiting for pending writes before an idle flush
_bdh_used_sessions = set()
_bdh_state_lock = threading.Lock()
_bdh_per_turn_slots = threading.BoundedSemaphore(_BDH_PER_TURN_MAX_INFLIGHT)
_bdh_per_turn_dropped = 0  # saturated per-turn writes dropped since process start
_SESSION_SYNTH_IDLE_SECONDS = float(os.environ.get("BDH_SESSION_SYNTH_IDLE_SECONDS", "300") or 300)
_SESSION_SYNTH_IDLE_POLL_SECONDS = float(os.environ.get("BDH_SESSION_SYNTH_IDLE_POLL_SECONDS", "60") or 60)
_session_idle_watcher = None
_session_idle_watcher_stop = None
_session_buffer_store = None
# Resolved client/project scopes are bound to a session after the first scoped
# turn. This prevents a later hook with missing or changed metadata from
# silently switching vaults mid-session.
_session_scope_bindings = {}  # session_id -> {vault_id, scope_key}
_pending_client_commands = {}  # session_id -> initial validation reservation, never authority
_AUTO_RETRIEVAL_MIN_SCORE = 0.30


def _bridge_session_ids_for_idle() -> set[str]:
    with _bdh_state_lock:
        return set(_session_buffers)


def _bridge_activity_snapshot(session_ids: set[str]) -> dict[str, float | None]:
    """Read the durable activity clock without importing or modifying Hermes core."""
    if not session_ids:
        return {}
    home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    db_path = home / "state.db"
    placeholders = ",".join("?" for _ in session_ids)
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0) as db:
            rows = db.execute(
                f"SELECT id, last_activity_at FROM sessions WHERE id IN ({placeholders})",
                tuple(session_ids),
            ).fetchall()
        return {str(session_id): activity for session_id, activity in rows}
    except (OSError, sqlite3.Error):
        return {}


def _start_session_idle_watcher() -> None:
    global _session_idle_watcher, _session_idle_watcher_stop, _session_buffer_store
    if not _SESSION_SYNTH_ENABLED or _session_idle_watcher is not None:
        return
    try:
        home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
        buffer_path = Path(os.environ.get(
            "BDH_SESSION_SYNTH_BUFFER_FILE",
            str(home / "bdh-session-synthesis-buffer.json"),
        ))
        _session_buffer_store = DurableSessionBuffer(buffer_path, home=home)
        recovered = _session_buffer_store.all_sessions()
        with _bdh_state_lock:
            for session_id, turns in recovered.items():
                if session_id not in _flushed_sessions and turns:
                    _session_buffers[session_id] = turns
        state_path = Path(os.environ.get(
            "BDH_SESSION_SYNTH_IDLE_STATE_FILE",
            str(home / "bdh-session-idle.json"),
        ))
        threshold = max(30.0, min(_SESSION_SYNTH_IDLE_SECONDS, 7 * 24 * 60 * 60))
        interval = max(1.0, min(_SESSION_SYNTH_IDLE_POLL_SECONDS, 300.0))
        _session_idle_watcher = SessionIdleWatcher(
            state_path,
            threshold_seconds=threshold,
            # The watcher receives canonical string buffer keys, not hook IDs.
            on_idle=lambda session_id: _flush_session_synthesis(session_id, final=False),
        )
        _session_idle_watcher_stop = _session_idle_watcher.start(
            _bridge_activity_snapshot,
            _bridge_session_ids_for_idle,
            interval_seconds=interval,
        )
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("[bdh-bridge] idle watcher start failed: %s", exc)


# Cron jobs are operational by default. A job must opt in explicitly in its
# own prompt before the bridge may read from or write to BDH.
BDH_CRON_OPT_IN_MARKER = "[BDH:ALLOW-CRON]"
_PROMPT_BLACKLIST_FILE = Path(
    os.environ.get(
        "BDH_PROMPT_BLACKLIST_FILE",
        Path(__file__).with_name("prompt_blacklist.txt"),
    )
)

# ---------------------------------------------------------------------------
# Query rewrite pipeline config (v0.8.0)
# ---------------------------------------------------------------------------

_QUERY_REWRITE_ENABLED = os.environ.get("BDH_QUERY_REWRITE_ENABLED", "").lower() in (
    "1", "true", "yes", "on",
)
_REWRITE_MODEL = os.environ.get("BDH_REWRITE_MODEL", "deepseek-v4-flash:cloud").strip() or "deepseek-v4-flash:cloud"
_REWRITE_TIMEOUT = _bounded_int(
    os.environ.get("BDH_REWRITE_TIMEOUT", "15"), 15, maximum=15
)
_REWRITE_API_URL = (
    os.environ.get("BDH_REWRITE_API_URL", "https://ollama.com/v1").strip().rstrip("/")
)
_REWRITE_API_KEY = os.environ.get(
    "BDH_REWRITE_API_KEY",
    os.environ.get("OLLAMA_API_KEY", ""),
)
_REWRITE_HTTP_REFERER = os.environ.get("BDH_REWRITE_HTTP_REFERER", "")
_REWRITE_APP_TITLE = os.environ.get("BDH_REWRITE_APP_TITLE", "BDH Hermes Bridge")
_REWRITE_PROMPT_FILE = os.environ.get("BDH_REWRITE_PROMPT_FILE", "")
_REWRITE_NOUS_URL = (
    os.environ.get("BDH_REWRITE_NOUS_URL", "https://inference-api.nousresearch.com/v1")
    .strip()
    .rstrip("/")
)
_REWRITE_NOUS_MODEL = (
    os.environ.get("BDH_REWRITE_NOUS_MODEL", "upstage/solar-pro4:free").strip()
    or "upstage/solar-pro4:free"
)
_REWRITE_OPENROUTER_URL = (
    os.environ.get("BDH_REWRITE_OPENROUTER_URL", "https://openrouter.ai/api/v1")
    .strip()
    .rstrip("/")
)
_REWRITE_OPENROUTER_MODEL = (
    os.environ.get("BDH_REWRITE_OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free").strip()
    or "nvidia/nemotron-3-ultra-550b-a55b:free"
)
_REWRITE_LOCAL_URL = (
    os.environ.get("BDH_REWRITE_LOCAL_URL", "http://127.0.0.1:8083/v1")
    .strip()
    .rstrip("/")
)
_REWRITE_LOCAL_MODEL = (
    os.environ.get("BDH_REWRITE_LOCAL_MODEL", "qwen3.8-27b-oq4e-mtp").strip()
    or "qwen3.8-27b-oq4e-mtp"
)
_CONTEXT_MESSAGES_N = _bounded_int(
    os.environ.get("BDH_CONTEXT_MESSAGES_N", "6"), 6, maximum=20
)
_CONTEXT_MSG_MAX_CHARS = _bounded_int(
    os.environ.get("BDH_CONTEXT_MSG_MAX_CHARS", "200"), 200, maximum=1000
)
# Size of the private background context injected into a turn. The bridge
# sends it to BDH with every automatic retrieval so the Harness shares that
# room across the ranked notes, instead of returning a larger context that
# would then be cut here mid-note.
_CONTEXT_BUDGET_CHARS = _bounded_int(
    os.environ.get("BDH_CONTEXT_BUDGET_CHARS", "4000"), 4000, minimum=500, maximum=32000
)
# Max number of search/query variants accepted from an LLM rewrite. Extras are
# dropped; duplicates/empty strings are filtered out. This keeps the bridge
# provider-agnostic regardless of how an LLM names the array.
_REWRITE_MAX_VARIANTS = _bounded_int(
    os.environ.get("BDH_REWRITE_MAX_VARIANTS", "10"), 10, maximum=10
)

# Default rewrite prompt. Can be overridden via BDH_REWRITE_PROMPT_FILE.
_DEFAULT_REWRITE_SYSTEM_PROMPT = (
    "You are a query router for a personal knowledge graph.\n"
    "The graph stores: concepts, decisions, architecture choices, "
    "project context, lessons learned, strategies, and factual "
    "knowledge about the user's projects and workflow. It does NOT "
    "store operational commands, system diagnostics, or transient "
    "task status.\n"
    "Given the current user message and recent conversation context, decide:\n"
    "1. Does this message require knowledge retrieval from the graph?\n"
    "2. Does this interaction contain a durable knowledge candidate worth storing?\n"
    "3. If retrieval is useful, rewrite the query as a clear, search-friendly "
    "query preserving the user's language and intent.\n"
    "4. If the message covers multiple genuinely independent topics, generate "
    "at most three retrieval sub-queries.\n"
    "5. Use context only to resolve references and omitted subjects. Never "
    "invent facts, decisions, entities, or conclusions.\n"
    "6. `search_query` is retrieval-only and may use concise English/technical "
    "keywords when that improves recall; `query` remains the canonical "
    "user-language intent for storage.\n"
    "Few-shot examples for routing calibration. Apply the same principles, not literal keyword matching.\n\n"
    "Example 1 — operational noise:\n"
    'User message: "ok committa e pusha il fix"\n'
    "Output:\n"
    '{"schema_version":2,"should_retrieve":false,"store_candidate":false,"query":"ok committa e pusha il fix","search_query":"","sub_queries":[],"knowledge_types":[],"confidence":0.95}\n\n'
    "Example 2 — operational acknowledgement:\n"
    'User message: "come andiamo?"\n'
    "Output:\n"
    '{"schema_version":2,"should_retrieve":false,"store_candidate":false,"query":"come andiamo?","search_query":"","sub_queries":[],"knowledge_types":[],"confidence":0.9}\n\n'
    "Example 3 — knowledge question:\n"
    'User message: "Come funziona l\'apprendimento Hebbiano?"\n'
    "Output:\n"
    "{\"schema_version\":2,\"should_retrieve\":true,\"store_candidate\":false,\"query\":\"Come funziona l'apprendimento Hebbiano?\",\"search_query\":\"Hebbian learning mechanism\",\"sub_queries\":[],\"knowledge_types\":[\"concepts\"],\"confidence\":0.95}\n\n"
    "Example 4 — architecture question:\n"
    'User message: "Qual è la differenza tra il read path e il write path del bridge?"\n'
    "Output:\n"
    '{"schema_version":2,"should_retrieve":true,"store_candidate":false,"query":"Differenza tra read path e write path del bridge","search_query":"BDH bridge read path vs write path","sub_queries":[],"knowledge_types":["architecture"],"confidence":0.95}\n\n'
    "Example 5 — durable decision:\n"
    'User message: "La scelta è usare il vault come substrato del grafo e Chroma solo come indice di embedding."\n'
    "Output:\n"
    '{"schema_version":2,"should_retrieve":false,"store_candidate":true,"query":"La scelta è usare il vault come substrato del grafo e Chroma solo come indice di embedding.","search_query":"","sub_queries":[],"knowledge_types":["architecture choices","decisions"],"confidence":0.95}\n\n'
    "Example 6 — durable proposal:\n"
    'User message: "Aggiungiamo query classification e routing per non inquinare il vault."\n'
    "Output:\n"
    '{"schema_version":2,"should_retrieve":false,"store_candidate":true,"query":"Aggiungere query classification e routing per prevenire la contaminazione del vault","search_query":"","sub_queries":[],"knowledge_types":["architecture choices","strategies"],"confidence":0.9}\n\n'
    "Example 7 — project status retrieval:\n"
    'User message: "Come avevamo risolto il problema del gateway BDH?"\n'
    "Output:\n"
    '{"schema_version":2,"should_retrieve":true,"store_candidate":false,"query":"Come avevamo risolto il problema del gateway BDH?","search_query":"BDH gateway problem solution fix","sub_queries":[],"knowledge_types":["lessons learned","decisions"],"confidence":0.95}\n\n'
    "Example 8 — unrelated external link:\n"
    'User message: "Cosa ne pensi di questo? https://example.com/article"\n'
    "Output:\n"
    '{"schema_version":2,"should_retrieve":false,"store_candidate":false,"query":"Cosa ne pensi di questo? https://example.com/article","search_query":"","sub_queries":[],"knowledge_types":[],"confidence":0.8}\n\n'
    "Important calibration rule: `should_retrieve` and `store_candidate` are independent. A question normally retrieves but is not itself a durable candidate. A durable decision or proposal may be stored without retrieving first. Operational commands, acknowledgements, status checks, and transient UI/task actions are neither. Never turn a short operational message into a knowledge query merely because recent context is technical.\n"
    "Reply as JSON only:\n"
    '{"schema_version": 2, "should_retrieve": true|false, "store_candidate": true|false, "query": "...", "search_query": "...", "sub_queries": ["..."], "knowledge_types": [], "confidence": 0.0}'
)


def _normalize_knowledge_types(value):
    """Keep a small, non-authoritative list of knowledge labels for telemetry."""
    if not isinstance(value, (list, tuple)):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()][:4]


def _normalize_confidence(value):
    """Return a bounded numeric confidence, or None when it is not trustworthy."""
    if isinstance(value, bool):
        return None
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        return None
    if not 0.0 <= confidence <= 1.0:
        return None
    return confidence


def _normalize_query_variants(result, user_message, max_variants=_REWRITE_MAX_VARIANTS):
    """Normalize optional provider-specific variant fields into a clean list.

    Some rewrite providers return `search_queries` or `query_variants` instead
    of (or alongside) the legacy `search_query` and `sub_queries` fields. This
    function coalesces all of them into a provider-neutral list of non-empty,
    deduplicated, bounded variant strings.

    Behavior:
      - If `search_query` is present and non-empty, it is treated as the
        first variant (legacy behavior preserved).
      - `search_queries` and `query_variants` arrays are appended if they are
        iterable strings.
      - `sub_queries` are appended as before.
      - Empty/whitespace-only strings, non-string entries, and duplicates are
        removed.
      - The list is truncated to `max_variants`.
      - The original `query` field is NEVER modified so the write path can keep
        using the user's real intent.

    Returns a dict with the same keys as the input plus normalized
    `search_query` (first variant) and `sub_queries` (remaining variants).
    On malformed input (e.g. `query` missing/empty, non-dict result), returns
    None so the caller falls back to the raw message.
    """
    if not isinstance(result, dict):
        return None

    # v2 separates retrieval from storage. Keep accepting v1 output so a
    # provider/model update cannot break the bridge during a rolling change.
    is_v2 = (
        result.get("schema_version") == 2
        or "should_retrieve" in result
        or "store_candidate" in result
    )
    if is_v2:
        if result.get("schema_version") != 2:
            return None
        should_retrieve = result.get("should_retrieve")
        store_candidate = result.get("store_candidate")
        if not isinstance(should_retrieve, bool) or not isinstance(store_candidate, bool):
            return None
    else:
        should_retrieve = result.get("should_query", True)
        if not isinstance(should_retrieve, bool):
            return None
        # v1 coupled both decisions. Preserve that behavior only for legacy
        # payloads; new v2 payloads must choose independently.
        store_candidate = should_retrieve

    raw_query = result.get("query", "")
    if raw_query is None and not (should_retrieve or store_candidate):
        raw_query = ""
    if not isinstance(raw_query, str):
        return None
    original_query = raw_query.strip()
    if not original_query and (should_retrieve or store_candidate):
        return None
    if not original_query:
        original_query = user_message.strip() if isinstance(user_message, str) else ""

    if not should_retrieve:
        if not is_v2:
            # Preserve the exact v1 rejection shape for older callers.
            return {
                "should_query": False,
                "query": original_query,
                "search_query": original_query,
                "sub_queries": [],
            }
        return {
            "schema_version": 2,
            "should_retrieve": False,
            "store_candidate": store_candidate,
            "should_query": False,
            "query": original_query,
            "search_query": "",
            "sub_queries": [],
            "knowledge_types": _normalize_knowledge_types(result.get("knowledge_types")),
            "confidence": _normalize_confidence(result.get("confidence")),
        }

    variants = []

    # Legacy single-string field must keep working exactly as before.
    legacy_search_query = result.get("search_query", "").strip()
    if legacy_search_query:
        variants.append(legacy_search_query)

    # Provider-specific arrays — accept either naming convention.
    for key in ("search_queries", "query_variants"):
        raw = result.get(key)
        if not isinstance(raw, (list, tuple)):
            continue
        for item in raw:
            if isinstance(item, str):
                item = item.strip()
                if item:
                    variants.append(item)

    # Legacy sub_queries already existed; keep them in the same stream.
    raw_subs = result.get("sub_queries", [])
    if isinstance(raw_subs, (list, tuple)):
        for item in raw_subs:
            if isinstance(item, str):
                item = item.strip()
                if item:
                    variants.append(item)

    # Deduplicate while preserving order, then bound the count.
    seen = set()
    deduped = []
    for v in variants:
        folded = v.casefold()
        if folded not in seen:
            seen.add(folded)
            deduped.append(v)
    # v2 deliberately caps the model at three alternatives. Legacy payloads
    # retain the previous configurable limit during the migration window.
    variant_limit = max(int(max_variants), 1)
    if is_v2:
        variant_limit = min(variant_limit, 3)
    if len(deduped) > variant_limit:
        logger.debug(
            f"[bdh-bridge] variants truncated from {len(deduped)} to {variant_limit}"
        )
        deduped = deduped[:variant_limit]

    search_query = deduped[0] if deduped else original_query
    sub_queries = deduped[1:] if len(deduped) > 1 else []

    return {
        "schema_version": 2 if is_v2 else 1,
        "should_retrieve": should_retrieve,
        "store_candidate": store_candidate,
        # Keep the v1 alias in normalized output for callers/tests that have
        # not migrated yet. New code must use should_retrieve explicitly.
        "should_query": should_retrieve,
        "query": original_query,
        "search_query": search_query,
        "sub_queries": sub_queries,
        "knowledge_types": _normalize_knowledge_types(result.get("knowledge_types")),
        "confidence": _normalize_confidence(result.get("confidence")),
    }


def _load_rewrite_system_prompt():
    """Load the rewrite system prompt.

    Returns the prompt from BDH_REWRITE_PROMPT_FILE if it exists and is
    non-empty; otherwise returns the embedded default. This keeps the bridge
    agnostic: a user can adapt the prompt to their language/vault without
    forking the code.
    """
    if _REWRITE_PROMPT_FILE:
        path = Path(_REWRITE_PROMPT_FILE).expanduser()
        try:
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError as e:
            logger.warning(f"[bdh-bridge] could not read custom prompt file {path}: {e} — using default")
    return _DEFAULT_REWRITE_SYSTEM_PROMPT


_REWRITE_SYSTEM_PROMPT = _load_rewrite_system_prompt()


def _current_rewrite_api_key():
    """Resolve the rewrite credential at call time, not only at import time.

    The gateway is launched by launchd and plugin discovery/import order can
    precede the final .env load.  Reading the module-level value only once
    makes the bridge permanently believe rewrite is disabled for that process.
    Prefer the dedicated bridge credential, then the shared Ollama credential,
    while retaining the import-time value for backwards compatibility/tests.
    """
    return (
        os.environ.get("BDH_REWRITE_API_KEY", "").strip()
        or os.environ.get("OLLAMA_API_KEY", "").strip()
        or _REWRITE_API_KEY.strip()
    )


def _nous_key_from_bdh_env() -> str:
    """Read NOUS_API_KEY from the BDH project .env (BDH-scoped credential).

    The bridge lives inside the Hermes gateway process, which does not load
    the BDH project's .env. Read it explicitly so BDH-* components use their
    own dedicated Nous key instead of Hermes' shared OAuth credential.
    """
    for candidate in (
        Path(__file__).resolve().parent.parent / "bdh-graph-harness" / ".env",
        Path(__file__).resolve().parent / ".env",
    ):
        try:
            if not candidate.is_file():
                continue
            for line in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("NOUS_API_KEY="):
                    value = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if value:
                        return value
        except OSError:
            continue
    return ""


def _current_nous_rewrite_credentials():
    """Resolve Nous Portal credentials through Hermes' runtime auth resolver."""
    explicit_key = (
        _nous_key_from_bdh_env()
        or os.environ.get("NOUS_API_KEY", "").strip()
        or os.environ.get("NOUS_AGENT_KEY", "").strip()
        or os.environ.get("NOUS_ACCESS_TOKEN", "").strip()
    )
    if explicit_key:
        return explicit_key, _REWRITE_NOUS_URL
    try:
        from hermes_cli.auth import resolve_nous_runtime_credentials

        credentials = resolve_nous_runtime_credentials(
            timeout_seconds=min(float(_REWRITE_TIMEOUT), 15.0),
            force_refresh=False,
        )
        api_key = str(credentials.get("api_key") or "").strip()
        base_url = str(credentials.get("base_url") or _REWRITE_NOUS_URL).strip().rstrip("/")
        return api_key, base_url
    except Exception as exc:
        logger.debug("[bdh-bridge] Nous rewrite credentials unavailable: %s", exc)
        return "", _REWRITE_NOUS_URL


def _rewrite_provider_candidates():
    """Return the ordered rewrite providers: Ollama, Nous, OpenRouter, oMLX."""
    nous_key, nous_url = _current_nous_rewrite_credentials()
    return [
        {
            "provider": "ollama-cloud",
            "url": _REWRITE_API_URL,
            "model": _REWRITE_MODEL,
            "api_key": _current_rewrite_api_key(),
        },
        {
            "provider": "nous",
            "url": nous_url or _REWRITE_NOUS_URL,
            "model": _REWRITE_NOUS_MODEL,
            "api_key": nous_key,
        },
        {
            "provider": "openrouter",
            "url": _REWRITE_OPENROUTER_URL,
            "model": _REWRITE_OPENROUTER_MODEL,
            "api_key": os.environ.get("OPENROUTER_API_KEY", "").strip(),
        },
        {
            "provider": "omlx",
            "url": _REWRITE_LOCAL_URL,
            "model": _REWRITE_LOCAL_MODEL,
            "api_key": "",
        },
    ]


def _is_rewrite_provider_local(provider):
    """Return whether a rewrite provider is local and needs no API key."""
    return provider == "omlx"


def _is_rewrite_provider_openai_compatible(provider):
    """Return whether the provider uses the OpenAI-compatible JSON contract."""
    return provider in {"nous", "openrouter", "omlx"}


def _rewrite_provider_supports_response_format(provider):
    """Return whether the provider advertises OpenAI JSON response mode."""
    return provider in {"openrouter", "omlx"}


def _is_prompt_blacklisted(message):
    """Return True when a prompt is operational/meta text excluded from BDH.

    The blacklist is intentionally file-backed so it can be edited without a
    code change or restart. Empty lines and lines beginning with ``#`` are
    ignored. Entries are case-insensitive literal substrings by default;
    entries prefixed with ``re:`` are treated as regular expressions.
    """
    if not isinstance(message, str) or not message.strip():
        return False
    try:
        lines = _PROMPT_BLACKLIST_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False

    text = message.casefold()
    for raw_line in lines:
        entry = raw_line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.casefold().startswith("re:"):
            try:
                if re.search(entry[3:], message, flags=re.IGNORECASE | re.DOTALL):
                    return True
            except re.error:
                logger.warning("[bdh-bridge] invalid blacklist regex ignored: %s", entry)
        elif entry.casefold() in text:
            return True
    return False


def _is_cron_source(kwargs):
    """A cron marker in either hook carrier vetoes implicit BDH access."""
    return any(
        str(carrier.get(field, "")).strip().casefold() == "cron"
        for carrier in (kwargs, kwargs.get("metadata")) if isinstance(carrier, dict)
        for field in ("platform", "source")
    )


def _cron_has_bdh_opt_in(message):
    """Allow BDH for a cron only when its own prompt opts in explicitly."""
    return isinstance(message, str) and BDH_CRON_OPT_IN_MARKER in message


def _turn_key(kwargs):
    """Return the stable key shared by tool and output hooks for this turn."""
    return kwargs.get("session_id") or kwargs.get("task_id")


def _profile_scoped_vault_id():
    """Read the generic vault override from the active Hermes profile scope.

    Hermes multiplexing keeps profile ``.env`` values in a ContextVar instead of
    merging them into ``os.environ``. Prefer that scoped resolver so a secondary
    profile cannot inherit the launch profile's BDH routing. The environment
    fallback remains for standalone bridge use outside Hermes.
    """
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        return os.environ.get("BDH_VAULT_ID", "").strip() or None
    value = get_secret("BDH_VAULT_ID", "")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _resolve_vault_id(explicit=None):
    """Resolve an explicit vault, then the active profile override, else BDH default."""
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return _profile_scoped_vault_id()


_SCOPE_ID_FIELDS = (
    ("bdh_scope_id", "scope"),
    ("project_id", "project"),
    ("client_id", "client"),
    ("workspace_id", "workspace"),
)
_SCOPE_REQUIRED_FIELDS = ("bdh_scope_required", "scope_required", "client_scoped")
_SCOPE_MAP_UNSET = object()


def _scope_text(value):
    """Return a non-empty structured scope value without coercing arbitrary data."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def _hook_value(kwargs, key):
    """Read a structured hook field, allowing metadata as an additive carrier."""
    value = _scope_text(kwargs.get(key))
    if value is not None:
        return value
    metadata = kwargs.get("metadata")
    if isinstance(metadata, dict):
        return _scope_text(metadata.get(key))
    return None


def _hook_flag(kwargs, keys):
    """Read an explicit boolean scope flag; invalid values fail closed upstream."""
    metadata = kwargs.get("metadata") if isinstance(kwargs.get("metadata"), dict) else {}
    for key in keys:
        value = kwargs.get(key, metadata.get(key))
        if isinstance(value, bool):
            if value:
                return True
        elif isinstance(value, str) and value.strip().casefold() in {"1", "true", "yes", "on"}:
            return True
    return False


class _VaultScopeMap(dict):
    """Normalized scope map plus keys whose configured destination was invalid."""

    def __init__(self):
        super().__init__()
        self.invalid_keys = set()


def _load_scope_map():
    """Load the optional identity-to-vault map from JSON env or JSON file.

    Keys are operator-defined structured identities, for example
    ``project:gastrocentrale`` or ``platform:discord|sender:client-a``. The
    map contains no credentials and is deliberately reloaded for each hook so
    operators can rotate routing without restarting Hermes.
    """
    sources = []
    map_file = os.environ.get("BDH_VAULT_SCOPE_MAP_FILE", "").strip()
    if map_file:
        try:
            sources.append(json.loads(Path(map_file).expanduser().read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError, RuntimeError):
            logger.warning("[bdh-bridge] invalid BDH_VAULT_SCOPE_MAP_FILE — scoped routing disabled")
            return None
    map_json = os.environ.get("BDH_VAULT_SCOPE_MAP_JSON", "").strip()
    if map_json:
        try:
            sources.append(json.loads(map_json))
        except (ValueError, TypeError, RecursionError):
            logger.warning("[bdh-bridge] invalid BDH_VAULT_SCOPE_MAP_JSON — scoped routing disabled")
            return None
    if not sources:
        return _VaultScopeMap()

    result = _VaultScopeMap()
    for source in sources:
        if not isinstance(source, dict):
            logger.warning("[bdh-bridge] vault scope map must be a JSON object — scoped routing disabled")
            return None
        for raw_key, raw_vault in source.items():
            key = _scope_text(raw_key)
            vault_id = _scope_text(raw_vault)
            if key is None or vault_id is None:
                logger.warning("[bdh-bridge] empty vault scope map entry ignored")
                if key is not None:
                    result.invalid_keys.add(key.casefold())
                continue
            normalized_key = key.casefold()
            previous = result.get(normalized_key)
            if previous is not None and previous != vault_id:
                logger.warning("[bdh-bridge] conflicting vault scope map entries — scoped routing disabled")
                return None
            result[normalized_key] = vault_id
    return result


def _scope_candidates(kwargs):
    """Return explicit scope keys and stable hook identity keys."""
    explicit = []
    for field, prefix in _SCOPE_ID_FIELDS:
        value = _hook_value(kwargs, field)
        if value:
            candidate = f"{prefix}:{value}"
            if candidate.casefold() not in {item.casefold() for item in explicit}:
                explicit.append(candidate)

    identity = []
    platform = _scope_text(kwargs.get("platform"))
    sender_id = _scope_text(kwargs.get("sender_id"))
    chat_id = _scope_text(kwargs.get("chat_id"))
    thread_id = _scope_text(kwargs.get("thread_id"))
    if platform and sender_id:
        identity.append(f"platform:{platform}|sender:{sender_id}")
    if platform and chat_id:
        identity.append(f"platform:{platform}|chat:{chat_id}")
    if platform and chat_id and thread_id:
        identity.append(f"platform:{platform}|chat:{chat_id}|thread:{thread_id}")
    return explicit, identity


def _scope_map_match(scope_map, candidates, allow_unprefixed=False):
    """Return matching ``(vault_id, key)`` pairs from a normalized scope map."""
    matches = []
    for candidate in candidates:
        lookup_keys = [candidate]
        if allow_unprefixed and ":" in candidate:
            lookup_keys.append(candidate.split(":", 1)[1])
        for lookup_key in lookup_keys:
            vault_id = scope_map.get(lookup_key.casefold())
            if vault_id:
                matches.append((vault_id, candidate))
                break
    return matches


def _scope_map_has_invalid_match(scope_map, candidates, allow_unprefixed=False):
    invalid_keys = getattr(scope_map, "invalid_keys", set())
    for candidate in candidates:
        lookup_keys = [candidate]
        if allow_unprefixed and ":" in candidate:
            lookup_keys.append(candidate.split(":", 1)[1])
        for lookup_key in lookup_keys:
            normalized_key = lookup_key.casefold()
            if normalized_key in invalid_keys:
                return True
            if scope_map is not None and normalized_key in scope_map:
                break
    return False


_VAULT_RESOLVER_FIELDS = (
    "session_id",
    "task_id",
    "turn_id",
    "platform",
    "sender_id",
    "parent_session_id",
    "is_first_turn",
    "project_id",
    "client_id",
    "workspace_id",
    "bdh_scope_id",
    "chat_id",
    "thread_id",
)
_VAULT_RESOLVER_METADATA_FIELDS = frozenset(field for field, _prefix in _SCOPE_ID_FIELDS)
_VAULT_RESOLVER_IDENTITY_FIELDS = frozenset(("platform", "sender_id", "chat_id", "thread_id"))
_VAULT_RESOLVER_BINDING_FIELDS = (
    "session_id",
    "platform",
    "sender_id",
    "parent_session_id",
    "project_id",
    "client_id",
    "workspace_id",
    "bdh_scope_id",
    "chat_id",
    "thread_id",
)


def _profile_scoped_vault_resolver_spec():
    """Read the optional resolver spec from the active Hermes profile scope."""
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        value = os.environ.get("BDH_VAULT_RESOLVER")
    else:
        value = get_secret("BDH_VAULT_RESOLVER", "")
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return value


def _synthesis_profile_stamp():
    """Compare Hermes profile identities without recording paths or credentials."""
    try:
        from agent.secret_scope import current_secret_scope_home
        home = current_secret_scope_home()
        if home:
            return hashlib.sha256(os.fsencode(Path(home).resolve())).hexdigest()
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        pass  # Older Hermes or no reliable profile identity.
    return None


def _scope_map_configured():
    # An empty object or unreadable file must not enable single-vault writes.
    return bool(os.environ.get("BDH_VAULT_SCOPE_MAP_FILE", "").strip()
                or os.environ.get("BDH_VAULT_SCOPE_MAP_JSON", "").strip())


def _vault_resolver_input(kwargs):
    """Build the resolver's allowlisted, message-free hook context."""
    context = {}
    for field in _VAULT_RESOLVER_FIELDS:
        if field in _VAULT_RESOLVER_METADATA_FIELDS:
            value = _hook_value(kwargs, field)
        elif field in _VAULT_RESOLVER_IDENTITY_FIELDS:
            value = _scope_text(kwargs.get(field))
        else:
            value = kwargs.get(field)
            if isinstance(value, str):
                value = value.strip() or None
            elif not isinstance(value, (bool, int)):
                continue
        if value is None:
            continue
        context[field] = value
    context["operation"] = "scope"
    return context


def _vault_resolver_binding_context(context):
    """Keep stable scope identifiers for safe same-session abstention checks."""
    return {
        field: context[field]
        for field in _VAULT_RESOLVER_BINDING_FIELDS
        if field in context
    }


def _resolver_binding_matches(existing, current):
    """True when every scope signal on this turn agrees with its prior binding."""
    bound = existing.get("resolver_binding")
    if not isinstance(bound, dict) or not isinstance(current, dict):
        return False
    # Turn keys stringify IDs for compatibility. A lookup hit alone cannot
    # authorize a different typed session (e.g. 37 versus "37").
    if existing.get("command_client_id"):
        sid = current.get("session_id")
        if type(sid) is not type(bound.get("session_id")) or sid != bound.get("session_id"):
            return False
    return all(
        field == "session_id" or (field in bound and bound[field] == value)
        for field, value in current.items()
    )


def _vault_resolver_failure(reason):
    reason = " ".join(str(reason).split())[:300] or "resolver failed"
    logger.warning("[bdh-bridge] vault resolver failed closed: %s", reason)
    return {
        "vault_id": None,
        "scope_key": "resolver",
        "scoped": True,
        "error": reason,
    }


def _consult_vault_resolver(kwargs):
    """Consult the optional resolver once, without importing it when unset."""
    try:
        spec = _profile_scoped_vault_resolver_spec()
    except Exception as exc:
        return _vault_resolver_failure(
            f"resolver configuration unavailable ({type(exc).__name__})"
        )
    if spec is None:
        return None

    try:
        import importlib

        package_module = sys.modules.get(__package__) if __package__ else None
        if getattr(package_module, "__path__", None):
            module_name = f"{__package__}.vault_resolver_loader"
        else:
            module_name = "vault_resolver_loader"
        resolver_module = importlib.import_module(module_name)
        context = _vault_resolver_input(kwargs)
        resolver_binding = _vault_resolver_binding_context(context)
        result = resolver_module.invoke_vault_resolver(spec, context)
    except Exception as exc:
        return _vault_resolver_failure(exc)

    if result is None:
        return {"abstained": True, "resolver_binding": resolver_binding}
    if result.get("error") is not None:
        reason = result["error"]
        logger.warning("[bdh-bridge] vault resolver denied scope: %s", reason)
        return {
            "vault_id": None,
            "scope_key": "resolver",
            "scoped": True,
            "error": reason,
        }
    return {
        "vault_id": result["vault_id"],
        "scope_key": "resolver",
        "scoped": True,
        "error": None,
        "resolver_binding": resolver_binding,
    }


def _scope_map_entry_failure():
    """Block a resolver fallback when its current scope has a malformed map entry."""
    try:
        spec = _profile_scoped_vault_resolver_spec()
    except Exception as exc:
        return _vault_resolver_failure(
            f"resolver configuration unavailable ({type(exc).__name__})"
        )
    if spec is None:
        return None
    logger.warning("[bdh-bridge] malformed vault scope map entry — resolver not consulted")
    return {
        "vault_id": None,
        "scope_key": None,
        "scoped": True,
        "error": "vault scope map entry is invalid",
    }


def _resolve_scope_with_resolver(kwargs, fallback_error=None):
    """Use a resolver decision or continue with the existing built-in outcome."""
    if kwargs.get("_bdh_command_scope") and fallback_error is not None:
        return fallback_error
    resolution = _consult_vault_resolver(kwargs)
    if resolution is None:
        if fallback_error is not None:
            return fallback_error
        return {
            "vault_id": _resolve_vault_id(),
            "scope_key": None,
            "scoped": False,
            "error": None,
        }
    if resolution.get("abstained"):
        abstention = {
            "resolver_abstained": True,
            "resolver_binding": resolution.get("resolver_binding"),
        }
        if fallback_error is not None:
            return {**fallback_error, **abstention}
        fallback = {
            "vault_id": _resolve_vault_id(),
            "scope_key": None,
            "scoped": False,
            "error": None,
        }
        return {**fallback, **abstention}
    return resolution


def _resolve_hook_scope(kwargs, *, scope_map_override=_SCOPE_MAP_UNSET):
    """Resolve hook scope with explicit, deterministic, fail-closed semantics."""
    # A directly supplied vault remains the highest-precedence compatibility
    # contract used by explicit callers and existing single-vault integrations.
    for key in ("vault_id", "bdh_vault_id"):
        value = _scope_text(kwargs.get(key))
        if value:
            return {"vault_id": value, "scope_key": key, "scoped": True, "error": None}
    metadata = kwargs.get("metadata")
    if isinstance(metadata, dict):
        for key in ("vault_id", "bdh_vault_id"):
            value = _scope_text(metadata.get(key))
            if value:
                return {"vault_id": value, "scope_key": key, "scoped": True, "error": None}

    explicit, identity = _scope_candidates(kwargs)
    scope_required = _hook_flag(kwargs, _SCOPE_REQUIRED_FIELDS)
    scope_map = (
        _load_scope_map()
        if scope_map_override is _SCOPE_MAP_UNSET
        else scope_map_override
    )

    if explicit:
        if _scope_map_has_invalid_match(scope_map, explicit, allow_unprefixed=True):
            invalid_map_error = _scope_map_entry_failure()
            if invalid_map_error is not None:
                return invalid_map_error
        if not scope_map:
            if _scope_map_has_invalid_match(scope_map, identity):
                invalid_map_error = _scope_map_entry_failure()
                if invalid_map_error is not None:
                    return invalid_map_error
            error = {
                "vault_id": None,
                "scope_key": None,
                "scoped": True,
                "error": "explicit client/project scope is not configured",
            }
            if scope_map is None:
                return error
            return _resolve_scope_with_resolver(kwargs, error)
        matches = _scope_map_match(scope_map, explicit, allow_unprefixed=True)
        # Every explicit identity must resolve. Partial resolution is unsafe:
        # it can look successful while silently selecting the wrong client.
        if len(matches) < len(explicit):
            identity_matches = _scope_map_match(scope_map, identity)
            if matches or identity_matches:
                return {
                    "vault_id": None,
                    "scope_key": None,
                    "scoped": True,
                    "error": "explicit client/project scope is partially mapped or conflicts with a mapped identity",
                }
            if _scope_map_has_invalid_match(scope_map, identity):
                invalid_map_error = _scope_map_entry_failure()
                if invalid_map_error is not None:
                    return invalid_map_error
            error = {
                "vault_id": None,
                "scope_key": None,
                "scoped": True,
                "error": "explicit client/project scope is not configured",
            }
            return _resolve_scope_with_resolver(kwargs, error)
        vaults = {vault for vault, _ in matches}
        if len(vaults) != 1:
            return {
                "vault_id": None,
                "scope_key": None,
                "scoped": True,
                "error": "explicit client/project scope is ambiguous",
            }
        vault_id = next(iter(vaults))
        return {"vault_id": vault_id, "scope_key": matches[0][1], "scoped": True, "error": None}

    if scope_map is None:
        # A broken/conflicting map is not an unmapped scope: the extension must
        # not choose through a contradictory routing configuration. Keep the
        # historical fallback unchanged when no resolver is configured.
        try:
            resolver_spec = _profile_scoped_vault_resolver_spec()
        except Exception as exc:
            return _vault_resolver_failure(
                f"resolver configuration unavailable ({type(exc).__name__})"
            )
        if resolver_spec is not None:
            return {
                "vault_id": None,
                "scope_key": None,
                "scoped": True,
                "error": "vault scope map is invalid",
            }
        if scope_required:
            return {
                "vault_id": None,
                "scope_key": None,
                "scoped": True,
                "error": "required client/project scope is missing or unmapped",
            }
        return {"vault_id": _resolve_vault_id(), "scope_key": None, "scoped": False, "error": None}

    if _scope_map_has_invalid_match(scope_map, identity):
        invalid_map_error = _scope_map_entry_failure()
        if invalid_map_error is not None:
            return invalid_map_error

    if scope_map:
        matches = _scope_map_match(scope_map, identity)
        vaults = {vault for vault, _ in matches}
        if len(vaults) > 1:
            return {
                "vault_id": None,
                "scope_key": None,
                "scoped": True,
                "error": "client identity maps to multiple vaults",
            }
        if len(vaults) == 1:
            vault_id = next(iter(vaults))
            return {"vault_id": vault_id, "scope_key": matches[0][1], "scoped": True, "error": None}

    if scope_required:
        error = {
            "vault_id": None,
            "scope_key": None,
            "scoped": True,
            "error": "required client/project scope is missing or unmapped",
        }
        return _resolve_scope_with_resolver(kwargs, error)
    return _resolve_scope_with_resolver(kwargs)


def _client_command_error(reason):
    logger.warning("[bdh-bridge] client command scope rejected: %s", reason)
    return {
        "vault_id": None,
        "scope_key": "client_command",
        "scoped": True,
        "error": reason,
    }


def _command_binding_context(kwargs, client_id, vault_id):
    """Capture the same stable fields we will compare on every follow-up."""
    metadata = kwargs.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    context = {"client_id": client_id.casefold()}
    for field in (*_VAULT_RESOLVER_BINDING_FIELDS, "vault_id", "bdh_vault_id"):
        for source in (kwargs, metadata):
            value = source.get(field)
            if value is None:
                continue
            if isinstance(value, str):
                if value != value.strip():
                    return None
                if not value:
                    continue
                # Only the client key is case-insensitive. Parent and sender
                # IDs are opaque and must not alias on a case-only change.
                if field == "client_id":
                    value = value.casefold()
            elif field not in ("session_id", "parent_session_id") or type(value) is not int:
                return None
            if field in ("vault_id", "bdh_vault_id"):
                if value != vault_id:
                    return None
                continue
            if field in context and context[field] != value:
                return None
            context[field] = value
    return context


def _resolve_client_command_scope(kwargs, client_id, *, binding=None):
    """Resolve a client command through the static map and live vault registry only."""
    scope_kwargs = dict(kwargs)
    scope_kwargs["client_id"] = client_id
    scope_kwargs["_bdh_command_scope"] = True

    scope_map = _load_scope_map()
    if scope_map is None:
        return scope_kwargs, _client_command_error("client scope map is invalid")

    client_candidate = f"client:{client_id}"
    explicit, _ = _scope_candidates(scope_kwargs)
    if _scope_map_has_invalid_match(
        scope_map, explicit, allow_unprefixed=True
    ):
        return scope_kwargs, _client_command_error("explicit scope mapping is invalid")
    matches = _scope_map_match(
        scope_map, [client_candidate], allow_unprefixed=True
    )
    if len(matches) != 1:
        return scope_kwargs, _client_command_error("client selector is unknown or unmapped")
    mapped_vault_id = matches[0][0]

    context = _command_binding_context(kwargs, client_id, mapped_vault_id)
    if context is None:
        return scope_kwargs, _client_command_error("conflicting client command scope fields")
    for field in _VAULT_RESOLVER_IDENTITY_FIELDS:
        value = _hook_value(kwargs, field)
        if value:
            scope_kwargs[field] = value

    # The command selector must not be bypassed by a direct-vault short circuit;
    # compare direct fields above, then validate all structured scope fields.
    scope_kwargs.pop("vault_id", None)
    scope_kwargs.pop("bdh_vault_id", None)
    metadata = scope_kwargs.get("metadata")
    if isinstance(metadata, dict):
        metadata = dict(metadata)
        metadata.pop("vault_id", None)
        metadata.pop("bdh_vault_id", None)
        scope_kwargs["metadata"] = metadata

    resolution = _resolve_hook_scope(scope_kwargs, scope_map_override=scope_map)
    if resolution.get("error") or resolution.get("vault_id") != mapped_vault_id:
        return scope_kwargs, resolution if resolution.get("error") else _client_command_error(
            "client command conflicts with another mapped scope"
        )

    _, identities = _scope_candidates(scope_kwargs)
    identity_matches = _scope_map_match(scope_map, identities)
    identity_vaults = {vault_id for vault_id, _ in identity_matches}
    if (
        _scope_map_has_invalid_match(scope_map, identities)
        or len(identity_vaults) > 1
        or (identity_vaults and identity_vaults != {mapped_vault_id})
    ):
        return scope_kwargs, _client_command_error(
            "client command conflicts with the mapped platform identity"
        )

    resolution = {**resolution, "command_client_id": client_id, "resolver_binding": context}
    # Reject known conflicts locally, then validate the live registry on
    # every turn. Recheck the snapshot when publishing the turn state.
    if binding is not None:
        with _bdh_state_lock:
            if (_session_scope_bindings.get(str(kwargs.get("session_id"))) is not binding
                    or mapped_vault_id != binding["vault_id"]
                    or (binding.get("command_client_id") and not _resolver_binding_matches(binding, context))):
                return scope_kwargs, _client_command_error("bound client scope changed")

    registry_ids = _bdh_vault_registry_ids()
    if registry_ids is None:
        return scope_kwargs, _client_command_error("BDH vault registry is unavailable or invalid")
    if mapped_vault_id not in registry_ids:
        return scope_kwargs, _client_command_error("mapped vault is not registered in BDH")
    return scope_kwargs, resolution


def _bdh_vault_registry_ids():
    """Return the live configured vault IDs, or ``None`` if the registry is unusable."""
    try:
        result = _bdh_request("/api/vaults", timeout=2, retries=1)
    except Exception as exc:
        logger.warning(
            "[bdh-bridge] client selector registry check failed: %s",
            type(exc).__name__,
        )
        return None
    if (not isinstance(result, dict) or result.get("error") or result.get("errors")
            or result.get("ok", True) is not True or result.get("success", True) is not True
            or not isinstance(result.get("vaults"), list)):
        logger.warning("[bdh-bridge] client selector registry response is invalid")
        return None
    ids = set()
    for entry in result["vaults"]:
        vault_id = entry.get("id") if isinstance(entry, dict) else None
        if not vault_id or vault_id != _scope_text(vault_id) or vault_id in ids:
            logger.warning("[bdh-bridge] client selector registry response is invalid")
            return None
        ids.add(vault_id)
    return ids


def _bind_session_scope_locked(kwargs, resolution, *, expected_binding=None):
    """Bind scope under the same lock as turn publication, after external I/O."""
    session_id = kwargs.get("session_id")
    if session_id:
        session_id = str(session_id)
        existing = _session_scope_bindings.get(session_id)
        # A missing snapshot matters too: an overlapping ordinary turn
        # must not acquire client authority it never validated.
        if existing is not expected_binding and (
            expected_binding is not None or resolution.get("command_client_id")
            or (existing and existing.get("command_client_id"))
        ):
            return _client_command_error("client binding changed during resolution")
        if existing:
            if resolution.get("error") and not resolution.get("resolver_abstained"):
                return resolution
            command_id = existing.get("command_client_id")
            if command_id:
                if not resolution.get("command_client_id"):
                    return _client_command_error("client binding requires a validated command scope")
                current = _command_binding_context(kwargs, command_id, existing["vault_id"])
                if not _resolver_binding_matches(existing, current):
                    return _client_command_error("session has a new unresolved scope")
                resolution = {**resolution, "command_client_id": command_id}
            if resolution.get("resolver_abstained"):
                explicit, identity = _scope_candidates(kwargs)
                if existing.get("resolver_binding") is not None:
                    matches = _resolver_binding_matches(
                        existing, resolution.get("resolver_binding")
                    )
                elif explicit or identity:
                    matches = existing.get("scope_key") in explicit + identity
                else:
                    matches = True
                if not matches:
                    return {
                        **resolution,
                        "vault_id": None,
                        "scoped": True,
                        "error": "session has a new unresolved scope",
                    }
                return {
                    **resolution,
                    "vault_id": existing["vault_id"],
                    "scope_key": existing["scope_key"],
                    "scoped": True,
                    "error": None,
                }
            if resolution.get("error"):
                return resolution
            if resolution.get("vault_id") not in (None, existing["vault_id"]):
                return {
                    **resolution,
                    "vault_id": None,
                    "scoped": True,
                    "error": "session scope changed to a different vault",
                }
            if resolution.get("command_client_id") and not command_id:
                _session_scope_bindings[session_id] = {
                    **existing, "command_client_id": resolution["command_client_id"],
                    "resolver_binding": resolution["resolver_binding"],
                }
            return {
                **resolution,
                "vault_id": existing["vault_id"],
                "scope_key": existing["scope_key"],
                "scoped": True,
                "error": None,
            }
        if resolution.get("error"):
            return resolution
        if resolution.get("scoped"):
            binding_context = resolution.get("resolver_binding")
            if binding_context is None:
                binding_context = _vault_resolver_binding_context(
                    _vault_resolver_input(kwargs)
                )
            _session_scope_bindings[session_id] = {
                "vault_id": resolution.get("vault_id"),
                "scope_key": resolution.get("scope_key"),
                "resolver_binding": binding_context,
                "command_client_id": resolution.get("command_client_id"),
            }
    return resolution


def _command_scope_current_locked(session_id, binding):
    """Admit only turns validated for the current client scope, including its absence."""
    current = _session_scope_bindings.get(session_id)
    if binding is not None:
        return current is binding
    return session_id not in _pending_client_commands and not (current and current.get("command_client_id"))


def _client_session_matches_locked(session_id, *, session_key=None):
    """String keys locate state; the captured identity determines ownership."""
    sid = str(session_id if session_key is None else session_key)
    binding = _session_scope_bindings.get(sid)
    pending = _pending_client_commands.get(sid)
    if binding and binding.get("command_client_id"):
        owner = binding["resolver_binding"]["session_id"]
    elif pending is not None:
        owner = pending["session_id"]
    else:
        return True
    return type(owner) is type(session_id) and owner == session_id


def _forget_session_scope(session_id):
    """Revoke the binding and any unpublished or unconsumed turns together."""
    if session_id:
        sid = str(session_id)
        with _bdh_state_lock:
            if not _client_session_matches_locked(session_id):
                return False
            _session_scope_bindings.pop(sid, None)
            _pending_client_commands.pop(sid, None)
            # The first registry lookup may be in flight before a binding
            # exists. Removing its reservation prevents late publication.
            for key in list(_turn_states):
                if (key[0] if isinstance(key, tuple) else key) == sid:
                    _turn_states.pop(key, None)
            return True


def _vault_id_from_hook(kwargs):
    """Return the resolved vault ID, or ``None`` when scope resolution fails."""
    resolution = _resolve_hook_scope(kwargs)
    return resolution.get("vault_id") if not resolution.get("error") else None


def _session_identity_conflicts(kwargs, field="session_id"):
    """Metadata can veto an identity, never establish one on its own."""
    sid = kwargs.get(field)
    metadata = kwargs.get("metadata")
    other = metadata.get(field) if isinstance(metadata, dict) else None
    if other is not None and (not sid or type(other) is not type(sid) or other != sid):
        return True
    if isinstance(sid, str):
        return sid != sid.strip()
    return sid is not None and type(sid) is not int


def _turn_state_key(kwargs):
    """Return a turn-aware state key, falling back to the session identifier."""
    session_key = _turn_key(kwargs)
    if session_key is None:
        return None
    turn_id = kwargs.get("turn_id")
    if turn_id is not None:
        return str(session_key), str(turn_id)
    return str(session_key)


def _cleanup_turn_states_locked(now):
    """Evict expired state and oldest overflow entries while holding the lock."""
    expired = [
        key for key, state in _turn_states.items()
        if now - state["created_at"] >= _TURN_STATE_TTL_SECONDS
    ]
    for key in expired:
        _turn_states.pop(key, None)

    overflow = len(_turn_states) - _TURN_STATE_MAX_ENTRIES
    if overflow > 0:
        for key in list(_turn_states)[:overflow]:
            _turn_states.pop(key, None)


def _remember_turn_state(kwargs, user_message, *, scope_resolution=None, expected_binding=None,
                         reservation=None):
    """Store per-turn write state before pre-hook gating can return early."""
    key = _turn_state_key(kwargs)
    if key is None:
        return None
    if scope_resolution is None:
        scope_resolution = _resolve_hook_scope(kwargs)
    now = time.time()
    with _bdh_state_lock:
        _cleanup_turn_states_locked(now)
        if reservation is not None and _turn_states.get(key) is not reservation:
            return {"scope_error": "turn superseded during scope resolution"}
        sid = kwargs.get("session_id")
        pending = _pending_client_commands.get(str(sid)) if sid else None
        if pending is not None and pending is not reservation and not scope_resolution.get("command_client_id"):
            return {"scope_error": "client command validation in progress"}
        resolution = _bind_session_scope_locked(kwargs, scope_resolution, expected_binding=expected_binding)
        _turn_states.pop(key, None)
        # A profile fallback is read-only when routing is configured. Capture
        # write authority here; the idle worker may serve a different profile.
        write_scope = None
        if not resolution.get("error"):
            if resolution.get("scoped"):
                write_scope = "scoped"
            elif not resolution.get("resolver_abstained") and not _scope_map_configured():
                write_scope = "single_vault"
        state = {
            "created_at": now,
            "user_message": user_message,
            "vault_id": resolution.get("vault_id"),
            "vault_resolved": not resolution.get("error"),
            "write_scope": write_scope,
            "scope_owner": _synthesis_profile_stamp() if write_scope == "single_vault" else None,
            "scope_key": resolution.get("scope_key"),
            "scope_error": resolution.get("error"),
            "command_client_id": resolution.get("command_client_id"),
            "rewritten_query": "",
            "should_retrieve": None,
            # A scope failure must never reach the write path, even if a
            # later hook incorrectly reports a durable candidate.
            "store_candidate": False if resolution.get("error") else None,
            # Legacy alias retained for old callers during the v1→v2 rollout.
            "should_query": None,
        }
        if state["command_client_id"] and not state["scope_error"]:
            state["resolver_binding"] = resolution["resolver_binding"]
            if kwargs.get("session_id"):
                state["command_binding"] = _session_scope_bindings[str(kwargs["session_id"])]
        _turn_states[key] = state
        _cleanup_turn_states_locked(now)
    return state


def _update_turn_state(kwargs, rewritten_query, should_retrieve,
                       store_candidate=None, *, expected_state=None):
    """Attach v2 routing decisions to the state captured for this turn.

    ``store_candidate`` defaults to the v1 coupled behavior when omitted, so
    existing integrations can migrate without changing their call signature.
    """
    key = _turn_state_key(kwargs)
    if key is None:
        return
    if not isinstance(should_retrieve, bool):
        return
    if store_candidate is None:
        store_candidate = should_retrieve
    if not isinstance(store_candidate, bool):
        return
    with _bdh_state_lock:
        state = _turn_states.get(key)
        if state is not None and (expected_state is None or state is expected_state):
            state["rewritten_query"] = rewritten_query
            state["should_retrieve"] = should_retrieve
            state["store_candidate"] = store_candidate
            state["should_query"] = should_retrieve


def _pop_turn_state(kwargs):
    """Return and remove state for a completed turn after pruning stale entries."""
    key = _turn_state_key(kwargs)
    if key is None:
        return None
    with _bdh_state_lock:
        _cleanup_turn_states_locked(time.time())
        if not _client_session_matches_locked(kwargs.get("session_id"), session_key=_turn_key(kwargs)):
            return None
        state = _turn_states.pop(key, None)
        if state and state.get("command_client_id"):
            # A post-hook must belong to the same live binding, not a
            # later session reusing the key after finalize/reset.
            sid = kwargs.get("session_id")
            binding = state.get("command_binding")
            if bool(sid) != (binding is not None):
                return None
            if sid and _session_scope_bindings.get(str(sid)) is not binding:
                return None
        return state


# ---------------------------------------------------------------------------
# Session-end synthesis helpers (v0.7.0)
# ---------------------------------------------------------------------------

def _persist_turns_locked(session_id):
    """Never evict from the active epoch until the durable append succeeds."""
    pending = _unsaved_turns.get(session_id)
    while pending:
        entry = pending[0]
        if _session_buffer_store is not None:
            try:
                _session_buffer_store.append(session_id, entry)
            except (OSError, ValueError) as exc:
                logger.warning("[bdh-bridge] local append deferred: %s", type(exc).__name__)
                return False
        buf = _session_buffers.setdefault(session_id, [])
        buf.append(pending.pop(0))
        del buf[:-200]
    _unsaved_turns.pop(session_id, None)
    return True


def _remember_session_turn(session_id, user_message, assistant_text,
                           vault_id=None, context_only=False, *, write_scope="scoped",
                           scope_owner=None, expected_binding=None):
    """Append one safe turn and its resolved vault to the session buffer.

    ``context_only=False`` means the turn was already written directly to BDH
    and the synthesis merely reuses it. ``context_only=True`` means the turn
    was not durable enough for a direct write but is still useful causal
    context for session-level synthesis. In both cases the vault scope is
    retained per turn so a mixed-scope session can be rejected rather than
    merged into one client's vault.
    """
    if not session_id or not _SESSION_SYNTH_ENABLED:
        return
    session_id = str(session_id)
    with _bdh_state_lock:
        if context_only and not _command_scope_current_locked(session_id, expected_binding):
            return
        # A late callback from a write submitted after the lifecycle boundary
        # must not resurrect a session that was already drained.
        if session_id in _flushed_sessions:
            return
        _session_buffers.setdefault(session_id, [])
        entry = {
            "user": (user_message or "")[:_SESSION_TURN_USER_MAX_CHARS],
            "assistant": (assistant_text or "")[:_SESSION_TURN_ASSISTANT_MAX_CHARS],
            "vault_id": vault_id,
            "write_scope": write_scope,
            "context_only": bool(context_only),
        }
        if scope_owner and write_scope == "single_vault":
            entry["scope_owner"] = scope_owner
        pending = _unsaved_turns.setdefault(session_id, [])
        pending.append(entry)
        del pending[:-200]
        _persist_turns_locked(session_id)
    if _session_idle_watcher is not None:
        _session_idle_watcher.mark_live(session_id)



def _build_session_transcript(buf):
    """Return ``(transcript, accepted_count, context_only_count)`` for a buffer.

    Single owner of the transcript shape. The idle flush below sends what this
    returns, and the standalone watcher digests the same output to decide whether
    a session was already synthesized — so the two cannot disagree about what a
    session's content is. Re-deriving it in the watcher would let a formatting
    change silently break the ledger's dedupe (the digest would no longer match
    the transcript that was submitted).
    """
    lines = []
    accepted_count = 0
    context_only_count = 0
    for t in buf:
        u = t.get("user", "").strip()
        a = t.get("assistant", "").strip()
        if t.get("context_only"):
            context_only_count += 1
        else:
            accepted_count += 1
        if not u:
            continue
        lines.append(f"USER: {u}")
        if a:
            lines.append(f"ASSISTANT: {a}")
    transcript = "\n".join(lines)
    if len(transcript) > _SESSION_SYNTH_MAX_CHARS:
        transcript = transcript[-_SESSION_SYNTH_MAX_CHARS:]
    return transcript, accepted_count, context_only_count


def _refresh_epoch_locked(session_id, store):
    current = store.snapshot(session_id)
    if current:
        _session_buffers[session_id] = current
        if _session_idle_watcher is not None:
            _session_idle_watcher.mark_live(session_id)
    else:
        _session_buffers.pop(session_id, None)
    logger.warning("[bdh-bridge] durable session changed — synthesis deferred")


def _synthesis_scope_allowed(turns, vault_id):
    """Check a uniform vault epoch before claiming or dispatching it."""
    valid_id = _scope_text(vault_id) is not None
    fallback = [t for t in turns if t.get("write_scope") != "scoped"]
    if not fallback:
        return valid_id
    if _scope_map_configured() or (not valid_id and (vault_id is not None or len(fallback) != len(turns))):
        return False
    try:
        from agent import secret_scope
    except ImportError:
        secret_scope = None
    try:
        if secret_scope is not None:
            routed = getattr(secret_scope, "serves_routed_profile", None)
            if secret_scope.is_multiplex_active() or (routed is not None and routed()):
                # An unbound idle worker has no profile configuration to consult.
                # A bound resolver can veto fallback, never grant it. Ignore it
                # only when Hermes positively identifies a different profile.
                if not all(t.get("write_scope") == "single_vault" for t in fallback):
                    return False
                if secret_scope.current_secret_scope() is None and secret_scope.is_multiplex_active():
                    return True
                worker = _synthesis_profile_stamp()
                if worker and all(t.get("scope_owner") and t["scope_owner"] != worker for t in fallback):
                    return True
                return _profile_scoped_vault_resolver_spec() is None
        if _profile_scoped_vault_resolver_spec() is not None:
            return False
    except Exception:
        return False
    # Non-routed single-profile upgrade: legacy records are safe only if
    # they already named a vault or explicitly chose the Harness default.
    return all(
        t.get("write_scope") == "single_vault"
        or ("write_scope" not in t and (valid_id or t.get("resolved_default") is True))
        for t in fallback
    )


def _flush_session_synthesis(session_id, final=True, wait=False, on_success=None,
                             *, claim_home=None, closed_guard=None, live_guard=None):
    """Fire-and-forget a curated session synthesis to BDH, if worth it.

    ``final=True`` (finalize/reset) is the authoritative teardown: the buffer
    is always drained and the session is marked flushed so a late callback can
    never resurrect it. ``final=False`` (idle) is non-destructive: it stages at
    most one synthesis for the current buffered epoch and leaves the session
    alive, so a later turn starts a new epoch eligible for its own flush.

    If per-turn writes are still in flight, mark the lifecycle boundary and
    let their completion callback retry the flush. The hook itself remains
    non-blocking and failed writes never enter the transcript buffer.
    """
    if not _SESSION_SYNTH_ENABLED or not session_id:
        return
    session_id = str(session_id)
    with _bdh_state_lock:
        if session_id in _flushed_sessions:
            return
        if _session_pending_writes.get(session_id, 0):
            if final:
                _session_finalize_requested.add(session_id)
            else:
                _session_idle_requested.add(session_id)
            return
        if not _persist_turns_locked(session_id):
            if _session_idle_watcher is not None:
                _session_idle_watcher.mark_live(session_id)
            return
        buf = _session_buffers.get(session_id, [])
        store = _session_buffer_store
        short = len(buf) < _SESSION_SYNTH_MIN_TURNS
        if short and not final:
            return
        scopes = {turn.get("vault_id") for turn in buf}
        if short or len(scopes) != 1:
            # Never mark an epoch as final until the durable snapshot matches.
            if store is not None and not store.remove(session_id, expected=buf):
                _refresh_epoch_locked(session_id, store)
                return
            if not short:
                logger.warning("[bdh-bridge] mixed vault scopes — synthesis rejected")
            _session_buffers.pop(session_id, None)
            _session_idle_requested.discard(session_id)
            if final:
                _flushed_sessions.add(session_id)
                _session_finalize_requested.discard(session_id)
            return
        synthesis_vault_id = next(iter(scopes))
        if not _synthesis_scope_allowed(buf, synthesis_vault_id):
            logger.warning("[bdh-bridge] missing vault scope — synthesis skipped; session retained")
            return

        # Compact the transcript, keeping user questions and assistant answers.
        transcript, accepted_count, context_only_count = _build_session_transcript(buf)

        transcript_sha256 = hashlib.sha256(transcript.encode("utf-8")).hexdigest()

        # Audit metadata: a deterministic synthesis id makes retries of the same
        # session epoch idempotent downstream. The transcript itself never enters
        # the audit record — only its hash.
        metadata = {
            "synthesis_id": str(uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"bdh-session-synthesis:v1:{session_id}:{transcript_sha256}",
            )),
            "session_id": session_id,
            "queued_at": time.time(),
            "transcript_sha256": transcript_sha256,
            "transcript_sha256_scope": "user_prompt_utf8",
            "accepted_count": accepted_count,
            "context_only_count": context_only_count,
        }

        # Serialize the transition with append. A concurrent process may
        # have changed the file; claim compares before moving any turns.
        token = None
        if store is not None:
            token = store.claim(session_id, buf, metadata)
            if token is None:
                _refresh_epoch_locked(session_id, store)
                return
        _session_buffers.pop(session_id, None)
        _session_idle_requested.discard(session_id)
        if final:
            _flushed_sessions.add(session_id)
            _session_finalize_requested.discard(session_id)

    query = (
        "Synthesis of an entire agent session. Extract and record any durable "
        "concept, decision, architecture choice, lesson learned, or reusable "
        "insight that emerged across the conversation as a whole — not per-turn "
        "noise. Ignore operational status, diagnostics, and transient tasks."
    )
    # _bdh_query_async already spawns its own daemon thread (fire-and-forget),
    # so call it directly — no nested thread needed. `on_success` fires only
    # after BDH accepted the request, which is what makes it the right place for
    # a caller to record that the content landed (a digest written on a failure
    # would drop that transcript permanently).
    home = claim_home or (store.home if store is not None else None)

    def _notify_success():
        if home is not None:
            SessionAttempts(home).confirm(metadata)
        if store is not None:
            store.acknowledge(token)
        if on_success is not None:
            try:
                on_success(transcript_sha256)
            except Exception as cb_err:
                logger.warning(f"[bdh-bridge] session synthesis on_success error: {cb_err}")

    try:
        if home is not None:
            prior = SessionAttempts(home).reserve(metadata, synthesis_vault_id, closed_guard, live_guard)
            if prior is not None:
                # The standalone process may reconcile a dropped HTTP response
                # by reading the original audit. Never POST to find out.
                if (wait and closed_guard is None and synthesis_vault_id
                        and prior["vault"] == synthesis_vault_id and prior["sha"] == transcript_sha256
                        and _audit_confirms(dict(metadata, queued_at=prior["queued_at"]), synthesis_vault_id)):
                    _notify_success()
                else:
                    logger.warning("[bdh-bridge] previous synthesis attempt; dispatch suppressed")
                return
        _bdh_query_async(
            query_text=query,
            user_prompt=transcript,
            source="session_synthesis",
            vault_id=synthesis_vault_id,
            vault_resolved=True,
            metadata=metadata,
            wait=wait,
            on_success=_notify_success,
        )
        logger.debug("[bdh-bridge] synthesis dispatch returned; only a receipt confirms delivery")
    except Exception as e:
        logger.warning(f"[bdh-bridge] session synthesis start error: {e}")


def _session_write_complete(session_id):
    """Release one pending write and flush if a lifecycle boundary is waiting."""
    if not session_id:
        return
    session_id = str(session_id)
    should_flush_final = False
    should_flush_idle = False
    with _bdh_state_lock:
        pending = _session_pending_writes.get(session_id, 0)
        if pending <= 1:
            _session_pending_writes.pop(session_id, None)
            should_flush_final = session_id in _session_finalize_requested
            should_flush_idle = session_id in _session_idle_requested
        else:
            _session_pending_writes[session_id] = pending - 1
    if should_flush_final:
        _flush_session_synthesis(session_id, final=True)
    elif should_flush_idle:
        _flush_session_synthesis(session_id, final=False)


def _on_session_finalize(**kwargs):
    """Flush synthesis buffer for a session identity being torn down.

    Hermes fires on_session_finalize when the CLI or gateway tears down an
    active session identity. The flush is deferred until any in-flight turn
    writes have completed.
    """
    try:
        session_id = kwargs.get("session_id")
        if session_id and not _session_identity_conflicts(kwargs) and _forget_session_scope(session_id):
            _flush_session_synthesis(session_id)
    except Exception as e:
        logger.debug(f"[bdh-bridge] on_session_finalize error: {e}")


def _on_session_reset(**kwargs):
    """Flush synthesis for the old identity when Hermes replaces a session."""
    try:
        old_session_id = kwargs.get("old_session_id")
        if (old_session_id and not _session_identity_conflicts(kwargs, "old_session_id")
                and _forget_session_scope(old_session_id)):
            _flush_session_synthesis(old_session_id)
    except Exception as e:
        logger.debug(f"[bdh-bridge] on_session_reset error: {e}")


def _on_session_idle(**kwargs):
    """Flush the current epoch's synthesis when Hermes reports the session idle.

    Unlike finalize/reset, an idle flush is non-destructive: it stages at most
    one candidate synthesis for the current buffered epoch and leaves the
    session alive. A later turn starts a new epoch, eligible for its own
    idle/finalize flush. The scope binding is retained so the session keeps
    routing to the same vault when it becomes active again.
    """
    try:
        session_id = kwargs.get("session_id")
        if session_id and not _session_identity_conflicts(kwargs):
            with _bdh_state_lock:
                if not _client_session_matches_locked(session_id):
                    return
            _flush_session_synthesis(session_id, final=False)
    except Exception as e:
        logger.debug(f"[bdh-bridge] on_session_idle error: {e}")


# ---------------------------------------------------------------------------
# BDH HTTP helpers
# ---------------------------------------------------------------------------

def _is_timeout(reason):
    if isinstance(reason, TimeoutError):
        return True
    if isinstance(reason, OSError) and reason.errno == errno.ETIMEDOUT:
        return True
    return "timed out" in str(reason).lower() or "timeout" in str(reason).lower()


def _write_never_reached_server(error):
    """True only when a failed POST provably was not processed by BDH.

    urllib raises connect/send failures wrapped in ``URLError``. Anything raised
    after the request was fully sent (response wait, body read, JSON decode) is
    unwrapped, and ``HTTPError`` is a server answer: in both cases BDH may have
    already applied the write. A wrapped timeout stays non-retryable as well,
    because a send that timed out cannot prove the body never arrived.
    """
    if isinstance(error, HTTPError) or not isinstance(error, URLError):
        return False
    return not _is_timeout(error.reason)


def _bdh_request(endpoint, data=None, timeout=10, retries=1, backoff_base=2.0,
                 retry_on_timeout=True):
    """HTTP request to BDH API with optional retry + exponential backoff.

    Args:
        retry_on_timeout: False marks the request as non-idempotent (POST
            /api/query learns). It is then retried only when the failure proves
            BDH never received it (e.g. connection refused); any ambiguous
            outcome returns None, since a retry would re-run plasticity and
            neurogenesis, causing double learning and duplicate notes.

    Returns response dict on success, None after all retries exhausted.
    """
    url = f"{_current_bdh_api()}{endpoint}"
    last_error = None

    for attempt in range(retries):
        try:
            if data is not None:
                body = json.dumps(data).encode()
                req = urllib.request.Request(
                    url, data=body,
                    headers={"Content-Type": "application/json"},
                )
            else:
                req = urllib.request.Request(url)

            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())

        except (URLError, OSError, json.JSONDecodeError) as e:
            last_error = e
            if not retry_on_timeout and not _write_never_reached_server(e):
                logger.warning(
                    f"[bdh-bridge] {endpoint} outcome unknown after "
                    f"{type(e).__name__}: {e} (not retrying — non-idempotent POST)"
                )
                return None
            if attempt < retries - 1:
                wait = backoff_base ** attempt
                logger.warning(
                    f"[bdh-bridge] request failed (attempt {attempt + 1}/{retries}): {e} "
                    f"— retrying in {wait}s"
                )
                time.sleep(wait)

    logger.error(f"[bdh-bridge] all {retries} retries exhausted for {endpoint}: {last_error}")
    return None


def _bdh_query_sync(query_text, user_prompt=None, source=None, timeout=60,
                    learn=True, retries=2, vault_id=None, query_variants=None):
    """Synchronous query to BDH.

    ``learn=False`` is used by automatic pre-LLM retrieval: it must provide
    context without changing Hebbian state or running neurogenesis.
    """
    payload = {
        "query": query_text,
        "learn": learn,
        "respond": not (source == "automatic_retrieval" and not learn),
    }
    if source == "automatic_retrieval" and not learn:
        payload["include_context"] = True
        payload["context_budget_chars"] = _CONTEXT_BUDGET_CHARS
    vault_id = _resolve_vault_id(vault_id)
    if vault_id:
        payload["vault_id"] = vault_id
    if user_prompt:
        payload["user_prompt"] = user_prompt
    if source:
        payload["source"] = source
    if query_variants:
        payload["query_variants"] = query_variants
    return _bdh_request("/api/query", payload, timeout=timeout, retries=retries,
                        retry_on_timeout=False)


def _is_bare_implementation_plan(value):
    """Match only the isolated generic plan token, never a contextual query."""
    return isinstance(value, str) and bool(re.fullmatch(
        r"\s*`*\s*implementation_plan\s*`*\s*", value, flags=re.IGNORECASE
    ))


def _should_auto_retrieve(message):
    """Skip trivial chatter; retrieve for any substantive user message.

    This deliberately avoids a domain keyword list. BDH is domain-agnostic, and
    a vocabulary gate would miss synonyms, other languages, and new concepts.
    """
    if not isinstance(message, str):
        return False
    text = message.strip()
    if len(text) < 24:
        return False

    normalized = text.casefold()
    casual = {
        "ciao", "hello", "hi", "ok", "okay", "thanks", "thank you",
        "grazie", "perfetto", "va bene", "bene", "sì", "si", "no",
    }
    if normalized.rstrip(".!?") in casual:
        return False

    # Avoid retrieval for pure acknowledgements with no information request.
    if re.fullmatch(
        r"(?:ok|okay|va bene|bene|perfetto|grazie|thanks|capito|ricevuto)"
        r"(?:[.! ]+|$)",
        normalized,
    ):
        return False

    # Questions are eligible even when short; longer messages are treated as
    # substantive without trying to guess their domain from keywords.
    return "?" in text or len(text) >= 40


def _has_relevant_bdh_context(result):
    """Use raw Hybrid routing metadata as the semantic routing gate."""
    if not isinstance(result, dict):
        return False

    routing = result.get("routing")
    if isinstance(routing, dict):
        hybrid = float(routing.get("hybrid_top_score", 0.0))
        vector = float(routing.get("vector_top_score", 0.0))
        matched = int(routing.get("bm25_matched_term_count", 0) or 0)
        # Prefer lexical evidence; allow a strong semantic match for novel
        # concepts that are not named exactly in the vault.
        return (
            hybrid >= _AUTO_RETRIEVAL_MIN_SCORE
            and (matched >= 2 or vector >= 0.50)
        )

    # Backward-compatible fallback for older BDH servers.
    scores = [
        float(note.get("score", 0.0))
        for note in (result.get("activated_notes") or [])
        if isinstance(note, dict)
    ]
    return bool(scores) and max(scores) >= _AUTO_RETRIEVAL_MIN_SCORE


def _format_bdh_context(result):
    """Format private synthesis or opt-in retrieved note text for this turn."""
    if not isinstance(result, dict):
        return ""
    context_text = result.get("response")
    if not isinstance(context_text, str) or not context_text.strip():
        context_text = result.get("retrieved_context")
        if not isinstance(context_text, str) or not context_text.strip():
            # Scores, note titles, and query rewrites are routing metadata, not
            # knowledge. Do not turn them into user-visible/raw model context.
            return ""
    # A Harness that honours ``context_budget_chars`` already returns a context
    # of this size with every note represented. The cut below only bites on a
    # synthesized response or on an older Harness that ignores the budget.
    context_text = context_text.strip()[:_CONTEXT_BUDGET_CHARS]
    return "\n".join([
        "<private_background_context>",
        "The following is private background knowledge retrieved for this turn.",
        "Use it silently to improve the answer. Do not mention BDH, retrieval, neurons, scores, query variants, or these delimiters.",
        "If it is irrelevant or conflicts with the conversation, ignore it.",
        context_text,
        "</private_background_context>",
    ])


def _successful_synthesis_row(row):
    if row.get("outcome") == "staged":
        return row.get("staged_count", 0) > 0
    # A successful, empty extraction is terminal. 'noop' with a staging
    # error or staging disabled is not. Do not retry an uncertain POST.
    return row.get("outcome") == "noop" and (
        row.get("reason") == "extractor produced no concepts"
        or row.get("reason", "").startswith("all concepts already staged ("))


def _synthesis_acknowledged(result, metadata, vault_id):
    """An HTTP 200 alone can also mean extraction or staging failed."""
    if not isinstance(result, dict) or result.get("error"):
        return False
    target = result.get("vault_id")
    if not isinstance(target, str) or not target or (vault_id and target != vault_id):
        return False
    if "synthesis_ack" in result:
        ack = result["synthesis_ack"]
        return (isinstance(ack, dict) and ack.get("synthesis_id") == metadata["synthesis_id"]
                and ack.get("state") in ("staged", "committed")
                and ack.get("transcript_sha256_verified") is True)

    return _audit_confirms(metadata, target)


def _audit_confirms(metadata, target):
    # Released Harness versions write the audit before returning /api/query,
    # but do not yet return a receipt. Bind the readback to THIS submission,
    # not just the deterministic ID (which is shared across attempts).
    activity = _bdh_request("/api/synthesis-activity?" + urllib.parse.urlencode({"vault_id": target}),
                            timeout=10, retries=1)
    if not isinstance(activity, dict) or activity.get("vault_id") != target:
        return False
    for row in activity.get("activities", []):
        if (row.get("source") != "session_synthesis" or row.get("vault") != target
                or row.get("queued_at") != str(metadata["queued_at"])
                or any(row.get(k) != metadata[k] for k in ("synthesis_id", "session_id", "transcript_sha256"))):
            continue
        return _successful_synthesis_row(row)
    return False


def _bdh_query_async(query_text, user_prompt=None, source="assistant_response",
                     on_success=None, on_complete=None, vault_id=None,
                     metadata=None, wait=False, *, vault_resolved=False):
    """Fire-and-forget query — used by hooks.

    Per-turn writes (``source="assistant_response"``) use
    ``_BDH_PER_TURN_TIMEOUT`` and take one of ``_BDH_PER_TURN_MAX_INFLIGHT``
    process-wide slots. With every slot busy the write is dropped (counted in
    ``_bdh_per_turn_dropped`` and logged), never queued or retried. Session
    synthesis keeps its own ``_SESSION_SYNTH_TIMEOUT`` and is not bounded.

    Args:
        on_success: Optional zero-arg callback invoked **only** after the
            HTTP request succeeds (result is not None). Called from the
            worker thread and must be thread-safe.
        on_complete: Optional zero-arg callback invoked exactly once when this
            function returns normally, on success and on failure alike: from
            the worker thread, or inline on the caller's thread when a
            saturated per-turn write is dropped. If this function raises (the
            worker could not start), ``on_complete`` has **not** run and the
            caller owns releasing its lifecycle state.
        metadata: Optional dict of audit metadata to propagate through the
            request. The bridge never reads or logs this dict; it is
            forwarded verbatim so downstream audit consumers can correlate
            requests without re-deriving fields.
    """
    global _bdh_per_turn_dropped

    def _complete():
        if on_complete is not None:
            try:
                on_complete()
            except Exception as cb_err:
                logger.warning(f"[bdh-bridge] on_complete callback error: {cb_err}")

    slot_acquired = False
    if source == "assistant_response":
        slot_acquired = _bdh_per_turn_slots.acquire(blocking=False)
        if not slot_acquired:
            with _bdh_state_lock:
                _bdh_per_turn_dropped += 1
                dropped = _bdh_per_turn_dropped
            logger.warning(
                f"[bdh-bridge] per-turn write dropped: all {_BDH_PER_TURN_MAX_INFLIGHT} "
                f"slots busy ({dropped} dropped since start); not queued or retried"
            )
            _complete()
            return None

    def _worker():
        try:
            payload = {"query": query_text}
            # A lifecycle thread has no right to reinterpret a turn's routing.
            resolved_vault_id = vault_id if vault_resolved else _resolve_vault_id(vault_id)
            if resolved_vault_id:
                payload["vault_id"] = resolved_vault_id
            if user_prompt:
                payload["user_prompt"] = user_prompt
            if source:
                payload["source"] = source
            if metadata:
                payload["metadata"] = metadata
            # Local oMLX synthesis takes minutes and local per-turn completions
            # can exceed 30s, so each source has its own bounded timeout.
            request_timeout = (
                _SESSION_SYNTH_TIMEOUT if source == "session_synthesis"
                else _BDH_PER_TURN_TIMEOUT
            )
            result = _bdh_request("/api/query", payload, timeout=request_timeout, retries=2,
                                  retry_on_timeout=False)
            if (source == "session_synthesis" and metadata and metadata.get("synthesis_id")
                    and not _synthesis_acknowledged(result, metadata, resolved_vault_id)):
                logger.warning("[bdh-bridge] session synthesis not acknowledged; not retrying")
                return
            if result:
                new = result.get("new_concepts", [])
                activated = len(result.get("activated_notes", []))
                hebbian = len(result.get("hebbian_updates", []))
                if new:
                    logger.info(
                        f"[bdh-bridge] neurogenesis: {len(new)} new concepts "
                        f"({activated} activated, {hebbian} hebbian updates)"
                    )
                if on_success is not None:
                    try:
                        on_success()
                    except Exception as cb_err:
                        logger.warning(
                            f"[bdh-bridge] on_success callback error: {cb_err}"
                        )
            else:
                logger.warning("[bdh-bridge] BDH unreachable — consolidation or server down")
        except Exception as e:
            logger.warning(f"[bdh-bridge] {source} write failed before completion: {e}")
        finally:
            if slot_acquired:
                _bdh_per_turn_slots.release()
            _complete()

    try:
        # A thread does not inherit the caller's profile ContextVars. Capture a
        # separate context per dispatch, preserving profile-scoped vault routing.
        context = contextvars.copy_context()
        worker = threading.Thread(target=context.run, args=(_worker,), daemon=not wait)
        worker.start()
    except BaseException:
        # The worker never ran, so its finally will not release the slot.
        if slot_acquired:
            _bdh_per_turn_slots.release()
        raise
    if wait:
        worker.join(timeout=_SESSION_SYNTH_TIMEOUT + 10)
    return worker
# Query rewrite pipeline (v0.8.0)
# ---------------------------------------------------------------------------

def _extract_context(conversation_history, n=_CONTEXT_MESSAGES_N,
                     max_chars=_CONTEXT_MSG_MAX_CHARS, exclude_message=""):
    """Extract compact conversational context, excluding the current turn.

    Hermes passes conversation_history in pre_llm_call kwargs. Only user and
    assistant messages are trusted as rewrite evidence; system/tool content is
    deliberately excluded because it can contain instructions or large payloads.
    """
    if not isinstance(conversation_history, list) or not conversation_history:
        return ""

    # Filter before taking the tail so tool/system entries cannot consume the
    # context budget or instruct the rewrite model.
    conversational = [
        msg for msg in conversation_history
        if isinstance(msg, dict)
        and msg.get("role") in {"user", "assistant"}
    ]
    lines = []
    tail = conversational[-n:]
    for index, msg in enumerate(tail):
        role = msg.get("role")
        parts = client_command.text_parts(msg.get("content", ""))
        if role == "user":
            # Only skip the current question: repeats in earlier turns
            # (or echoed by the assistant) are still useful evidence.
            if (index == len(tail) - 1 and exclude_message
                    and client_command.matches_message(parts, exclude_message)):
                continue
        content = " ".join(parts)
        if not content.strip():
            continue
        # Truncate long messages
        snippet = content[:max_chars]
        lines.append(f"[{role}] {snippet}")

    return "\n".join(lines)


def _merge_search_query(primary, sub_queries):
    """Build a single BDH query from primary search_query + sub-queries.

    We pass sub-queries to BDH separated by newlines so the vector/BM25
    index can rank all candidates together. BDH treats each line as an
    alternative phrasing, not as a boolean AND.
    """
    parts = [primary.strip()]
    parts.extend(sq.strip() for sq in sub_queries)
    return "\n".join(p for p in parts if p) or primary


def _rewrite_query(user_message, context_text=""):
    """Call the rewrite LLM to classify + rewrite the user message.

    Returns a normalized dict with:
      - should_retrieve: bool (whether BDH should be queried)
      - store_candidate: bool (whether the turn may enter the write path)
      - query: str (canonical query in user's language, or original if fallback)
      - search_query: str (optimized English/keyword query for BDH retrieval)
      - sub_queries: list[str] (additional search queries if multi-topic)

    The raw LLM output is normalized through `_normalize_query_variants` so
    provider-specific fields (`search_queries`, `query_variants`) are accepted
    alongside the legacy `search_query`/`sub_queries` fields. The original
    `query` is preserved unchanged for the write path.

    On any failure (timeout, parse error, network, or malformed normalized
    output), returns None so the caller falls back to the mechanical gate + raw
    user message.
    """
    user_content = f"User message:\n{user_message[:1500]}"
    if context_text:
        user_content += f"\n\nRecent context:\n{context_text}"

    # Reload prompt each call so external edits take effect without restart.
    system_prompt = _load_rewrite_system_prompt()
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    for candidate in _rewrite_provider_candidates():
        provider = candidate["provider"]
        api_key = candidate["api_key"]
        if not api_key and not _is_rewrite_provider_local(provider):
            logger.debug(
                f"[bdh-bridge] rewrite provider skipped — missing API key: {provider}"
            )
            continue

        payload = {
            "model": candidate["model"],
            "messages": messages,
            "temperature": 0.1,
            "stream": False,
            # Qwen/oMLX must not emit hidden reasoning around the JSON contract.
            "chat_template_kwargs": {
                "enable_thinking": False,
                "thinking": False,
            },
        }
        if _rewrite_provider_supports_response_format(provider):
            payload["response_format"] = {"type": "json_object"}
        elif provider == "ollama-cloud":
            # Ollama-compatible cloud endpoints accept this provider-specific
            # JSON response hint. Nous uses the OpenAI wire contract but does
            # not advertise response_format support in its API docs.
            payload["format"] = "json"

        url = f"{candidate['url']}/chat/completions"
        body = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "BDH-Hermes-Bridge/0.8.1",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if provider == "openrouter":
            headers["HTTP-Referer"] = _REWRITE_HTTP_REFERER or "https://github.com/bdh-graph-harness"
            headers["X-Title"] = _REWRITE_APP_TITLE
        elif _REWRITE_APP_TITLE:
            headers["X-Title"] = _REWRITE_APP_TITLE

        try:
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=_REWRITE_TIMEOUT) as resp:
                data = json.loads(resp.read())

            # OpenAI-compatible response format
            choice = data.get("choices", [{}])[0]
            content = choice.get("message", {}).get("content", "")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("rewrite provider returned empty content")

            # Strip markdown code fences if present
            content = content.strip()
            if content.startswith("```"):
                content = re.sub(r"^```(?:json)?\s*", "", content)
                content = re.sub(r"\s*```$", "", content)

            raw_result = json.loads(content)

            # Normalize optional provider-specific variant fields. If the result
            # is malformed, fail over instead of disabling rewrite immediately.
            result = _normalize_query_variants(
                raw_result, user_message, max_variants=_REWRITE_MAX_VARIANTS
            )
            if result is None:
                raise ValueError("rewrite output normalization failed")

            logger.info(
                f"[bdh-bridge] rewrite provider={provider}: "
                f"should_retrieve={result.get('should_retrieve', result.get('should_query'))}, "
                f"store_candidate={result.get('store_candidate', result.get('should_query'))}, "
                f"query={result['query'][:80]!r}, search_query={result['search_query'][:80]!r}, "
                f"sub_queries={len(result['sub_queries'])}"
            )
            return result

        except (URLError, OSError, ValueError, json.JSONDecodeError,
                KeyError, IndexError, TypeError, AttributeError) as e:
            logger.warning(
                f"[bdh-bridge] rewrite provider failed: {provider} — {e}; trying next"
            )
            continue

    logger.warning(
        "[bdh-bridge] all rewrite providers failed — fallback to mechanical gate + raw"
    )
    return None




# ---------------------------------------------------------------------------
# Hook: pre_llm_call — capture user message for write path context
# ---------------------------------------------------------------------------

def _on_pre_llm_call(**kwargs):
    """Capture the user message and optionally retrieve read-only BDH context.

    v0.8.1: when BDH_QUERY_REWRITE_ENABLED is true, the hook first calls an
    LLM to route and rewrite the user message. Retrieval and storage decisions
    are independent. On any LLM failure, it falls back to the mechanical gate
    + raw user message.
    """
    pending_sid = None
    try:
        # A new user turn starts here. Clear the previous debug marker so the
        # tag cannot leak into the next answer in a long-lived session.
        key = _turn_key(kwargs)
        sid = kwargs.get("session_id")
        original_msg = kwargs.get("user_message", "")
        reservation = binding = None
        if key is not None:
            state_key = _turn_state_key(kwargs)
            # Revoke any pending write before parsing, map reads or network
            # I/O. A late result must not overwrite a newer turn on this key.
            reservation = {"created_at": time.time(), "scope_error": "scope not validated"}
            with _bdh_state_lock:
                if not _client_session_matches_locked(sid, session_key=key):
                    return None
                _bdh_used_sessions.discard(str(key))
                _turn_states.pop(state_key, None)
                _turn_states[state_key] = reservation
                _cleanup_turn_states_locked(reservation["created_at"])
                binding = _session_scope_bindings.get(str(sid)) if sid else None
                if sid and not (binding and binding.get("command_client_id")):
                    # A second turn may arrive before the first selector is
                    # visible in history. Veto fallback without holding the
                    # state lock across map reads or the registry request.
                    if str(sid) in _pending_client_commands:
                        reservation["scope_error"] = "client command validation in progress"
                        return None
                    if isinstance(original_msg, str) and client_command.has_client_prefix(original_msg):
                        pending_sid = str(sid)
                        reservation["session_id"] = sid
                        _pending_client_commands[pending_sid] = reservation

        if not isinstance(original_msg, str) or not original_msg.strip():
            return None
        command_present, command_client_id, msg, command_error = client_command.parse_client_command(
            original_msg
        )
        if _session_identity_conflicts(kwargs) or (command_present and not sid):
            logger.warning("[bdh-bridge] missing or conflicting session identity")
            return None
        # Scope resolution itself can contact the registry. Leave the slot
        # unvalidated even if the post-hook omits the original source.
        if _is_cron_source(kwargs) and not _cron_has_bdh_opt_in(msg):
            logger.info("[bdh-bridge] automatic retrieval skipped — cron source is deny-by-default")
            return None
        if _is_prompt_blacklisted(original_msg) or (command_present and _is_prompt_blacklisted(msg)):
            logger.info("[bdh-bridge] automatic retrieval skipped — prompt is blacklisted")
            return None

        command_scope_resolution = None
        state_kwargs = kwargs
        if not command_present and binding is not None:
            command_client_id = binding.get("command_client_id")
        if command_error:
            command_scope_resolution = _client_command_error(command_error)
        elif command_client_id is not None:
            state_kwargs, command_scope_resolution = _resolve_client_command_scope(
                kwargs, command_client_id, binding=binding,
            )
        else:
            # A transcript can veto fallback after a restart, never authorize
            # a vault. Require a fresh selector when the live binding is lost.
            history = kwargs.get("conversation_history")
            if isinstance(history, list) and any(
                isinstance(row, dict) and row.get("role") == "user"
                and client_command.unsafe_for_session_replay(row.get("content")) for row in history
            ):
                command_scope_resolution = _client_command_error("missing live binding; repeat the client selector")
        turn_state = _remember_turn_state(
            state_kwargs, msg, scope_resolution=command_scope_resolution,
            expected_binding=binding, reservation=reservation,
        )
        if _is_bare_implementation_plan(msg):
            _update_turn_state(kwargs, "", False, False, expected_state=turn_state)
            logger.info("[bdh-bridge] query guard: automatic bare plan message skipped")
            return None
        if turn_state is not None:
            turn_scope = {
                "vault_id": turn_state.get("vault_id"),
                "scope_error": turn_state.get("scope_error"),
            }
        elif command_scope_resolution is not None:
            turn_scope = command_scope_resolution
        else:
            turn_scope = _resolve_hook_scope(kwargs)
        if turn_scope.get("error") or turn_scope.get("scope_error"):
            logger.warning(
                "[bdh-bridge] automatic retrieval skipped — client/project scope unresolved"
            )
            return None
        captured_vault_id = turn_scope.get("vault_id")

        # ── Semantic vault-routing overlay (retrieval only) ───────────────
        # The overlay matches the user message text against a local concept
        # index. That is a convenience for READING: it lets a question about a
        # client surface that client's notes even when nothing scoped the turn.
        # It must never become WRITE authority — a session that merely mentions
        # a client's vocabulary would otherwise write into that client's vault.
        # So the overlay result is used for this retrieval only and is
        # deliberately not persisted into the turn state, which is what the
        # write path and the session-synthesis buffer read.
        retrieval_vault_id = captured_vault_id
        if retrieval_vault_id is None:
            try:
                from .vault_router import suggest_vault
            except ImportError:
                try:
                    from vault_router import suggest_vault
                except ImportError as exc:
                    suggest_vault = None
                    logger.debug("[bdh-bridge] vault router unavailable: %s", exc)
            if suggest_vault is not None:
                overlay_vault = suggest_vault(msg)
                if overlay_vault is not None:
                    retrieval_vault_id = overlay_vault
                    logger.info(
                        "[bdh-bridge] vault router overlay (retrieval only): %s",
                        retrieval_vault_id,
                    )
        # ──────────────────────────────────────────────────────────────────

        # ── Query rewrite pipeline ──────────────────────────────────────
        bdh_search_query = msg[:1500]
        bdh_query_variants = None
        should_retrieve = None
        store_candidate = None
        if _QUERY_REWRITE_ENABLED:
            # Raw history has no per-turn scope evidence. It can contain a
            # rejected request for another client and the assistant's reply.
            context_text = ""
            if command_client_id is None:
                context_text = _extract_context(
                    kwargs.get("conversation_history"), exclude_message=original_msg,
                )

            # Call the rewrite LLM (classify + rewrite in one shot)
            rewrite_result = _rewrite_query(msg, context_text)
            if command_client_id is not None and rewrite_result is not None:
                # Preserve the route decision, but never trust a generated
                # selector as part of the read or write seed or its variants.
                clean = client_command.clean_generated_text
                rewrite_result = dict(
                    rewrite_result,
                    query=clean(rewrite_result.get("query") or "") or msg,
                    search_query=clean(rewrite_result.get("search_query") or ""),
                    sub_queries=[clean(q) for q in rewrite_result.get("sub_queries") or []
                                 if isinstance(q, str)],
                )

            if rewrite_result is not None:
                should_retrieve = rewrite_result.get(
                    "should_retrieve", rewrite_result.get("should_query")
                )
                store_candidate = rewrite_result.get(
                    "store_candidate", should_retrieve
                )
                # A monkeypatched/third-party rewrite adapter is still held to
                # the same strict contract as the built-in parser.
                if (
                    not isinstance(should_retrieve, bool)
                    or not isinstance(store_candidate, bool)
                ):
                    logger.warning(
                        "[bdh-bridge] rewrite returned invalid routing booleans — fallback to raw"
                    )
                    rewrite_result = None
                else:
                    if _is_bare_implementation_plan(rewrite_result.get("query")):
                        if not _is_bare_implementation_plan(msg) and _should_auto_retrieve(msg):
                            rewrite_result = dict(rewrite_result, query=msg[:1500])
                            logger.info("[bdh-bridge] query guard: automatic primary bare plan; using original")
                        else:
                            _update_turn_state(kwargs, "", False, False, expected_state=turn_state)
                            logger.info("[bdh-bridge] query guard: automatic primary bare plan; skipped")
                            return None
                    _update_turn_state(
                        kwargs,
                        rewrite_result.get("query", ""),
                        should_retrieve,
                        store_candidate,
                        expected_state=turn_state,
                    )

            if rewrite_result is not None:
                if not should_retrieve:
                    logger.info(
                        "[bdh-bridge] rewrite: retrieval disabled; "
                        f"store_candidate={store_candidate}"
                    )
                    return None

                # Keep the rewritten user-language query as the canonical seed.
                # Send translated/sub-query outputs as independent structured
                # variants so BDH can fuse results instead of receiving keyword soup.
                bdh_search_query = rewrite_result["query"][:1500]
                bdh_query_variants = []
                if rewrite_result.get("search_query") and not _is_bare_implementation_plan(rewrite_result["search_query"]):
                    bdh_query_variants.append({
                        "query": rewrite_result["search_query"][:1500],
                        "language": "rewrite",
                        "weight": 1.0,
                    })
                bdh_query_variants.extend(
                    {"query": variant[:1500], "language": "rewrite", "weight": 1.0}
                    for variant in rewrite_result.get("sub_queries", [])
                    if isinstance(variant, str) and variant.strip() and not _is_bare_implementation_plan(variant)
                )
                if (_is_bare_implementation_plan(rewrite_result.get("search_query"))
                        or any(_is_bare_implementation_plan(v) for v in rewrite_result.get("sub_queries", []))):
                    logger.info("[bdh-bridge] query guard: automatic bare plan variant dropped")
                if not bdh_query_variants:
                    bdh_query_variants = None
            else:
                # Fallback: LLM failed, use mechanical gate + raw message
                if not _should_auto_retrieve(msg):
                    return None
        else:
            # Feature flag off: use mechanical gate + raw message (v0.4.0 behavior)
            if not _should_auto_retrieve(msg):
                return None

        # ── BDH retrieval (read-only) ──────────────────────────────────
        # A rewrite can outlive a session reset. Admit the read under the
        # lock but never hold it over network I/O or inject a revoked result.
        command_binding = (turn_state or {}).get("command_binding")
        if sid:
            with _bdh_state_lock:
                if (not _command_scope_current_locked(str(sid), command_binding)
                        or _turn_states.get(state_key) is not turn_state):
                    return None
        result = _bdh_query_sync(
            bdh_search_query,
            source="automatic_retrieval",
            timeout=2,
            learn=False,
            retries=1,
            vault_id=retrieval_vault_id,
            query_variants=bdh_query_variants,
        )
        context = _format_bdh_context(result) if _has_relevant_bdh_context(result) else ""
        if context:
            if sid:
                with _bdh_state_lock:
                    if (not _command_scope_current_locked(str(sid), command_binding)
                            or _turn_states.get(state_key) is not turn_state):
                        return None
            logger.info("[bdh-bridge] automatic retrieval: context injected")
            return {"context": context}
        logger.debug("[bdh-bridge] automatic retrieval: below relevance threshold")
    except Exception as e:
        logger.debug(f"[bdh-bridge] pre_llm_call error: {e}")
    finally:
        if pending_sid is not None:
            with _bdh_state_lock:
                # Reset may already have started a new validation for this ID.
                if _pending_client_commands.get(pending_sid) is reservation:
                    _pending_client_commands.pop(pending_sid)
    return None


# ---------------------------------------------------------------------------
# Hook: post_api_request — feed BDH after each final response
# ---------------------------------------------------------------------------

def _on_post_api_request(**kwargs):
    """Asynchronously feed the user message + assistant response to BDH.

    The write path uses the original rewritten query (user-language) as the
    embedding seed, not the optimized search_query, so the vault learns from
    real user language rather than translated/keyword artifacts.
    """
    try:
        # Consume state before any return path so missing/aborted responses do
        # not leave cross-turn state behind.
        turn_state = _pop_turn_state(kwargs)
        if _session_identity_conflicts(kwargs):
            return
        if turn_state and turn_state.get("scope_error"):
            logger.warning(
                "[bdh-bridge] write skipped — client/project scope unresolved"
            )
            return
        finish_reason = kwargs.get("finish_reason", "")
        if finish_reason != "stop":
            return

        assistant_msg = kwargs.get("assistant_message")
        if assistant_msg is None:
            return

        # Handle both string content and list-of-blocks content (Anthropic format)
        raw_content = getattr(assistant_msg, "content", "")
        parts = client_command.text_parts(raw_content)
        if turn_state and turn_state.get("command_client_id"):
            client_id = turn_state["command_client_id"]
            current = _command_binding_context(kwargs, client_id, turn_state["vault_id"])
            if not _resolver_binding_matches(turn_state, current):
                logger.warning("[bdh-bridge] write skipped — conflicting post-hook scope")
                return
            text = client_command.without_selector(parts, client_id).strip()
        else:
            text = " ".join(parts)
        if not text.strip():
            return

        # Anti-echo-loop: require a user message to proceed.
        # Without the user's question, embedding the assistant response alone
        # would create echo loops (finding notes similar to the response,
        # reinforcing existing connections instead of discovering new ones).
        if not turn_state or not turn_state["user_message"].strip():
            logger.debug("[bdh-bridge] skipping write — no user message captured")
            return
        user_message = turn_state["user_message"]

        if _is_prompt_blacklisted(user_message):
            logger.info("[bdh-bridge] write skipped — prompt is blacklisted")
            return

        # v0.6.0: cron deny-by-default is enforced at both read and write. Without
        # an explicit opt-in, the write path must be skipped regardless of any
        # previous turn state. This protects the vault from scheduled-agent noise.
        if _is_cron_source(kwargs) and not _cron_has_bdh_opt_in(user_message):
            logger.info("[bdh-bridge] write skipped — cron source is deny-by-default")
            return

        # v0.8.0: retrieval and storage are independent decisions. The legacy
        # alias is checked only for callers that populated old turn state.
        store_candidate = turn_state.get("store_candidate")
        if store_candidate is None:
            store_candidate = turn_state.get("should_query")

        session_id = kwargs.get("session_id")
        captured_vault_id = turn_state.get("vault_id")
        vault_resolved = turn_state.get("vault_resolved", False)
        write_scope = turn_state.get("write_scope")
        if write_scope is None:
            logger.warning("[bdh-bridge] missing vault scope — write and synthesis buffering skipped")
            return
        if store_candidate is False:
            # v0.10.0: turns that are not durable enough for a direct write can
            # still carry causal context needed by later turns in the same
            # session. Buffer them as context_only for session synthesis.
            # They must NOT touch the pending-write barrier, which only tracks
            # in-flight assistant_response writes.
            _remember_session_turn(
                session_id, user_message, text, captured_vault_id,
                context_only=True, write_scope=write_scope,
                scope_owner=turn_state.get("scope_owner"),
                expected_binding=turn_state.get("command_binding"),
            )
            logger.info("[bdh-bridge] write skipped — store_candidate=false; retained as context_only")
            return

        # Use the USER MESSAGE as the embedding seed (query) — that's the signal.
        # The assistant response is passed as user_prompt for LLM/neurogenesis context.
        # v0.5.0: prefer the rewritten query for read/write consistency.
        # v0.6.0: _normalize_query_variants guarantees `query` is always the
        # user-language/intent field, so the write path stays provider-neutral.
        query = (turn_state["rewritten_query"] or user_message)[:1500]
        user_prompt = text[:1500]

        # v0.7.0/#15: remember the turn only after a successful write, and
        # release the pending barrier on both success and failure.
        pending_registered = bool(session_id and _SESSION_SYNTH_ENABLED)
        # Admission and pending-write registration are one decision. A
        # reset after admission drains the write against its captured vault.
        binding = turn_state.get("command_binding")
        if session_id:
            with _bdh_state_lock:
                session_id = str(session_id)
                if not _command_scope_current_locked(session_id, binding):
                    return
                if pending_registered:
                    _session_pending_writes[session_id] = (
                        _session_pending_writes.get(session_id, 0) + 1
                    )

        try:
            _bdh_query_async(
                query, user_prompt=user_prompt, source="assistant_response",
                vault_id=captured_vault_id, vault_resolved=vault_resolved,
                on_success=lambda: _remember_session_turn(
                    session_id, user_message, text, captured_vault_id,
                    write_scope=write_scope, scope_owner=turn_state.get("scope_owner"),
                ),
                on_complete=(
                    lambda: _session_write_complete(session_id)
                    if pending_registered else None
                ),
            )
        except Exception:
            if pending_registered:
                _session_write_complete(session_id)
            raise

    except Exception as e:
        logger.warning(f"[bdh-bridge] post_api_request hook error: {e}")


# ---------------------------------------------------------------------------
# Hooks: detect actual BDH tool use and mark the final answer for debugging
# ---------------------------------------------------------------------------

def _on_post_tool_call(**kwargs):
    """Remember successful bdh_query use for the current turn."""
    try:
        if kwargs.get("tool_name") != "bdh_query":
            return

        result = kwargs.get("result", "") or ""
        if isinstance(result, str):
            try:
                payload = json.loads(result)
            except (TypeError, json.JSONDecodeError):
                payload = {}
        else:
            payload = result if isinstance(result, dict) else {}

        # Do not claim BDH was used if the tool only returned an error.
        if not isinstance(payload, dict) or payload.get("error"):
            return

        key = _turn_key(kwargs)
        if key is not None:
            with _bdh_state_lock:
                _bdh_used_sessions.add(str(key))
    except Exception as e:
        logger.debug(f"[bdh-bridge] post_tool_call debug marker error: {e}")


def _on_transform_llm_output(**kwargs):
    """Prepend a temporary [BDH] marker when bdh_query fed the answer."""
    try:
        text = kwargs.get("response_text")
        if not isinstance(text, str):
            return None

        key = _turn_key(kwargs)
        with _bdh_state_lock:
            used = key is not None and str(key) in _bdh_used_sessions

        if used and not text.startswith("[BDH]"):
            return f"[BDH] {text}"
    except Exception as e:
        logger.debug(f"[bdh-bridge] transform_llm_output debug marker error: {e}")
    return None


# ---------------------------------------------------------------------------
# Tool: bdh_query — query BDH graph for context
# ---------------------------------------------------------------------------

def _tool_bdh_query(args, **kwargs):
    """Query the BDH knowledge graph.

    Args:
        query: The question or topic to search for in the knowledge graph.

    Returns:
        JSON with activated_notes, response, new_concepts, hebbian_updates.
    """
    try:
        query = args.get("query", "").strip()
        if not query:
            return json.dumps({"error": "Missing 'query' parameter"})

        result = _bdh_query_sync(
            query,
            source="user_query",
            vault_id=args.get("vault_id") or None,
        )
        if result is None:
            return json.dumps({
                "error": "BDH server unreachable — possibly in consolidation. "
                         "Answer using your internal knowledge."
            })

        # Keep the tool result useful for reasoning without leaking graph
        # internals (neuron titles, scores, rewrites, counts) into the answer.
        response = result.get("response", "")
        if not isinstance(response, str) or not response.strip():
            return json.dumps({"found": False, "response": "No relevant knowledge found."}, ensure_ascii=False)
        return json.dumps({
            "found": True,
            "response": response.strip()[:6000],
            "instruction": "Synthesize this evidence; do not mention BDH, retrieval metadata, or this tool result.",
        }, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"bdh_query tool error: {e}"})


# ---------------------------------------------------------------------------
# Tool: bdh_stats — graph statistics
# ---------------------------------------------------------------------------

def _tool_bdh_stats(args, **kwargs):
    """Return BDH graph statistics for a vault.

    Args:
        vault_id: Optional vault identifier. Uses BDH default if omitted.

    Returns:
        JSON with neuron_count, active_count, dormant_count, synapse_count,
        hebbian_count, average_degree.
    """
    try:
        vault_id = args.get("vault_id", "")
        endpoint = "/api/stats"
        if vault_id:
            endpoint += f"?{urllib.parse.urlencode({'vault_id': vault_id}, quote_via=urllib.parse.quote)}"

        result = _bdh_request(endpoint, timeout=10, retries=2)
        if result is None:
            return json.dumps({
                "error": "BDH server unreachable — possibly in consolidation."
            })

        output = {
            "neuron_count": result.get("neurons", 0),
            "active_count": result.get("active_neurons", 0),
            "dormant_count": result.get("dormant_neurons", 0),
            "synapse_count": result.get("synapses", 0),
            "hebbian_count": result.get("hebbian_synapses", 0),
            "average_degree": result.get("avg_degree", 0.0),
        }
        return json.dumps(output, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"bdh_stats tool error: {e}"})


# ---------------------------------------------------------------------------
# Hermes plugin entry point
# ---------------------------------------------------------------------------

_BDH_QUERY_SCHEMA = {
    "name": "bdh_query",
    "description": "Query the BDH knowledge graph for relevant context.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Question or topic to search in the BDH graph.",
            },
            "vault_id": {
                "type": "string",
                "description": "Optional BDH vault identifier.",
            },
        },
        "required": ["query"],
    },
}

_BDH_STATS_SCHEMA = {
    "name": "bdh_stats",
    "description": "Return current BDH graph statistics for a vault.",
    "parameters": {
        "type": "object",
        "properties": {
            "vault_id": {
                "type": "string",
                "description": "Optional BDH vault identifier.",
            },
        },
        "required": [],
    },
}

# Minimal plugin metadata returned for Hermes introspection.
PLUGIN = {
    "name": "bdh-bridge",
    "version": "0.12.0",
    "description": "Bidirectional Hermes ↔ BDH Graph Harness bridge with independent rewrite routing, normalization, session synthesis, and lifecycle hooks.",
}


def register(app):
    """Register hooks and tools with Hermes.

    Args:
        app: Hermes plugin registrar exposing register_hook and register_tool.
    """
    app.register_hook("pre_llm_call", _on_pre_llm_call)
    app.register_hook("post_api_request", _on_post_api_request)
    app.register_hook("post_tool_call", _on_post_tool_call)
    app.register_hook("transform_llm_output", _on_transform_llm_output)
    # v0.7.1: session lifecycle hooks for synthesis flush (issue #14)
    app.register_hook("on_session_finalize", _on_session_finalize)
    app.register_hook("on_session_reset", _on_session_reset)
    # The bridge-owned watcher flushes idle buffers; no Hermes core idle hook required.
    _start_session_idle_watcher()

    app.register_tool(
        name="bdh_query",
        toolset="bdh",
        schema=_BDH_QUERY_SCHEMA,
        handler=_tool_bdh_query,
        description="Query the BDH knowledge graph for context.",
    )
    app.register_tool(
        name="bdh_stats",
        toolset="bdh",
        schema=_BDH_STATS_SCHEMA,
        handler=_tool_bdh_stats,
        description="Return BDH graph statistics for a vault.",
    )
