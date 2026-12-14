"""Built-in handlers available before extension startup."""

from framework.plugins.scoped_config import ScopedConfigSectionHandler


def builtin_scoped_config_sections() -> dict[str, ScopedConfigSectionHandler]:
    # Built-ins remain available to direct service/worker callers before extension startup.
    from framework.budget.scoped_config import (  # noqa: PLC0415  # LAYER-1: cycle via framework.budget.scoped_config
        budget_scoped_config_section,
    )

    return {budget_scoped_config_section.section: budget_scoped_config_section}
