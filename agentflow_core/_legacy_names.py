"""Step 2 import names. Keep this leaf usable by config without loading the framework."""

PREFIXES = {
    "framework": "agentflow_core",
    **{name: f"agentflow_core.{name}" for name in ("app", "config", "migrations", "sandbox")},
    **{
        name: f"agentflow_core.bundled.{name}"
        for name in (
            "agents",
            "connection_providers",
            "tools",
            "prompts",
            "skills",
            "artifacts",
            "content_packs",
            "knowledge_bases",
            "eval_datasets",
            "eval_environments",
        )
    },
}
# Product scripts will get exact entries when split from repository tooling.
EXACT = {"main": "agentflow_core.main"}
MOVED = frozenset({"agents", "connection_providers", "migrations"})


def new_name(name: str) -> str:
    root, dot, tail = name.partition(".")
    return EXACT.get(name, PREFIXES.get(root, root) + dot + tail)


def old_name(name: str) -> str:
    # The bootstrap and content container have no legacy equivalents.
    if name in {__package__, __name__, f"{__package__}.bundled", f"{__package__}._migration_imports"}:
        return name
    for old, new in EXACT.items():
        if name == new:
            return old
    # Specific packages take precedence over the flattened framework.
    for old, new in reversed(PREFIXES.items()):
        if name == new or name.startswith(new + "."):
            return old + name[len(new) :]
    return name


def runtime_name(name: str) -> str:
    """Resolve either spelling to the tree that owns the file at this stage."""
    old = old_name(name)
    return new_name(old) if old.partition(".")[0] in MOVED else old
