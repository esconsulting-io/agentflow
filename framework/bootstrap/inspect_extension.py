"""Child process for the public extension test kit."""

from pathlib import Path
import sys

from pydantic import TypeAdapter

from config.settings import settings
from framework.artifacts.defaults import get_artifact_defaults
from framework.bootstrap.check_extensions import check
from framework.content_sources.registry import ExtensionLoadError
from framework.extension_settings import sections
from framework.extensions.api.testing import ArtifactView, ExtensionCheckResult
from framework.plugins.registry import plugin_registry
from framework.plugins.scope_levels import management_levels
from framework.security.redaction import redact_text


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
