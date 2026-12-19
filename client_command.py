"""Client command syntax shared by the bridge and the standalone session guard.

Parsing never grants access. Only the live hook can validate scope and bind a vault.
"""

import json
import re


_SELECTOR = re.compile(r"client:([A-Za-z0-9][A-Za-z0-9._-]*)(?=\s|$)")
# Match standalone echoes and Markdown quotes, not URL hosts, paths or ports.
_GENERATED_SELECTOR = re.compile(
    r"(?:^[ \t>]*|(?<=[\s`'\"(\[{>*“‘]))client:[A-Za-z0-9][A-Za-z0-9._-]*"
    r"(?=$|[\s`'\")\]}>*,;:!?“”’])[ \t]*", re.MULTILINE,
)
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
    """Rejoin split selector echoes, preserving normal body separators."""
    compact = "".join(parts)
    if "client:" not in compact:
        return " ".join(parts)
    # Omit block separators inside a known selector, not after its ID. If
    # the ID is unknown, prefer the first boundary after at least one ID char.
    prefix = "client:"
    boundaries = set()
    prose_starts = set()
    offset = 0
    for part in parts:
        if len(part.split(None, 1)) > 1:
            prose_starts.add(offset)
        offset += len(part)
        boundaries.add(offset)
    # Quotes and Markdown formatting can precede a split selector. Keep
    # existing separators outside the token, even in a multi-line reply.
    for match in re.finditer(prefix, compact):
        first = match.end()
        end = first + len(client_id or "")
        if not client_id or compact[first:end].casefold() != client_id.casefold():
            end = first + 1
        boundaries.difference_update(range(match.start() + 1, end))
    # Splitting a URL at its authority can turn a hostname into a standalone
    # selector. Reassemble the URL before looking for generated echoes.
    for url in re.finditer(r"(https?://client:[0-9]+)(?:[/?#][^\s<>\"`]*)?", compact, re.IGNORECASE):
        rejoined = False
        for pos in range(url.start() + 1, url.end()):
            if pos not in boundaries:
                continue
            # Once the URL has been rejoined, prefer the normal separator
            # for the next block rather than swallowing adjacent prose.
            if pos > url.end(1) and (rejoined or pos in prose_starts):
                break
            if compact.startswith(prefix, pos) and compact[pos-2:pos] != "//":
                break
            boundaries.discard(pos)
            rejoined = True
    rendered = []
    offset = 0
    for part in parts:
        if offset and offset in boundaries:
            rendered.append(" ")
        rendered.append(part)
        offset += len(part)
    return clean_generated_text("".join(rendered))
