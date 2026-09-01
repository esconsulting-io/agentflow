"""Disposable PostgreSQL contracts for the global model catalog head."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from config import settings as config_settings
from framework import control_database
from framework.billing.provider_rate_cards import (
    ProviderBillingScope,
    ProviderRateCard,
    ProviderRateEntry,
    get_effective_rate_card,
    register_provider_billing_scope,
)
from framework.database.tenant_provisioning import TenantProvisioner
from framework.llm import model_catalog_store
from framework.llm.model_catalog import (
    CatalogFacts,
    CatalogSnapshot,
    _catalog_snapshot_id,
    _catalog_snapshot_to_payload,
)
from framework.llm.model_registry import ModelSpec, get_code_model_spec
from tests.fixtures.model_catalog_extension import EXTENSION_MODEL_ID, EXTENSION_MODEL_SPEC, EXTENSION_MODULE

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]
TEST_INSTALLATION_ID = str(uuid4())


@pytest.fixture(scope="module", autouse=True)
def _require_database_url() -> None:
    if not os.getenv("DATABASE_URL"):
        pytest.fail("Model catalog integration tests require DATABASE_URL")


def _database_url(database_name: str) -> str:
    return (
        sa.engine.make_url(os.environ["DATABASE_URL"])
        .set(drivername="postgresql+psycopg", database=database_name)
        .render_as_string(hide_password=False)
    )


@asynccontextmanager
async def _disposable_catalog_database() -> AsyncIterator[str]:
    database_name = f"model-catalog-test-{uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    if not await provisioner.create_database(database_name):
        raise RuntimeError(f"Disposable model catalog database already exists: {database_name}")
    try:
        database_url = _database_url(database_name)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                actual = connection.scalar(sa.text("SELECT current_database()"))
        finally:
            engine.dispose()
        if actual != database_name:
            raise RuntimeError(f"Refusing test write: expected {database_name!r}, connected to {actual!r}")
        yield database_url
    finally:
        await model_catalog_store.close_model_catalog_store()
        result = await provisioner.deprovision_tenant(
            database_name,
            force=True,
            deprovision_s3_bucket=False,
        )
        if not result.database_dropped:
            raise RuntimeError(f"Disposable model catalog database was not dropped: {database_name}")


async def _migrate_catalog_database(database_url: str, *, extension_modules: str | None = None) -> None:
    root = Path(__file__).parents[2]
    env = os.environ.copy()
    env["AGENTFLOW_CONTROL_DATABASE_URL"] = database_url
    env["AGENTFLOW_INSTALLATION_ID"] = TEST_INSTALLATION_ID
    env["PYTHON_DOTENV_DISABLED"] = "1"
    if extension_modules is not None:
        env["AGENTFLOW_EXTENSION_MODULES"] = extension_modules
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(root) if existing_pythonpath is None else f"{root}{os.pathsep}{existing_pythonpath}"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(root / "scripts" / "migrate_model_catalog.py"),
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, (stdout + stderr).decode(errors="replace")


async def _run_rollback_command(
    database_url: str,
    *,
    target_snapshot_id: str,
    expected_revision: int,
) -> tuple[int, str, str]:
    root = Path(__file__).parents[2]
    env = os.environ.copy()
    env["AGENTFLOW_CONTROL_DATABASE_URL"] = database_url
    env["AGENTFLOW_INSTALLATION_ID"] = TEST_INSTALLATION_ID
    env["PYTHON_DOTENV_DISABLED"] = "1"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(root / "scripts" / "rollback_model_catalog.py"),
        "--target-snapshot-id",
        target_snapshot_id,
        "--expected-head-revision",
        str(expected_revision),
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    return process.returncode or 0, stdout.decode(), stderr.decode()


def _run_catalog_migration(database_url: str, target: str, *, downgrade: bool = False) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parents[2] / "catalog_migrations"))
    config.attributes["database_url"] = database_url
    (command.downgrade if downgrade else command.upgrade)(config, target)


def _snapshot_payload(sequence: int) -> dict[str, object]:
    snapshot_id = f"catalog-snapshot-{sequence:04d}"
    return {
        "schema_version": 1,
        "snapshot": {
            "snapshot_id": snapshot_id,
            "fetched_at": f"2026-08-21T12:00:0{sequence}+00:00",
            "source_versions": {
                "openrouter": f"etag-{sequence}",
                "litellm": f"sha-{sequence}",
                "openai_pricing": f"sha256:openai-{sequence}",
            },
            "facts": {},
            "provenance": {},
            "warnings": [],
            "rejected": [],
        },
    }


def _global_openai_rate_card(*, rate_card_id: str, effective_from: datetime, price: str) -> ProviderRateCard:
    return ProviderRateCard(
        rate_card_id=rate_card_id,
        billing_scope_id=None,
        provider="openai",
        source="model_catalog",
        source_version=rate_card_id,
        currency="USD",
        effective_from=effective_from,
        entries=(
            ProviderRateEntry(
                model="openai/gpt-5.4-mini",
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1"),
                unit_price=Decimal(price),
                dimensions={"service_tier": "standard"},
            ),
        ),
    )


@pytest.mark.asyncio
async def test_transactional_head_cas_and_restart_safe_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _disposable_catalog_database() as database_url:
        await _migrate_catalog_database(database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        await model_catalog_store.close_model_catalog_store()

        first, second, stale = (_snapshot_payload(sequence) for sequence in range(1, 4))
        first_commit = await model_catalog_store.commit_model_catalog_snapshot(first, expected_revision=0)
        assert first_commit is not None and first_commit.committed is True
        assert first_commit.state.revision == 1

        second_commit = await model_catalog_store.commit_model_catalog_snapshot(second, expected_revision=1)
        assert second_commit is not None and second_commit.committed is True
        assert second_commit.state.revision == 2

        stale_commit = await model_catalog_store.commit_model_catalog_snapshot(stale, expected_revision=1)
        assert stale_commit is not None and stale_commit.committed is False
        assert stale_commit.state.revision == 2
        assert stale_commit.state.payload == second
        assert (await model_catalog_store.load_model_catalog_state()).payload == second  # type: ignore[union-attr]
        compact_head = await model_catalog_store.load_model_catalog_head()
        assert compact_head is not None
        assert compact_head.snapshot_id == second["snapshot"]["snapshot_id"]
        assert compact_head.revision == 2

        rollback = await model_catalog_store.rollback_model_catalog_head(expected_revision=2)
        assert rollback is not None and rollback.committed is True
        assert rollback.state.revision == 3
        assert rollback.state.payload == first

        await model_catalog_store.close_model_catalog_store()
        restarted_state = await model_catalog_store.load_model_catalog_state()
        assert restarted_state is not None
        assert restarted_state.revision == 3
        assert restarted_state.payload == first

        swap_back = await model_catalog_store.rollback_model_catalog_head(expected_revision=3)
        assert swap_back is not None and swap_back.state.payload == second
        assert swap_back.state.revision == 4

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                revision = connection.scalar(sa.text("SELECT version_num FROM model_catalog_alembic_version"))
                head = connection.execute(
                    sa.text("SELECT snapshot_id, revision FROM model_catalog_head WHERE singleton_id = 1")
                ).one()
                history = connection.execute(
                    sa.text("SELECT revision, snapshot_id, action FROM model_catalog_head_history ORDER BY revision")
                ).all()
        finally:
            engine.dispose()

        assert revision == "catalog_0004_provider_rate_cards"
        assert tuple(head) == ("catalog-snapshot-0002", 4)
        assert history == [
            (1, "catalog-snapshot-0001", "refresh"),
            (2, "catalog-snapshot-0002", "refresh"),
            (3, "catalog-snapshot-0001", "rollback"),
            (4, "catalog-snapshot-0002", "rollback"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_id", "spec", "extension_modules"),
    (
        ("openai/gpt-5.4", get_code_model_spec("openai/gpt-5.4"), None),
        (EXTENSION_MODEL_ID, EXTENSION_MODEL_SPEC, EXTENSION_MODULE),
    ),
    ids=("canonical-model", "extension-model"),
)
async def test_control_migration_republishes_standard_list_rates_from_a_preexisting_catalog_head(
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
    spec: ModelSpec,
    extension_modules: str | None,
) -> None:
    provider = spec.provider
    fetched_at = "2026-08-22T12:34:56+00:00"
    source_versions = {"litellm": f"pre-rate-card-migration-{uuid4()}"}
    snapshot = CatalogSnapshot(
        snapshot_id=_catalog_snapshot_id(source_versions, fetched_at),
        fetched_at=fetched_at,
        facts={
            model_id: CatalogFacts(
                cost_per_1k_tokens=dict(spec.cost_per_1k_tokens or {}),
                long_context_token_threshold=spec.long_context_token_threshold,
                long_context_cost_per_1k_tokens=spec.long_context_cost_per_1k_tokens,
                service_tier_cost_per_1k_tokens=spec.service_tier_cost_per_1k_tokens,
                long_context_service_tier_cost_per_1k_tokens=spec.long_context_service_tier_cost_per_1k_tokens,
            )
        },
        provenance={model_id: "code_pricing+litellm_metadata"},
        source_versions=source_versions,
        available_model_ids=frozenset({model_id}),
    )

    async with _disposable_catalog_database() as database_url:
        _run_catalog_migration(database_url, "catalog_0003_installation")
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        await model_catalog_store.close_model_catalog_store()
        committed = await model_catalog_store.commit_model_catalog_snapshot(
            _catalog_snapshot_to_payload(snapshot),
            expected_revision=0,
        )
        assert committed is not None and committed.committed is True

        await _migrate_catalog_database(database_url, extension_modules=extension_modules)
        await model_catalog_store.close_model_catalog_store()
        scope = ProviderBillingScope(
            billing_scope_id=f"pbs_{uuid4().hex}",
            provider=provider,
            scope_kind="byo",
            pricing_authorization="standard_list",
        )
        await register_provider_billing_scope(scope)
        restored = await get_effective_rate_card(
            provider=provider,
            billing_scope_id=scope.billing_scope_id,
            effective_at=datetime.now(timezone.utc),
        )

        assert restored is not None
        assert restored.provider == provider
        assert model_id in restored.models_for_operation("chat_completion")

        await _migrate_catalog_database(database_url, extension_modules=extension_modules)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                global_provider_cards = connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM provider_rate_cards "
                        "WHERE provider = :provider AND billing_scope_id IS NULL"
                    ),
                    {"provider": provider},
                )
        finally:
            engine.dispose()
        assert global_provider_cards == 1


@pytest.mark.asyncio
async def test_failed_or_losing_catalog_publication_cannot_change_independent_effective_rate_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_settings, "MODEL_CATALOG_REFRESH_INTERVAL_SECONDS", 10**9)
    async with _disposable_catalog_database() as database_url:
        await _migrate_catalog_database(database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        await model_catalog_store.close_model_catalog_store()

        scope = ProviderBillingScope(
            billing_scope_id="pbs_atomic_publication_openai",
            provider="openai",
            scope_kind="platform",
            pricing_authorization="standard_list",
        )
        await register_provider_billing_scope(scope)
        baseline_at = datetime(2026, 8, 1, tzinfo=timezone.utc)
        baseline_card = _global_openai_rate_card(
            rate_card_id="provider-rate-card:atomic-baseline:openai",
            effective_from=baseline_at,
            price="0.000000125",
        )
        baseline = await model_catalog_store.commit_model_catalog_snapshot(
            _snapshot_payload(1),
            expected_revision=0,
            provider_rate_cards=(baseline_card,),
        )
        assert baseline is not None and baseline.committed is True

        winner_card = _global_openai_rate_card(
            rate_card_id="provider-rate-card:atomic-winner:openai",
            effective_from=datetime(2026, 8, 10, tzinfo=timezone.utc),
            price="0.000000150",
        )
        winner = await model_catalog_store.commit_model_catalog_snapshot(
            _snapshot_payload(2),
            expected_revision=1,
            provider_rate_cards=(winner_card,),
        )
        assert winner is not None and winner.committed is True

        losing_card = _global_openai_rate_card(
            rate_card_id="provider-rate-card:atomic-loser:openai",
            effective_from=datetime(2026, 8, 15, tzinfo=timezone.utc),
            price="0.000000100",
        )
        loser = await model_catalog_store.commit_model_catalog_snapshot(
            _snapshot_payload(3),
            expected_revision=1,
            provider_rate_cards=(losing_card,),
        )
        assert loser is not None and loser.committed is False

        rolled_back_card = _global_openai_rate_card(
            rate_card_id="provider-rate-card:atomic-rolled-back:openai",
            effective_from=datetime(2026, 8, 20, tzinfo=timezone.utc),
            price="0.000000075",
        )
        conflicting_baseline = _global_openai_rate_card(
            rate_card_id=baseline_card.rate_card_id,
            effective_from=baseline_at,
            price="0.000000001",
        )
        failed = await model_catalog_store.commit_model_catalog_snapshot(
            _snapshot_payload(4),
            expected_revision=2,
            provider_rate_cards=(rolled_back_card, conflicting_baseline),
        )
        assert failed is None

        selected_before_rollback = await get_effective_rate_card(
            provider="openai",
            billing_scope_id=scope.billing_scope_id,
            effective_at=datetime(2026, 8, 31, tzinfo=timezone.utc),
        )
        assert selected_before_rollback == winner_card

        rollback = await model_catalog_store.rollback_model_catalog_head(expected_revision=2)
        assert rollback is not None and rollback.committed is True
        selected_after_rollback = await get_effective_rate_card(
            provider="openai",
            billing_scope_id=scope.billing_scope_id,
            effective_at=datetime(2026, 8, 31, tzinfo=timezone.utc),
        )
        # Catalog inventory rollback is not a pricing rollback. The last
        # durably published provider rate schedule remains effective because
        # pricing provenance and lifecycle are independent from inventory.
        assert selected_after_rollback == winner_card

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                candidate_count = connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM provider_rate_cards WHERE rate_card_id IN (:loser_id, :rolled_back_id)"
                    ),
                    {
                        "loser_id": losing_card.rate_card_id,
                        "rolled_back_id": rolled_back_card.rate_card_id,
                    },
                )
        finally:
            engine.dispose()
        assert candidate_count == 0


@pytest.mark.asyncio
async def test_snapshot_ids_are_immutable_and_refresh_lease_elects_one_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_catalog_database() as database_url:
        await _migrate_catalog_database(database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        await model_catalog_store.close_model_catalog_store()

        payload = _snapshot_payload(1)
        committed = await model_catalog_store.commit_model_catalog_snapshot(payload, expected_revision=0)
        assert committed is not None and committed.committed is True
        changed = _snapshot_payload(1)
        changed["snapshot"]["source_versions"] = {"openrouter": "different"}  # type: ignore[index]
        assert await model_catalog_store.commit_model_catalog_snapshot(changed, expected_revision=1) is None
        state = await model_catalog_store.load_model_catalog_state()
        assert state is not None and state.payload == payload and state.revision == 1

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            for statement in (
                "UPDATE model_catalog_snapshots SET payload = '{}'::jsonb WHERE snapshot_id = :snapshot_id",
                "DELETE FROM model_catalog_snapshots WHERE snapshot_id = :snapshot_id",
            ):
                with (
                    pytest.raises(sa.exc.DBAPIError, match="model catalog snapshots are immutable"),
                    engine.begin() as connection,
                ):
                    connection.execute(
                        sa.text(statement),
                        {"snapshot_id": payload["snapshot"]["snapshot_id"]},  # type: ignore[index]
                    )
        finally:
            engine.dispose()

        async with (
            model_catalog_store.model_catalog_refresh_lease() as first_lease,
            model_catalog_store.model_catalog_refresh_lease() as second_lease,
        ):
            assert first_lease is True
            assert second_lease is False


@pytest.mark.asyncio
async def test_configured_unmigrated_catalog_database_surfaces_schema_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_catalog_database() as database_url:
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        await model_catalog_store.close_model_catalog_store()

        with pytest.raises(model_catalog_store.ModelCatalogStoreError, match="identity could not be validated"):
            await model_catalog_store.load_model_catalog_state()


@pytest.mark.asyncio
async def test_control_database_health_requires_exact_catalog_migration_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_catalog_database() as database_url:
        await asyncio.to_thread(_run_catalog_migration, database_url, "catalog_0003_installation")
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        await model_catalog_store.close_model_catalog_store()

        assert await control_database.health_check_control_database() is False

        await asyncio.to_thread(_run_catalog_migration, database_url, "head")

        assert await control_database.health_check_control_database() is True


@pytest.mark.asyncio
async def test_control_database_is_fenced_to_one_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _disposable_catalog_database() as database_url:
        await asyncio.to_thread(_run_catalog_migration, database_url, "head")
        claimed_installation_id = str(uuid4())
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url, raising=False)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", claimed_installation_id, raising=False)
        await model_catalog_store.close_model_catalog_store()

        assert await model_catalog_store.load_model_catalog_state() is None

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                stored_installation_id = connection.scalar(
                    sa.text("SELECT installation_id FROM agentflow_installation WHERE singleton_id = 1")
                )
        finally:
            engine.dispose()
        assert str(stored_installation_id) == claimed_installation_id

        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", str(uuid4()))
        await model_catalog_store.close_model_catalog_store()

        with pytest.raises(
            model_catalog_store.ModelCatalogStoreError,
            match="belongs to AgentFlow installation",
        ):
            await model_catalog_store.load_model_catalog_state()


@pytest.mark.asyncio
async def test_lifespan_fails_closed_for_unmigrated_store_then_serves_validated_local_lkg(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app import lifespan as lifespan_module
    from framework.llm import model_catalog
    from framework.llm.model_registry import get_agentflow_model_catalog_ids

    async with _disposable_catalog_database() as database_url:
        snapshot_path = tmp_path / "model_catalog_snapshot.json"
        service = model_catalog.ModelCatalogService()
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_PATH", str(snapshot_path))
        monkeypatch.setattr(config_settings, "MODEL_CATALOG_LITELLM_PROJECTION_ENABLED", False)
        monkeypatch.setattr(model_catalog, "get_model_catalog_service", lambda: service)
        await model_catalog_store.close_model_catalog_store()

        with pytest.raises(RuntimeError, match="no validated catalog snapshot"):
            await lifespan_module._initialize_model_catalog_readiness()
        assert service.active_snapshot_id is None
        assert get_agentflow_model_catalog_ids() == []

        fetched_at = "2026-08-21T12:00:00+00:00"
        source_versions = {"test": "validated-local-lkg"}
        snapshot = model_catalog.CatalogSnapshot(
            snapshot_id=model_catalog._catalog_snapshot_id(source_versions, fetched_at),
            fetched_at=fetched_at,
            facts={},
            provenance={},
            source_versions=source_versions,
            available_model_ids=frozenset(model_catalog.get_supported_model_ids()),
        )
        snapshot_path.write_text(
            json.dumps(model_catalog._catalog_snapshot_to_payload(snapshot)),
            encoding="utf-8",
        )

        try:
            await lifespan_module._initialize_model_catalog_readiness()
            assert service.active_snapshot_id == snapshot.snapshot_id
            assert get_agentflow_model_catalog_ids()
            assert service.status()["snapshot_stale"] is True
            assert service.status()["persisted_snapshot_path"] == str(snapshot_path)
        finally:
            service.clear()


@pytest.mark.asyncio
async def test_operator_rollback_command_validates_target_and_rejects_cas_loser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _disposable_catalog_database() as database_url:
        await _migrate_catalog_database(database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        await model_catalog_store.close_model_catalog_store()

        first = await model_catalog_store.commit_model_catalog_snapshot(_snapshot_payload(1), expected_revision=0)
        second = await model_catalog_store.commit_model_catalog_snapshot(_snapshot_payload(2), expected_revision=1)
        assert first is not None and first.committed
        assert second is not None and second.committed

        invalid_code, _invalid_stdout, invalid_stderr = await _run_rollback_command(
            database_url,
            target_snapshot_id="catalog-snapshot-not-a-candidate",
            expected_revision=2,
        )
        assert invalid_code == 2
        assert json.loads(invalid_stderr)["status"] == "rejected"
        unchanged = await model_catalog_store.load_model_catalog_state()
        assert unchanged is not None and unchanged.revision == 2

        success_code, success_stdout, success_stderr = await _run_rollback_command(
            database_url,
            target_snapshot_id="catalog-snapshot-0001",
            expected_revision=2,
        )
        assert success_code == 0
        assert success_stderr == ""
        assert json.loads(success_stdout) == {
            "previous_snapshot_id": "catalog-snapshot-0002",
            "revision": 3,
            "snapshot_id": "catalog-snapshot-0001",
            "status": "rolled_back",
        }

        loser_code, _loser_stdout, loser_stderr = await _run_rollback_command(
            database_url,
            target_snapshot_id="catalog-snapshot-0002",
            expected_revision=2,
        )
        assert loser_code == 3
        assert json.loads(loser_stderr)["status"] == "cas_lost"
        winner = await model_catalog_store.load_model_catalog_state()
        assert winner is not None and winner.revision == 3
        assert winner.payload == _snapshot_payload(1)


@pytest.mark.asyncio
async def test_rollout_migration_runner_applies_the_dedicated_catalog_lineage() -> None:
    from scripts import migrate_tenants

    async with _disposable_catalog_database() as database_url:
        migrated = await asyncio.to_thread(
            migrate_tenants.run_model_catalog_migration,
            {
                "AGENTFLOW_CONTROL_DATABASE_URL": database_url,
                "AGENTFLOW_INSTALLATION_ID": TEST_INSTALLATION_ID,
                "PYTHON_DOTENV_DISABLED": "1",
            },
        )
        assert migrated is True

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                revision = connection.scalar(sa.text("SELECT version_num FROM model_catalog_alembic_version"))
        finally:
            engine.dispose()

        assert revision == "catalog_0004_provider_rate_cards"


@pytest.mark.asyncio
async def test_head_migration_backfills_newest_preexisting_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _disposable_catalog_database() as database_url:
        await _migrate_catalog_database(database_url)
        await asyncio.to_thread(
            _run_catalog_migration,
            database_url,
            "catalog_0001_model_catalog",
            downgrade=True,
        )
        payload = _snapshot_payload(1)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        """
                        INSERT INTO model_catalog_snapshots
                            (
                                snapshot_id, schema_version, fetched_at, source_versions,
                                content_digest, payload, stored_at
                            )
                        VALUES (
                            :snapshot_id,
                            1,
                            :fetched_at,
                            CAST(:source_versions AS jsonb),
                            :content_digest,
                            CAST(:payload AS jsonb),
                            now()
                        )
                        """
                    ),
                    {
                        "snapshot_id": "catalog-snapshot-0001",
                        "fetched_at": "2026-08-21T12:00:01+00:00",
                        "source_versions": '{"openrouter":"etag-1","litellm":"sha-1"}',
                        "content_digest": model_catalog_store._snapshot_values(payload)["content_digest"],
                        "payload": json.dumps(payload),
                    },
                )
        finally:
            engine.dispose()

        await asyncio.to_thread(_run_catalog_migration, database_url, "head")
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", TEST_INSTALLATION_ID)
        await model_catalog_store.close_model_catalog_store()

        state = await model_catalog_store.load_model_catalog_state()

        assert state is not None
        assert state.revision == 1
        assert state.payload == payload


@pytest.mark.asyncio
async def test_catalog_migrations_coexist_with_main_alembic_lineage() -> None:
    async with _disposable_catalog_database() as database_url:
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.begin() as connection:
                connection.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(64) PRIMARY KEY)"))
                connection.execute(
                    sa.text("INSERT INTO alembic_version (version_num) VALUES (:revision)"),
                    {"revision": "0203_collapse_legacy_agent_lab_lane_origin"},
                )
        finally:
            engine.dispose()

        await _migrate_catalog_database(database_url)

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                main_revision = connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                catalog_revision = connection.scalar(sa.text("SELECT version_num FROM model_catalog_alembic_version"))
        finally:
            engine.dispose()

        assert main_revision == "0203_collapse_legacy_agent_lab_lane_origin"
        assert catalog_revision == "catalog_0004_provider_rate_cards"
