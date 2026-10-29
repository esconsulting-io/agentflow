"""Reject excessive parser work before untrusted HTML can stall a request."""

import pytest

from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document

pytestmark = pytest.mark.unit


@pytest.mark.timeout(2, func_only=True)
@pytest.mark.parametrize("depth", [127, 32_000])
def test_excessive_html_nesting_is_rejected_with_bounded_work(depth: int) -> None:
    # The implied html/body nodes count toward the 128-element limit. The
    # larger input remains below 512KB but used to spend seconds building a
    # quadratic-depth parser stack before the post-parse depth check ran.
    document = "<div>" * depth + "Content" + "</div>" * depth
    with pytest.raises(HtmlValidationError, match="^HTML nesting exceeds the 128-element limit\\.$"):
        validate_html_canvas_document(document)


def test_html_at_the_depth_limit_remains_accepted_and_stable() -> None:
    document = "<div>" * 126 + "Content" + "</div>" * 126
    canonical = validate_html_canvas_document(document).html
    assert validate_html_canvas_document(canonical).html == canonical


@pytest.mark.timeout(2, func_only=True)
@pytest.mark.parametrize("count", [257, 30_000])
def test_excessive_attributes_are_rejected_with_bounded_work(count: int) -> None:
    document = "<div " + " ".join(f"x{index}=x" for index in range(count)) + ">Content</div>"
    with pytest.raises(HtmlValidationError, match="^HTML elements may not exceed 256 attributes\\.$"):
        validate_html_canvas_document(document)


def test_html_at_the_attribute_limit_remains_accepted_and_stable() -> None:
    document = "<div " + " ".join(f"x{index}=x" for index in range(256)) + ">Content</div>"
    canonical = validate_html_canvas_document(document).html
    assert validate_html_canvas_document(canonical).html == canonical
