"""Prove a historical alpha upgrades without losing saved evaluation or budget records.

Uses only newly created databases on the explicitly supplied test server. The
baseline must be a clean checkout of its immutable release SHA. No stamping,
schema reset, application bootstrap, provider calls or deployment is performed.
"""

from __future__ import annotations

import argparse
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory
import sqlalchemy as sa
from sqlalchemy.engine import make_url

_ROOT = Path(__file__).resolve().parents[2]
_SERVICE_OWNER = "afp:v1:service:YWdlbnRmbG93:YWdlbnRmbG93Oi8vZXZhbHVhdGlvbnM:ZXZhbHVhdGlvbi1ydW5uZXI"
_OWNER = "afp:v1:human:dGVzdA:aHR0cHM6Ly90ZXN0cy5pbnZhbGlk:c2hhcmVkLWFscGhhLXByZXNlcnZhdGlvbg"
_BASELINES = {
    "bd802835cfdb5dfa7b870efee5aff44fa163330a": "0280_eval_lab_configurations",
    "2e8ab63ae1fd48b0f9bb11decebee8fd714e8107": "0373_remove_openweather_integration",
}


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def _environment(root: Path, url: str) -> dict[str, str]:
    return {
        **os.environ,
        "DATABASE_URL": url,
        "AGENTFLOW_EXTENSION_MODULES": "",
        "OPENAI_API_KEY": "local-migration-test-only",
        "DD_TRACE_ENABLED": "false",
        "LITELLM_LOCAL_MODEL_COST_MAP": "true",
        "ENVIRONMENT": "development",
        "PYTHONPATH": str(root),
    }


def _upgrade(root: Path, url: str, log: Path) -> None:
    with log.open("w") as output:
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=root,
            env=_environment(root, url),
            stdout=output,
            stderr=subprocess.STDOUT,
            check=True,
        )


def _refuse_downgrade(
    root: Path,
    url: str,
    log: Path,
    expected_detail: str = "A shared alpha cannot be downgraded into divergent histories",
) -> None:
    with log.open("w") as output:
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "base"],
            cwd=root,
            env=_environment(root, url),
            stdout=output,
            stderr=subprocess.STDOUT,
            check=False,
        )
    assert result.returncode != 0
    assert expected_detail in log.read_text()


def _seed(connection: sa.Connection, baseline_head: str) -> dict[str, str]:
    ids = {
        name: str(uuid4()) for name in ("agent", "conversation", "run", "set", "item", "policy", "headless", "settings")
    }
    now = datetime(2026, 11, 25, 12, 0)
    existing_settings = connection.scalar(sa.text("SELECT id FROM tenant_config"))
    if existing_settings is not None:
        ids["settings"] = str(existing_settings)
    connection.execute(
        sa.text(
            "INSERT INTO tenant_config (id,llm_helper_models) VALUES (:id,CAST(:helpers AS jsonb)) "
            "ON CONFLICT (id) DO UPDATE SET llm_helper_models=EXCLUDED.llm_helper_models"
        ),
        {
            "id": ids["settings"],
            "helpers": json.dumps(
                {"autocomplete": "openai/gpt-5.4-mini", "conversation_topics": "openai/gpt-5.4-mini"}
            ),
        },
    )
    connection.execute(
        sa.text("INSERT INTO agents (id,name) VALUES (:id,'Shared alpha preservation')"), {"id": ids["agent"]}
    )
    connection.execute(
        sa.text(
            "INSERT INTO conversations (id,agent_id,owner_user_id,origin_type,origin_id) "
            "VALUES (:id,:agent,:owner,'experiment',:origin)"
        ),
        {"id": ids["conversation"], "agent": ids["agent"], "owner": _SERVICE_OWNER, "origin": ids["run"]},
    )
    if baseline_head == _BASELINES["2e8ab63ae1fd48b0f9bb11decebee8fd714e8107"]:
        connection.execute(
            sa.text(
                "INSERT INTO conversations (id,agent_id,owner_user_id,origin_type,origin_id) "
                "VALUES (:id,:agent,:owner,'agent_chat',:origin)"
            ),
            {"id": ids["headless"], "agent": ids["agent"], "owner": _OWNER, "origin": ids["headless"]},
        )
    connection.execute(
        sa.text(
            "INSERT INTO evaluation_question_sets (id,owner_user_id,name,created_at,updated_at) "
            "VALUES (:id,:owner,'Preserved checks',:now,:now)"
        ),
        {"id": ids["set"], "owner": _OWNER, "now": now},
    )
    connection.execute(
        sa.text(
            "INSERT INTO evaluation_question_set_items (id,question_set_id,position,turns) "
            "VALUES (:id,:set,0,CAST(:turns AS jsonb))"
        ),
        {
            "id": ids["item"],
            "set": ids["set"],
            "turns": json.dumps([{"question": "What must survive?", "expected_answer": "Both alpha histories."}]),
        },
    )
    connection.execute(
        sa.text(
            "INSERT INTO evaluation_runs "
            "(id,owner_user_id,status,created_at,updated_at,question_set_ids,judge_model_id,judge_reasoning) "
            "VALUES (:id,:owner,'completed',:now,:now,CAST(:sets AS jsonb),'openai/gpt-5.4-mini','{}'::jsonb)"
        ),
        {"id": ids["run"], "owner": _OWNER, "now": now, "sets": json.dumps([ids["set"]])},
    )
    document = '{"monthly_cap_usd":"15.00000000"}'
    connection.execute(
        sa.text(
            "INSERT INTO budget_policy_versions "
            "(policy_id,version,policy_document,policy_digest,cap_override_known,cap_override_usd) "
            "VALUES (:id,1,CAST(:doc AS jsonb),:digest,true,:cap)"
        ),
        {
            "id": ids["policy"],
            "doc": document,
            "digest": hashlib.sha256(document.encode()).hexdigest(),
            "cap": Decimal("15.00000000"),
        },
    )
    return ids


