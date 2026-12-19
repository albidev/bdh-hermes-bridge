"""Client command syntax shared by the bridge and the standalone session guard.

Parsing never grants access. Only the live hook can validate scope and bind a vault.
"""

import json
import re


_SELECTOR = re.compile(r"client:([A-Za-z0-9][A-Za-z0-9._-]*)(?=\s|$)")
_CONTENT_JSON_PREFIX = "\x00json:"  # Hermes SessionDB structured content sentinel


def has_client_prefix(text: str) -> bool:
    return text.lstrip().startswith("client:")


def parse_client_command(message):
    """Return (present, client ID, body, error) for leading selectors only."""
    if not isinstance(message, str) or not has_client_prefix(message):
        return False, None, message, None
    remaining = message.lstrip()
    client_id = None
    while has_client_prefix(remaining):
        match = _SELECTOR.match(remaining)
        if match is None:
            return True, None, "", "malformed explicit client selector"
        if client_id is not None and client_id.casefold() != match[1].casefold():
            return True, None, "", "conflicting explicit client selectors"
        client_id = match[1]
        remaining = remaining[match.end():].lstrip()
    if not remaining:
        return True, None, "", "client selector requires a request"
    return True, client_id, remaining, None


def unsafe_for_session_replay(content) -> bool:
    """Veto command sessions, including malformed selectors and split text blocks."""
    if not isinstance(content, str):
        return content is not None
    if not content.startswith(_CONTENT_JSON_PREFIX):
        return has_client_prefix(content)
    try:
        decoded = json.loads(content[len(_CONTENT_JSON_PREFIX):])
    except (ValueError, RecursionError):
        return True
    blocks = decoded if isinstance(decoded, list) else [decoded]
    parts = []
    for block in blocks:
        text = block.get("text", "") if isinstance(block, dict) else block
        if not isinstance(text, str) or has_client_prefix(text):
            return True
        parts.append(text)
    return has_client_prefix("".join(parts))
