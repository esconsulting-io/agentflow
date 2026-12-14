"""Built-in handlers available before extension startup."""

from framework.budget.scoped_config import budget_scoped_config_section
from framework.plugins.scoped_config import ScopedConfigSectionHandler


def builtin_scoped_config_sections() -> dict[str, ScopedConfigSectionHandler]:
    # Built-ins remain available to direct service/worker callers before extension startup.

    return {budget_scoped_config_section.section: budget_scoped_config_section}