def _snapshot(connection: sa.Connection, ids: dict[str, str], baseline_head: str) -> dict[str, list[dict]]:
    selections = {
        "settings": ("tenant_config", "id,llm_helper_models", "id"),
        "agent": ("agents", "id,name", "id"),
        "conversation": ("conversations", "id,agent_id,owner_user_id,origin_type,origin_id", "id"),
        "run": ("evaluation_runs", "id,owner_user_id,status,question_set_ids,judge_model_id,judge_reasoning", "id"),
        "set": ("evaluation_question_sets", "id,owner_user_id,name,created_at,updated_at", "id"),
        "item": ("evaluation_question_set_items", "id,question_set_id,position,turns", "id"),
        "policy": (
            "budget_policy_versions",
            "policy_id,version,policy_document,policy_digest,cap_override_known,cap_override_usd",
            "policy_id",
        ),
    }
    if baseline_head == _BASELINES["2e8ab63ae1fd48b0f9bb11decebee8fd714e8107"]:
        selections["headless"] = selections["conversation"]
    return {
        name: [
            dict(row)
            for row in connection.execute(
                sa.text(f"SELECT {columns} FROM {table} WHERE {key}=:id"), {"id": ids[name]}
            ).mappings()
        ]
        for name, (table, columns, key) in selections.items()
    }


