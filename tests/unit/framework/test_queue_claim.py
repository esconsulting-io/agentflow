"""The shared SKIP LOCKED claim builders accept ordered, bounded, targeted claims and reject the rest (DATA-7)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import sqlalchemy as sa

from agentflow_core.database.queue_claim import InvalidQueueClaim, skip_locked_claim, skip_locked_select

_ROOT = Path(__file__).resolve().parents[3]

_t = sa.table("t", sa.column("id"), sa.column("due"))
_u = sa.table("u", sa.column("id"))


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM t WHERE due <= now() ORDER BY due, id LIMIT :limit FOR UPDATE SKIP LOCKED",
        "SELECT id FROM t WHERE due <= now() ORDER BY due, id FOR UPDATE SKIP LOCKED LIMIT 10",
        "WITH c AS (SELECT t.id FROM t JOIN u USING(id) WHERE (SELECT 1) = 1 ORDER BY t.due LIMIT 1 "
        "FOR UPDATE OF t SKIP LOCKED) UPDATE t SET due = now() FROM c WHERE t.id = c.id",
    ],
)
def test_ordered_bounded_claims_pass(sql: str) -> None:
    assert skip_locked_claim(sql).text == sql


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SELECT id FROM t WHERE due <= now() LIMIT 5 FOR UPDATE SKIP LOCKED", "ORDER BY"),
        ("SELECT id FROM t WHERE due <= now() ORDER BY due FOR UPDATE SKIP LOCKED", "LIMIT"),
        ("SELECT t.id FROM t JOIN u USING(id) ORDER BY t.due LIMIT 1 FOR UPDATE SKIP LOCKED", "OF"),
        (
            "SELECT id FROM t WHERE id IN (SELECT id FROM u ORDER BY id LIMIT 1) FOR UPDATE SKIP LOCKED",
            "ORDER BY",
        ),
        ("SELECT id FROM t ORDER BY id LIMIT 1 FOR UPDATE", "SKIP LOCKED"),
    ],
)
def test_unordered_unbounded_or_untargeted_claims_fail(sql: str, reason: str) -> None:
    with pytest.raises(InvalidQueueClaim, match=reason):
        skip_locked_claim(sql)


def test_key_claim_needs_no_order_or_limit() -> None:
    sql = "SELECT id FROM t WHERE id = :id FOR UPDATE SKIP LOCKED"
    assert skip_locked_claim(sql, by_key=True).text == sql


def test_any_order_sweep_still_needs_a_limit() -> None:
    sql = "WITH e AS (SELECT id FROM t WHERE due < now() LIMIT :limit FOR UPDATE SKIP LOCKED) DELETE FROM t USING e"
    assert skip_locked_claim(sql, any_order=True).text == sql
    with pytest.raises(InvalidQueueClaim, match="LIMIT"):
        skip_locked_claim("SELECT id FROM t WHERE due < now() FOR UPDATE SKIP LOCKED", any_order=True)


def test_orm_select_must_be_ordered_limited_and_targeted() -> None:
    with pytest.raises(InvalidQueueClaim, match="ORDER BY"):
        skip_locked_select(sa.select(_t.c.id).limit(1))
    with pytest.raises(InvalidQueueClaim, match="LIMIT"):
        skip_locked_select(sa.select(_t.c.id).order_by(_t.c.due))
    joined = sa.select(_t.c.id).join(_u, _u.c.id == _t.c.id).order_by(_t.c.due).limit(1)
    with pytest.raises(InvalidQueueClaim, match="of="):
        skip_locked_select(joined)
    claimed = skip_locked_select(joined, of=_t)
    compiled = str(claimed.compile(dialect=sa.dialects.postgresql.dialect()))
    assert compiled.endswith("FOR UPDATE OF t SKIP LOCKED")


def test_every_production_text_claim_is_well_formed() -> None:
    """Each skip_locked_claim(...) literal in the tree passes the builder (f-string holes stand in as `x`)."""
    checked = 0
    for path in sorted((_ROOT / "agentflow_core").rglob("*.py")) + sorted((_ROOT / "app").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "skip_locked_claim" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not (isinstance(node, ast.Call) and ast.unparse(node.func) == "skip_locked_claim" and node.args):
                continue
            literal = node.args[0]
            if isinstance(literal, ast.JoinedStr):
                sql = "".join(v.value if isinstance(v, ast.Constant) else "x" for v in literal.values)
            elif isinstance(literal, ast.Constant) and isinstance(literal.value, str):
                sql = literal.value
            else:
                continue
            flags = {
                k.arg: bool(k.value.value)
                for k in node.keywords
                if k.arg in ("by_key", "any_order") and isinstance(k.value, ast.Constant)
            }
            skip_locked_claim(str(sql), **flags)
            checked += 1
    assert checked >= 14
