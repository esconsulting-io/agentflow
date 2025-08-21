import asyncio
import pytest
import sys
import types

# Pre-stub heavy/optional modules before importing anything that may transitively load them
sys.modules.setdefault('fitz', types.SimpleNamespace())  # PyMuPDF
sys.modules.setdefault('sentence_transformers', types.SimpleNamespace(SentenceTransformer=object))
sys.modules.setdefault('framework.knowledge.chunking', types.SimpleNamespace(
    ChunkingConfig=object,
    ChunkingStrategy=object,
))
sys.modules.setdefault('framework.knowledge.embedders.sentence_transformer', types.SimpleNamespace())
sys.modules.setdefault('framework.knowledge.embedders', types.SimpleNamespace(
    SentenceTransformerEmbedder=object,
    OpenAIEmbedder=object,
))
sys.modules.setdefault('framework.knowledge.knowledge_base', types.SimpleNamespace(KnowledgeBase=type('KB', (), {})))
sys.modules.setdefault('tools.internal.retrieval', types.SimpleNamespace(search_knowledge_bases=lambda **kw: {'results': [], 'total_results': 0}))


# Utilities
class FakeAgent:
    def __init__(self, name: str = "TestAgent"):
        self.name = name
        self._config_overrides = {
            'llm_config': { 'model': 'openai/gpt-4o', 'temperature': 0.2 },
            'max_turns': 1,
        }
        # Minimal config shape used by execution flow
        class Cfg:
            def __init__(self, overrides):
                self.llm_config = overrides['llm_config']
                self.max_turns = overrides['max_turns']
                self.enable_retrieval = False
                self.enable_planning = False
                self.enable_reasoning = False
                self.enable_reflection = False
                self.max_reflection_attempts = 0
                self.max_conversation_messages = 50
                self.target_conversation_messages = 30
                self.preserve_recent_turns = 10
        self.config = Cfg(self._config_overrides)
        self.tool_manager = type('TM', (), { 'list_tools': lambda _self, format="openai": [] })()
        self.last_input = None
        self.last_conversation_history = None

    def list_tools(self):
        return []

    async def run(self, input: str, stream: bool, verbose: bool, call_id: str, conversation_id: str, message_id: str, conversation_history: list, **kwargs):
        self.last_input = input
        self.last_conversation_history = conversation_history
        if stream:
            # Yield nothing; endpoint will convert to SSE in streaming mode (not used in tests)
            if False:
                yield None
        else:
            # Non-stream: still an async generator
            if False:
                yield None
        return


@pytest.mark.asyncio
async def test_text_only_attachments_injected(monkeypatch):
    # Arrange backend dependencies
    from agentflow.app.endpoints import execution as exec_mod

    fake_agent = FakeAgent()
    monkeypatch.setattr(exec_mod, 'get_agent_by_id', lambda agent_id: fake_agent)

    # Minimal stubs
    monkeypatch.setattr(exec_mod, 'collect_events_to_json', lambda gen: [])
    monkeypatch.setattr(exec_mod, 'build_execution_kwargs', lambda request, include_ids=False, include_capabilities=False, additional_overrides=None: {})
    monkeypatch.setattr(exec_mod, 'build_capability_overrides', lambda request: {})

    # Attachment content stub
    async def fake_get_attachment_content(file_id: str):
        return {
            'metadata': {
                'file_id': file_id,
                'original_name': 'report.pdf',
                'file_type': '.pdf',
                'file_size': 100,
                'agent_id': 'universal',
                'conversation_id': 'conv1',
                'uploaded_at': 'now',
                'estimated_tokens': 10,
                'summary': 'Summary',
                'file_path': '/tmp/report.pdf'
            },
            'content': {
                'text': 'PDF content goes here',
                'structured': {},
                'summary': 'Summary'
            }
        }
    monkeypatch.setattr(exec_mod, 'get_attachment_content', fake_get_attachment_content)

    # Act
    req = exec_mod.BaseAgentRequest(
        message="Please summarize @[%s]" % ('report.pdf'),
        conversation_id="conv1",
        message_id="m1",
        stream=False,
        attachment_ids=["file123"]
    )
    resp = await exec_mod.chat_with_agent(req, agent_id="AnyAgent")

    # Assert the agent saw the formatted file content in input
    assert isinstance(resp, dict) and 'events' in resp
    assert fake_agent.last_input is not None
    # The text fallback includes "You have been provided with the following document"
    assert "You have been provided" in fake_agent.last_input
    assert "Document 1: report.pdf" in fake_agent.last_input
    assert "PDF content goes here" in fake_agent.last_input


