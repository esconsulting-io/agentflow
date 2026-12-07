"""Replace NUL characters in model and tool output before it reaches Postgres.

Postgres ``text`` cannot store U+0000 and ``jsonb`` rejects the ``\\u0000``
escape, so a single NUL anywhere in a tool argument, tool result, or model text
fails the whole INSERT/UPDATE and the row is lost. Models do emit NUL (degenerate
tool-call arguments), and tools return it from binary-ish sources. Each NUL is
replaced with U+FFFD so the row persists and the substitution stays visible.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import inspect
from sqlalchemy.orm import Mapper

NUL = "\x00"
REPLACEMENT_CHARACTER = "\ufffd"


def replace_nul_characters(value: Any) -> tuple[Any, int]:
    """Return ``value`` with NUL replaced in every string, dict key, and nested item, and the number replaced."""
    if isinstance(value, str):
        count = value.count(NUL)
        return (value.replace(NUL, REPLACEMENT_CHARACTER), count) if count else (value, 0)
    if isinstance(value, dict):
        items = [(replace_nul_characters(key), replace_nul_characters(item)) for key, item in value.items()]
        count = sum(key_count + item_count for (_, key_count), (_, item_count) in items)
        if not count:
            return value, 0
        result = {}
        for (key, _), (item, _) in items:
            if key in result:
                raise ValueError("NUL replacement would merge distinct object keys")
            result[key] = item
        return result, count
    if isinstance(value, list | tuple):
        replaced = [replace_nul_characters(item) for item in value]
        count = sum(item_count for _, item_count in replaced)
        return (type(value)(item for item, _ in replaced), count) if count else (value, 0)
    return value, 0


def log_nul_characters_replaced(*, table: str, identity: str, count: int) -> None:
    from framework.logging.enhanced_logger import (  # noqa: PLC0415  # LAYER-1: tests patch framework.logging.enhanced_logger.get_logger at its source; a module-level binding would bypass the patch
        get_logger,
    )

    get_logger().warning(
        f"Replaced {count} NUL character(s) with U+FFFD before writing {table} ({identity})",
        event="database.nul_characters_replaced",
        data={"table": table, "identity": identity, "count": count},
    )


def replace_nul_characters_in_row(mapper: Mapper[Any], _connection: Any, target: Any) -> None:
    """``before_insert``/``before_update`` listener for tables that store model and tool output verbatim."""
    loaded = inspect(target).dict
    count = 0
    for column in mapper.column_attrs:
        if column.key not in loaded:
            continue
        value, replaced = replace_nul_characters(loaded[column.key])
        if replaced:
            setattr(target, column.key, value)
            count += replaced
    if count:
        log_nul_characters_replaced(table=target.__tablename__, identity=f"id={loaded['id']}", count=count)
