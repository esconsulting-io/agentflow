from bs4 import BeautifulSoup
import pytest

from framework.knowledge.sources.html_text import extract_html_text

pytestmark = pytest.mark.unit


def _extract(html: str):
    return extract_html_text(BeautifulSoup(html, "html.parser"))


def test_nested_content_is_disjoint_and_preserves_inline_word_boundaries() -> None:
    extraction = _extract(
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

    assert extraction.text.count("The platform. Enter keeps words readable.") == 1
    assert extraction.text.count("# Platform Guide") == 1
    assert "Repeated navigation" not in extraction.text
    assert extraction.duplicate_block_count == 0


def test_realistic_nested_fixture_deduplicates_parent_and_child_content() -> None:
    extraction = _extract(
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

    assert extraction.text.count("Install the package once.") == 1
    assert extraction.text.count("Run the setup command.") == 1
    assert "Site navigation" not in extraction.text
    assert "Footer links" not in extraction.text


def test_lists_tables_headings_and_code_keep_structure() -> None:
    extraction = _extract(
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

    assert "- First item" in extraction.blocks
    assert "- Nested item" in extraction.blocks
    assert "- Second item" in extraction.blocks
    assert "Name | Value" in extraction.blocks
    assert "mode | safe" in extraction.blocks
    assert 'def run():\n    return "safe"' in extraction.blocks


def test_list_and_definition_items_keep_nested_paragraph_text() -> None:
    extraction = _extract(
        """
        <main>
          <ul><li><p>Paragraph list item.</p></li></ul>
          <dl><dt><p>Term</p></dt><dd><p>Definition text.</p></dd></dl>
        </main>
        """
    )

    assert "- Paragraph list item." in extraction.blocks
    assert "Term" in extraction.blocks
    assert "Definition text." in extraction.blocks


def test_missing_main_uses_body_and_empty_pages_are_empty() -> None:
    assert _extract("<body><div><p>Body content.</p></div></body>").text == "Body content."
    assert _extract("<html><head></head><body></body></html>").text == ""


def test_duplicate_ratio_metric_is_based_on_candidate_blocks() -> None:
    extraction = _extract("<main>" + "<p>Same sentence.</p>" * 3 + "</main>")

    assert extraction.blocks == ("Same sentence.",)
    assert extraction.candidate_block_count == 3
    assert extraction.duplicate_block_count == 2
    assert extraction.duplicate_block_ratio == pytest.approx(2 / 3)