def _schema(connection: sa.Connection) -> dict[str, list[tuple]]:
    queries = {
        "columns": """SELECT c.relname,a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,
            a.attidentity,a.attgenerated,pg_get_expr(d.adbin,d.adrelid)
            FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
            WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
            ORDER BY c.relname,a.attname""",
        "constraints": """SELECT c.relname,k.conname,pg_get_constraintdef(k.oid),k.convalidated
            FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'
            ORDER BY c.relname,k.conname""",
        "indexes": """SELECT tablename,indexname,indexdef FROM pg_indexes
            WHERE schemaname='public' ORDER BY tablename,indexname""",
        "functions": """SELECT p.proname,pg_get_function_identity_arguments(p.oid),pg_get_functiondef(p.oid)
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='public' AND p.prokind='f'
            ORDER BY p.proname,pg_get_function_identity_arguments(p.oid)""",
        "triggers": """SELECT c.relname,t.tgname,pg_get_triggerdef(t.oid)
            FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND NOT t.tgisinternal ORDER BY c.relname,t.tgname""",
    }
    return {name: [tuple(row) for row in connection.execute(sa.text(query))] for name, query in queries.items()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="New evidence directory")
    args = parser.parse_args()
    baseline = args.baseline.resolve()
    baseline_sha = _git(baseline, "rev-parse", "HEAD")
    if baseline_sha not in _BASELINES or _git(baseline, "status", "--porcelain"):
        raise RuntimeError("Baseline must be a clean checkout of the frozen alpha-174 or alpha-175 source")
    baseline_head = _BASELINES[baseline_sha]
    candidate_config = Config(str(_ROOT / "alembic.ini"))
    candidate_config.set_main_option("script_location", str(_ROOT / "migrations"))
    candidate_head = ScriptDirectory.from_config(candidate_config).get_current_head()
    assert candidate_head is not None
    args.output.mkdir(parents=True, exist_ok=False)
    server = make_url(os.environ["ALPHA_RECONCILIATION_DATABASE_URL"]).set(drivername="postgresql+psycopg")
    database = f"alpha-reconciliation-{uuid4().hex}"
    admin = sa.create_engine(server)
    quoted_database = admin.dialect.identifier_preparer.quote(database)
    with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(sa.text(f"CREATE DATABASE {quoted_database}"))
    engine = sa.create_engine(server.set(database=database))
    url = server.set(database=database).render_as_string(hide_password=False)
    fresh_database = f"alpha-reconciliation-{uuid4().hex}"
    quoted_fresh_database = admin.dialect.identifier_preparer.quote(fresh_database)
    fresh_engine = None
    try:
        _upgrade(baseline, url, args.output / "baseline.log")
        with engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == baseline_head
            ids = _seed(connection, baseline_head)
            before = _snapshot(connection, ids, baseline_head)
            assert all(len(rows) == 1 for rows in before.values())
        if baseline_head == "0280_eval_lab_configurations":
            with engine.connect() as connection:
                baseline_schema = _schema(connection)
            _refuse_downgrade(
                _ROOT,
                url,
                args.output / "refused-legacy-downgrade.log",
                "The reconciled alpha histories cannot be split by downgrading shared schema",
            )
            with engine.connect() as connection:
                assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == baseline_head
                assert _snapshot(connection, ids, baseline_head) == before
                assert _schema(connection) == baseline_schema
        _upgrade(_ROOT, url, args.output / "shared.log")
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == candidate_head
            assert _snapshot(connection, ids, baseline_head) == before
        _upgrade(_ROOT, url, args.output / "repeat.log")
        with engine.connect() as connection:
            assert _snapshot(connection, ids, baseline_head) == before
            upgraded_schema = _schema(connection)
        _refuse_downgrade(_ROOT, url, args.output / "refused-downgrade.log")
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == candidate_head
            assert _snapshot(connection, ids, baseline_head) == before
            assert _schema(connection) == upgraded_schema
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(sa.text(f"CREATE DATABASE {quoted_fresh_database}"))
        fresh_engine = sa.create_engine(server.set(database=fresh_database))
        _upgrade(
            _ROOT,
            server.set(database=fresh_database).render_as_string(hide_password=False),
            args.output / "fresh.log",
        )
        with fresh_engine.connect() as connection:
            fresh_schema = _schema(connection)
        for name, schema in (("upgraded-schema", upgraded_schema), ("fresh-schema", fresh_schema)):
            (args.output / f"{name}.json").write_text(json.dumps(schema, indent=2, default=str) + "\n")
        differences = [name for name in fresh_schema if fresh_schema[name] != upgraded_schema[name]]
        if differences:
            raise RuntimeError(
                f"Historical and fresh shared schemas differ in {differences}; inspect the schema artifacts"
            )
        receipt = {
            "baseline_sha": baseline_sha,
            "baseline_head": baseline_head,
            "candidate_sha": _git(_ROOT, "rev-parse", "HEAD"),
            "candidate_tree": _git(_ROOT, "write-tree"),
            "candidate_dirty": bool(_git(_ROOT, "status", "--porcelain")),
            "shared_head": candidate_head,
            "preserved": before,
            "repeat_upgrade": "pass",
            "unsafe_downgrade_refused_without_changes": "pass",
            "legacy_downgrade_refused_before_join": (
                "pass" if baseline_head == "0280_eval_lab_configurations" else "not-applicable"
            ),
            "fresh_schema_parity": "pass",
            "schema_sha256": hashlib.sha256(json.dumps(upgraded_schema, sort_keys=True).encode()).hexdigest(),
            "result": "pass",
        }
        (args.output / "receipt.json").write_text(json.dumps(receipt, indent=2, default=str) + "\n")
        print(
            f"PASS: {baseline_head} -> {candidate_head}; all preservation records unchanged; "
            "repeat upgrade unchanged; catalog matches fresh shared schema"
        )
    finally:
        engine.dispose()
        if fresh_engine is not None:
            fresh_engine.dispose()
            with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.execute(sa.text(f"DROP DATABASE {quoted_fresh_database} WITH (FORCE)"))
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(sa.text(f"DROP DATABASE {quoted_database} WITH (FORCE)"))
        admin.dispose()


if __name__ == "__main__":
    main()
