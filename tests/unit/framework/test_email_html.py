from __future__ import annotations

import pytest

from framework.guardrails.email_html import evaluate_email_html

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _document(body: str, *, head: str = '<meta charset="utf-8"><title>Message</title>') -> str:
    return f'<!doctype html><html lang="en"><head>{head}</head><body>{body}</body></html>'


def _feedback(body: str, *, head: str = '<meta charset="utf-8"><title>Message</title>') -> tuple[str, ...]:
    return evaluate_email_html(_document(body, head=head), {})


def test_accepts_minimal_complete_document() -> None:
    assert evaluate_email_html(_document("<p>Hello</p>"), {}) == ()


def test_accepts_representative_table_email() -> None:
    html = _document(
        """
        <table role="presentation" width="600" cellpadding="0" cellspacing="0"
               style="width: 600px; border-collapse: collapse; background-color: #ffffff">
          <tbody><tr><td style="padding: 16px; text-align: center">
            <h1 style="color: navy; font-size: 24px; margin: 0">Welcome</h1>
            <p>Read the <a href="https://example.com/start" target="_blank" rel="noopener">guide</a>.</p>
            <img src="https://example.com/logo.png" alt="Example" width="120" height="40">
            <img src="https://example.com/divider.png" alt="" role="presentation" width="600" height="1">
          </td></tr></tbody>
        </table>
        """
    )

    assert evaluate_email_html(html, {}) == ()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("```html\n" + _document("<p>Hello</p>") + "\n```", "outside the html root"),
        ("Explanation\n" + _document("<p>Hello</p>"), "outside the html root"),
        (_document("<p>Hello</p>") + " trailing", "outside the html root"),
        ('<html><head><meta charset="utf-8"></head><body></body></html>', "doctype"),
        ('<!doctype svg><html><head><meta charset="utf-8"></head><body></body></html>', "doctype"),
        ("<!doctype html><html><body></body></html>", "head"),
        ('<!doctype html><html><head><meta charset="utf-8"></head></html>', "body"),
        (_document("<p>Hello</p>", head="<title>Message</title>"), "charset"),
        (_document("<p>Hello</p>", head='<meta charset="iso-8859-1">'), "charset"),
        (_document("<p>Hello</p><!-- tracking -->"), "comment"),
    ],
)
def test_rejects_incomplete_or_wrapped_source(content: str, expected: str) -> None:
    feedback = evaluate_email_html(content, {})

    assert feedback
    assert expected in " ".join(feedback).lower()


@pytest.mark.parametrize(
    "body",
    [
        '<table role="presentation"><tr><td>Unclosed</table>',
        "<p><div>Misnested</div></p>",
        "<ul><li>One<li>Two</ul>",
    ],
)
def test_rejects_source_that_html_tree_builders_repair(body: str) -> None:
    feedback = _feedback(body)

    assert feedback
    assert any("source" in message.lower() or "parse" in message.lower() for message in feedback)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<script>alert(1)</script>", "script"),
        ("<form><input></form>", "form"),
        ('<iframe src="https://example.com"></iframe>', "iframe"),
        ("<svg><path></path></svg>", "svg"),
        ("<custom-card>Hi</custom-card>", "custom-card"),
        ('<p onclick="go()">Hi</p>', "onclick"),
        ('<p data-user="1">Hi</p>', "data-user"),
        ('<p class="a" class="b">Hi</p>', "duplicate"),
        ('<p xml:lang="en">Hi</p>', "xml:lang"),
        ("<style>p { color: red; }</style><p>Hi</p>", "style"),
        ('<link rel="stylesheet" href="https://example.com/mail.css"><p>Hi</p>', "link"),
    ],
)
def test_rejects_excluded_elements_and_attributes(body: str, expected: str) -> None:
    feedback = _feedback(body)

    assert feedback
    assert expected in " ".join(feedback).lower()


@pytest.mark.parametrize(
    "href",
    [
        "https://example.com/path?campaign=welcome",
        "mailto:hello@example.com",
        "tel:+15551234567",
    ],
)
def test_accepts_approved_link_schemes(href: str) -> None:
    assert _feedback(f'<p><a href="{href}">Contact</a></p>') == ()


@pytest.mark.parametrize(
    "href",
    [
        "http://example.com",
        "/relative",
        "//example.com/path",
        "#section",
        "javascript:alert(1)",
        "data:text/html,hello",
        "file:///tmp/message.html",
        "https://user:secret@example.com/private",
    ],
)
def test_rejects_unapproved_link_urls_without_echoing_values(href: str) -> None:
    feedback = _feedback(f'<p><a href="{href}">Open</a></p>')

    assert feedback
    assert "href" in " ".join(feedback).lower()
    assert href not in " ".join(feedback)


@pytest.mark.parametrize("src", ["http://example.com/a.png", "cid:logo", "data:image/png;base64,AAAA", "/a.png"])
def test_rejects_non_https_images(src: str) -> None:
    feedback = _feedback(f'<img src="{src}" alt="Image">')

    assert feedback
    assert "src" in " ".join(feedback).lower()


