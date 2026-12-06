"""Checks for SQL identifiers that code interpolates into statement text (QRY-5).

Values always travel as bind parameters. Column and table names cannot, so a
site that builds them from code-owned data (dataclass fields, projection keys)
passes them through :func:`require_sql_identifiers` right before interpolation.
"""

from collections.abc import Collection, Iterable
import re

_SQL_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]*")


def require_sql_identifiers(names: Iterable[str], *, allowed: Collection[str] | None = None) -> tuple[str, ...]:
    """Return ``names`` unchanged if each is a plain lowercase identifier (and in ``allowed`` when given).

    Raises ``ValueError`` naming the first rejected identifier.
    """
    checked = tuple(names)
    for name in checked:
        if not isinstance(name, str) or _SQL_IDENTIFIER.fullmatch(name) is None:
            raise ValueError(f"Refusing to interpolate SQL identifier {name!r}: not a plain lowercase identifier")
        if allowed is not None and name not in allowed:
            raise ValueError(f"Refusing to interpolate SQL identifier {name!r}: not in the allowed set")
    return checked
