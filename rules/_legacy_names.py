"""Historical spellings for rule checks and negative import tests only."""

from agentflow_core._legacy_names import PREFIXES


def old_name(name: str) -> str:
    # Specific packages take precedence over the flattened framework.
    for old, new in reversed(PREFIXES.items()):
        if name == new or name.startswith(new + "."):
            return old + name[len(new) :]
    raise ValueError(f"No historical package for {name!r}")
