# path: tests/unit/framework/llm/test_example.py
from unittest.mock import patch

from agentflow_core.llm import litellm_service


def test_reaches_into_litellm_service(monkeypatch):
    with patch("agentflow_core.llm.litellm_service.acompletion"):  # expect: TEST-3/litellm-internals
        pass
    monkeypatch.setattr(litellm_service, "acompletion", None)  # expect: TEST-3/litellm-internals