@pytest.mark.asyncio
async def test_text_only_docx_attachments_injected(monkeypatch):
    # Arrange backend dependencies
    from agentflow.app.endpoints import execution as exec_mod

    fake_agent = FakeAgent()
    monkeypatch.setattr(exec_mod, 'get_agent_by_id', lambda agent_id: fake_agent)

    monkeypatch.setattr(exec_mod, 'collect_events_to_json', lambda gen: [])
    monkeypatch.setattr(exec_mod, 'build_execution_kwargs', lambda request, include_ids=False, include_capabilities=False, additional_overrides=None: {})
    monkeypatch.setattr(exec_mod, 'build_capability_overrides', lambda request: {})

    async def fake_get_attachment_content(file_id: str):
        return {
            'metadata': {
                'file_id': file_id,
                'original_name': 'notes.docx',
                'file_type': '.docx',
                'file_size': 200,
                'agent_id': 'universal',
                'conversation_id': 'conv-docx',
                'uploaded_at': 'now',
                'estimated_tokens': 20,
                'summary': 'Docx summary',
                'file_path': '/tmp/notes.docx'
            },
            'content': {
                'text': 'DOCX text content here',
                'structured': {},
                'summary': 'Docx summary'
            }
        }
    monkeypatch.setattr(exec_mod, 'get_attachment_content', fake_get_attachment_content)

    req = exec_mod.BaseAgentRequest(
        message="Please summarize @[%s]" % ('notes.docx'),
        conversation_id="conv-docx",
        message_id="m-docx",
        stream=False,
        attachment_ids=["file-docx-1"]
    )
    resp = await exec_mod.chat_with_agent(req, agent_id="AnyAgent")

    assert isinstance(resp, dict) and 'events' in resp
    assert fake_agent.last_input is not None
    # Ensure DOCX text made it into the prompt
    assert "You have been provided" in fake_agent.last_input
    assert "Document 1: notes.docx" in fake_agent.last_input
    assert "DOCX text content here" in fake_agent.last_input


@pytest.mark.asyncio
async def test_processing_placeholder_injection(monkeypatch):
    from agentflow.app.endpoints import execution as exec_mod

    fake_agent = FakeAgent()
    monkeypatch.setattr(exec_mod, 'get_agent_by_id', lambda agent_id: fake_agent)
    monkeypatch.setattr(exec_mod, 'collect_events_to_json', lambda gen: [])
    monkeypatch.setattr(exec_mod, 'build_execution_kwargs', lambda request, include_ids=False, include_capabilities=False, additional_overrides=None: {})
    monkeypatch.setattr(exec_mod, 'build_capability_overrides', lambda request: {})

    async def fake_get_attachment_content(file_id: str):
        return {
            'metadata': {
                'file_id': file_id,
                'original_name': 'big.pdf',
                'file_type': '.pdf',
                'file_size': 50_000_000,
                'agent_id': 'universal',
                'conversation_id': 'conv-big',
                'uploaded_at': 'now',
                'estimated_tokens': 0,
                'summary': 'Processing...',
                'file_path': '/tmp/big.pdf',
                'processing': True,
            },
            'content': {
                'text': '',
                'structured': {},
                'summary': 'Processing...'
            }
        }
    monkeypatch.setattr(exec_mod, 'get_attachment_content', fake_get_attachment_content)

    req = exec_mod.BaseAgentRequest(
        message="Please process the big file",
        conversation_id="conv-big",
        message_id="m-big",
        stream=False,
        attachment_ids=["file-big"]
    )
    resp = await exec_mod.chat_with_agent(req, agent_id="AnyAgent")
    assert isinstance(resp, dict) and 'events' in resp
    assert fake_agent.last_input is not None
    assert 'Processing...' in fake_agent.last_input


