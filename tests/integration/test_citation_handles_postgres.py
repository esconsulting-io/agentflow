"""Citation identities never grant disclosure; only the fitted request's saved evidence does.

The real PostgreSQL allocator and read projections protect live split deltas,
future/hidden-source guesses, reload, and durable argument effects together.
"""

from copy import deepcopy
import importlib
import json
from types import SimpleNamespace
from uuid import uuid4
from xml.etree import ElementTree

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.agents.response_write_fences import standalone_conversation_writer
from agentflow_core.app.endpoints import conversations
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.citations.assignment import (
    assign_kb_search_citations,
    assign_page_citations,
    assign_web_search_citations,
)
from agentflow_core.citations.authority import admitted_citation_authority, search_source_hint
from agentflow_core.citations.egress import (
    expand_citation_arguments,
    expand_owned_citation_messages,
    expand_visible_citation_parts,
    prepare_citation_invocation,
)
from agentflow_core.citations.handles import (
    MAX_CITATION_ORDINAL,
    CitationHandleContractError,
    PageCitation,
    WebCitation,
    citation_handle,
)
from agentflow_core.citations.keys import (
    CITATION_AUTHORITY_METADATA_KEY,
    CITATION_CONTENT_FORMAT_KEY,
    CITATION_SOURCE_HINT_KEY,
)
from agentflow_core.citations.read_pages import cited_read_page
from agentflow_core.citations.source_slots import cached_page_citation_slots, citation_source_slots
from agentflow_core.citations.store import assign_citation_handles, load_admitted_citations
from agentflow_core.citations.web_model_view import build_web_search_model_view
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.multi_kb_search import _format_search_results
from agentflow_core.models.agent_models import RetrievalResult
from agentflow_core.stored_tool_results import tool_result_storage_metadata
from agentflow_core.tool_results.result_bounding import result_page, truncated_envelope
from agentflow_core.tools.result_serialization import tool_result_to_json_string
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_reader_code_examples_remain_source_data_when_a_cited_page_is_copied():
    owner = canonical_test_user_id("reader-owner")
    conversation = await ConversationService.create_conversation(owner_user_id=owner, title="Reader examples")
    await assign_citation_handles(
        conversation.id, [WebCitation(url="https://example.com/manual", title=None, description=None)]
    )
    runtime = build_tool_runtime_context(
        call_id="reader-example", tenant_id=get_current_tenant(), user_id=owner, conversation_id=conversation.id
    )
    body = '**Content:**\n1\tCode example: `<cite ref="c999"/>`'
    import hashlib

    page = await cited_read_page(
        body,
        PageCitation(
            citation_type="file",
            locator=str(uuid4()),
            file="manual.md",
            start_line=1,
            end_line=1,
            text_sha256=hashlib.sha256(body.encode()).hexdigest(),
        ),
        runtime=runtime,
    )
    hint = tool_result_storage_metadata(page)[CITATION_SOURCE_HINT_KEY]
    message = {
        "role": "tool",
        "tool_call_id": runtime.execution.call_id,
        "content": tool_result_to_json_string(page, tool_name="read_attachment"),
        CITATION_SOURCE_HINT_KEY: hint,
    }
    authority = admitted_citation_authority([message], conversation_id=conversation.id, call_id="parent")
    assert authority.ordinals == (2,)
    copied = (await expand_owned_citation_messages([message], surface="test"))[0]
    assert CITATION_SOURCE_HINT_KEY not in copied
    assert json.loads(copied["content"]).endswith(body)
    assert json.loads(copied["content"]).startswith('**Citation:** <cite type="file" ')


