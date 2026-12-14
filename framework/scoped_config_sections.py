"""Built-in handlers available before extension startup."""

from framework.budget.scoped_config import budget_scoped_config_section
from framework.plugins.contributed_resources import ContributedResources
from framework.plugins.scoped_config import ScopedConfigSectionHandler


def scoped_config_sections(resources: ContributedResources) -> dict[str, ScopedConfigSectionHandler]:
    # Built-ins remain available to direct service/worker callers before extension startup.

    return {budget_scoped_config_section.section: budget_scoped_config_section, **resources.scoped_config_sections()}
