import sys

if getattr(fn, "__module__", "") != "agentflow_core.observability.llmobs":  # expect: LAYER-1/module-identity
    sys.modules.get("agentflow_core.bundled.tools.research.url_context")  # expect: LAYER-1/module-identity
if fn.__module__.startswith(("tools.", "external.")):  # expect: LAYER-1/module-identity
    pass
if name == "framework" or name.startswith("framework."):  # expect: LAYER-1/module-identity, LAYER-1/module-identity
    pass