@pytest.mark.asyncio
async def test_kb_only_context_injected(monkeypatch):
    from agentflow.app.endpoints import execution as exec_mod

    fake_agent = FakeAgent()
    monkeypatch.setattr(exec_mod, 'get_agent_by_id', lambda agent_id: fake_agent)
    monkeypatch.setattr(exec_mod, 'collect_events_to_json', lambda gen: [])
    monkeypatch.setattr(exec_mod, 'build_execution_kwargs', lambda request, include_ids=False, include_capabilities=False, additional_overrides=None: {})
    monkeypatch.setattr(exec_mod, 'build_capability_overrides', lambda request: {})

    # Mock knowledge base retrieval
    class FakeKB:
        def __init__(self, id, name, description="Test KB", tags=None, group=None):
            self.id = id
            self.name = name
            self.description = description
            self.tags = tags or []
            self.group = group
            self.source_paths = ["/data/doc1.txt"]
        def get_stats(self):
            return { 'total_chunks': 1 }

    def fake_get_by_id(kb_id):
        return FakeKB(kb_id, name="AcmeKB")

    async def fake_search_knowledge_bases(query, top_k, search_type, similarity_threshold, enable_query_rewrite, enable_query_expansion, enable_hyde, enable_surrounding_chunks, neighboring_chunks_count, metadata_filters, kb_filter, agent_name):
        return {
            'results': [
                {
                    'kb_name': 'AcmeKB',
                    'chunk': { 'content': 'KB fact about widgets', 'source_file': 'widgets.txt' }
                }
            ],
            'total_results': 1
        }

    # Patch imports used inside function
    monkeypatch.setattr(exec_mod, 'KnowledgeBase', type('KB', (), { 'get_by_id': staticmethod(fake_get_by_id) }))
    import types
    fake_tools_mod = types.SimpleNamespace(search_knowledge_bases=fake_search_knowledge_bases)
    monkeypatch.setitem(exec_mod.__dict__, 'tools', types.SimpleNamespace(internal=fake_tools_mod))
    # Also support direct import path used in exec_mod
    import sys
    sys.modules['tools.internal.retrieval'] = types.SimpleNamespace(search_knowledge_bases=fake_search_knowledge_bases)
    sys.modules['framework.knowledge.knowledge_base'] = types.SimpleNamespace(KnowledgeBase=type('KB', (), { 'get_by_id': staticmethod(fake_get_by_id) }))

    req = exec_mod.BaseAgentRequest(
        message="Use the @AcmeKB context",
        conversation_id="conv2",
        message_id="m2",
        stream=False,
        knowledge_base_ids=["kb-1"]
    )
    resp = await exec_mod.chat_with_agent(req, agent_id="AnyAgent")

    assert isinstance(resp, dict) and 'events' in resp
    assert fake_agent.last_input is not None
    # Should contain the KB context block
    assert "<knowledge_base_context" in fake_agent.last_input
    assert "KB fact about widgets" in fake_agent.last_input


