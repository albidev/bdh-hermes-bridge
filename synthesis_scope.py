"""Fail-closed admission gate for session/room synthesis vault routing.

Background
----------
Synthesis is a *write* path: it can create notes in a vault. The previous
recovery path resolved a vault from the transcript text through the semantic
vault router overlay (``vault_router.suggest_vault``). That is a substring
match over an operator-maintained concept index, so any session that merely
*mentions* a client's vocabulary was routed into that client's vault — even
when the session was served by an unrelated profile and contained no client
work at all.

Topic is not authority. The actor is. This module authorises a synthesis
target from explicit actor signals only:

1. an **addressed actor** — a bot mentioned by handle in a user message
   (``@somebot``). This is the most explicit signal available: it says who was
   asked to do the work, which is independent of which profile happened to
   serve the run;
2. an explicit room registry entry (``room_vaults.json``), provided no member
   profile contradicts it;
3. the serving profile name, matched against configured profile prefixes;
4. the room's non-default member profiles, when they agree on one vault;
5. a **verified default-profile 1:1 session**, only when the local policy
   explicitly opts into Core and the watcher found it in the default SessionDB;
6. otherwise -> ``None``: no synthesis. There is deliberately no implicit fallback.

Signals 2-4 describe *who ran the session*. Signal 1 describes *who was
addressed*, and is what catches a session whose runner profile is unrelated to
the work (e.g. a client task run from a default profile).

Only ``@handle`` tokens are read from message text — never the surrounding
prose. The handle pattern and the handle -> vault mapping are configuration:
this module ships the mechanism, an operator supplies the names.

The policy file is local and gitignored; mappings are operator config, not
repository content. Absent or invalid policy means "synthesize nothing",
which is the safe direction for a write path.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

logger = logging.getLogger(__name__)

DEFAULT_POLICY_PATH = "synthesis-policy.local.json"
POLICY_ENV = "BDH_SYNTHESIS_POLICY_FILE"
ROOM_REGISTRY_ENV = "BDH_ROOM_VAULT_REGISTRY"

# A room with no vault in the registry is not a synthesis scope by itself; the
# member-profile rule still applies, but only for profiles the operator listed.
_DEFAULT_PROFILE_NAMES = frozenset({"", "default", "none"})

# An addressed actor: ``@handle`` where handle is a bot/profile identifier.
# Match whole tokens in priority order. A dotted email domain may follow a
# Unicode local part. Otherwise use the handle alphabet for word boundaries
# so unspaced text (请@alice) and adjacent actors (@alice@bob) still work.
_MENTION_TOKEN_RE = re.compile(
    r"(?<=\w)@[\w-]+(?:\.[\w-]+)+"  # email
    r"|(?<![A-Za-z0-9_])(?:"
    r"@[A-Za-z0-9_.-]+/(?![A-Za-z][A-Za-z0-9+.-]*:\S)"  # scope, not /scheme:...
    r"[A-Za-z0-9_~-][A-Za-z0-9._~-]*(?:@[A-Za-z0-9._~-]+)?"  # package and tag
    r"|(?P<actors>(?:@[A-Za-z0-9][A-Za-z0-9_.-]{0,63})+)"
    r")"
)


@dataclass(frozen=True)
class SynthesisPolicy:
    """Authorised actor -> vault mappings plus room-registry opt-in.

    ``mention_prefixes`` map an addressed handle (or handle prefix) to a vault;
    ``profile_vaults`` map a serving profile name (or prefix) to a vault.
    """

    version: int = 1
    profile_vaults: Mapping[str, str] = field(default_factory=dict)
    mention_prefixes: Mapping[str, str] = field(default_factory=dict)
    allow_room_registry: bool = True
    room_registry_path: str = ""
    allow_default_core_sessions: bool = False

    @property
    def configured(self) -> bool:
        return bool(
            self.profile_vaults
            or self.mention_prefixes
            or self.allow_default_core_sessions
            or (self.allow_room_registry and self.room_registry_path)
        )


_DISABLED = SynthesisPolicy(profile_vaults={}, mention_prefixes={}, allow_room_registry=False)


def _policy_path() -> Path:
    """Resolve the policy file independently of the process working directory.

    A daemon's CWD is not a stable contract, so the fallback is anchored to
    this module's directory. ``BDH_SYNTHESIS_POLICY_FILE`` overrides it.
    """
    raw = os.environ.get(POLICY_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent / DEFAULT_POLICY_PATH


def policy_file_path() -> Path:
    """Return the operator policy path used by both loading and preflight checks."""
    return _policy_path()


def _registry_path(policy: SynthesisPolicy) -> Path | None:
    raw = os.environ.get(ROOM_REGISTRY_ENV, "").strip() or policy.room_registry_path
    if not raw:
        return None
    return Path(raw).expanduser()


def _normalise_prefix_map(raw: Any, field_name: str) -> dict[str, str]:
    """Validate a prefix -> vault mapping; invalid input degrades to empty."""
    if not isinstance(raw, Mapping):
        if raw is not None:
            logger.warning("[synthesis-scope] %s must be an object — ignored", field_name)
        return {}
    result: dict[str, str] = {}
    for prefix, vault in raw.items():
        prefix_text = str(prefix or "").strip().casefold()
        vault_text = str(vault or "").strip()
        if not prefix_text or not vault_text:
            continue
        result[prefix_text] = vault_text
    return result


def validate_policy_document(data: Any) -> str | None:
    """Return a concise schema error for operator policy, or ``None`` when valid."""
    if not isinstance(data, dict):
        return "policy must be a JSON object"
    version = data.get("version", 1)
    try:
        if isinstance(version, bool) or int(version) < 1:
            return "version must be a positive integer"
    except (TypeError, ValueError):
        return "version must be a positive integer"
    for key in ("allow_room_registry", "allow_default_core_sessions"):
        if key in data and not isinstance(data[key], bool):
            return f"{key} must be a boolean"
    for key in ("profile_vaults", "mention_prefixes"):
        if key in data and data[key] is not None and not isinstance(data[key], Mapping):
            return f"{key} must be an object"
    if "room_registry_path" in data and data["room_registry_path"] is not None and not isinstance(data["room_registry_path"], str):
        return "room_registry_path must be a string"
    return None


def load_policy() -> SynthesisPolicy:
    """Load the local synthesis policy; disabled unless explicitly valid."""
    path = _policy_path()
    if not path.exists():
        logger.debug("[synthesis-scope] policy missing at %s — synthesis disabled", path)
        return _DISABLED
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        logger.warning("[synthesis-scope] invalid policy (%s) — synthesis disabled", exc)
        return _DISABLED
    error = validate_policy_document(data)
    if error:
        logger.warning("[synthesis-scope] invalid policy (%s) — synthesis disabled", error)
        return _DISABLED

    return SynthesisPolicy(
        version=int(data.get("version") or 1),
        profile_vaults=_normalise_prefix_map(data.get("profile_vaults"), "profile_vaults"),
        mention_prefixes=_normalise_prefix_map(data.get("mention_prefixes"), "mention_prefixes"),
        allow_room_registry=data.get("allow_room_registry", True),
        room_registry_path=str(data.get("room_registry_path") or "").strip(),
        allow_default_core_sessions=data.get("allow_default_core_sessions", False),
    )




def load_room_registry(policy: SynthesisPolicy) -> dict[str, str]:
    """Load the explicit room_id -> vault registry, if configured."""
    if not policy.allow_room_registry:
        return {}
    path = _registry_path(policy)
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(room_id): str(vault).strip()
        for room_id, vault in data.items()
        if str(room_id).strip() and str(vault or "").strip()
    }


def vault_for_profile(profile_name: Any, policy: SynthesisPolicy) -> str | None:
    """Map a serving profile name to a vault by configured prefix."""
    name = str(profile_name or "").strip().casefold()
    if name in _DEFAULT_PROFILE_NAMES:
        return None
    for prefix, vault in policy.profile_vaults.items():
        if name == prefix or name.startswith(f"{prefix}-"):
            return vault
    return None


def extract_mentions(*texts: Any) -> list[str]:
    """Return the ``@handle`` tokens addressed in *texts*, casefolded, unique.

    Only handle tokens are read. Prose is never inspected, so this cannot
    regress into the textual routing the actor gate replaced.
    """
    seen: list[str] = []
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        for token in _MENTION_TOKEN_RE.finditer(text):
            run = token.group("actors")
            if not run:
                continue
            for handle in run[1:].casefold().split("@"):
                if handle not in seen:
                    seen.append(handle)
    return seen


def vault_for_mentions(mentions: Iterable[Any], policy: SynthesisPolicy) -> str | None:
    """Map addressed handles to a vault by configured prefix.

    Returns ``None`` when nothing matches, and also when the addressed handles
    disagree on a vault: an ambiguous address is not an authorisation, and
    guessing between two customers is exactly the mistake this gate exists to
    prevent.
    """
    matched: set[str] = set()
    for raw in mentions or ():
        handle = str(raw or "").strip().casefold().lstrip("@")
        if not handle:
            continue
        for prefix, vault in policy.mention_prefixes.items():
            if handle == prefix or handle.startswith(f"{prefix}-"):
                matched.add(vault)
                break
    if len(matched) == 1:
        return next(iter(matched))
    if len(matched) > 1:
        logger.warning(
            "[synthesis-scope] addressed actors disagree on a vault (%s) — skipped",
            sorted(matched),
        )
    return None



def _member_profiles(members: Sequence[Any] | None) -> list[str]:
    profiles: list[str] = []
    for member in members or ():
        if isinstance(member, Mapping):
            value = member.get("profile")
        else:
            value = member
        name = str(value or "").strip().casefold()
        if name and name not in _DEFAULT_PROFILE_NAMES:
            profiles.append(name)
    return profiles


def resolve_synthesis_vault(
    *,
    session_profile: Any = None,
    session_mentions: Iterable[Any] | None = None,
    room_id: Any = None,
    room_members: Sequence[Any] | None = None,
    policy: SynthesisPolicy | None = None,
    registry: Mapping[str, str] | None = None,
    trusted_default_session: bool = False,
) -> str | None:
    """Return the authorised vault for a synthesis target, or ``None``.

    ``None`` means "do not synthesize". Callers must never substitute a
    semantic/textual guess for a missing authorisation.

    Precedence is by how explicit the actor signal is. An addressed actor wins
    over the serving profile: being *asked* is a stronger statement about the
    work than being the runner, and it is what routes a client task run from an
    unrelated profile to the right vault.
    """
    active = policy if policy is not None else load_policy()
    if not active.configured:
        return None
    mentions = tuple(session_mentions or ())

    if registry is not None:
        # The policy decides whether the room registry is an authority at all.
        rooms = dict(registry) if active.allow_room_registry else {}
    else:
        rooms = load_room_registry(active)
    member_vaults = {
        vault
        for vault in (vault_for_profile(name, active) for name in _member_profiles(room_members))
        if vault
    }
    # A room with any unauthorised (default) participant is not a client scope:
    # its transcript carries non-client traffic, so it is never synthesized.
    mixed_room = _has_default_member(room_members)

    room_key = str(room_id or "").strip()
    if room_key and room_key in rooms and not mixed_room:
        registry_vault = rooms[room_key]
        # An addressed actor outranks the room's registry entry, but a
        # contradiction is never silently resolved in either direction.
        addressed = vault_for_mentions(mentions, active)
        if addressed is not None:
            if addressed == registry_vault:
                return addressed
            logger.warning(
                "[synthesis-scope] room %s addressed actor -> %s contradicts registry=%s — skipped",
                room_key, addressed, registry_vault,
            )
            return None
        # The serving profile wins when it is itself authorised, so a single
        # profile's work is never labelled with another vault's identity.
        serving = vault_for_profile(session_profile, active)
        if serving is not None:
            if member_vaults and registry_vault not in member_vaults:
                logger.warning(
                    "[synthesis-scope] room %s registry=%s contradicts member profiles %s — skipped",
                    room_key, registry_vault, sorted(member_vaults),
                )
                return None
            return serving
        # No authorised serving profile (e.g. a driverless room): the registry
        # entry is the authorisation, but only while no member profile says
        # otherwise. Ambiguity is never resolved by guessing.
        if member_vaults and member_vaults != {registry_vault}:
            logger.warning(
                "[synthesis-scope] room %s member profiles %s disagree with registry=%s — skipped",
                room_key, sorted(member_vaults), registry_vault,
            )
            return None
        return registry_vault

    # An addressed actor is the strongest signal: it names who was asked to do
    # the work, independently of the profile that served the run.
    addressed = vault_for_mentions(mentions, active)
    if addressed is not None:
        return addressed

    # An explicitly opted-in default-profile 1:1 session may write to Core,
    # but only when its caller verified the session lives in the default DB.
    # Unknown/ambiguous @mentions and rooms must never fall back to Core.
    if (active.allow_default_core_sessions and trusted_default_session
            and str(session_profile or "").strip().casefold() == "default"
            and not mentions and not room_key and not room_members):
        return "core"

    # No serving-profile fallback for client vaults, and that is the point of
    # this function's actor model. A client profile says which agent RAN the
    # turn, not what the work belongs to: a chat opened in a client profile to
    # work on Hermes/BDH is served by that profile and would be filed into the
    # client vault on every idle pass, with no residual signal distinguishing it
    # from real client work. Profile identity stays authoritative in the room branch
    # above, where it is corroborated by the registry entry and the full
    # membership; on its own it is not an authorisation.
    #
    # A 1:1 session therefore needs an addressed actor. Without one it is
    # unscoped: losing a synthesis is recoverable, contaminating a client vault
    # is not.
    if len(member_vaults) == 1 and not mixed_room:
        return next(iter(member_vaults))

    return None



def _has_default_member(members: Sequence[Any] | None) -> bool:
    """True when a room has any non-authorised (default) participant.

    A mixed room is not a client scope: its transcript contains non-client
    traffic, so it must not be synthesized into the client's vault.
    """
    for member in members or ():
        value = member.get("profile") if isinstance(member, Mapping) else member
        if str(value or "").strip().casefold() in _DEFAULT_PROFILE_NAMES:
            return True
    return False
