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
    """Veto command sessions in live history or serialized SessionDB rows."""
    if isinstance(content, str):
        if not content.startswith(_CONTENT_JSON_PREFIX):
            return has_client_prefix(content)
        try:
            content = json.loads(content[len(_CONTENT_JSON_PREFIX):])
        except (ValueError, RecursionError):
            return True
    if content is None:
        return False
    blocks = content if isinstance(content, list) else [content]
    parts = []
    for block in blocks:
        text = block.get("text", "") if isinstance(block, dict) else block
        if not isinstance(text, str) or has_client_prefix(text):
            return True
        parts.append(text)
    return has_client_prefix("".join(parts))


def without_selector(text, compact=None, client_id=None):
    """Strip a leading command or echo for BDH, never for authorization.

    Prefer the normal space between blocks. Join fragments without a space
    when they split the prefix or the known client ID itself.
    """
    present, parsed, body, error = parse_client_command(text)
    if compact and has_client_prefix(compact) and (
        not present or error or (client_id and parsed.casefold() != client_id.casefold())
    ):
        _, _, body, error = parse_client_command(compact)
    return "" if error else body
