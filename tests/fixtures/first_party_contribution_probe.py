"""Fresh-process probes for default and independently selected first-party contributions."""

import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType

from framework import content_paths
from framework.agents.agent_factory import AgentFactory
from framework.artifacts import defaults as artifacts
from framework.extensions.loader import load_extensions
from framework.extensions.registry import extension_registry
from framework.skills import defaults as skills


def probe(mode: str) -> dict:
    with TemporaryDirectory() as empty:
        if mode == "isolated":
            # Remove Core's default content roots, then use the actual supported extension loader.
            content_paths._first_party_content_roots = lambda *_args: ()
            artifacts._default_artifacts_root = lambda: Path(empty)
            skills._default_skills_root = lambda: Path(empty)
            load_extensions(["framework.first_party.brand", "framework.first_party.model_council"])
        else:
            if mode == "overlap":
                from framework.first_party.brand import extension

                alias = ModuleType("same_brand_descriptor_alias")
                alias.extension = extension
                sys.modules[alias.__name__] = alias
                load_extensions(["framework.first_party.brand", alias.__name__, "framework.first_party.model_council"])
            AgentFactory.ensure_implementations_registered()
        from agents.tool_defaults import get_system_agent_tool_defaults
        from framework.first_party.brand.rendering import render_brand_skill
        from framework.first_party.model_council.tool import model_council
        from framework.services.brand_template_renderer import render_brand_skill as legacy_renderer
        from framework.tools.registry import tool_registry
        from tools.internal.model_council import model_council as legacy_tool

        assert legacy_renderer is render_brand_skill
        assert legacy_tool is model_council
        definition = tool_registry.get_tool("model_council")
        assert definition is not None and definition is model_council.get()
        [brand] = [item for item in skills.load_skill_defaults() if item.name == "brand"]
        [council] = [item for item in artifacts.load_artifact_defaults() if item.name == "model_council"]
        if mode == "isolated":
            assert len(skills.load_skill_defaults()) == len(artifacts.load_artifact_defaults()) == 1
        body, files = render_brand_skill({"company_name": "Acme"}, {}, brand)
        return {
            "extensions": [loaded.descriptor.id for loaded in extension_registry.list()],
            "brand": hashlib.sha256(
                json.dumps([brand.body, brand.files, body, files], sort_keys=True).encode()
            ).hexdigest(),
            "artifact": [council.name, council.icon, council.llm_authored, council.required_tools, council.body],
            "council": [definition.name, definition.supports_async, definition.auth],
            "agent": AgentFactory.list_implementations()["ModelCouncilAgent"].__name__,
            "agent_tools": sorted(get_system_agent_tool_defaults()["ModelCouncilAgent"]),
        }


if __name__ == "__main__":
    print(json.dumps(probe(sys.argv[1]), sort_keys=True))
