"""Bundled skill composition, separate from optional agent assignments."""

SKILL_COMPANIONS: dict[str, tuple[str, ...]] = {
    "html-canvas": ("html-template-registry",),
    "motion-html-canvas": ("html-template-registry",),
}
GOAL_SKILL_NAME = "goal-management"


def required_skill_names(names: set[str]) -> set[str]:
    """Resolve bundled playbook dependencies without creating assignments."""
    expanded = set(names)
    pending = list(names)
    while pending:
        for dependency in SKILL_COMPANIONS.get(pending.pop(), ()):
            if dependency not in expanded:
                expanded.add(dependency)
                pending.append(dependency)
    return expanded
