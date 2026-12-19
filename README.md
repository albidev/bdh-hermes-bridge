<p align="center">
  <img src="cover.png" alt="BDH Hermes Bridge" width="100%">
</p>

# bdh-hermes-bridge

Bidirectional plugin bridge between [Hermes Agent](https://github.com/NousResearch/hermes-agent) and [BDH Graph Harness](https://github.com/albidev/bdh-graph-harness).

The plugin connects Hermes' real conversations to BDH's neural knowledge graph and exposes BDH context as native Hermes tools. It learns from actual usage — not fabricated bridge queries.

> **Status:** experimental standalone Hermes plugin, version **0.12.0**.

Start with [isolated onboarding](docs/quickstart.md), then [operations/privacy](docs/operations.md) and [compatibility](docs/compatibility.md); use the [alpha checklist](docs/alpha-checklist.md) before rollout. Discovery/stats verification does not run conversation hooks. **Enabling the plugin is not read-only**; rewrite/synthesis flags are not universal write-disable switches.

## What it does

### Automatic read path — BDH → Hermes

At `pre_llm_call`, the bridge captures the original user message and applies a conservative eligibility gate. It automatically retrieves context for substantive knowledge messages — for example debugging, architecture, configuration, project questions, decisions, or references to earlier context. Casual messages such as “ciao”, “grazie”, and “ok” are skipped.

When `BDH_QUERY_REWRITE_ENABLED=true`, the bridge first asks a small LLM to classify and optionally rewrite the message. The **read path** uses `search_query` (an optimized/English/keyword form when helpful); the **write path** uses the canonical user-language `query`. Retrieval and storage are independent decisions: a turn can be `retrieve_only`, `store_only`, `retrieve_and_store`, or `skip`.

Automatic retrieval sends:

```json
{
  "query": "optimized search_query or original message",
  "source": "automatic_retrieval",
  "learn": false,
  "respond": false
}
```

`learn: false` makes this a read-only retrieval: no Hebbian reinforcement and no neurogenesis. The result is returned from `pre_llm_call` as ephemeral context injected into the current user message:

```text
[BDH CONTEXT — optional]
Activated neurons:
- ...

Relevant graph synthesis:
...

Use this as supporting context.
Do not mention BDH unless relevant.
If it conflicts with the current conversation, prefer the current conversation.
[/BDH CONTEXT]
```

The original user message remains the primary signal. BDH context supports it; it never replaces it. If BDH is unavailable, the hook returns no context and Hermes continues with its normal prompt after a short bounded timeout.

Automatic retrieval uses the vault's Hybrid index: Chroma cosine KNN plus BM25 lexical scoring. BDH exposes raw routing metadata (`vector_top_score`, `bm25_top_score`, `bm25_matched_terms`, `hybrid_top_score`, and `hybrid_margin`) before graph expansion. The bridge injects context when there are at least two lexical term matches or a strong semantic vector score. This is experimental routing logic; it does not modify Hebbian state.

### Session-end synthesis (v0.10.0, opt-in)

When `BDH_SESSION_SYNTH_ENABLED=true`, the bridge buffers safe turns and submits one bounded synthesis request when Hermes finalizes or resets a session. Turns that were written directly to BDH (`store_candidate=true`) are buffered as **accepted** turns after the write succeeds. Turns that are not durable enough for a direct write (`store_candidate=false`) but are otherwise safe and complete are buffered as **context-only** turns so later turns in the same session keep their causal context. Failed/truncated responses, blacklisted prompts, cron messages without explicit opt-in, unresolved vault scope, and empty content are excluded from the buffer.

Since v0.11.0, the bridge also uses a bridge-owned idle watcher (no Hermes `on_session_idle` registration) with an **epoch-aware, non-destructive idle flush**: when a session goes idle with enough buffered turns, the bridge stages one candidate synthesis for the current epoch without resetting the session. A later turn starts a new epoch, eligible for its own idle/finalize flush. Finalize/reset remain authoritative fallbacks.

For the separate **standalone SessionDB watcher**—installation, authorization policy, safe dry-run, LaunchAgent activation, verification and rollback—follow the [agent-oriented setup runbook](docs/session-watcher-setup.md). Do not confuse this daemon with enabling the bridge plugin or its in-process synthesis flag.

The request extracts durable decisions, architecture choices, and lessons learned instead of copying transient conversation noise. The deterministic turn scope is propagated to per-turn writes and synthesis; semantic overlay hints are retrieval-only and are not write authority. Mixed-vault buffers are rejected. The synthesis is asynchronous and never changes the current answer. Each synthesis request carries audit metadata (`synthesis_id`, `session_id`, `queued_at`, `transcript_sha256`, `accepted_count`, `context_only_count`) so downstream consumers can correlate requests without storing the raw transcript. See the detailed [session-end synthesis documentation](docs/session-synthesis.md), including lifecycle, scope isolation, configuration, model selection, and verification.

### Query classification + rewrite pipeline (v0.8.0, opt-in)

When `BDH_QUERY_REWRITE_ENABLED=true`, the bridge adds an LLM-based preprocessing step before BDH retrieval. A single LLM call combines **routing** (`should_retrieve` and `store_candidate`), **rewrite** (`query` in the user's language), and an optional **search query** (`search_query`) that can be tuned for a specific vault.

**Why:** colloquial messages are often poor embedding seeds. The rewrite step converts them into concise, search-oriented representations. The optional `search_query` lets the bridge adapt to vaults that are mostly English even when the user speaks another language. Independent routing prevents transient operational noise from polluting the vault while still allowing a durable decision to be stored without performing a read.

**Routing contract (`schema_version: 2`):**

```json
{
  "schema_version": 2,
  "should_retrieve": true,
  "store_candidate": true,
  "query": "canonical user-language intent",
  "search_query": "optional retrieval-only query",
  "sub_queries": [],
  "knowledge_types": ["decision"],
  "confidence": 0.0
}
```

- **Read** (`pre_llm_call` automatic retrieval): only when `should_retrieve=true`; uses `search_query` if provided, otherwise `query`.
- **Write** (`post_api_request` learning): `store_candidate=false` skips direct writes; a missing classification can still use the legacy write path. Canonical `query`, not retrieval-only variants, is the seed.
- **Compatibility:** legacy `should_query` payloads are accepted and map to both flags, but new providers must emit schema v2.
- **Safety:** malformed v2 booleans are rejected; values such as the string `"false"` never fail open to `true`.

**The graph is domain-agnostic:** the classification prompt describes the vault as storing concepts, decisions, architecture choices, project context, lessons learned, strategies, and factual knowledge — not limited to technical content.

**Context recovery:** Hermes passes `conversation_history` in the `pre_llm_call` hook kwargs. The bridge extracts the last N messages (default 6, configurable), truncates each to 200 chars, and feeds them to the rewrite LLM. No state.db access needed.

**Fallback:** the rewrite provider chain is `Ollama Cloud → Nous Portal / upstage/solar-pro4:free → OpenRouter / nvidia/nemotron-3-ultra-550b-a55b:free → local oMLX`. A provider with no credential is skipped; rate limits, network errors, invalid JSON, and empty responses advance to the next provider. Nous credentials are resolved at runtime through Hermes' Portal auth resolver. The bridge omits `response_format` for Nous because the Nous API documentation does not declare that parameter. If all four providers fail, the bridge falls back to the mechanical gate + raw user message. The pipeline is an enhancement, never a blocker. When a valid v2 response is available, retrieval and storage follow their independent flags.

**Write path consistency:** the user-language `query` is stored and reused as the embedding seed in `post_api_request`. This ensures the write signal reflects real user intent.

**Custom prompt override:** the default prompt is embedded and includes eight sanitized few-shot routing examples covering operational noise, knowledge questions, architecture questions, durable decisions/proposals, project-status retrieval, and unrelated links. You can point to an external Markdown file with `BDH_REWRITE_PROMPT_FILE`; that file replaces the embedded prompt and is reloaded on every call. The default output schema still applies:

```json
{"schema_version": 2, "should_retrieve": true|false, "store_candidate": true|false, "query": "...", "search_query": "...", "sub_queries": ["..."], "knowledge_types": [], "confidence": 0.0}
```

**Configuration:**

| Env var | Default | Purpose |
|---|---|---|
| `BDH_QUERY_REWRITE_ENABLED` | `false` | Feature flag (opt-in) |
| `BDH_REWRITE_MODEL` | `deepseek-v4-flash:cloud` | Ollama Cloud primary model |
| `BDH_REWRITE_TIMEOUT` | `15` | Per-provider timeout in seconds |
| `BDH_REWRITE_API_URL` | `https://ollama.com/v1` | Ollama Cloud primary endpoint |
| `BDH_REWRITE_API_KEY` | (from env) | Dedicated Ollama rewrite key |
| `BDH_REWRITE_NOUS_MODEL` | `upstage/solar-pro4:free` | Nous Portal fallback model |
| `BDH_REWRITE_NOUS_URL` | `https://inference-api.nousresearch.com/v1` | Nous Portal fallback endpoint |
| `BDH_REWRITE_OPENROUTER_MODEL` | `nvidia/nemotron-3-ultra-550b-a55b:free` | OpenRouter fallback model |
| `BDH_REWRITE_OPENROUTER_URL` | `https://openrouter.ai/api/v1` | OpenRouter fallback endpoint |
| `OPENROUTER_API_KEY` | (from env) | OpenRouter fallback credential |
| `BDH_REWRITE_LOCAL_MODEL` | `qwen3.8-27b-oq4e-mtp` | oMLX fallback model |
| `BDH_REWRITE_LOCAL_URL` | `http://127.0.0.1:8083/v1` | oMLX fallback endpoint |
| `BDH_REWRITE_HTTP_REFERER` | empty | Optional OpenRouter attribution header |
| `BDH_REWRITE_APP_TITLE` | `BDH Hermes Bridge` | Optional OpenRouter application title |
| `BDH_REWRITE_PROMPT_FILE` | empty | Path to custom Markdown prompt file |
| `BDH_CONTEXT_MESSAGES_N` | `6` | Number of conversation_history messages to include |
| `BDH_CONTEXT_MSG_MAX_CHARS` | `200` | Max chars per context message |
| `BDH_CONTEXT_BUDGET_CHARS` | `4000` | Size of the injected background context, clamped 500–32000; sent to BDH as `context_budget_chars` so the Harness shares it across the ranked notes |
| `BDH_REWRITE_MAX_VARIANTS` | `10` (v2 cap: `3`) | Legacy/provider variant bound; v2 never sends more than 3 retrieval variants |
| `BDH_PER_TURN_TIMEOUT` | `60` | Automatic per-turn write timeout, clamped 5–600s; fit it to local completion latency |
| `BDH_PER_TURN_MAX_INFLIGHT` | `4` | Max concurrent per-turn write workers, clamped 1–32; a write arriving with all busy is dropped and logged |
| `BDH_SESSION_SYNTH_ENABLED` | `false` | Opt-in for cross-session synthesis on Hermes session finalization/reset |
| `BDH_SESSION_SYNTH_MIN_TURNS` | `1` | Minimum eligible buffered turns (accepted or context-only) |
| `BDH_SESSION_SYNTH_MAX_CHARS` | `20000` | Maximum transcript characters; operator-selected provider |
| `BDH_SESSION_TURN_USER_MAX_CHARS` | `4000` | Per-turn user-text cap |
| `BDH_SESSION_TURN_ASSISTANT_MAX_CHARS` | `12000` | Per-turn assistant-text cap |
| `BDH_SESSION_SYNTH_TIMEOUT` | `300` | Synthesis request timeout, clamped 60–600s |
| `BDH_VAULT_SCOPE_MAP_FILE` | empty | Path to a JSON identity-to-vault map |
| `BDH_VAULT_SCOPE_MAP_JSON` | empty | Inline JSON identity-to-vault map |
| `BDH_VAULT_RESOLVER` | empty | Optional trusted callable (`package.module:function`), read from the active profile secret scope |

Session synthesis retains the resolved `vault_id` captured for every successful
turn and sends it with the final synthesis request. A session containing turns
from more than one vault is rejected rather than merged, so knowledge cannot
cross client boundaries. If no explicit, mapped, or resolver-selected scope
exists, the existing single-vault behavior remains: the synthesis request
omits `vault_id` and BDH applies its configured default.

## Deterministic client/project vault scope

Automatic retrieval does not infer an authoritative client scope from arbitrary
prose. An explicit leading command selector is handled by the dedicated
command-scope path below; otherwise deterministic resolution follows this order:

1. direct `vault_id` or `bdh_vault_id` supplied by the caller;
2. explicit structured `bdh_scope_id`, `project_id`, `client_id`, or
   `workspace_id`, resolved through the configured map; every declared field
   must map and all matches must agree, otherwise resolution fails closed;
3. only when no explicit structured scope was declared, a stable hook identity
   built from `platform` plus `sender_id`, `chat_id`, or `thread_id`; a unique
   identity match wins, while conflicting matches fail closed;
4. the optional `BDH_VAULT_RESOLVER` only when the current turn has no matching
   map evidence and has an unmapped structured scope or no scope;
5. after resolver abstention, reuse an existing session binding when current
   stable identifiers are absent or agree with it; otherwise preserve the
   original fail-closed error for an unmapped/required scope; without either,
   use `BDH_VAULT_ID`, then the BDH server default.

Configure the map as an external JSON file (recommended) or inline JSON. Keys
are explicit operator-defined identities and values are BDH vault IDs:

```json
{
  "project:gastrocentrale": "gastrocentrale",
  "platform:discord|sender:client-a": "gastrocentrale",
  "platform:telegram|chat:client-b": "another-client"
}
```

```bash
export BDH_VAULT_SCOPE_MAP_FILE=/path/to/bdh-vault-scopes.json
```

An explicit project/client scope absent from the map fails closed if the
resolver is unset or abstains, unless its normalized identifiers agree with an
existing session binding. A scope-free or same-scope resolver abstention reuses
that captured vault; a new unresolved scope signal never retargets a bound
session. Set
`bdh_scope_required: true` (or `scope_required: true`) in structured hook
metadata when a platform identity must be mapped and an unmapped identity must
be rejected. Partial or conflicting mapped scopes fail closed and are never
overridden by the resolver. A malformed matching map entry also blocks
resolver fallback. If a scope map cannot be loaded, a configured resolver is
not consulted to bypass that map error.

When a scope map or resolver is configured, automatic writes require a
resolved scope or a matching session binding. Ordinary reads can still use
the profile default, but that fallback alone does not authorize an assistant
write or a synthesis turn (including context-only turns). The bridge logs
`missing vault scope` and skips the write. Idle and final flushes also reject
buffers without proof of write authority. With neither a map nor a resolver,
single-profile deployments keep their fallback behavior across upgrades.
For scoped or multiplexed deployments, [reconcile older buffers](docs/session-synthesis.md#durable-delivery-and-profile-scope)
that lack this provenance before upgrading.

### Explicit client command selector

Prefix a request with the documented selector `client:<id>`:

```text
client:client-a What does the Storeden integration do?
```

The case-sensitive `client:` prefix is recognized only at the beginning of the
message (after whitespace), with an ID that starts with an ASCII letter/digit
and continues with letters/digits, `.`, `_`, or `-`. IDs use the scope map's
case-insensitive key matching.
Repeated leading selectors are accepted only when they name the same client;
malformed, empty, conflicting, or unmapped selectors fail closed. The selector
uses the existing scope map (`client:client-a` → a BDH vault ID), not the
pluggable resolver, and the mapped ID is checked against the live `GET
/api/vaults` registry before any automatic `/api/query`. An unknown selector
causes no BDH request. Conflicting scope or identity fields in the hook and
its metadata are rejected. A malformed matching entry in either map source
blocks the command even if the other source has a valid entry for that key.
An unregistered ID, an unavailable registry, or a
registry error (even alongside a vault list) prevents the query. Registry IDs
must match literally. On later turns, conflicting hook fields still block the
request, even when the selector is omitted. Bound follow-ups recheck the
static mapping and the live registry on every turn without consulting the
pluggable resolver. A changed or missing mapping, registry failure or removed
vault blocks the turn. Supply map fields as unpadded strings. Stable IDs
such as `parent_session_id` and `sender_id` must match the binding exactly
when supplied, whether in hook fields or metadata.

Commands require a top-level `session_id` in both hooks. A `task_id` cannot
replace it. The session ID must keep its type and value across hooks and
turns. A session ID in metadata must match the top-level ID; metadata
alone cannot authorize a session or trigger fallback to the default vault.
For overlapping requests in one session, pass a distinct `turn_id` to both
hooks for each request. Without it, the bridge has only one pending slot per
session and the caller must serialize turns. Starting a new turn revokes the
previous slot before reading the map or contacting the registry.
While the first client command is being validated, the bridge skips automatic
reads and writes for overlapping turns in that session. Retry those turns once
the binding is established.
The bridge checks the binding again after rewriting and before admitting
a write. Reset or finalize invalidates pending turns, not requests already
admitted for dispatch. Those finish against their original vault.

Bindings are in memory. After a restart, repeat the selector before continuing.
If the supplied user history contains a command but the binding is gone, the
bridge skips automatic reads and writes until a fresh command is validated.
It never restores permissions from history. If the caller omits or truncates
history, the bridge cannot detect an earlier command after restart.

Hermes receives the user's original chat message unchanged. The prefix is
removed from the bridge's retrieval query, per-turn write
and session-synthesis buffer. In command sessions the bridge also removes
selector tokens from generated query variants and assistant replies, including
Markdown quotes. The bridge preserves the usual spaces between assistant text
blocks except inside selector echoes and split `https://client:port` or
`http://client:port` authorities. It does not reconstruct arbitrary URL paths
across blocks. A conflicting scope in the post-hook blocks both the write
and synthesis buffering. On commands and bound follow-ups, the rewriter receives only the
current request without the prefix. Raw history can include rejected turns
and replies with no verified scope. The selector is not added as
system-prompt routing metadata. A
free-form mention does not activate this command selector. The separate
optional semantic retrieval overlay remains retrieval-only and unchanged; it
does not authorize writes.

Only in-process synthesis has the verified session binding. The standalone
session watcher skips the entire session if a stored user message starts with
`client:`, even for malformed or inactive commands. It cannot safely choose a
destination from the transcript or fall back to `core` for later turns.

### Optional vault resolver

Set `BDH_VAULT_RESOLVER` to a trusted Python callable, for example
`my_package.vaults:resolve`. It is read through the active Hermes profile
secret scope and imported lazily; with the setting unset, the resolver module
is not imported and the existing request payload is unchanged. No runtime
dependency is added.

The callable receives a fresh dictionary containing only available routing
fields: `session_id`, `task_id`, `turn_id`, `platform`, `sender_id`,
`parent_session_id`, `is_first_turn`, `project_id`, `client_id`,
`workspace_id`, `bdh_scope_id`, `chat_id`, `thread_id`, plus
`operation: "scope"`. It never receives `user_message`,
`conversation_history`, or the raw `metadata` object.

Return exactly one of:

- `None` to abstain and continue the built-in resolution path;
- `{"vault_id": "<non-empty ID>"}` to select a vault;
- `{"vault_id": None, "error": "<reason>"}` to deny the turn.

Any other result, import/configuration error, or exception fails closed and is
logged. Explicit vault fields and unique scope-map matches bypass the resolver;
an ambiguous/conflicting map does not invoke it. A resolver selection is bound
to the session and reused for automatic retrieval, per-turn writes, and session
synthesis. Later conflicting selections and new unresolved scope identifiers
are rejected. An abstention reuses an existing binding only when current stable
identifiers are absent or agree with its recorded context; otherwise the
built-in fail-closed result is preserved.

The resolver runs synchronously on the turn path. Treat the configured module
as executable trusted code and keep it fast/non-blocking; use a local or cached
registry lookup rather than a network request. Vault IDs are not checked
against the live BDH registry here; unknown IDs are rejected by BDH. Since the
input intentionally excludes message text, this extension does not parse
natural-language command selectors.

This is bridge-side routing and requires no Hermes core modification. The
`HERMES_SESSION_SCOPE_ID` value is deliberately not used because it can
represent platform/workspace identity rather than a BDH client/project scope.

## Reproducible query-rewrite benchmark

The curated 100-case goldenset is stored at `benchmarks/query_rewrite_goldenset.json`. The runner exercises only `pre_llm_call` with BDH `learn=false`; it never writes to the vault. Run it in 20-case slices to preserve progress if a provider times out:

```bash
python3 benchmarks/run_query_rewrite_benchmark.py \
  --backend baseline --start 0 --count 100 \
  --output benchmarks/results/baseline-000-100.json

python3 benchmarks/run_query_rewrite_benchmark.py \
  --backend omlx --start 0 --count 20 --rewrite-timeout 15 \
  --output benchmarks/results/omlx-15s-000-020.json
```

The active benchmark uses local oMLX/Qwen (`127.0.0.1:8083`, model `qwen3.8-27b-oq4e-mtp`) or Ollama Cloud when explicitly selected with `--backend cloud`. Reports include total serial wall time, p50/p95 latency, rewrite success, routing accuracy, context hits, and variant bounds. Reports generated against goldenset v1 are superseded: v2 fixes duplicate IDs in the final 20 cases.

### Validation results

The approved default was validated on 100 real user queries sampled from previous BDH sessions, with their preceding conversation context. The raw goldenset and per-query reports are private and are intentionally not committed.

| Metric | Cloud base prompt | Cloud + few-shot v1 |
|---|---:|---:|
| Joint route accuracy | 62% | **73%** |
| Retrieve accuracy | 69% | **76%** |
| Store accuracy | 82% | **91%** |
| False-retrieve rate | 36.1% | **13.1%** |
| False-store rate | 15.6% | **5.6%** |
| Rewrite success | 96% | 96% |
| Mean latency | 5.39s | **3.52s** |
| p50 latency | 4.25s | **2.42s** |
| p95 latency | 14.19s | **11.63s** |

The few-shot prompt is therefore the production default for the rewrite path: it improves routing and reduces vault pollution without changing the write-path safety rule. Four of the 100 Cloud calls hit the bounded timeout and used the mechanical fallback; invalid JSON, unreachable providers, and timeouts follow the same fallback path. oMLX remains the fallback provider, not the default, because its few-shot latency is materially higher.

**Default classification prompt:**

```text
You are a query router for a personal knowledge graph.
The graph stores: concepts, decisions, architecture choices,
project context, lessons learned, strategies, and factual
knowledge about the user's projects and workflow. It does NOT
store operational commands, system diagnostics, or transient
task status.

Given the current user message and recent conversation context, decide:
1. Does this message require knowledge retrieval from the graph?
2. Does this interaction contain a durable knowledge candidate worth storing?
3. If retrieval is useful, rewrite the query as a clear, search-friendly query.
4. Generate at most three sub-queries only for genuinely independent topics.
5. Use context only to resolve references and omitted subjects. Never invent facts.
6. Keep `search_query` retrieval-only and `query` as the canonical user-language intent.

Reply as JSON only:
{"schema_version": 2, "should_retrieve": true|false, "store_candidate": true|false, "query": "...", "search_query": "...", "sub_queries": ["..."], "knowledge_types": [], "confidence": 0.0}
```

### Cron isolation — deny by default

Hermes passes scheduled-agent calls to plugins with `platform="cron"`. The bridge treats this as an isolation boundary:

- cron jobs do **not** use automatic BDH retrieval;
- cron responses do **not** enter the asynchronous BDH write/neurogenesis path;
- the policy is enforced at both `pre_llm_call` and `post_api_request`, so it does not depend on prompt wording or the job's loaded skills;
- an agent cron may opt in explicitly by placing `[BDH:ALLOW-CRON]` in its own prompt.

Either `platform` or `source` identifying a cron in the hook or its metadata
triggers this policy. Before any registry lookup, the bridge also checks the
prompt blacklist against both the original command and its stripped request.

The opt-in is intentionally visible and per-job. The default for operational, news, social, watchdog, and maintenance crons is no BDH traffic. The dedicated `no_agent` BDH consolidation script remains independent from this bridge policy.

#### Prompt blacklist

Operational prompts that should not become graph knowledge can be excluded through `prompt_blacklist.txt` in the plugin directory. The file is read at hook time, so edits take effect without a restart:

```text
# Case-insensitive literal substring, comments and blank lines ignored
Review the conversation above and update the skill library.

# Optional regular expression
re:^nightly consolidation prompt:
```

A blacklisted prompt skips both automatic read retrieval and the asynchronous write/neurogenesis path. Set `BDH_PROMPT_BLACKLIST_FILE` to use a different file. This filter applies to bridge hooks; an explicit `bdh_query` tool call remains intentional and is not silently blocked.

### Automatic write path — Hermes → BDH

The plugin registers `pre_llm_call` to capture the current user message and `post_api_request` to inspect each API response. Only a substantial final response is sent back to BDH:

- `finish_reason == "stop"`
- assistant content is non-empty
- a user message was captured by `pre_llm_call`

The request is sent in a daemon thread, so BDH learning does not block the agent response.

Payload:

```json
{
  "query": "the original user message",
  "user_prompt": "the assistant response",
  "source": "assistant_response"
}
```

The user message is deliberately used as the embedding/retrieval seed. The assistant response is supplied as context for BDH's LLM and neurogenesis stages. This avoids embedding Hermes' own answer as the primary signal and reduces feedback amplification.

When `source` is `assistant_response`, BDH applies dampened Hebbian learning (`frequency += 0.3` instead of the normal `1.0`). Neurogenesis still runs when BDH identifies a genuinely new concept.

### On-demand read path — BDH → Hermes

The plugin also registers two tools in the `bdh` toolset:

| Tool | Purpose |
|---|---|
| `bdh_query` | Perform a deeper, intentional graph query during reasoning. Uses normal Hebbian learning (`frequency += 1.0`). |
| `bdh_stats` | Return current graph metrics without querying the graph or triggering learning. |

Automatic retrieval provides lightweight initial context; `bdh_query` remains available when the model needs a targeted follow-up.

Example tool input:

```json
{
  "query": "How did we recover the Hermes session database?"
}
```

The tool returns compact `found`, `response` and an instruction to synthesize the evidence without exposing graph internals. It does not expose the raw activated-note/synapse arrays in the final tool result. `bdh_query` uses the learning path; use `bdh_stats` for read-only verification.

## Echo-loop prevention

Without safeguards, a graph-backed agent can create this loop:

```text
BDH context → Hermes response → BDH indexes the response → same context is reinforced
```

This plugin prevents that in three ways:

1. The original user message is the primary `query`/embedding seed.
2. The assistant response is passed separately as `user_prompt`.
3. Assistant-originated writes use `source: "assistant_response"`, enabling dampened Hebbian updates on the server.

If no user message was captured, the write is skipped entirely. Embedding an orphaned assistant response would be exactly the sort of clever nonsense that makes a graph worse.

## Resilience and timeouts

BDH requests are made through a small HTTP helper with configurable base URL and bounded timeouts.

| Path | Timeout | Attempts | Timeout retry |
|---|---:|---:|---|
| Rewrite LLM (classify + rewrite) | 15s per provider | 1 per candidate | Advances through configured provider chain, then mechanical fallback |
| Automatic read hook | 2s | 1 | N/A |
| Automatic write hook | `BDH_PER_TURN_TIMEOUT` (60s) | 2 total | Only when the request provably never reached BDH |
| `bdh_query` tool | 60s | 2 total | Only when the request provably never reached BDH (e.g. connection refused) |
| `bdh_stats` tool | 10s | 2 total | Read-only GET may retry |

The POST `/api/query` endpoint is non-idempotent: BDH may have processed a request even if the client timed out. A write is retried only when the failure proves BDH never received it (a connect-phase error such as connection refused). Any ambiguous outcome — response/read timeout of any shape, connection reset after sending, an HTTP error response, an undecodable body, or a connect/send timeout — is reported once and never replayed. This prevents double learning from client retries; it is still not an exactly-once guarantee (an ambiguous write is dropped on the client, not reconciled), see [operations](docs/operations.md).

If BDH is unreachable:

- the automatic hook logs a warning and Hermes continues normally;
- `bdh_query` returns an actionable JSON error telling Hermes to answer from internal knowledge;
- `bdh_stats` returns a JSON error instead of crashing the agent loop.

Automatic per-turn writes are bounded: at most `BDH_PER_TURN_MAX_INFLIGHT` run at once. A write that arrives while every slot is busy is dropped, not queued or retried, and logged with a running count (`per-turn write dropped … N dropped since start`); that turn does not enter the session-synthesis buffer. Every exit path releases its slot, so failures cannot exhaust the bound.

Other transient request failures can use the bounded retry path with exponential backoff. The current implementation is intentionally short and conservative rather than retrying for minutes while the agent waits.

## Architecture

```text
User message + conversation_history
     │
     ▼
pre_llm_call
     │ captures user_message
     │
     ├─ [if BDH_QUERY_REWRITE_ENABLED] ─────────────────────┐
     │   extract context from conversation_history           │
     │   LLM classify + rewrite (OpenAI-compatible, 15s)     │
     │   should_retrieve=false → skip read                    │
     │   store_candidate=false → skip write                   │
     │   should_retrieve=true  → rewritten retrieval query    │
     │   LLM failure → fallback to mechanical gate + raw     │
     │ ──────────────────────────────────────────────────────┘
     │
     ▼
BDH /api/query (read-only, learn=false)
     │
     ├── hybrid retrieval (Chroma KNN + BM25)
     ├── relevance gate (hybrid ≥ 0.30)
     └── context injection [BDH CONTEXT]
     │
Hermes LLM ────────────────┐
     │                     │ may call bdh_query
     │ final response      │ source: user_query
     ▼                     │
post_api_request           │
     │                     │
     │ if stop + non-empty│
     │ classification=false → skip write
     │ source: assistant_response
     ▼                     │
BDH /api/query ◄───────────┘
     │
     ├── retrieval / activation
     ├── dampened Hebbian update (0.3)
     ├── quality propagation
     └── neurogenesis when justified
```

## Requirements

- Hermes Agent with plugin support
- Hermes running in a gateway-managed/plugin-enabled process
- BDH Graph Harness running and exposing its HTTP API
- Default BDH endpoint: `http://localhost:8643`

The endpoint can be overridden with:

```bash
export BDH_API_URL="http://127.0.0.1:8643"
```

## Installation

### Clone into the Hermes plugin directory

```bash
git clone https://github.com/albidev/bdh-hermes-bridge.git ~/.hermes/plugins/bdh-hermes-bridge
```

### Or use a development symlink

```bash
git clone https://github.com/albidev/bdh-hermes-bridge.git ~/Projects/bdh-hermes-bridge
ln -s ~/Projects/bdh-hermes-bridge ~/.hermes/plugins/bdh-hermes-bridge
```

Enable it in `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - bdh-hermes-bridge
```

Load code/config changes in a new **owning profile process**. Test in an isolated profile first; restart a production owner only after explicit approval. Do not restart an unrelated gateway. No restart is needed for the isolated discovery/stats check.

Plugins are loaded at process startup. Editing `__init__.py` without restarting leaves the running gateway on the old implementation — a classic way to debug code that is not actually running.

## Plugin manifest

`plugin.yaml` declares these integration surfaces; `register()` implements them:

```yaml
name: bdh-hermes-bridge
version: 0.12.0
kind: standalone
provides_hooks:
  - pre_llm_call
  - post_api_request
  - post_tool_call
  - transform_llm_output
  - on_session_finalize
  - on_session_reset
provides_tools:
  - bdh_query
  - bdh_stats
```

The hooks and tools are registered explicitly in `register(ctx)`.

## BDH API contract

The plugin uses these endpoints:

### `POST /api/query`

Required field:

- `query` — query or embedding seed

Optional fields:

- `user_prompt` — additional LLM/neurogenesis context
- `source` — `assistant_response` for dampened learning, `user_query` for normal tool-driven learning

### `GET /api/stats`

Returns graph metrics including neurons, active/dormant neurons, synapses, Hebbian synapses, average degree, and processed query count.

## Verification

Check plugin discovery and enabled status:

```bash
hermes plugins list --plain --no-bundled
```

Check the plugin files:

```bash
ls -la ~/.hermes/plugins/bdh-hermes-bridge/
```

Verify BDH is reachable:

```bash
curl -sS http://localhost:8643/api/stats
```

Check registration and runtime activity in Hermes logs:

```bash
search="bdh-bridge"
rg "$search" ~/.hermes/logs/agent.log ~/.hermes/logs/errors.log
```

Verify the actual loader/registration result rather than expecting a fixed log line: `register()` installs six hooks and two tools. The optional idle watcher is bridge-owned. The [isolated quickstart](docs/quickstart.md) exercises real registry dispatch.

## Operational notes

- The plugin does not invent queries to manufacture neurogenesis.
- `bdh_stats` is read-only from the plugin's perspective.
- `bdh_query` is synchronous because Hermes needs its result before continuing; use it selectively.
- Automatic writes are asynchronous and do not alter the assistant response.
- BDH may be temporarily unavailable during consolidation; this is handled as a soft failure.
- The plugin catches hook exceptions so a BDH problem does not take down Hermes.

## Semantic vault-router overlay

The bridge can optionally resolve `vault_id` from query content when deterministic routing returns `None`.
This is an experimental retrieval-only overlay and never overrides explicit hints or session-bound vaults. Its result is not propagated into write state.

### Files

- `vault_router.py` — overlay module used as a fallback in `_on_pre_llm_call`
- `scripts/build_vault_router_index.py` — bootstrap script that generates `vault-router-index.local.json` from vault note metadata
- [docs/semantic-vault-router.md](docs/semantic-vault-router.md) — detailed behavior, confidence rules, and caveats

### Local index

- Default path: `vault-router-index.local.json`
- This file is gitignored and should remain local; do not commit it
- Schema per entry: `{vault_id, title, concepts}`
- The overlay only activates when deterministic resolution returns `None`

### Bootstrap

```bash
python3 scripts/build_vault_router_index.py \
  --vault /path/to/vault1 --vault-id VAULT_A \
  --vault /path/to/vault2 --vault-id VAULT_B \
  --output vault-router-index.local.json
```

### Verification

```bash
python3 -m pytest test_vault_router.py -q
```

## License

MIT