@pytest.mark.parametrize(
    "revision,new_type",
    [
        ("0403_page_citation_handles", "file"),
        ("0414_wiki_citation_handles", "wiki"),
    ],
)
async def test_page_citation_upgrade_releases_replacement_lock_before_validating(monkeypatch, revision, new_type):
    migration = importlib.import_module(f"agentflow_core.migrations.versions.{revision}")
    db = await get_database()
    engine = sa.create_engine(db.engine.url.set(drivername="postgresql+psycopg"))
    schema = f"page_citations_{uuid4().hex}"
    observed = []
    try:
        with engine.begin() as connection:
            connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(
                sa.text(f'''CREATE TABLE "{schema}".conversation_citation_handles (
                citation_type varchar(16) CONSTRAINT check_conversation_citation_handles_citation_type
                CHECK(citation_type IN ('kb','web')))''')
            )
            connection.execute(
                sa.text(f'''INSERT INTO "{schema}".conversation_citation_handles
                VALUES ('kb'),('web')''')
            )
        with engine.connect() as connection:
            connection.execute(sa.text(f'SET search_path="{schema}",public'))
            connection.execute(sa.text("SET lock_timeout='1234ms'"))
            connection.commit()
            context = MigrationContext.configure(connection)
            operations = Operations(context)
            execute = operations.execute

            def verify_then_execute(sql):
                if "VALIDATE CONSTRAINT" in str(sql):
                    with engine.connect() as reader:
                        reader.execute(sa.text("SET lock_timeout='500ms'"))
                        observed.append(
                            reader.scalar(sa.text(f'SELECT count(*) FROM "{schema}".conversation_citation_handles'))
                        )
                return execute(sql)

            monkeypatch.setattr(operations, "execute", verify_then_execute)
            monkeypatch.setattr(migration, "op", operations)
            with context.begin_transaction():
                migration.upgrade()
            assert observed == [2]
            assert connection.scalar(sa.text("SHOW lock_timeout")) == "1234ms"
            connection.execute(
                sa.text("INSERT INTO conversation_citation_handles VALUES (:new_type)"), {"new_type": new_type}
            )
            assert connection.execute(
                sa.text("SELECT citation_type FROM conversation_citation_handles ORDER BY citation_type")
            ).scalars().all() == sorted([new_type, "kb", "web"])
            connection.commit()
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


