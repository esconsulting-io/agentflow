import pytest

from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document


def test_static_html_canvas_accepts_safe_inline_document():
    result = validate_html_canvas_document(
        """
        <!doctype html>
        <html>
          <head>
            <link rel="preconnect" href="https://fonts.googleapis.com">
            <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
            <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;700">
            <style>
              * { box-sizing: border-box; }
              body { margin: 0; font-family: Inter, Arial, sans-serif; }
              .spark { background: linear-gradient(135deg, #0f766e, #f59e0b); }
            </style>
          </head>
          <body><main class="spark"><h1>Renewal Snapshot</h1></main></body>
        </html>
        """,
    )

    assert result.html_bytes > 0
    assert result.frame_count == 0
    assert result.duration_seconds is None


def test_html_canvas_accepts_svg_image_data_href():
    result = validate_html_canvas_document(
        """
        <svg viewBox="0 0 10 10" xmlns="http://www.w3.org/2000/svg">
          <image href="data:image/png;base64,AAAA" width="10" height="10" />
          <image xlink:href="data:image/jpeg;base64,BBBB" width="5" height="5" />
        </svg>
        """,
    )

    assert result.html_bytes > 0


@pytest.mark.parametrize(
    "html,expected",
    [
        ('<script>alert("x")</script>', "Unsupported HTML tag <script>"),
        ('<section onclick="alert(1)">Bad</section>', "Inline event handlers are not supported"),
        ('<img src="https://example.com/pixel.png">', "External or active URL is not supported"),
        ('<img src="/pixel.png">', "External or active URL is not supported"),
        (
            '<img srcset="data:image/png;base64,AAAA 1x, https://example.com/pixel.png 2x">',
            "srcset is not supported",
        ),
        ("<style>@import url('https://example.com/app.css');</style>", "CSS @import is not supported"),
        ("<style>.x{background:url(https://example.com/a.png)}</style>", "Remote, relative, or active CSS url()"),
        ("<style>.x{background:url('/a.png')}</style>", "Remote, relative, or active CSS url()"),
        ('<meta http-equiv="refresh" content="0; url=https://example.com">', "meta http-equiv"),
        ('<link rel="stylesheet" href="https://example.com/app.css">', "Only Google Fonts stylesheet/preconnect links"),
        ('<link rel="preconnect" href="https://example.com">', "Only Google Fonts stylesheet/preconnect links"),
        ('<link rel="preconnect" href="http://fonts.gstatic.com">', "Only Google Fonts stylesheet/preconnect links"),
        ('<a href="data:image/png;base64,AAAA">Bad</a>', "External or active URL is not supported"),
    ],
)
def test_html_canvas_rejects_unsupported_surfaces(html: str, expected: str):
    with pytest.raises(HtmlValidationError, match=expected):
        validate_html_canvas_document(html)


def test_motion_canvas_validates_frame_contract():
    result = validate_html_canvas_document(
        """
        <!doctype html>
        <html>
          <body>
            <main data-motion-canvas data-aspect-ratio="16:9">
              <section class="motion-frame" data-duration="5">Open</section>
              <section class="motion-frame" data-duration="7.5">Close</section>
            </main>
          </body>
        </html>
        """,
        require_motion=True,
    )

    assert result.frame_count == 2
    assert result.duration_seconds == 12.5


@pytest.mark.parametrize(
    "html,expected",
    [
        ("<main></main>", "exactly one element with data-motion-canvas"),
        ("<main data-motion-canvas><section>No frame</section></main>", "at least one .motion-frame"),
        (
            '<main data-motion-canvas><section class="motion-frame" data-duration="0">Bad</section></main>',
            "data-duration must be positive",
        ),
        (
            '<main data-motion-canvas><section class="motion-frame" data-duration="nan">Bad</section></main>',
            "data-duration must be positive",
        ),
    ],
)
def test_motion_canvas_rejects_invalid_contract(html: str, expected: str):
    with pytest.raises(HtmlValidationError, match=expected):
        validate_html_canvas_document(html, require_motion=True)
