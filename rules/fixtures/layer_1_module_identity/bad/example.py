import sys

if getattr(fn, "__module__", "") != "framework.observability.llmobs":  # expect: LAYER-1/module-identity
    sys.modules.get("tools.research.url_context")  # expect: LAYER-1/module-identity
if fn.__module__.startswith(("tools.", "external.")):  # expect: LAYER-1/module-identity
    pass
if name == "framework" or name.startswith("framework."):  # expect: LAYER-1/module-identity, LAYER-1/module-identity
    pass