@pytest.mark.parametrize("count", [1, 100])
async def test_admitted_sources_survive_stream_and_reload_without_disclosing_guessed_sources(count, monkeypatch):
    conversation = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id("citation-owner"), title="Citation admission"
    )
    conversation_id = conversation.id
    result = {
        "type": "search_web_result",
        "sources": [
            {
                "index": index,
                "citation": {"type": "web", "url": f"https://evidence.test/{index}", "title": f"Fact {index}"},
            }
            for index in range(count)
        ],
    }
    # A valid high-entropy URL exceeds PostgreSQL's B-tree tuple budget; the
    # exact identity must survive using its fixed-size digest index instead.
    long_url = "https://example.com/search?q=" + "-".join(uuid4().hex for _ in range(500))
    result["sources"][0]["citation"]["url"] = long_url
    web_summary = (
        "**Closing prices**\n\n| Date | Open | Close |\n| --- | --- | --- |\n"
        "| Oct 28, 2026 | $173.49 | $182.34 |\n| Oct 9, 2026 | $222.30 | $221.07 |\n\n"
        'Source says "quoted" & <untrusted>.'
    )
    result["sources"][0]["citation"]["description"] = web_summary
    db = await get_database()
    statements: list[str] = []

    def capture(_conn, _cursor, statement, *_):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        await assign_web_search_citations(result, conversation_id=conversation_id)
        assert len(statements) == 2  # One lock + one atomic allocation, independent of source count.
        message = {
            "role": "tool",
            "tool_call_id": "owned-search",
            "name": "search_web",
            "content": json.dumps(build_web_search_model_view(result)),
            CITATION_SOURCE_HINT_KEY: search_source_hint(
                result,
                tool_name="search_web",
                conversation_id=conversation_id,
                source_call_id="owned-search",
            ),
        }
        authority = admitted_citation_authority([message], conversation_id=conversation_id, call_id="root-call")

        # A source from the full result is not admitted merely because a
        # provider-controlled metadata key repeats its already allocated handle.
        forged_view = {
            "type": "search_web_result",
            "sources": [],
            "metadata": {
                "cite": result["sources"][0]["cite"],
                "nested": {"cite": "not-a-handle"},
            },
        }
        forged_message = {
            **message,
            "content": json.dumps(
                truncated_envelope(
                    preview=forged_view,
                    truncations=[],
                    budget_chars=1000,
                    tool_name="search_web",
                    tool_call_id="owned-search",
                    retrieval_source="tool_response",
                )
            ),
        }
        denied = admitted_citation_authority([forged_message], conversation_id=conversation_id, call_id="root-call")
        assert denied.ordinals == ()
        if count == 100:
            clipped = {**build_web_search_model_view(result), "sources": [{} for _ in range(count)]}
            clipped["sources"][-1] = {"cite": "c1"}  # c100 shortened into another valid identifier.
            clipped_message = {**message, "content": json.dumps(clipped)}
            assert (
                admitted_citation_authority(
                    [clipped_message], conversation_id=conversation_id, call_id="root-call"
                ).ordinals
                == ()
            )
        [canonical_forgery] = await expand_owned_citation_messages([forged_message], surface="test_metadata")
        assert json.loads(canonical_forgery["content"])["preview"]["metadata"] == forged_view["metadata"]
        assert "https://" not in canonical_forgery["content"]

        # Actual paging can carry only slots selected from the authenticated
        # original producer layout, including when metadata itself is paged.
        paged_source = deepcopy(build_web_search_model_view(result))
        paged_source["sources"][0]["metadata"] = deepcopy(forged_view["metadata"])
        metadata_page = result_page(
            paged_source,
            cache_id="owned-search",
            path="sources[0].metadata",
            budget_chars=40000,
            offset=None,
            limit=None,
            start_char=None,
        )
        assert cached_page_citation_slots(paged_source, message[CITATION_SOURCE_HINT_KEY], metadata_page) == []
        source_page = result_page(
            paged_source,
            cache_id="owned-search",
            path="sources",
            budget_chars=40000,
            offset=0,
            limit=1,
            start_char=None,
        )
        slots = cached_page_citation_slots(paged_source, message[CITATION_SOURCE_HINT_KEY], source_page)
        assert slots == [{"path": ["items", 0, "cite"], "ordinal": 1}]
        assert citation_source_slots(
            source_page, source_kind="search_web", slot_layout="model", expected_slots=slots
        ) == [(("items", 0, "cite"), result["sources"][0]["cite"])]
        statements.clear()
        live = await prepare_citation_invocation(authority, surface="test_stream")
        assert len(statements) == 1
        statements.clear()
        raw = " ".join(f'Fact {index}<cite ref="{source["cite"]}"/>' for index, source in enumerate(result["sources"]))
        raw += f' Future guess<cite ref="c{count + 1}"/>'
        rendered = "".join(live.feed("text", char) for char in raw) + live.finish("text")
        assert len(statements) == 0  # Neither split openers nor 100 complete citations perform I/O.
        assert 'ref="c' not in rendered and rendered.count('<cite type="web"') == count
        for source in result["sources"]:
            assert f'url="{source["citation"]["url"]}"' in rendered
        assert rendered.endswith("Future guess")
        [first_cite, *_] = ElementTree.fromstring(f"<response>{rendered}</response>").findall("cite")
        assert first_cite.attrib["url"] == long_url
        assert first_cite.attrib["description"] == web_summary
        assert "&#10;" in rendered

        # A private child/source allocated later cannot retroactively authorize
        # the earlier guess, even though the caller can access this conversation.
        hidden = {
            "type": "search_web_result",
            "sources": [
                {"index": 0, "citation": {"type": "web", "url": "https://private.test/unpresented"}},
            ],
        }
        await assign_web_search_citations(hidden, conversation_id=conversation_id)
        assert hidden["sources"][0]["cite"] == f"c{count + 1}"
        owner_id = canonical_test_user_id("citation-owner")
        principal = set_full_context_fixture(None, get_current_tenant(), owner_id)
        async with standalone_conversation_writer(
            conversation_id=conversation_id,
            call_id="root-call",
            parent_call_id=None,
            agent_id=None,
            message_id=None,
            user_id=owner_id,
        ) as run:
            await ExecutionService.record_agent_text_segment(
                conversation_id=conversation_id,
                call_id="root-call",
                parent_call_id=None,
                root_call_id="root-call",
                content=raw,
                seq=1,
                extra_metadata={CITATION_AUTHORITY_METADATA_KEY: authority.to_metadata()},
            )
            assert run is not None
            assert await settle_conversation_run(run_id=run.id, status="completed") is None
        async with db.async_session_factory() as session:
            row = (
                (
                    await session.execute(
                        sa.text(
                            "SELECT * FROM conversation_parts WHERE conversation_id=:id AND part_type='agent_text'"
                        ),
                        {"id": conversation_id},
                    )
                )
                .mappings()
                .one()
            )
        stored = ConversationPartData.model_validate(dict(row))
        statements.clear()
        [visible] = await expand_visible_citation_parts([stored], surface="test_reload")
        assert len(statements) == 1
        assert stored.content == raw and visible.content == rendered
        assert CITATION_AUTHORITY_METADATA_KEY not in visible.extra_metadata
        assert "private.test" not in visible.content

        # The SPA replaces streamed text with this endpoint after completion.
        # Exercise its real visibility, privacy and timeline projection together.
        app = FastAPI()
        app.include_router(conversations.router)
        app.dependency_overrides[conversations.get_current_principal] = lambda: principal
        statements.clear()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/conversations/{conversation_id}/timeline")
        assert response.status_code == 200, response.text
        messages = response.json()["messages"]
        [reply] = [message for message in messages if message["role"] == "assistant"]
        assert reply["content"] == rendered
        [reloaded_cite, *_] = ElementTree.fromstring(f"<response>{reply['content']}</response>").findall("cite")
        assert reloaded_cite.attrib["description"] == web_summary
        assert reply["content"].count('<cite type="web"') == count
        assert "<cite ref=" not in response.text
        assert "private.test" not in response.text
        assert CITATION_AUTHORITY_METADATA_KEY not in response.text
        assert CITATION_SOURCE_HINT_KEY not in response.text
        assert sum("FROM conversation_citation_handles AS handle" in sql for sql in statements) == 1

        # The same saved scope expands JSON string leaves without corrupting
        # quoting or retyping numbers, while the provider-owned JSON stays raw.
        raw_json = json.dumps({"answer": raw, "count": count})
        structured = stored.model_copy(
            update={
                "content": raw_json,
                "extra_metadata": {**stored.extra_metadata, CITATION_CONTENT_FORMAT_KEY: "json"},
            }
        )
        statements.clear()
        [public_json] = await expand_visible_citation_parts([structured], surface="test_json_reload")
        assert len(statements) == 1
        assert json.loads(public_json.content) == {"answer": rendered, "count": count}
        assert structured.content == raw_json and CITATION_CONTENT_FORMAT_KEY not in public_json.extra_metadata

        # The real search formatter permits unnamed stored chunks. Allocation
        # must retain their strict locator/index without inventing a filename.
        kb_id, chunk_id, document_id = (str(uuid4()) for _ in range(3))
        unnamed = RetrievalResult(
            results=_format_search_results(
                [
                    Document(
                        id=chunk_id,
                        content="An unnamed fact.",
                        metadata={
                            "kb_id": kb_id,
                            "document_id": document_id,
                            "chunk_index": 0,
                        },
                    )
                ],
                [SimpleNamespace(id=kb_id, name="citation-kb", source_type="file")],
            ),
            total_results=1,
            search_metadata={},
        ).model_dump(mode="json")
        await assign_kb_search_citations(unnamed, conversation_id=conversation_id)
        kb_hint = search_source_hint(
            unnamed, tool_name="retrieval", conversation_id=conversation_id, source_call_id="unnamed-search"
        )
        kb_authority = admitted_citation_authority(
            [
                {
                    "role": "tool",
                    "tool_call_id": "unnamed-search",
                    "content": tool_result_to_json_string(unnamed, tool_name="retrieval"),
                    CITATION_SOURCE_HINT_KEY: kb_hint,
                }
            ],
            conversation_id=conversation_id,
            call_id="unnamed-call",
        )
        kb_live = await prepare_citation_invocation(kb_authority, surface="test_unnamed")
        handle = unnamed["results"][0]["chunk"]["cite"]
        kb_text = kb_live.expand(f'<cite ref="{handle}"/>', strict=True)
        assert f'id="{unnamed["results"][0]["chunk"]["citation_id"]}"' in kb_text
        assert 'chunk_index="0"' in kb_text and " file=" not in kb_text
        assert unnamed["results"][0]["chunk"]["source_file"] == "unknown"

        # A digest is an index key, not interchangeable source authority.
        # A corrupt/colliding stored identity must fail the allocation atomically.
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE conversation_citation_handles SET source_identity=:wrong "
                    "WHERE conversation_id=:id AND ordinal=1"
                ),
                {"id": conversation_id, "wrong": "https://different.test/source"},
            )
            await session.commit()
        try:
            with pytest.raises(CitationHandleContractError, match="does not match its digest"):
                await assign_web_search_citations(result, conversation_id=conversation_id)
        finally:
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.text(
                        "UPDATE conversation_citation_handles SET source_identity=:original "
                        "WHERE conversation_id=:id AND ordinal=1"
                    ),
                    {"id": conversation_id, "original": long_url},
                )
                await session.commit()

        # A populated map is the sole durable association for raw stored refs;
        # downgrade must fail without dropping or rewriting those associations.
        migration = importlib.import_module("agentflow_core.migrations.versions.0318_conversation_citation_handles")
        async with db.engine.begin() as connection:
            await connection.run_sync(
                lambda bind: monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(bind)))
            )
            with pytest.raises(RuntimeError, match="Citation mappings are populated"):
                await connection.run_sync(lambda _bind: migration.downgrade())
            preserved = await connection.scalar(
                sa.text(
                    "SELECT source_identity FROM conversation_citation_handles WHERE conversation_id=:id AND ordinal=1"
                ),
                {"id": conversation_id},
            )
            assert preserved == long_url
        with pytest.raises(ValueError, match="999999999"):
            citation_handle(MAX_CITATION_ORDINAL + 1)

        arguments = {"body": f'<cite ref="{result["sources"][0]["cite"]}"/>', "id": 7}
        effects = expand_citation_arguments(arguments, live)
        assert effects["body"].startswith('<cite type="web"') and effects["id"] == 7
        assert arguments["body"].startswith("<cite ref=")
        with pytest.raises(CitationHandleContractError, match="not authorized"):
            expand_citation_arguments({"body": f'<cite ref="c{count + 1}"/>'}, live)
        with pytest.raises(CitationHandleContractError, match="Incomplete citation"):
            expand_citation_arguments({"body": '<cite ref="c1' + "x" * 2100}, live)
        assert expand_citation_arguments({"example": '&lt;cite ref="c999"/&gt;'}, live) == {
            "example": '&lt;cite ref="c999"/&gt;'
        }
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)


