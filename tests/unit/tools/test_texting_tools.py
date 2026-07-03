import importlib

import pytest

pytestmark = pytest.mark.unit


def test_removed_texting_tool_module_remains_import_compatible():
    module = importlib.import_module("tools.texting.text_tools")

    assert module.__all__ == []
    assert not hasattr(module, "send_text_message")
