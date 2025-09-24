import asyncio
import os
import sys
from types import SimpleNamespace


class FakeAgent:
    def __init__(self, name: str = "TestAgent"):
        self.name = name
        self._config_overrides = {
            "llm_config": {"model": "openai/gpt-4o", "temperature": 0.2},
            "max_turns": 1,
        }

        class Cfg:
            def __init__(self, overrides):
                self.llm_config = overrides["llm_config"]
                self.max_turns = overrides["max_turns"]
                self.enable_retrieval = False
                self.enable_planning = False
                self.enable_reasoning = False
                self.enable_reflection = False
                self.max_reflection_attempts = 0
                self.max_conversation_messages = 50
                self.target_conversation_messages = 30
                self.preserve_recent_turns = 10

        self.config = Cfg(self._config_overrides)
        self.tool_manager = SimpleNamespace(list_tools=lambda format="openai": [])
        self.last_input = None
        self.last_conversation_history = None

    async def run(
        self,
        input: str,
        stream: bool,
        verbose: bool,
        call_id: str,
        conversation_id: str,
        message_id: str,
        conversation_history: list,
        **kwargs,
    ):
        self.last_input = input
        self.last_conversation_history = conversation_history
        if False:
            yield None


async def run_smoke_tests():
    # Ensure project root is on sys.path
    current_file = os.path.abspath(__file__)
    agentflow_dir = os.path.dirname(os.path.dirname(current_file))  # .../agentflow
    project_root = os.path.dirname(agentflow_dir)
    for p in (project_root, agentflow_dir):
        if p not in sys.path:
            sys.path.insert(0, p)

    # Pre-stub modules that cause heavy imports (fitz/PyMuPDF) or external retrieval/embeddings
    import types

    # Minimal KnowledgeBase stub to satisfy top-level imports in shared.py
    sys.modules["framework.knowledge.knowledge_base"] = types.SimpleNamespace(
        KnowledgeBase=type("KB", (), {})
    )
    # Minimal retrieval stub
    sys.modules["tools.internal.retrieval"] = types.SimpleNamespace(
        search_knowledge_bases=lambda **kw: {"results": [], "total_results": 0}
    )
    # Embedding-related stubs
    sys.modules.setdefault(
        "sentence_transformers", types.SimpleNamespace(SentenceTransformer=object)
    )
    sys.modules.setdefault(
        "framework.knowledge.chunking",
        types.SimpleNamespace(ChunkingConfig=object, ChunkingStrategy=object),
    )
    sys.modules.setdefault(
        "framework.knowledge.embedders.sentence_transformer", types.SimpleNamespace()
    )
    sys.modules.setdefault(
        "framework.knowledge.embedders",
        types.SimpleNamespace(
            SentenceTransformerEmbedder=object, OpenAIEmbedder=object
        ),
    )
    # FastAPI multipart dependency stub to avoid import-time check
    sys.modules.setdefault("multipart", types.SimpleNamespace())
    try:
        import fastapi.dependencies.utils as fdu

        fdu.ensure_multipart_is_installed = (
            lambda: None
        )  # no-op to bypass import-time check
    except Exception:
        pass

    import agentflow.app.endpoints.execution as exec_mod

    # Monkeypatch helpers
    def patch(name, value):
        setattr(exec_mod, name, value)

    # Common stubs
    async def _collect_events_to_json_stub(gen):
        return []

    patch("collect_events_to_json", _collect_events_to_json_stub)
    patch(
        "build_execution_kwargs",
        lambda request, include_ids=False, include_capabilities=False, additional_overrides=None: {},
    )
    patch("build_capability_overrides", lambda request: {})

    # 1) PDF-like text attachment
    agent1 = FakeAgent()
    patch("get_agent_by_id", lambda agent_id: agent1)

    async def fake_get_attachment_pdf(fid: str):
        return {
            "metadata": {
                "file_id": fid,
                "original_name": "report.pdf",
                "file_type": ".pdf",
                "file_size": 100,
                "agent_id": "universal",
                "conversation_id": "conv1",
                "uploaded_at": "now",
                "estimated_tokens": 10,
                "summary": "Summary",
                "file_path": "/tmp/report.pdf",
            },
            "content": {
                "text": "PDF content goes here",
                "structured": {},
                "summary": "Summary",
            },
        }

    patch("get_attachment_content", fake_get_attachment_pdf)
    req1 = exec_mod.BaseAgentRequest(
        message="Please summarize @[report.pdf]",
        conversation_id="conv1",
        message_id="m1",
        stream=False,
        attachment_ids=["file123"],
    )
    await exec_mod.chat_with_agent(req1, agent_id="AnyAgent")
    assert (
        "You have been provided" in agent1.last_input
        and "report.pdf" in agent1.last_input
    )

    # 2) DOCX attachment
    agent2 = FakeAgent()
    patch("get_agent_by_id", lambda agent_id: agent2)

    async def fake_get_attachment_docx(fid: str):
        return {
            "metadata": {
                "file_id": fid,
                "original_name": "notes.docx",
                "file_type": ".docx",
                "file_size": 200,
                "agent_id": "universal",
                "conversation_id": "conv-docx",
                "uploaded_at": "now",
                "estimated_tokens": 20,
                "summary": "Docx summary",
                "file_path": "/tmp/notes.docx",
            },
            "content": {
                "text": "DOCX text content here",
                "structured": {},
                "summary": "Docx summary",
            },
        }

    patch("get_attachment_content", fake_get_attachment_docx)
    req2 = exec_mod.BaseAgentRequest(
        message="Please summarize @[notes.docx]",
        conversation_id="conv-docx",
        message_id="m-docx",
        stream=False,
        attachment_ids=["file-docx-1"],
    )
    await exec_mod.chat_with_agent(req2, agent_id="AnyAgent")
    assert (
        "notes.docx" in agent2.last_input
        and "DOCX text content here" in agent2.last_input
    )

    # 3) Combined files + KB
    agent3 = FakeAgent()
    patch("get_agent_by_id", lambda agent_id: agent3)

    async def fake_get_attachment_csv(fid: str):
        return {
            "metadata": {
                "file_id": fid,
                "original_name": "data.csv",
                "file_type": ".csv",
                "file_size": 10,
                "agent_id": "universal",
                "conversation_id": "conv3",
                "uploaded_at": "now",
                "estimated_tokens": 5,
                "summary": "CSV",
                "file_path": "/tmp/data.csv",
            },
            "content": {"text": "col1,col2\n1,2", "structured": {}, "summary": "CSV"},
        }

    patch("get_attachment_content", fake_get_attachment_csv)
    # Patch KB modules used inside execution
    sys.modules["tools.internal.retrieval"] = types.SimpleNamespace(
        search_knowledge_bases=lambda **kw: {
            "results": [
                {
                    "kb_name": "AcmeKB",
                    "chunk": {"content": "KB content here", "source_file": "doc.txt"},
                }
            ],
            "total_results": 1,
        }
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
                            "source_paths": ["/data/doc.txt"],
                            "get_stats": lambda self: {"total_chunks": 1},
                        },
                    )()
                )
            },
        )
    )
    req3 = exec_mod.BaseAgentRequest(
        message="Cross-reference the file and KB",
        conversation_id="conv3",
        message_id="m3",
        stream=False,
        attachment_ids=["fileA"],
        knowledge_base_ids=["kb-2"],
    )
    await exec_mod.chat_with_agent(req3, agent_id="AnyAgent")
    assert (
        "<combined_context>" in agent3.last_input
        and "data.csv" in agent3.last_input
        and "KB content here" in agent3.last_input
    )

    # 4) Image path uses vision content list
    agent4 = FakeAgent()
    patch("get_agent_by_id", lambda agent_id: agent4)

    async def fake_get_attachment_img(fid: str):
        return {
            "metadata": {
                "file_id": fid,
                "original_name": "image.png",
                "file_type": ".png",
                "file_size": 10,
                "agent_id": "universal",
                "conversation_id": "conv4",
                "uploaded_at": "now",
                "estimated_tokens": 1,
                "summary": "Image",
                "file_path": "/tmp/image.png",
            },
            "content": {
                "text": "Image content text",
                "structured": {},
                "summary": "Img",
            },
        }

    patch("get_attachment_content", fake_get_attachment_img)
    # Stub image utils used by vision
    sys.modules["framework.vision.image_utils"] = SimpleNamespace(
        encode_image_to_base64=lambda p: "base64",
        get_image_mime_type=lambda p: "image/png",
        determine_detail_level=lambda p, d: "low",
        validate_image_file=lambda p: True,
        is_image_url=lambda u: False,
    )
    req4 = exec_mod.BaseAgentRequest(
        message="What is in this image?",
        conversation_id="conv4",
        message_id="m4",
        stream=False,
        attachment_ids=["img1"],
        image_detail="high",
    )
    await exec_mod.chat_with_agent(req4, agent_id="AnyAgent")
    # Verify multimodal appended to history
    parts = agent4.last_conversation_history[-1]["content"]
    assert (
        isinstance(parts, list)
        and parts[0].get("type") == "text"
        and any(p.get("type") == "image_url" for p in parts[1:])
    )

    print(
        "Smoke tests passed: attachments (pdf/docx), KB, combined, and vision paths validated."
    )


if __name__ == "__main__":
    asyncio.run(run_smoke_tests())