@pytest.mark.asyncio
async def test_combined_files_and_kb_injected(monkeypatch):
    from agentflow.app.endpoints import execution as exec_mod

    fake_agent = FakeAgent()
    monkeypatch.setattr(exec_mod, 'get_agent_by_id', lambda agent_id: fake_agent)
    monkeypatch.setattr(exec_mod, 'collect_events_to_json', lambda gen: [])
    monkeypatch.setattr(exec_mod, 'build_execution_kwargs', lambda request, include_ids=False, include_capabilities=False, additional_overrides=None: {})
    monkeypatch.setattr(exec_mod, 'build_capability_overrides', lambda request: {})

    async def fake_get_attachment_content(file_id: str):
        return {
            'metadata': {
                'file_id': file_id,
                'original_name': 'data.csv',
                'file_type': '.csv',
                'file_size': 10,
                'agent_id': 'universal',
                'conversation_id': 'conv3',
                'uploaded_at': 'now',
                'estimated_tokens': 5,
                'summary': 'CSV',
                'file_path': '/tmp/data.csv'
            },
            'content': { 'text': 'col1,col2\n1,2', 'structured': {}, 'summary': 'CSV' }
        }
    monkeypatch.setattr(exec_mod, 'get_attachment_content', fake_get_attachment_content)

    class FakeKB:
        def __init__(self, id, name):
            self.id = id
            self.name = name
            self.description = 'KB Desc'
            self.tags = []
            self.group = None
            self.source_paths = ["/data/doc.txt"]
        def get_stats(self):
            return { 'total_chunks': 1 }

    def fake_get_by_id(kb_id):
        return FakeKB(kb_id, name="AcmeKB")

    async def fake_search_knowledge_bases(**kwargs):
        return {
            'results': [
                { 'kb_name': 'AcmeKB', 'chunk': { 'content': 'KB content here', 'source_file': 'doc.txt' } }
            ],
            'total_results': 1
        }

    # Patch modules
    import types, sys
    sys.modules['tools.internal.retrieval'] = types.SimpleNamespace(search_knowledge_bases=lambda **kw: fake_search_knowledge_bases(**kw))
    sys.modules['framework.knowledge.knowledge_base'] = types.SimpleNamespace(KnowledgeBase=type('KB', (), { 'get_by_id': staticmethod(fake_get_by_id) }))

    req = exec_mod.BaseAgentRequest(
        message="Cross-reference the file and KB",
        conversation_id="conv3",
        message_id="m3",
        stream=False,
        attachment_ids=["fileA"],
        knowledge_base_ids=["kb-2"]
    )
    resp = await exec_mod.chat_with_agent(req, agent_id="AnyAgent")

    assert isinstance(resp, dict) and 'events' in resp
    assert fake_agent.last_input is not None
    assert "<combined_context>" in fake_agent.last_input
    assert "Uploaded Documents" in fake_agent.last_input
    assert "data.csv" in fake_agent.last_input
    assert "KB content here" in fake_agent.last_input


@pytest.mark.asyncio
async def test_image_attachment_uses_vision_parts(monkeypatch):
    from agentflow.app.endpoints import execution as exec_mod

    fake_agent = FakeAgent()
    monkeypatch.setattr(exec_mod, 'get_agent_by_id', lambda agent_id: fake_agent)
    monkeypatch.setattr(exec_mod, 'collect_events_to_json', lambda gen: [])
    monkeypatch.setattr(exec_mod, 'build_execution_kwargs', lambda request, include_ids=False, include_capabilities=False, additional_overrides=None: {})
    monkeypatch.setattr(exec_mod, 'build_capability_overrides', lambda request: {})

    # Image attachment
    async def fake_get_attachment_content(file_id: str):
        return {
            'metadata': {
                'file_id': file_id,
                'original_name': 'image.png',
                'file_type': '.png',
                'file_size': 10,
                'agent_id': 'universal',
                'conversation_id': 'conv4',
                'uploaded_at': 'now',
                'estimated_tokens': 1,
                'summary': 'Image',
                'file_path': '/tmp/image.png'
            },
            'content': { 'text': 'Image content text', 'structured': {}, 'summary': 'Img' }
        }
    monkeypatch.setattr(exec_mod, 'get_attachment_content', fake_get_attachment_content)

    # Ensure vision path can build image content without real file IO
    import types, sys
    sys.modules['framework.vision.image_utils'] = types.SimpleNamespace(
        encode_image_to_base64=lambda p: 'base64',
        get_image_mime_type=lambda p: 'image/png',
        determine_detail_level=lambda p, d: 'low',
        validate_image_file=lambda p: True,
        is_image_url=lambda u: False,
    )

    req = exec_mod.BaseAgentRequest(
        message="What is in this image?",
        conversation_id="conv4",
        message_id="m4",
        stream=False,
        attachment_ids=["img1"],
        image_detail="high"
    )
    await exec_mod.chat_with_agent(req, agent_id="AnyAgent")

    # Assert multimodal content was appended to conversation history
    assert fake_agent.last_conversation_history is not None
    assert isinstance(fake_agent.last_conversation_history[-1]['content'], list)
    parts = fake_agent.last_conversation_history[-1]['content']
    # Expect text + image parts
    assert parts and parts[0].get('type') == 'text'
    assert any(p.get('type') == 'image_url' for p in parts[1:])


