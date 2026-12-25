# path: tests/unit/framework/llm/test_example.py
from unittest.mock import patch


def test_fakes_the_transport():
    with patch("agentflow_core.llm.http_client.build_client"):
        pass
