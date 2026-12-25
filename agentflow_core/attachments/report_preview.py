"""Plain-text search previews for Markdown reports."""

from bs4 import BeautifulSoup  # pyright: ignore[reportPrivateImportUsage]

from agentflow_core.artifacts.report_markdown import CHART_SENTINEL_TAG, render_markdown_to_html
from agentflow_core.attachments.markdown_render import get_string_attr


def render_markdown_to_text(md_text: str) -> str:
    """Extract visible preview text using the document's Markdown grammar."""
    _, html = render_markdown_to_html(md_text)
    soup = BeautifulSoup(html, "html.parser")
    for hidden in soup.find_all(["script", "style", CHART_SENTINEL_TAG]):
        hidden.decompose()
    for image in soup.find_all("img"):
        image.replace_with(get_string_attr(image, "alt") or "")
    for block in soup.find_all(["p", "div", "li", "th", "td", "br", "pre", "h1", "h2", "h3", "h4", "h5", "h6"]):
        block.append(" ")
    return " ".join(soup.get_text().split())
