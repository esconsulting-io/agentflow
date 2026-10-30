"""Catalog readiness and current main upgrade together without losing tenant state."""

from decimal import Decimal
import hashlib
import json
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CATALOG_HEAD = "0252_tenant_catalog_readiness"
_MAIN_HEAD = "0260_prompt_block_owner_scope"
_MERGE_HEAD = "0261_perf_catalog_merge"


@pytest.mark.parametrize(
    "installed",
    [
        (),
        (_CATALOG_HEAD,),
        (_MAIN_HEAD,),
        (_CATALOG_HEAD, _MAIN_HEAD),
        ("0262_restore_main_authoring",),
        ("0262_agent_default_turns_25",),
        ("0262_restore_main_authoring", "0262_agent_default_turns_25"),
        ("0263_authoring_turns_merge",),
        ("0263_agent_retrieval_mode",),
        ("0263_authoring_turns_merge", "0263_agent_retrieval_mode"),
        ("0266_authoring_owner_merge",),
        ("0267_catalog_owner_activation",),
        ("0266_authoring_owner_merge", "0267_catalog_owner_activation"),
    ],
)
def test_catalog_and_current_main_upgrade_preserves_populated_state(installed: tuple[str, ...]) -> None:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"perf_merge_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    conversation_id, owner_id, tenant_config_id = uuid4().hex, uuid4(), uuid4()
    initial_catalog = None
    initial_activation = None
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        for revision in installed:
            command.upgrade(config, revision)
        if installed:
            with engine.begin() as connection:
                connection.execute(
                    sa.text("INSERT INTO conversations(id,title) VALUES(:id,'Preserved')"), {"id": conversation_id}
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO conversation_root_turn_leases"
                        "(conversation_id,generation,owner_id,attempt_id,expires_at) "
                        "VALUES(:id,7,:owner,'existing-attempt',now()+interval '1 hour')"
                    ),
                    {"id": conversation_id, "owner": owner_id},
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO tenant_config(id,monthly_budget_usd,chat_settings) "
                        'VALUES(:id,123.45,\'{"verbosity":"concise"}\')'
                    ),
                    {"id": tenant_config_id},
                )
                if _CATALOG_HEAD in installed:
                    connection.execute(
                        sa.text(
                            "INSERT INTO system_catalog_state"
                            "(id,desired_revision,completed_revision,compatible_revisions,"
                            "lease_owner,lease_expires_at) "
                            "VALUES(1,'existing-revision','existing-revision','[\"existing-revision\"]',"
                            "'existing-owner',now()+interval '1 hour')"
                        )
                    )
                initial_lease = connection.execute(sa.text("SELECT * FROM conversation_root_turn_leases")).one()
                if _CATALOG_HEAD in installed:
                    initial_catalog = connection.execute(sa.text("SELECT * FROM system_catalog_state")).one()
                if "0267_catalog_owner_activation" in installed:
                    if "0266_authoring_owner_merge" in installed:
                        from tests.fixtures.catalog_ownership import drain_receipt

                        raw = json.dumps(drain_receipt("migration-owned-fixture")).encode()
                        connection.execute(
                            sa.text(
                                "UPDATE catalog_ownership_activation SET state='active',revision=9,"
                                "receipt=CAST(:receipt AS jsonb),receipt_sha256=:digest,activated_at=now() WHERE id=1"
                            ),
                            {"receipt": raw.decode(), "digest": hashlib.sha256(raw).hexdigest()},
                        )
                    initial_activation = connection.execute(sa.text("SELECT * FROM catalog_ownership_activation")).one()
        command.upgrade(config, "head")
        command.upgrade(config, "head")
        script = ScriptDirectory.from_config(config)
        heads = script.get_heads()
        assert heads == ["0268_mainagent_authoring_merge"]
        merge = script.get_revision(_MERGE_HEAD)
        assert merge is not None
        assert set(merge.down_revision) == {_CATALOG_HEAD, _MAIN_HEAD}
        assert _MERGE_HEAD in {revision.revision for revision in script.walk_revisions()}
        with engine.connect() as connection:
            activation = connection.execute(sa.text("SELECT * FROM catalog_ownership_activation")).one()
            if initial_activation is not None:
                assert activation == initial_activation
            else:
                assert (activation.state, activation.revision, activation.receipt) == ("inactive", 0, None)
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all() == heads
            assert (
                connection.execute(sa.text("SELECT to_regclass('funder_enrollment_requests')")).scalar_one()
                == "funder_enrollment_requests"
            )
            assert "owner_scope" in {column["name"] for column in sa.inspect(connection).get_columns("prompt_blocks")}
            assert "retrieval_mode" in {column["name"] for column in sa.inspect(connection).get_columns("agents")}
            if installed:
                assert connection.execute(sa.text("SELECT * FROM conversation_root_turn_leases")).one() == initial_lease
                assert (
                    connection.execute(
                        sa.text("SELECT title FROM conversations WHERE id=:id"), {"id": conversation_id}
                    ).scalar_one()
                    == "Preserved"
                )
                assert connection.execute(
                    sa.text("SELECT monthly_budget_usd,chat_settings FROM tenant_config WHERE id=:id"),
                    {"id": tenant_config_id},
                ).one() == (Decimal("123.45"), {"verbosity": "concise"})
            if initial_catalog is not None:
                assert connection.execute(sa.text("SELECT * FROM system_catalog_state")).one() == initial_catalog
            else:
                assert connection.execute(sa.text("SELECT count(*) FROM system_catalog_state")).scalar_one() == 0
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(
                sa.text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=:name"), {"name": name}
            )
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
        admin.dispose()
