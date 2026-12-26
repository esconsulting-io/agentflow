"""Child process for the public extension test kit."""

from pathlib import Path
import sys

from pydantic import TypeAdapter

from agentflow_core.artifacts.defaults import get_artifact_defaults
from agentflow_core.bootstrap.check_extensions import check
from agentflow_core.config.settings import settings
from agentflow_core.content_sources.registry import ExtensionLoadError
from agentflow_core.extension_settings import sections
from agentflow_core.extensions.api.testing import ArtifactView, ExtensionCheckResult
from agentflow_core.plugins.registry import plugin_registry
from agentflow_core.plugins.scope_levels import management_levels
from agentflow_core.security.redaction import redact_text


def inspect_extension(module_name: str) -> ExtensionCheckResult:
    result = check()
    loaded, summary = next(
        (item, text)
        for item, (text, _) in zip(result.loaded_extensions, result.summaries(), strict=True)
        if item.module_name == module_name
    )
    report = loaded.report
    levels = {}
    for provider in report.added.get("provider", ()):
        kind, _, name = provider.partition("/")
        if kind == "scope_directory":
            levels[name] = management_levels(name, plugin_registry.get_scope_directory_provider(name))
    views = {
        artifact.name: ArtifactView(artifact.mdx_source, artifact.example_data)
        for artifact in get_artifact_defaults()
        if artifact.name in report.added.get("artifact", ())
        and artifact.mdx_source is not None
        and artifact.example_data is not None
    }
    warnings = (*report.warnings(result.selected_providers), *sorted(report.unused | report.replaced))
    return ExtensionCheckResult(
        summary=summary,
        warnings=tuple(redact_text(item) for item in warnings),
        added={kind: tuple(sorted(names)) for kind, names in report.added.items() if names},
        levels=levels,
        sections={
            key: handler.definition for key, handler in sections().items() if handler.owner == loaded.descriptor.id
        },
        views=views,
    )


if __name__ == "__main__":
    try:
        payload = inspect_extension(settings.AGENTFLOW_EXTENSION_MODULES[0])
    except ExtensionLoadError as error:
        payload = str(error)
    Path(sys.argv[1]).write_bytes(TypeAdapter(ExtensionCheckResult | str).dump_json(payload))
