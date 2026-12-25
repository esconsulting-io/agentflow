"""One Markdown grammar for report rendering and chart discovery."""

from collections.abc import Sequence
import json

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict
from mdit_py_plugins.footnote import footnote_plugin

from agentflow_core.utils.json_types import JsonObject

_MARKDOWN = MarkdownIt("commonmark", {"html": True}).enable("table").use(footnote_plugin)

# A chart sentinel inserted in place of each chart fence before HTML conversion
# so the per-format embed routine has a stable element to swap out. Markdown
# passes arbitrary HTML through, and BeautifulSoup hands the sentinel back as
# a Tag object the exporter can match on.
CHART_SENTINEL_TAG = "agentflow-chart"


def _render_chart_fence(
    renderer: RendererHTML, tokens: Sequence[Token], index: int, options: OptionsDict, env: EnvType
) -> str:
    token = tokens[index]
    if token.level != 0 or token.info.strip() != "chart":
        return renderer.fence(tokens, index, options, env)

    try:
        parsed = json.loads(token.content)
        spec = parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        spec = None
    specs = env["chart_specs"]
    chart_index = len(specs)
    specs.append(spec)
    return f'<{CHART_SENTINEL_TAG} data-index="{chart_index}"></{CHART_SENTINEL_TAG}>\n'


_MARKDOWN.add_render_rule("fence", _render_chart_fence)


def _render_markdown_list(
    renderer: RendererHTML, tokens: Sequence[Token], index: int, options: OptionsDict, env: EnvType
) -> str:
    tokens[index].attrSet("data-report-list", "markdown")
    return renderer.renderToken(tokens, index, options, env)


_MARKDOWN.add_render_rule("ordered_list_open", _render_markdown_list)
_MARKDOWN.add_render_rule("bullet_list_open", _render_markdown_list)


def render_markdown_to_html(md_text: str) -> tuple[list[JsonObject | None], str]:
    """Parse one document, preserving literal examples and document-wide references.

    Document-level chart fences render as sentinels for each exporter's image
    walker. Per-render state keeps concurrent exports' chart indices isolated.
    """
    chart_specs: list[JsonObject | None] = []
    html = _MARKDOWN.render(md_text, {"chart_specs": chart_specs})
    return chart_specs, html


def chart_fences(md_text: str) -> list[Token]:
    """The document-level ``chart`` fences, in order, exactly as ``render_markdown_to_html`` extracts them."""
    return [
        token
        for token in _MARKDOWN.parse(md_text, {})
        if token.type == "fence" and token.level == 0 and token.info.strip() == "chart"
    ]
