"""The same field and array paths identify cached tool results and their cited sources."""

import json
import re

_IDENTIFIER_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PATH_TOKEN = re.compile(r'\.?([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]|\[("(?:[^"\\]|\\.)*")\]')


def child_path(base: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{base}[{key}]"
    if _IDENTIFIER_KEY.fullmatch(key):
        return f"{base}.{key}" if base else key
    return f"{base}[{json.dumps(key, ensure_ascii=False)}]"


def parse_result_path(path: str) -> list[str | int]:
    """Parse ``items[3].text`` / ``["odd key"]`` paths emitted by ``child_path``."""
    tokens: list[str | int] = []
    position = 0
    while position < len(path):
        match = _PATH_TOKEN.match(path, position)
        if match is None or (position == 0 and match.group(0).startswith(".")):
            raise ValueError(f"Invalid result path {path!r} at character {position}")
        name, index, quoted = match.groups()
        if name is not None:
            tokens.append(name)
        elif index is not None:
            tokens.append(int(index))
        else:
            tokens.append(json.loads(quoted))
        position = match.end()
    return tokens