@pytest.mark.asyncio
async def test_llm_receives_combined_context(monkeypatch):
    # Use the unified test factory to set up a mock llm in the registry
    from tests.utils.unified_test_utils import TestServiceFactory
    services = TestServiceFactory.setup_clean_test_environment()
    mock_llm = services['llm_service']

    # Create a real Agent so the normal LLM message construction is used
    from framework.agents.agent import Agent
    agent = Agent(name="CombinedCtxAgent")

    # Patch agent lookup to return our agent instance
    from agentflow.app.endpoints import execution as exec_mod
    monkeypatch.setattr(exec_mod, 'get_agent_by_id', lambda agent_id: agent)

    # Stub attachment content (small text file)
    async def fake_get_attachment_content(file_id: str):
        return {
            'metadata': {
                'file_id': file_id,
                'original_name': 'doc.txt',
                'file_type': '.txt',
                'file_size': 1024,
                'agent_id': 'universal',
                'conversation_id': 'conv-ctx',
                'uploaded_at': 'now',
                'estimated_tokens': 100,
                'summary': 'Short summary',
                'file_path': '/tmp/doc.txt'
            },
            'content': { 'text': 'Text body of document', 'structured': {}, 'summary': 'Short summary' }
        }
    monkeypatch.setattr(exec_mod, 'get_attachment_content', fake_get_attachment_content)

    # Stub KB retrieval functions
    import types as _types, sys as _sys
    _sys.modules['tools.internal.retrieval'] = _types.SimpleNamespace(search_knowledge_bases=lambda **kw: {
        'results': [{ 'kb_name': 'AcmeKB', 'chunk': { 'content': 'KB content here', 'source_file': 'kb.txt' } }],
        'total_results': 1
    })
    _sys.modules['framework.knowledge.knowledge_base'] = _types.SimpleNamespace(KnowledgeBase=type('KB', (), {
        'get_by_id': staticmethod(lambda kb_id: type('FakeKB', (), {
            'id': kb_id, 'name': 'AcmeKB', 'description': 'KB Desc', 'tags': [], 'group': None, 'source_paths': ['/data/kb.txt'],
            'get_stats': lambda self: { 'total_chunks': 1 }
        })())
    }))

    # Build request that includes both file and KB
    req = exec_mod.BaseAgentRequest(
        message="Use @AcmeKB and the attached doc",
        conversation_id="conv-ctx",
        message_id="m-ctx",
        stream=False,
        attachment_ids=["file-ctx"],
        knowledge_base_ids=["kb-ctx-1"]
    )

    await exec_mod.chat_with_agent(req, agent_id="AnyAgent")

    # Assert the mock LLM saw the combined context message
    assert mock_llm.calls_made, "Mock LLM should have been called"
    last_call = mock_llm.calls_made[-1]
    messages = last_call['messages']
    # First should be system
    assert messages and messages[0].get('role') == 'system'
    # Next user message should contain combined_context tags
    user_msgs = [m for m in messages if m.get('role') == 'user']
    assert user_msgs, "Expected a user message"
    user_text = user_msgs[-1].get('content')
    assert isinstance(user_text, str) and '<combined_context>' in user_text
    assert 'Uploaded Documents' in user_text and 'doc.txt' in user_text
    assert 'knowledge_base_context' in user_text


