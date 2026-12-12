"""The one way to claim queue rows with ``FOR UPDATE SKIP LOCKED`` (rulebook DATA-7).

Every worker queue and reaper in this codebase claims rows the same way: pick an ordered, bounded batch of due rows,
skip the ones another worker holds, lock the rest. When each site spells that by hand, the shape drifts: a claim
without ``ORDER BY`` starves old rows, one without ``LIMIT`` locks a whole backlog in one transaction, and a claim over
a join without ``OF`` locks rows in tables it never meant to own. The two builders here check that shape once:

- ``skip_locked_claim(sql)`` for SQL text: every ``FOR [NO KEY] UPDATE ... SKIP LOCKED`` in it must close a select
  that has an ``ORDER BY`` and a ``LIMIT``; a select over a join must name the locked relation with ``OF``. A claim
  of one row by its key (``WHERE id = :id``) passes ``by_key=True`` instead of ordering and limiting. A retention
  sweep that takes any expired rows (no index on its clock, so an unordered ``LIMIT`` stops scanning early) passes
  ``any_order=True``: still bounded and targeted, just not oldest-first.
- ``skip_locked_select(stmt)`` for a SQLAlchemy ``Select``: the statement must be ordered and limited; it is returned
  with ``with_for_update(skip_locked=True)`` (``of=`` when it joins).

The ``DATA-7/raw-skip-locked`` rule (``rules/data_7_raw_skip_locked.py``) flags ``SKIP LOCKED`` and
``skip_locked=True`` anywhere else.
"""

from __future__ import annotations

from functools import lru_cache
import re
from typing import TypeVar

import sqlalchemy as sa
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.sql.selectable import Join

SelectT = TypeVar("SelectT", bound=Select)

_SKIP_LOCKED = re.compile(
    r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE(?P<of>\s+OF\s+[\w.]+(?:\s*,\s*[\w.]+)*)?\s+SKIP\s+LOCKED\b", re.IGNORECASE
)
_SELECT = re.compile(r"\bSELECT\b", re.IGNORECASE)
_ORDER_BY = re.compile(r"\bORDER\s+BY\b", re.IGNORECASE)
_LIMIT = re.compile(r"\bLIMIT\s+(?::\w+|\d+)", re.IGNORECASE)
_LIMIT_AFTER = re.compile(r"\s*LIMIT\s+(?::\w+|\d+)", re.IGNORECASE)
_JOIN = re.compile(r"\bJOIN\b", re.IGNORECASE)


class InvalidQueueClaim(ValueError):
    """A ``SKIP LOCKED`` claim is unordered, unbounded, or locks more relations than it owns."""


def _claim_select(sql: str, lock_start: int) -> str:
    """The text of the select a lock clause closes: from its ``SELECT`` keyword at the same paren depth."""
    depth = 0
    for index in range(lock_start - 1, -1, -1):
        char = sql[index]
        if char == ")":
            depth += 1
        elif char == "(":
            if depth == 0:
                break
            depth -= 1
        elif (
            depth == 0
            and _SELECT.match(sql, index)
            and (index == 0 or not (sql[index - 1].isalnum() or sql[index - 1] == "_"))
        ):
            return sql[index:lock_start]
    raise InvalidQueueClaim("FOR UPDATE SKIP LOCKED does not close a SELECT")


def _top_level(text: str) -> str:
    """Drop parenthesised sub-expressions so subqueries' ORDER BY/LIMIT/JOIN do not count for the claim."""
    out: list[str] = []
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0:
            out.append(char)
    return "".join(out)


@lru_cache(maxsize=256)
def _validated(sql: str, by_key: bool, any_order: bool) -> str:
    locks = list(_SKIP_LOCKED.finditer(sql))
    if not locks:
        raise InvalidQueueClaim("skip_locked_claim() needs a FOR UPDATE ... SKIP LOCKED clause")
    for lock in locks:
        select = _top_level(_claim_select(sql, lock.start()))
        if by_key:
            continue
        if not any_order and not _ORDER_BY.search(select):
            raise InvalidQueueClaim("A SKIP LOCKED claim must ORDER BY its due key so old rows are not starved")
        if not (_LIMIT.search(select) or _LIMIT_AFTER.match(sql, lock.end())):
            raise InvalidQueueClaim("A SKIP LOCKED claim must LIMIT its batch so one transaction cannot lock a backlog")
        if _JOIN.search(select) and lock.group("of") is None:
            raise InvalidQueueClaim("A SKIP LOCKED claim over a JOIN must name the relation it locks: FOR UPDATE OF x")
    return sql


def skip_locked_claim(sql: str, *, by_key: bool = False, any_order: bool = False) -> TextClause:
    """Return ``sa.text(sql)`` once its ``FOR UPDATE ... SKIP LOCKED`` claims are ordered, bounded and targeted.

    ``by_key=True`` is for a claim of one row by its key, which needs no order or limit. ``any_order=True`` is for a
    retention sweep that may take any due rows; it still needs a ``LIMIT``.
    """
    return sa.text(_validated(sql, by_key, any_order))


def skip_locked_select(stmt: SelectT, *, of: object | None = None) -> SelectT:
    """Lock an ordered, limited ``Select`` with ``FOR UPDATE [OF of] SKIP LOCKED``."""
    if not stmt._order_by_clauses:  # noqa: SLF001 - SQLAlchemy exposes no public accessor for this
        raise InvalidQueueClaim("A SKIP LOCKED claim must ORDER BY its due key so old rows are not starved")
    if stmt._limit_clause is None:  # noqa: SLF001 - SQLAlchemy exposes no public accessor for this
        raise InvalidQueueClaim("A SKIP LOCKED claim must LIMIT its batch so one transaction cannot lock a backlog")
    froms = stmt.get_final_froms()
    if of is None and (len(froms) > 1 or any(isinstance(source, Join) for source in froms)):
        raise InvalidQueueClaim("A SKIP LOCKED claim over a JOIN must name the relation it locks: of=Model")
    return stmt.with_for_update(of=of, skip_locked=True)  # type: ignore[arg-type]


__all__ = ["InvalidQueueClaim", "skip_locked_claim", "skip_locked_select"]
