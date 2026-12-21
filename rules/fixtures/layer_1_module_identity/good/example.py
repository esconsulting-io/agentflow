import sys

if fn.__module__ == module.__name__:
    sys.modules.get(module.__name__)
if fn.__module__.startswith(f"{package.__name__}.") or path == "prompts.blockIds":
    pass
