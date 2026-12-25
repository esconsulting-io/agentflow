from scripts.move_to_agentflow_core import rewrite


def test_rewrite_preserves_bindings_and_resolves_only_importable_names():
    data = """
ForeignKey("agents.id")
log(event="tools.started")
payload["prompts.blockIds"]
key = "knowledge_bases/report.pdf"
method = "tools/call"
patch("framework.core_paths.not_a_real_attribute")
"""
    source = (
        """
from framework.core_paths import PACKAGE_ROOT
import config as settings
import framework.core_paths
print(framework.core_paths)
patch("framework.core_paths.PACKAGE_ROOT")
"""
        + data
    )
    expected = (
        """
from agentflow_core.core_paths import PACKAGE_ROOT
import agentflow_core.config as settings
import agentflow_core.core_paths, agentflow_core as framework
print(framework.core_paths)
patch("agentflow_core.core_paths.PACKAGE_ROOT")
"""
        + data
    )
    assert rewrite(source) == expected
    assert rewrite(expected) == expected