def test_requires_image_alt_and_explicit_decorative_semantics() -> None:
    assert _feedback('<img src="https://example.com/a.png">')
    assert _feedback('<img src="https://example.com/a.png" alt="">')
    assert _feedback('<img src="https://example.com/a.png" alt="Image" role="presentation">')
    assert _feedback('<img src="https://example.com/a.png" alt="" role="presentation">') == ()


def test_requires_presentation_role_on_layout_tables() -> None:
    assert _feedback("<table><tr><td>Hi</td></tr></table>")
    assert _feedback('<table role="presentation"><tr><td>Hi</td></tr></table>') == ()


def test_accepts_exact_optional_viewport_metadata() -> None:
    head = (
        '<meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
        "<title>Message</title>"
    )

    assert _feedback("<p>Hello</p>", head=head) == ()


@pytest.mark.parametrize(
    "head",
    [
        '<meta charset="utf-8"><meta http-equiv="refresh" content="0; url=https://example.com">',
        '<meta charset="utf-8"><meta name="viewport" content="initial-scale=1">',
        '<meta charset="utf-8"><meta name="robots" content="noindex">',
    ],
)
def test_rejects_other_metadata(head: str) -> None:
    assert _feedback("<p>Hello</p>", head=head)


@pytest.mark.parametrize(
    "content",
    [
        '<!doctype html><html><head><title>Message</title></head><body><meta charset="utf-8"></body></html>',
        '<!doctype html><html><head><meta charset="utf-8"></head><body><title>Message</title></body></html>',
    ],
)
def test_rejects_head_only_elements_in_body(content: str) -> None:
    feedback = evaluate_email_html(content, {})

    assert feedback
    assert "inside head" in " ".join(feedback).lower()


@pytest.mark.parametrize(
    "style",
    [
        "color: #123456; font-family: Arial, sans-serif; line-height: 1.4",
        "border-top-color: rgb(1, 2, 3); border-top-style: solid; border-top-width: 1px",
        "margin: 0 8px; padding: 4px 10%; text-align: center",
        "font-size: 1.2em; font-style: italic; font-weight: 700; text-decoration: underline",
    ],
)
def test_accepts_approved_inline_css(style: str) -> None:
    assert _feedback(f'<p style="{style}">Hello</p>') == ()


@pytest.mark.parametrize(
    ("element", "style", "expected"),
    [
        ("p", "display: flex", "display"),
        ("p", "display: grid", "display"),
        ("p", "position: absolute", "position"),
        ("p", "animation: pulse 1s", "animation"),
        ("p", "transform: scale(1)", "transform"),
        ("p", "content: 'x'", "content"),
        ("p", "background-image: url(https://example.com/a.png)", "background-image"),
        ("p", "color: var(--brand)", "var"),
        ("p", "width: calc(100% - 2px)", "width"),
        ("p", "--brand: red", "--brand"),
        ("p", "margin: -1px", "margin"),
        ("div", "padding: 4px", "padding"),
        ("p", "width: 100px", "width"),
        ("p", "color red", "css"),
    ],
)
def test_rejects_unapproved_inline_css(element: str, style: str, expected: str) -> None:
    feedback = _feedback(f'<{element} style="{style}">Hello</{element}>')

    assert feedback
    assert expected in " ".join(feedback).lower()
    assert style not in " ".join(feedback)


@pytest.mark.parametrize(
    "style",
    [
        "color: red blue",
        "background-color: red blue",
        "font-family: ,",
        "font-family: Arial,,sans-serif",
        "color: red !important",
        "border-top-color: red blue",
        "border-left-style: solid dashed",
        "border-right-width: 1px 2px",
        "margin-top: 1px 2px",
        "padding-left: 1px 2px",
        "font-size: 1e999px",
        "line-height: 1e999",
    ],
)
def test_rejects_values_outside_the_exact_css_grammar(style: str) -> None:
    assert _feedback(f'<p style="{style}">Hello</p>')


def test_rejects_non_finite_dimension() -> None:
    assert _feedback('<table role="presentation" style="width: 1e999px"></table>')


@pytest.mark.parametrize("href", ["https://exa\nmple.com/a", "https://example.com/a b", "mailto:hello\n@example.com"])
def test_rejects_url_whitespace_that_urlsplit_would_normalize(href: str) -> None:
    assert _feedback(f'<a href="{href}">Open</a>')


def test_oversized_numeric_attribute_returns_feedback() -> None:
    feedback = _feedback(f'<img src="https://example.com/a.png" alt="Image" width="{"9" * 5000}">')

    assert feedback
    assert "width" in " ".join(feedback).lower()


def test_feedback_is_stable_deduplicated_and_bounded() -> None:
    body = "".join(f"<x-{index}></x-{index}>" for index in range(14)) + "<script></script><script></script>"

    first = _feedback(body)
    second = _feedback(body)

    assert first == second
    assert len(first) == 13
    assert "omitted" in first[-1].lower()
    assert sum("script" in message.lower() for message in first) <= 1


def test_rejects_nonempty_config_instead_of_ignoring_it() -> None:
    with pytest.raises(ValueError, match="does not accept configuration"):
        evaluate_email_html(_document("<p>Hello</p>"), {"repair": True})
