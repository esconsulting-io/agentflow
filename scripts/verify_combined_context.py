import asyncio
import os
import sys
import types


def stub_heavy_deps():
    # Vision/PDF and NLP
    sys.modules.setdefault("fitz", types.SimpleNamespace())
    sys.modules.setdefault(
        "sentence_transformers", types.SimpleNamespace(SentenceTransformer=object)
    )
    sys.modules.setdefault("bs4", types.SimpleNamespace(BeautifulSoup=object))
    sys.modules.setdefault("docx", types.SimpleNamespace())

    # aiohttp minimal
    class _StubClientSession:
        def __init__(self, *args, **kwargs):
            pass

    aiohttp_stub = sys.modules.setdefault("aiohttp", types.SimpleNamespace())
    aiohttp_stub.ClientSession = _StubClientSession
    # Vector DBs
    sys.modules.setdefault("faiss", types.SimpleNamespace())
    sys.modules.setdefault("asyncpg", types.SimpleNamespace())
    chromadb_pkg = types.ModuleType("chromadb")
    chromadb_utils_pkg = types.ModuleType("chromadb.utils")
    chromadb_utils_pkg.embedding_functions = types.SimpleNamespace()
    chromadb_pkg.utils = chromadb_utils_pkg
    sys.modules["chromadb"] = chromadb_pkg
    sys.modules["chromadb.utils"] = chromadb_utils_pkg
    # Knowledge base optional source
    sys.modules.setdefault(
        "framework.knowledge.sources.url",
        types.SimpleNamespace(UrlKnowledgeSource=object),
    )
    # FastAPI multipart check bypass
    try:
        import fastapi.dependencies.utils as fdu  # type: ignore

        fdu.ensure_multipart_is_installed = lambda: None
    except Exception:
        pass


async def main():
    # Ensure project root on path
    current = os.path.abspath(__file__)
    agentflow_dir = os.path.dirname(os.path.dirname(current))
    project_root = os.path.dirname(agentflow_dir)
    for p in (project_root, agentflow_dir):
        if p not in sys.path:
            sys.path.insert(0, p)

    stub_heavy_deps()

    # Use mock LLM from unified test utils
    from agentflow.tests.utils.unified_test_utils import TestServiceFactory

    services = TestServiceFactory.setup_clean_test_environment()
    mock_llm = services["llm_service"]

    import agentflow.app.endpoints.execution as exec_mod

    from framework.agents.agent import Agent

    # Use a real Agent instance, but registry returns it directly
    agent = Agent(name="CombinedCtxAgent")
    exec_mod.get_agent_by_id = lambda agent_id: agent

    # Stub a small text attachment
    async def fake_get_attachment_content(file_id: str):
        return {
            "metadata": {
                "file_id": file_id,
                "original_name": "doc.txt",
                "file_type": ".txt",
                "file_size": 2048,
                "agent_id": "universal",
                "conversation_id": "conv-ctx",
                "uploaded_at": "now",
                "estimated_tokens": 120,
                "summary": "Short summary",
                "file_path": "/tmp/doc.txt",
            },
            "content": {
                "text": "Text body of document",
                "structured": {},
                "summary": "Short summary",
            },
        }

    exec_mod.get_attachment_content = fake_get_attachment_content

    # Stub KB retrieval imports
    async def _async_search_knowledge_bases(**kw):
        return {
            "results": [
                {
                    "kb_name": "AcmeKB",
                    "chunk": {"content": "KB content here", "source_file": "kb.txt"},
                }
            ],
            "total_results": 1,
        }

    sys.modules["tools.internal.retrieval"] = types.SimpleNamespace(
        search_knowledge_bases=_async_search_knowledge_bases
    )
    sys.modules["framework.knowledge.knowledge_base"] = types.SimpleNamespace(
        KnowledgeBase=type(
            "KB",
            (),
            {
                "get_by_id": staticmethod(
                    lambda kb_id: type(
                        "FakeKB",
                        (),
                        {
                            "id": kb_id,
                            "name": "AcmeKB",
                            "description": "KB Desc",
                            "tags": [],
                            "group": None,
                            "source_paths": ["/data/kb.txt"],
                            "get_stats": lambda self: {"total_chunks": 1},
                        },
                    )()
                )
            },
        )
    )

    # Build request with both file and KB
    req = exec_mod.BaseAgentRequest(
        message="Use @AcmeKB and the attached doc",
        conversation_id="conv-ctx",
        message_id="m-ctx",
        stream=False,
        attachment_ids=["file-ctx"],
        knowledge_base_ids=["kb-ctx-1"],
    )

    await exec_mod.chat_with_agent(req, agent_id="AnyAgent")

    # Validate captured LLM messages
    if not mock_llm.calls_made:
        raise RuntimeError("Mock LLM was not called")
    last_call = mock_llm.calls_made[-1]
    messages = last_call["messages"]
    if not messages or messages[0].get("role") != "system":
        raise RuntimeError("Missing system message in LLM call")
    user_msgs = [m for m in messages if m.get("role") == "user"]
    if not user_msgs:
        raise RuntimeError("Missing user message in LLM call")
    user_text = user_msgs[-1].get("content")
    assert isinstance(user_text, str)
    assert "<combined_context>" in user_text
    assert "Uploaded Documents" in user_text and "doc.txt" in user_text
    assert "knowledge_base_context" in user_text

    print("OK: Combined context delivered to LLM.")


if __name__ == "__main__":
    asyncio.run(main())