async def test_fetched_page_handles_only_authorize_visible_readable_pages():
    conversation = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id("page-reader"), title="Page citations"
    )
    pages = [
        {"status": "ok", "text": "See c2", "url": "https://example.org/start", "final_url": "https://example.org/end"},
        {"status": "error", "url": "https://example.org/error"},
        {"status": "ok", "text": "", "url": "https://example.org/empty"},
        {"status": "ok", "text": "other", "url": "https://example.org/other"},
    ]
    await assign_page_citations(pages, conversation_id=conversation.id)
    assert [page.get("cite") for page in pages] == ["c1", None, None, "c2"]
    result = {"type": "url_context_result", "pages": pages}
    hint = search_source_hint(
        result, tool_name="get_url_context", conversation_id=conversation.id, source_call_id="pages"
    )
    message = {
        "role": "tool",
        "tool_call_id": "pages",
        "name": "get_url_context",
        CITATION_SOURCE_HINT_KEY: hint,
        "content": json.dumps({**result, "pages": pages[:3]}),
    }
    authority = admitted_citation_authority([message], conversation_id=conversation.id, call_id="root")
    assert authority.ordinals == (1,)
    (citation,) = (await load_admitted_citations([authority])).values()
    assert citation.to_json()["url"] == "https://example.org/end"
