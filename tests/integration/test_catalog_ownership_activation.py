"""Default-inactive ownership saves have no persisted or external side effects."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from framework.database.connection import get_database
from framework.services.catalog_ownership_activation import (
    CatalogOwnershipActivationInvalid,
    CatalogOwnershipActivationUnavailable,
    CatalogOwnershipInactive,
    change_catalog_ownership_activation,
    parse_drain_receipt,
)
from framework.services.custom_artifact_service import finalize_custom_artifact_draft
from tests.fixtures.catalog_ownership import active_catalog_owner_writes, drain_receipt  # noqa: F401
from tests.integration import test_scoped_custom_artifact_creation as scoped_tests

scoped_draft = scoped_tests.scoped_draft
pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture(autouse=True)
async def inactive_catalog_test_state(processing_tenant):
    # The disposable tenant is session-scoped: own the phase, never test order.
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session, tenant=processing_tenant, expected_revision=revision, deactivate=True, apply=True
        )


async def _snapshot(db):
    async with db.async_session_factory() as session:
        result = {}
        for table in (
            "skills",
            "skill_files",
            "artifacts",
            "scoped_resource_bindings",
            "persistence_outbox",
            "admin_audit_events",
        ):
            result[table] = (await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
        result["drafts"] = (await session.execute(text("SELECT id,state FROM artifact_instances ORDER BY id"))).all()
        return result


@pytest.mark.parametrize("kind", ["skill", "artifact", "draft"])
async def test_inactive_scoped_creation_has_zero_side_effects(scoped_draft, kind):
    db, create = scoped_draft
    draft_id, _conversation, _label, path = await create()
    before = await _snapshot(db)
    with pytest.raises(CatalogOwnershipInactive, match="^Scoped resource saving is not activated for this tenant\\.$"):
        if kind == "skill":
            await db.create_db_skill(
                name=f"inactive-{uuid4().hex}",
                description="Fictional summary",
                body="Use facts.",
                files={"notes.md": "Fictional support file"},
                created_by_user_id="author",
                creation_scope_path=path,
            )
        elif kind == "artifact":
            await db.create_db_artifact(
                name=f"inactive_{uuid4().hex}",
                label="Fictional brief",
                description="Fictional summary",
                body="Use facts.",
                available=True,
                created_by_user_id="author",
                owner_scope=path[-1],
            )
        else:
            await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
    assert await _snapshot(db) == before


@pytest.mark.parametrize("route", ["skills", "artifact-types", "draft"])
async def test_tenant_root_saves_do_not_require_scoped_ownership_activation(
    scoped_draft, processing_tenant, monkeypatch, route
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api_errors import ApiError, api_error_handler
    from app.endpoints import artifact_types, catalog_scope, skills
    from app.middleware.auth0_middleware import get_current_user
    from framework.database.migration_models import ArtifactInstance, ArtifactModel, SkillModel
    from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef
    from tests.fixtures.principals import authenticated_principal_fixture

    db, create = scoped_draft
    draft_id, _conversation, _label, path = await create("product")
    scope_path = ScopePath(segments=tuple(ScopeOption(ref=ref, display_name=ref.scope_type) for ref in path))

    async def selection(*_args, **_kwargs):
        return "external", scope_path

    monkeypatch.setattr(catalog_scope, "resolve_verified_scope_selection", selection)
    principal = authenticated_principal_fixture(
        user_id="scoped-author", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(skills.router)
    app.include_router(artifact_types.router)
    app.dependency_overrides[get_current_user] = lambda: principal
    if route == "draft":
        resource_id = await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
    else:
        body = {"name": f"tenant-{uuid4().hex}", "description": "Tenant summary", "body": "Use tenant facts."}
        if route == "skills":
            body["files"] = {"notes.md": "Tenant support file"}
        else:
            body.update(name=f"tenant_{uuid4().hex}", label="Tenant brief")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/" + route, json=body)
            assert response.status_code == (201 if route == "skills" else 200), response.text
            resource_id = response.json()["id"]
            detail = await client.get(f"/{route}/{resource_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["editable"] is True
            assert detail.json()["owner_scope"] is None
            scope_path = ScopePath(
                segments=(
                    *scope_path.segments,
                    ScopeOption(
                        ref=ScopeRef(provider="external", scope_type="hq", scope_id=uuid4().hex),
                        display_name="Child HQ",
                    ),
                )
            )
            inherited = await client.get(f"/{route}/{resource_id}")
            assert inherited.status_code == 200, inherited.text
            assert inherited.json()["editable"] is False
    async with db.async_session_factory() as session:
        row = await session.get(SkillModel if route == "skills" else ArtifactModel, resource_id)
        assert row.owner_scope is None
        assert row.created_by_user_id == ("scoped-author" if route == "draft" else principal.user_id)
        assert (
            await session.execute(
                text("SELECT count(*) FROM scoped_resource_bindings WHERE resource_id=:id"),
                {"id": str(resource_id)},
            )
        ).scalar_one() == 0
        assert (
            await session.execute(text("SELECT state FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one() == "inactive"
        if route == "draft":
            draft = await session.get(ArtifactInstance, draft_id)
            assert draft.state["saved_artifact_id"] == str(resource_id)
            assert (
                await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
                == resource_id
            )
        elif route == "skills":
            assert (
                await session.execute(
                    text("SELECT content FROM skill_files WHERE skill_id=CAST(:id AS uuid) AND path='notes.md'"),
                    {"id": str(resource_id)},
                )
            ).scalar_one() == "Tenant support file"


async def test_operator_dry_run_and_activation_are_explicit_and_atomic(processing_tenant, monkeypatch, tmp_path):
    from scripts import activate_catalog_ownership as operator

    db = await get_database()
    raw = json.dumps(drain_receipt(processing_tenant), indent=2).encode() + b"\n"
    digest = hashlib.sha256(raw).hexdigest()
    assert hashlib.sha256(parse_drain_receipt(raw, digest).model_dump_json().encode()).hexdigest() != digest
    receipt_path = tmp_path / "drain.json"
    receipt_path.write_bytes(raw)
    monkeypatch.setattr(
        operator, "build_tenant_database_url", lambda _tenant: db.engine.url.render_as_string(hide_password=False)
    )
    async with db.async_session_factory() as session, session.begin():
        before = (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).mappings().one()
        report = await change_catalog_ownership_activation(session, tenant=processing_tenant)
        assert report["applied"] is False
        assert report["state"] == "active"
        assert report["revision"] == before["revision"]
        assert (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).mappings().one() == before
    args = operator.parser().parse_args(
        [
            "--tenant",
            processing_tenant,
            "--drain-receipt",
            str(receipt_path),
            "--receipt-sha256",
            digest,
            "--expected-activation-revision",
            str(before["revision"]),
            "--apply",
            "--acknowledge-pre-owner-drain",
        ]
    )
    report = await operator.run(args)
    assert report["state"] == "active" and report["revision"] == before["revision"] + 1 and report["applied"] is True
    async with db.async_session_factory() as session:
        persisted = (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).mappings().one()
        assert persisted["receipt_sha256"] == digest
        assert persisted["receipt"] == json.loads(raw)
    async with db.async_session_factory() as session, session.begin():
        with pytest.raises(CatalogOwnershipActivationInvalid, match="revision does not match"):
            await change_catalog_ownership_activation(
                session,
                tenant=processing_tenant,
                expected_revision=before["revision"],
                receipt_raw=raw,
                receipt_sha256=digest,
                apply=True,
            )
    async with db.async_session_factory() as session, session.begin():
        await change_catalog_ownership_activation(
            session, tenant=processing_tenant, expected_revision=before["revision"] + 1, deactivate=True, apply=True
        )
        after = (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).mappings().one()
        assert after["state"] == "inactive" and after["revision"] == before["revision"] + 2
        assert after["receipt_sha256"] == digest and after["activated_at"] is not None


@pytest.mark.parametrize(
    "mutation",
    [
        "secret",
        "extra-role-field",
        "oversize",
        "wrong-role",
        "stale",
        "boolean-version",
        "receipt-freeze-missing",
        "receipt-freeze-false",
        "receipt-queue",
    ],
)
async def test_operator_rejects_invalid_receipts_without_persisting(processing_tenant, mutation):
    document = drain_receipt(processing_tenant)
    if mutation == "secret":
        document["token"] = "never-echo-this-fixture"
    elif mutation == "extra-role-field":
        document["roles"][0]["authorization"] = "never-echo-this-fixture"
    elif mutation == "oversize":
        document["roles"][0]["running_tasks"] = [f"owned-task-{i:04d}-" + "x" * 70 for i in range(1000)]
    elif mutation == "wrong-role":
        document["required_roles"] = ["missing-worker"]
    elif mutation == "boolean-version":
        document["contract_version"] = True
    elif mutation == "receipt-freeze-missing":
        del document["legacy_receipt_mutations_frozen"]
    elif mutation == "receipt-freeze-false":
        document["legacy_receipt_mutations_frozen"] = False
    elif mutation == "receipt-queue":
        document["old_queued_receipt_mutations"] = 1
    else:
        document["observed_at"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    raw = json.dumps(document).encode()
    digest = hashlib.sha256(raw).hexdigest()
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        before = (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).mappings().one()
        with pytest.raises(CatalogOwnershipActivationInvalid) as error:
            await change_catalog_ownership_activation(
                session,
                tenant=processing_tenant,
                expected_revision=before["revision"],
                receipt_raw=raw,
                receipt_sha256=digest,
                apply=True,
            )
        assert "never-echo" not in str(error.value)
        assert (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).mappings().one() == before


@pytest.mark.parametrize("route", ["skills", "artifact-types"])
@pytest.mark.parametrize("missing_state", ["inactive", "row", "table"])
async def test_inactive_http_saves_return_exact_denial_without_audit_or_files(
    scoped_draft, processing_tenant, monkeypatch, route, missing_state
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api_errors import ApiError, api_error_handler
    from app.endpoints import artifact_types, catalog_scope, skills
    from app.middleware.auth0_middleware import get_current_user
    from framework.database.migration_models import CatalogOwnershipActivation
    from framework.plugins.contracts import ScopeOption, ScopePath
    from tests.fixtures.principals import authenticated_principal_fixture

    db, create = scoped_draft
    _draft, _conversation, _label, path = await create()
    scope_path = ScopePath(segments=tuple(ScopeOption(ref=ref, display_name=ref.scope_type) for ref in path))

    async def selection(*_args, **_kwargs):
        return "external", scope_path

    monkeypatch.setattr(catalog_scope, "resolve_verified_scope_selection", selection)
    principal = authenticated_principal_fixture(
        user_id="scoped-author", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(skills.router)
    app.include_router(artifact_types.router)
    app.dependency_overrides[get_current_user] = lambda: principal
    saved_state = None
    renamed_table = None
    if missing_state == "row":
        async with db.async_session_factory() as session, session.begin():
            saved_state = dict(
                (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).mappings().one()
            )
            await session.execute(text("DELETE FROM catalog_ownership_activation"))
    elif missing_state == "table":
        renamed_table = "g5_missing_activation_" + uuid4().hex[:16]
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text(f"ALTER TABLE catalog_ownership_activation RENAME TO {renamed_table}"))
    try:
        before = await _snapshot(db)
        body = {"name": f"inactive-{uuid4().hex}", "description": "Fictional summary", "body": "Use facts."}
        if route == "skills":
            body["files"] = {"notes.md": "Fictional notes"}
        else:
            body.update(name=f"inactive_{uuid4().hex}", label="Fictional brief")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/" + route, json=body)
        assert response.status_code == (409 if missing_state == "inactive" else 503)
        assert response.json() == {
            "code": "catalog_ownership_activation_unavailable"
            if missing_state != "inactive"
            else "catalog_ownership_inactive",
            "message": "Catalog ownership activation is unavailable."
            if missing_state != "inactive"
            else "Scoped resource saving is not activated for this tenant.",
            "details": None,
        }
        assert await _snapshot(db) == before
    finally:
        if renamed_table is not None:
            async with db.async_session_factory() as session, session.begin():
                await session.execute(text(f"ALTER TABLE {renamed_table} RENAME TO catalog_ownership_activation"))
        if saved_state is not None:
            async with db.async_session_factory() as session, session.begin():
                session.add(CatalogOwnershipActivation(**saved_state))


async def test_receipt_freshness_is_checked_after_lock_wait(processing_tenant, monkeypatch):
    import asyncio

    from framework.services import catalog_ownership_activation as activation

    db = await get_database()
    clock = [datetime.now(timezone.utc)]
    document = drain_receipt(processing_tenant)
    document["observed_at"] = clock[0].isoformat().replace("+00:00", "Z")
    raw = json.dumps(document).encode()
    digest = hashlib.sha256(raw).hexdigest()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz is not None else clock[0]

    monkeypatch.setattr(activation, "datetime", Clock)
    started = asyncio.Event()
    pid = []

    async def apply():
        async with db.async_session_factory() as waiting, waiting.begin():
            pid.append((await waiting.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            started.set()
            return await change_catalog_ownership_activation(
                waiting,
                tenant=processing_tenant,
                expected_revision=revision,
                receipt_raw=raw,
                receipt_sha256=digest,
                apply=True,
            )

    async with db.async_session_factory() as holder, holder.begin():
        revision = (
            await holder.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1 FOR UPDATE"))
        ).scalar_one()
        task = asyncio.create_task(apply())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with db.async_session_factory() as observer:
                for _ in range(100):
                    blocked = (
                        await observer.execute(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid[0]})
                    ).scalar_one()
                    if blocked:
                        break
                else:
                    raise AssertionError("Activation never waited for the held state lock")
            clock[0] += timedelta(minutes=16)
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
    with pytest.raises(CatalogOwnershipActivationInvalid, match="freshness does not match"):
        await asyncio.wait_for(task, timeout=5)
    async with db.async_session_factory() as session:
        state = (
            await session.execute(text("SELECT state,revision FROM catalog_ownership_activation WHERE id=1"))
        ).one()
        assert state == ("inactive", revision)


@pytest.mark.parametrize("failure", ["conflicting-owner", "digest-mismatch", "postparse-payload"])
async def test_classifier_rejects_all_owners_atomically_before_activation(processing_tenant, failure):
    from framework.services.scoped_resource_binding_service import upsert_scoped_resource_binding_in_session

    db = await get_database()
    async with db.async_session_factory() as session:
        baseline = await change_catalog_ownership_activation(session, tenant=processing_tenant)
    skill = await db.create_db_skill(
        name=f"classify-{uuid4().hex}",
        description="Fictional notes",
        body="Use facts.",
        created_by_user_id="operator-fixture",
    )
    artifact = await db.create_db_artifact(
        name=f"classify_{uuid4().hex}",
        label="Fictional brief",
        description="Fictional notes",
        body="Use facts.",
        available=True,
        created_by_user_id="operator-fixture",
    )
    try:
        async with db.async_session_factory() as session, session.begin():
            bindings = [
                ("skill", skill, "one"),
                ("artifact_type", artifact, "one"),
            ]
            if failure == "conflicting-owner":
                bindings.append(("artifact_type", artifact, "two"))
            for kind, resource, scope in bindings:
                await upsert_scoped_resource_binding_in_session(
                    session,
                    provider="external",
                    scope_type="hq",
                    scope_id=scope,
                    resource_type=kind,
                    resource_id=resource["id"],
                    binding_action="add",
                    binding_document={
                        "scoped_creation": True,
                        "scoped_creation_scope_type": "hq",
                        "scoped_creation_scope_id": scope,
                        "enabled": True,
                    },
                )
        raw = json.dumps(drain_receipt(processing_tenant)).encode()
        digest = hashlib.sha256(raw).hexdigest()
        supplied_digest = digest
        supplied_raw = raw
        if failure == "digest-mismatch":
            supplied_digest = ("0" if digest[0] != "0" else "1") + digest[1:]
        elif failure == "postparse-payload":
            receipt = parse_drain_receipt(raw, digest)
            receipt.roles[0].running_tasks.append("unverified-postparse-task")
            supplied_raw = receipt.model_dump_json().encode()
        snapshot = await _snapshot(db)
        error = None
        async with db.async_session_factory() as session, session.begin():
            before = dict(
                (await session.execute(text("SELECT * FROM catalog_ownership_activation WHERE id=1"))).mappings().one()
            )
            try:
                await change_catalog_ownership_activation(
                    session,
                    tenant=processing_tenant,
                    expected_revision=before["revision"],
                    receipt_raw=supplied_raw,
                    receipt_sha256=supplied_digest,
                    apply=True,
                )
            except CatalogOwnershipActivationInvalid as exc:
                error = exc
        # Inspect a committed transaction through a fresh session: rejecting
        # after a write cannot be hidden by a test-owned outer rollback.
        async with db.async_session_factory() as session:
            after = dict(
                (await session.execute(text("SELECT * FROM catalog_ownership_activation WHERE id=1"))).mappings().one()
            )
            owners = [
                (
                    await session.execute(
                        text(f"SELECT owner_scope FROM {table} WHERE id=CAST(:id AS uuid)"), {"id": resource["id"]}
                    )
                ).scalar_one()
                for table, resource in [("skills", skill), ("artifacts", artifact)]
            ]
        print(
            json.dumps(
                {
                    "case": failure,
                    "before_state": before["state"],
                    "before_revision": before["revision"],
                    "after_state": after["state"],
                    "after_revision": after["revision"],
                    "audit_changed": after != before,
                    "classified_owned_rows": sum(owner is not None for owner in owners),
                    "raw_sha256": digest,
                    "supplied_sha256": supplied_digest,
                    "persisted_sha256": after["receipt_sha256"],
                    "persisted_payload_matches_raw": after["receipt"] == json.loads(raw),
                }
            )
        )
        assert error is not None
        assert after == before
        assert owners == [None, None]
        assert await _snapshot(db) == snapshot
        expected_error = "conflicting or malformed" if failure == "conflicting-owner" else "size or digest"
        assert expected_error in str(error)
        # Repair only the owned fixture receipt, then prove successful
        # classification persists both kinds and activation in one transaction.
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text(
                    "UPDATE scoped_resource_bindings SET binding_document=jsonb_set("
                    "binding_document, '{scoped_creation_scope_id}', '\"one\"'::jsonb) WHERE resource_id=:id"
                ),
                {"id": artifact["id"]},
            )
            report = await change_catalog_ownership_activation(
                session,
                tenant=processing_tenant,
                expected_revision=before["revision"],
                receipt_raw=raw,
                receipt_sha256=digest,
                apply=True,
            )
            assert report["owned_definitions"] == {
                kind: baseline["owned_definitions"][kind] + 1 for kind in ("skills", "artifacts")
            }
        async with db.async_session_factory() as session:
            for table, resource in [("skills", skill), ("artifacts", artifact)]:
                owner = (
                    await session.execute(
                        text(f"SELECT owner_scope FROM {table} WHERE id=CAST(:id AS uuid)"), {"id": resource["id"]}
                    )
                ).scalar_one()
                assert owner == {"provider": "external", "scope_type": "hq", "scope_id": "one"}
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM scoped_resource_bindings WHERE resource_id=ANY(:ids)"),
                {"ids": [skill["id"], artifact["id"]]},
            )
            await session.execute(text("DELETE FROM skills WHERE id=CAST(:id AS uuid)"), {"id": skill["id"]})
            await session.execute(text("DELETE FROM artifacts WHERE id=CAST(:id AS uuid)"), {"id": artifact["id"]})


async def test_cli_default_is_read_only_for_exact_owned_tenant(processing_tenant, monkeypatch):
    from scripts.activate_catalog_ownership import parser, run

    for name in ("AURORA_ENDPOINT", "AURORA_USERNAME", "AURORA_PASSWORD", "AURORA_PORT"):
        monkeypatch.delenv(name, raising=False)
    db = await get_database()
    before = await _snapshot(db)
    async with db.async_session_factory() as session:
        state = (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).one()
    report = await run(parser().parse_args(["--tenant", processing_tenant]))
    assert report["applied"] is False
    assert await _snapshot(db) == before
    async with db.async_session_factory() as session:
        assert (await session.execute(text("SELECT * FROM catalog_ownership_activation"))).one() == state


async def test_writer_shared_guard_serializes_deactivation(processing_tenant):
    import asyncio

    from framework.services.catalog_ownership_activation import require_catalog_owner_writes

    db = await get_database()
    raw = json.dumps(drain_receipt(processing_tenant)).encode()
    digest = hashlib.sha256(raw).hexdigest()
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session,
            tenant=processing_tenant,
            expected_revision=revision,
            receipt_raw=raw,
            receipt_sha256=digest,
            apply=True,
        )
    started = asyncio.Event()
    pid = []

    async def deactivate():
        async with db.async_session_factory() as session, session.begin():
            pid.append((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            started.set()
            return await change_catalog_ownership_activation(
                session, tenant=processing_tenant, expected_revision=revision + 1, deactivate=True, apply=True
            )

    task = None
    try:
        async with db.async_session_factory() as writer, writer.begin():
            await require_catalog_owner_writes(writer)
            task = asyncio.create_task(deactivate())
            await asyncio.wait_for(started.wait(), timeout=5)
            async with db.async_session_factory() as observer:
                for _ in range(100):
                    blocked = (
                        await observer.execute(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid[0]})
                    ).scalar_one()
                    if blocked:
                        break
                else:
                    raise AssertionError("Deactivation did not wait for the writer transaction")
            assert not task.done()
        report = await asyncio.wait_for(task, timeout=5)
        assert report["state"] == "inactive" and report["revision"] == revision + 2
        async with db.async_session_factory() as session, session.begin():
            with pytest.raises(CatalogOwnershipInactive):
                await require_catalog_owner_writes(session)
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("kind", ["skill", "artifact"])
@pytest.mark.usefixtures("active_catalog_owner_writes")
async def test_deactivated_owner_edits_cannot_mutate_support_files_or_definition(scoped_draft, processing_tenant, kind):
    db, resource_id, _path = await scoped_tests._create_scoped_catalog_resource(scoped_draft, kind)
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session, tenant=processing_tenant, expected_revision=revision, deactivate=True, apply=True
        )
    get = db.get_db_skill if kind == "skill" else db.get_db_artifact
    before = await get(id=resource_id)
    with pytest.raises(CatalogOwnershipInactive):
        if kind == "skill":
            await db.update_db_skill(resource_id, description="Forbidden edit", upsert_files={"notes.md": "Forbidden"})
        else:
            await db.update_db_artifact(resource_id, before["name"], None, description="Forbidden edit")
    assert await get(id=resource_id) == before
    if kind == "skill":
        async with db.async_session_factory() as session:
            assert (
                await session.execute(
                    text("SELECT content FROM skill_files WHERE skill_id=CAST(:id AS uuid)"), {"id": resource_id}
                )
            ).scalars().all() == ["Fictional support notes"]


@pytest.mark.usefixtures("active_catalog_owner_writes")
async def test_deactivated_restore_cannot_reactivate_owned_artifact(scoped_draft, processing_tenant):
    db, resource_id, path = await scoped_tests._create_scoped_catalog_resource(scoped_draft, "artifact")
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE artifacts SET is_active=false WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
        )
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session, tenant=processing_tenant, expected_revision=revision, deactivate=True, apply=True
        )
    with pytest.raises(CatalogOwnershipInactive):
        await db.restore_db_artifact(resource_id)
    async with db.async_session_factory() as session:
        assert (
            await session.execute(
                text("SELECT is_active FROM artifacts WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
            )
        ).scalar_one() is False
    raw = json.dumps(drain_receipt(processing_tenant)).encode()
    digest = hashlib.sha256(raw).hexdigest()
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session,
            tenant=processing_tenant,
            expected_revision=revision,
            receipt_raw=raw,
            receipt_sha256=digest,
            apply=True,
        )
    restored = await db.restore_db_artifact(resource_id)
    assert restored["is_active"] is True
    assert restored["owner_scope"] == path[-1].model_dump()


@pytest.mark.parametrize("kind", ["skill", "artifact"])
@pytest.mark.parametrize("ownership", ["stored", "receipt", "conflicting", "malformed"])
@pytest.mark.usefixtures("active_catalog_owner_writes")
async def test_deactivated_upsert_cannot_mutate_owned_definition(scoped_draft, processing_tenant, kind, ownership):
    db, resource_id, path = await scoped_tests._create_scoped_catalog_resource(scoped_draft, kind)
    get = db.get_db_skill if kind == "skill" else db.get_db_artifact
    before = await get(id=resource_id)
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session, tenant=processing_tenant, expected_revision=revision, deactivate=True, apply=True
        )
        if ownership != "stored":
            table = "skills" if kind == "skill" else "artifacts"
            await session.execute(
                text(f"UPDATE {table} SET owner_scope=NULL WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
            )
            if ownership in {"conflicting", "malformed"}:
                value = '"other-owner"' if ownership == "conflicting" else "null"
                await session.execute(
                    text(
                        "UPDATE scoped_resource_bindings SET binding_document=jsonb_set(binding_document, "
                        "'{scoped_creation_scope_id}', CAST(:value AS jsonb)) WHERE resource_id=:id AND scope_id=:root"
                    ),
                    {"value": value, "id": resource_id, "root": path[0].scope_id},
                )
    try:
        before = await get(id=resource_id)
        statements = []

        def query(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement.strip())

        event.listen(db.engine.sync_engine, "before_cursor_execute", query)
        try:
            error = (
                CatalogOwnershipActivationUnavailable
                if ownership in {"conflicting", "malformed"}
                else CatalogOwnershipInactive
            )
            with pytest.raises(error):
                if kind == "skill":
                    await db.upsert_db_skill(
                        id=resource_id,
                        name=before["name"],
                        description="Forbidden inactive upsert",
                        body=before["body"],
                        files={f"notes-{index}.md": "Forbidden inactive replacement" for index in range(25)},
                    )
                else:
                    await db.upsert_db_artifact(
                        id=resource_id,
                        name=before["name"],
                        description="Forbidden inactive upsert",
                        body=before["body"],
                        label=before["label"],
                        icon=before["icon"],
                    )
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        assert len(statements) == (3 if ownership in {"conflicting", "malformed"} else 2)
        assert all(statement.startswith("SELECT") for statement in statements), statements
        assert await get(id=resource_id) == before
        if kind == "skill":
            async with db.async_session_factory() as session:
                assert (
                    await session.execute(
                        text("SELECT path,content FROM skill_files WHERE skill_id=CAST(:id AS uuid)"),
                        {"id": resource_id},
                    )
                ).all() == [("notes.md", "Fictional support notes")]
    finally:
        if ownership in {"conflicting", "malformed"}:
            async with db.async_session_factory() as session, session.begin():
                await session.execute(
                    text(
                        "UPDATE scoped_resource_bindings SET binding_document=jsonb_set(binding_document, "
                        "'{scoped_creation_scope_id}', to_jsonb(CAST(:owner AS text))) WHERE resource_id=:id"
                    ),
                    {"owner": path[-1].scope_id, "id": resource_id},
                )


@pytest.mark.parametrize("kind", ["skill", "artifact"])
@pytest.mark.parametrize("system", [False, True])
async def test_inactive_upsert_preserves_unowned_legacy_and_system_writes(processing_tenant, kind, system):
    db = await get_database()
    resource_id = str(uuid4())
    fields = {
        "id": resource_id,
        "name": f"unowned-upsert-{uuid4().hex}",
        "body": "Use fictional facts.",
        "created_by_user_id": None if system else "legacy-author",
    }
    if kind == "skill":
        fields.update(is_system_skill=system, files={"notes.md": "Fictional support notes"})
        upsert = db.upsert_db_skill
    else:
        fields.update(label="Fictional brief", icon="document")
        upsert = db.upsert_db_artifact
    for description in ("Initial unowned definition", "Updated unowned definition"):
        saved = await upsert(**fields, description=description)
        assert saved["id"] == resource_id
        assert saved["description"] == description
    async with db.async_session_factory() as session:
        table = "skills" if kind == "skill" else "artifacts"
        assert (
            await session.execute(
                text(f"SELECT owner_scope FROM {table} WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
            )
        ).scalar_one() is None
        assert (
            await session.execute(text("SELECT state FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one() == "inactive"


@pytest.mark.parametrize("kind", ["skill", "artifact"])
@pytest.mark.usefixtures("active_catalog_owner_writes")
async def test_absent_upsert_serializes_same_id_scoped_insert_and_deactivation(processing_tenant, monkeypatch, kind):
    import asyncio

    from framework.plugins.contracts import ScopeRef

    db = await get_database()
    resource_id = str(uuid4())
    path = (
        ScopeRef(provider="external", scope_type="product", scope_id=uuid4().hex),
        ScopeRef(provider="external", scope_type="hq", scope_id=uuid4().hex),
    )
    fields = {"id": resource_id, "name": f"upsert-race-{uuid4().hex}", "body": "Fictional facts."}
    if kind == "skill":
        fields["files"] = {"notes.md": "Fictional support notes"}
        upsert = db.upsert_db_skill
        owner = {"creation_scope_path": path}
    else:
        fields.update(label="Fictional brief", icon="document")
        upsert = db.upsert_db_artifact
        owner = {"owner_scope": path[-1]}
    reached_insert, release_insert, deactivation_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = db._upsert_catalog_row
    paused = False

    async def pause_first_insert(session, **kwargs):
        nonlocal paused
        if kwargs["row_id"] == resource_id and not paused:
            paused = True
            reached_insert.set()
            await release_insert.wait()
        return await original(session, **kwargs)

    monkeypatch.setattr(db, "_upsert_catalog_row", pause_first_insert)
    pid = []

    async def deactivate():
        async with db.async_session_factory() as session, session.begin():
            revision = (
                await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
            ).scalar_one()
            pid.append((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            deactivation_started.set()
            return await change_catalog_ownership_activation(
                session, tenant=processing_tenant, expected_revision=revision, deactivate=True, apply=True
            )

    writer = asyncio.create_task(upsert(**fields, description="Scoped insert", **owner))
    deactivation = waiting_writer = None
    waiting_started = asyncio.Event()
    waiting_pid = []

    def observe_waiting_writer(connection, _cursor, statement, parameters, _context, _many):
        if (
            asyncio.current_task().get_name() == "unselected-upsert"
            and "pg_advisory_xact_lock" in statement
            and "resource-dependency-edit" in str(parameters)
        ):
            waiting_pid.append(connection.connection.driver_connection.get_server_pid())
            waiting_started.set()

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe_waiting_writer)
    try:
        await asyncio.wait_for(reached_insert.wait(), timeout=5)
        waiting_writer = asyncio.create_task(
            upsert(**fields, description="Unselected upsert"), name="unselected-upsert"
        )
        await asyncio.wait_for(waiting_started.wait(), timeout=5)
        async with db.async_session_factory() as observer, asyncio.timeout(5):
            while not await observer.scalar(
                text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": waiting_pid[0]}
            ):
                await asyncio.sleep(0)
        assert not waiting_writer.done()
        deactivation = asyncio.create_task(deactivate())
        await asyncio.wait_for(deactivation_started.wait(), timeout=5)
        async with db.async_session_factory() as observer:
            for _ in range(100):
                blocked = (
                    await observer.execute(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid[0]})
                ).scalar_one()
                if blocked:
                    break
            else:
                raise AssertionError("Deactivation crossed the absent-row upsert before ON CONFLICT")
        assert not deactivation.done()
        release_insert.set()
        await asyncio.wait_for(asyncio.gather(writer, waiting_writer), timeout=5)
        assert (await (db.get_db_skill if kind == "skill" else db.get_db_artifact)(id=resource_id))[
            "description"
        ] == "Unselected upsert"
        from framework.services.catalog_ownership import catalog_owners

        async with db.async_session_factory() as session:
            owners = await catalog_owners(session, "skill" if kind == "skill" else "artifact_type", [resource_id])
        assert owners[resource_id] == path[-1]
        assert (await asyncio.wait_for(deactivation, timeout=5))["state"] == "inactive"
        with pytest.raises(CatalogOwnershipInactive):
            await upsert(**fields, description="Forbidden after deactivation")
    finally:
        release_insert.set()
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe_waiting_writer)
        for task in (writer, waiting_writer, deactivation):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (writer, waiting_writer, deactivation) if task is not None), return_exceptions=True
        )
