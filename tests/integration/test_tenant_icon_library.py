from io import BytesIO
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.asgi import icon_reference_error_handler
from agentflow_core.app.endpoints import agents, icons
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.database.connection import get_async_session, get_database, tenant_context
from agentflow_core.database.migration_models import (
    Agent,
    AgentDefinitionVersion,
    ArtifactModel,
    Conversation,
    ConversationPart,
    IconAsset,
    IconAssetReference,
    KnowledgeBaseModel,
    McpServer,
    MentionTypeModel,
    ToolDefinitionVersion,
    ToolModel,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_library_permissions_pixels_and_persisted_assignments(processing_tenant):
    app = FastAPI()
    app.include_router(icons.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(provider="auth0", issuer="https://icons.auth0.test", subject="admin", kind="human"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    app.dependency_overrides[icons.get_current_user] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/icons",
            data={"name": "Brand"},
            files={
                "file": (
                    "brand.svg",
                    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
                    b'<rect width="10" height="10" fill="red"/></svg>',
                    "image/svg+xml",
                )
            },
        )
        assert response.status_code == 201, response.text
        asset_id = response.json()["id"]
        principal = principal.model_copy(update={"token_scopes": ()})
        library = await client.get("/api/v1/icons")
        assert library.json()["icons"] == [{"id": asset_id, "name": "Brand"}]
        assert library.json()["can_manage"] is False
        assert (await client.patch(f"/api/v1/icons/{asset_id}", json={"name": "Changed"})).status_code == 403
        assert (await client.delete(f"/api/v1/icons/{asset_id}")).status_code == 403
        denied = await client.post("/api/v1/icons", data={"name": "No"}, files={"file": ("x", b"invalid")})
        assert denied.status_code == 403
        image = await client.get(f"/api/v1/icons/{asset_id}/image")
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
        with Image.open(BytesIO(image.content)) as pixels:
            assert pixels.getpixel((0, 0)) == (255, 0, 0, 255)
        principal = principal.model_copy(update={"token_scopes": ("agentflow:admin",)})
        renamed = await client.patch(f"/api/v1/icons/{asset_id}", json={"name": "Renamed"})
        assert renamed.json() == {"id": asset_id, "name": "Renamed"}
        agent_id = str(uuid4())
        async with get_async_session() as session, session.begin():
            session.add(Agent(id=agent_id, name="IconUser", icon=asset_id))
        blocked = await client.delete(f"/api/v1/icons/{asset_id}")
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "icon_in_use"
        async with get_async_session() as session, session.begin():
            await session.execute(
                update(Agent)
                .where(Agent.id == agent_id)
                .values(
                    icon="crew-lead",
                    prompt_chips=[{"icon": asset_id, "label": "Help", "prompt": "Help"}],
                )
            )
        assert (await client.delete(f"/api/v1/icons/{asset_id}")).status_code == 409
        async with get_async_session() as session:
            refs = (await session.scalars(select(IconAssetReference.asset_id))).all()
            assert refs == [UUID(asset_id)]
        async with get_async_session() as session, session.begin():
            await session.execute(update(Agent).where(Agent.id == agent_id).values(prompt_chips=[]))
        assert (await client.delete(f"/api/v1/icons/{asset_id}")).status_code == 204
        assert (await client.get(f"/api/v1/icons/{asset_id}/image")).status_code == 404
        async with get_async_session() as session, session.begin():
            await session.execute(delete(Agent).where(Agent.id == agent_id))


async def test_foreign_tenant_asset_cannot_be_read_or_assigned(processing_tenant, disposable_processing_tenant):
    foreign_id = uuid4()
    content = BytesIO()
    Image.new("RGBA", (16, 16), "red").save(content, "PNG")
    async with tenant_context(disposable_processing_tenant), get_async_session() as session, session.begin():
        session.add(IconAsset(id=foreign_id, name="Foreign private icon", png=content.getvalue()))
    try:
        principal = AuthenticatedPrincipal(
            identity=PrincipalRef(provider="auth0", issuer="https://icons.auth0.test", subject="viewer", kind="human"),
            tenant_name=processing_tenant,
        )
        listed = await icons.list_icons(principal)
        assert foreign_id not in {item.id for item in listed.icons}
        with pytest.raises(ApiError) as rejected:
            await icons.get_icon_image(foreign_id, principal)
        assert rejected.value.code == "icon_not_found"
        await bootstrap_tenant(await get_database())
        agent_id = str(uuid4())
        async with get_async_session() as session, session.begin():
            session.add(Agent(id=agent_id, name="ForeignIconTarget", icon="crew-lead"))
        app = FastAPI()
        app.include_router(agents.router, prefix="/api/v1")
        app.add_exception_handler(IntegrityError, icon_reference_error_handler)
        app.add_exception_handler(ApiError, api_error_handler)
        admin = principal.model_copy(update={"token_scopes": ("agentflow:admin",)})
        app.dependency_overrides[agents.get_current_user] = lambda: admin
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                assignment = await client.patch(f"/api/v1/agents/{agent_id}", json={"icon": str(foreign_id)})
            assert assignment.status_code == 422, assignment.text
            assert assignment.json()["code"] == "icon_unavailable"
            async with get_async_session() as session:
                assert await session.scalar(select(Agent.icon).where(Agent.id == agent_id)) == "crew-lead"
        finally:
            async with get_async_session() as session, session.begin():
                await session.execute(delete(Agent).where(Agent.id == agent_id))

    finally:
        async with tenant_context(disposable_processing_tenant), get_async_session() as session, session.begin():
            await session.execute(delete(IconAsset).where(IconAsset.id == foreign_id))


@pytest.mark.parametrize("resource", ["tool", "kb", "artifact", "mention", "mcp"])
async def test_each_catalog_owns_a_deletion_protecting_reference(processing_tenant, resource):
    asset_id = uuid4()
    content = BytesIO()
    Image.new("RGBA", (16, 16), "red").save(content, "PNG")
    async with get_async_session() as session, session.begin():
        session.add(IconAsset(id=asset_id, name="Used", png=content.getvalue()))
    resource_id = uuid4()
    if resource == "tool":
        row = ToolModel(
            is_public=True, id=resource_id, name="icon_tool", source="custom", configuration={"icon": str(asset_id)}
        )
    elif resource == "kb":
        row = KnowledgeBaseModel(id=resource_id, name="Icon KB", config={"icon": str(asset_id)})
    elif resource == "artifact":
        row = ArtifactModel(
            id=resource_id, name="icon_artifact", label="Icon artifact", description="Icon test", icon=str(asset_id)
        )
    elif resource == "mention":
        row = MentionTypeModel(
            id=resource_id, key="icon_mention", label="Icon mention", provider_key="manual", icon=str(asset_id)
        )
    else:
        row = McpServer(
            id=resource_id,
            name="icon_server",
            display_name="Icon server",
            endpoint_url="https://example.com/mcp",
            icon=str(asset_id),
        )
    async with get_async_session() as session, session.begin():
        session.add(row)
    async with get_async_session() as session:
        with pytest.raises(IntegrityError, match="fk_icon_asset_reference"):
            await session.execute(delete(IconAsset).where(IconAsset.id == asset_id))
        await session.rollback()
    async with get_async_session() as session, session.begin():
        await session.execute(delete(type(row)).where(type(row).id == resource_id))
        await session.execute(delete(IconAsset).where(IconAsset.id == asset_id))


@pytest.mark.parametrize("history", ["agent", "tool", "conversation"])
async def test_saved_history_retains_pixels_after_current_selection_changes(processing_tenant, history):
    """Old authored revisions and execution details must not acquire broken images after cleanup."""

    asset_id = uuid4()
    owner_id = uuid4()
    content = BytesIO()
    Image.new("RGBA", (16, 16), "red").save(content, "PNG")
    async with get_async_session() as session, session.begin():
        session.add(IconAsset(id=asset_id, name="Historical", png=content.getvalue()))
    async with get_async_session() as session, session.begin():
        if history == "agent":
            owner = Agent(id=str(owner_id), name="HistoricalAgent", icon="crew-lead")
        elif history == "tool":
            owner = ToolModel(
                is_public=True, id=owner_id, name="historical_tool", source="custom", configuration={"icon": "crew-act"}
            )
        else:
            owner = Conversation(id=str(owner_id), origin_type="agent_chat")
        session.add(owner)
        await session.flush()
        if history == "agent":
            row = AgentDefinitionVersion(agent_id=str(owner_id), revision=1, document={"icon": str(asset_id)})
        elif history == "tool":
            row = ToolDefinitionVersion(
                tool_id=owner_id, revision=1, document={"configuration": {"icon": str(asset_id)}}
            )
        else:
            row = ConversationPart(
                id=str(uuid4()),
                conversation_id=str(owner_id),
                seq=1,
                part_type="tool_request",
                display_metadata={"icon": str(asset_id)},
            )
        session.add(row)
    async with get_async_session() as session:
        with pytest.raises(IntegrityError, match="fk_icon_asset_reference"):
            await session.execute(delete(IconAsset).where(IconAsset.id == asset_id))
        await session.rollback()
    async with get_async_session() as session, session.begin():
        # Removing the owning history (including cascades) releases its pixel reference.
        await session.execute(
            delete(type(owner)).where(
                type(owner).id == owner_id if history == "tool" else type(owner).id == str(owner_id)
            )
        )
        await session.execute(delete(IconAsset).where(IconAsset.id == asset_id))


async def test_library_listing_keeps_pixels_out_and_sql_constant_as_it_grows(processing_tenant):
    """A full picker must not fetch PNG blobs or perform one query per icon."""
    from agentflow_core.database.connection import get_database
    from tests.fixtures.query_budget import measure_queries

    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(provider="auth0", issuer="https://icons.auth0.test", subject="reader", kind="human"),
        tenant_name=processing_tenant,
    )
    db = await get_database()
    asset_ids = [uuid4() for _ in range(75)]
    content = BytesIO()
    Image.new("RGBA", (16, 16), "red").save(content, "PNG")
    try:
        for start, stop in ((0, 1), (1, 75)):
            async with get_async_session() as session, session.begin():
                session.add_all(
                    [
                        IconAsset(id=asset_id, name=f"Budget {asset_id}", png=content.getvalue())
                        for asset_id in asset_ids[start:stop]
                    ]
                )
            with measure_queries(db.engine.sync_engine) as observed:
                result = await icons.list_icons(principal)
            assert len(result.icons) == stop
            assert (len(observed.statements), observed.checkouts) == (1, 1)
            assert "png" not in observed.statements[0].lower()
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(delete(IconAsset).where(IconAsset.id.in_(asset_ids)))
