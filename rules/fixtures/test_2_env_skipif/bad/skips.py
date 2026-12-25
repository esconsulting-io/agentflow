# path: tests/integration/test_example.py
import os

import pytest

from agentflow_core.config import settings


@pytest.mark.skipif(not os.environ.get("OPENAI_API_KEY"), reason="needs a key")  # expect: TEST-2/env-skipif
def test_needs_a_key():
    pass


@pytest.mark.skipif(settings.settings.DISABLE_X, reason="off")  # expect: TEST-2/env-skipif
def test_needs_a_setting():
    pass
