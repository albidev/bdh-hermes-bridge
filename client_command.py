"""Client command syntax shared by the bridge and the standalone session guard.

Parsing never grants access. Only the live hook can validate scope and bind a vault.
"""

import json
import re


_SELECTOR = re.compile(r"client:([A-Za-z0-9][A-Za-z0-9._-]*)(?=\s|$)")
_GENERATED_SELECTOR = re.compile(r"(?:^[ \t>]*|(?<!\w))client:[A-Za-z0-9][A-Za-z0-9._-]*[ \t]*", re.MULTILINE)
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
        if not isinstance(text, str):
            return True
        parts.append(text)
    # Block boundaries are not message boundaries. An example in later
    # prose is not a command, but the prefix itself can span text blocks.
    return has_client_prefix("".join(parts))


def text_parts(content):
    if not isinstance(content, list):
        return [str(content)]
    return [block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content]


def matches_message(parts, original):
    """A text block boundary can be a space or a cut inside a word."""
    target = " ".join(original.split())
    offset = 0
    for part in parts:
        fragment = " ".join(part.split())
        if not fragment:
            continue
        if target.startswith(" ", offset):
            offset += 1
        if not target.startswith(fragment, offset):
            return False
        offset += len(fragment)
    return offset == len(target)


def clean_generated_text(text):
    """Remove selector echoes, including Markdown quotes, never grant scope."""
    return _GENERATED_SELECTOR.sub("", text).strip()


def without_selector(parts, client_id=None):
    """Join only split leading selectors, preserving normal body separators."""
    compact = "".join(parts)
    if not has_client_prefix(compact):
        return " ".join(parts)
    # Omit block separators inside a known selector, not after its ID. If
    # the ID is unknown, prefer the first boundary after at least one ID char.
    prefix = "client:"
    boundaries = set()
    offset = 0
    for part in parts:
        offset += len(part)
        boundaries.add(offset)
    start = 0
    while True:
        while start < len(compact) and compact[start].isspace():
            start += 1
        if not compact.startswith(prefix, start):
            break
        first = start + len(prefix)
        end = first + len(client_id or "")
        if not client_id or compact[first:end].casefold() != client_id.casefold():
            end = first + 1
        while end < len(compact) and end not in boundaries and not compact[end].isspace():
            end += 1
        boundaries.difference_update(range(start + 1, end))
        start = end
    rendered = []
    offset = 0
    for part in parts:
        if offset and offset in boundaries:
            rendered.append(" ")
        rendered.append(part)
        offset += len(part)
    _, _, body, error = parse_client_command("".join(rendered))
    return "" if error else body
