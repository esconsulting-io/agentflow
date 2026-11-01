from bs4 import BeautifulSoup
import pytest

from framework.knowledge.sources.html_text import extract_html_text

pytestmark = pytest.mark.unit


def _extract(html: str) -> str:
    return extract_html_text(BeautifulSoup(html, "html.parser"))


def _blocks(html: str) -> list[str]:
    return _extract(html).split("\n\n")


def test_nested_content_is_disjoint_and_preserves_inline_word_boundaries() -> None:
    text = _extract(
        """
        <html>
          <head><title>Platform Guide</title></head>
          <body>
            <nav>Repeated navigation should not be indexed.</nav>
            <main>
              <div class="wrapper">
                <section>
                  <h1>Platform</h1>
                  <p>The platform.<span>Enter</span> keeps words readable.</p>
                </section>
              </div>
            </main>
          </body>
        </html>
        """
    )

    assert text.count("The platform. Enter keeps words readable.") == 1
    assert text.count("# Platform Guide") == 1
    assert "Repeated navigation" not in text


def test_realistic_nested_fixture_emits_parent_and_child_content_once() -> None:
    text = _extract(
        """
        <body>
          <header>Site navigation</header>
          <div id="content">
            <div class="page-shell">
              <article>
                <div class="prose">
                  <h2>Getting started</h2>
                  <p>Install the package once.</p>
                  <div><section><p>Run the setup command.</p></section></div>
                </div>
              </article>
            </div>
          </div>
          <footer>Footer links</footer>
        </body>
        """
    )

    assert text.count("Install the package once.") == 1
    assert text.count("Run the setup command.") == 1
    assert "Site navigation" not in text
    assert "Footer links" not in text


def test_lists_tables_headings_and_code_keep_structure() -> None:
    blocks = _blocks(
        """
        <main>
          <h1>Reference</h1>
          <ul><li>First item<ul><li>Nested item</li></ul></li><li>Second item</li></ul>
          <table><tr><th>Name</th><th>Value</th></tr><tr><td>mode</td><td>safe</td></tr></table>
          <pre><code>def run():
    return "safe"
</code></pre>
        </main>
        """
    )

    assert "- First item" in blocks
    assert "- Nested item" in blocks
    assert "- Second item" in blocks
    assert "Name | Value" in blocks
    assert "mode | safe" in blocks
    assert 'def run():\n    return "safe"' in blocks


def test_list_and_definition_items_keep_nested_paragraph_text() -> None:
    blocks = _blocks(
        """
        <main>
          <ul><li><p>Paragraph list item.</p></li></ul>
          <dl><dt><p>Term</p></dt><dd><p>Definition text.</p></dd></dl>
        </main>
        """
    )

    assert "- Paragraph list item." in blocks
    assert "Term" in blocks
    assert "Definition text." in blocks


def test_missing_main_uses_body_and_empty_pages_are_empty() -> None:
    assert _extract("<body><div><p>Body content.</p></div></body>") == "Body content."
    assert _extract("<html><head></head><body></body></html>") == ""


def test_repeated_blocks_are_kept_verbatim_in_document_order() -> None:
    """Legitimate repetition (summaries, TOCs, refrains) must survive extraction.

    Every occurrence of a repeated block is kept, in document order, so the
    indexed text mirrors the page instead of a string-matching heuristic's
    edit of it.
    """
    blocks = _blocks(
        """
        <main>
          <h2>Summary</h2>
          <p>Ship the release on Friday.</p>
          <p>Details about the rollout plan.</p>
          <h2>Conclusion</h2>
          <p>Ship the release on Friday.</p>
        </main>
        """
    )

    assert blocks == [
        "## Summary",
        "Ship the release on Friday.",
        "Details about the rollout plan.",
        "## Conclusion",
        "Ship the release on Friday.",
    ]
