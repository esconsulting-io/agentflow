"""The complete static/motion sandbox corpus belongs to the pure HTML validator."""

import pytest

from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from tests.fixtures.html_canvas_security import _ACCEPTED_CONTROLS, _REJECTED, _motion

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("tool_name", ["create_html_canvas", "create_motion_html_canvas"])
@pytest.mark.parametrize("probe", sorted(_REJECTED))
def test_untrusted_canvas_security_probe_is_rejected(probe: str, tool_name: str) -> None:
    html, violation = _REJECTED[probe]
    motion = tool_name == "create_motion_html_canvas"
    supplied = _motion(html) if motion else html
    with pytest.raises(HtmlValidationError) as rejected:
        validate_html_canvas_document(supplied, require_motion=motion)
    assert str(rejected.value) == violation


@pytest.mark.parametrize("tool_name", ["create_html_canvas", "create_motion_html_canvas"])
@pytest.mark.parametrize("sample", sorted(_ACCEPTED_CONTROLS))
def test_script_free_controls_are_accepted_and_kept(sample: str, tool_name: str) -> None:
    motion = tool_name == "create_motion_html_canvas"
    html = _motion(_ACCEPTED_CONTROLS[sample]) if motion else _ACCEPTED_CONTROLS[sample]

    canonical = validate_html_canvas_document(html, require_motion=motion).html

    assert validate_html_canvas_document(canonical, require_motion=motion).html == canonical
    for control in ("<input ", "<select ", "<label "):
        assert html.count(control) == canonical.count(control)
