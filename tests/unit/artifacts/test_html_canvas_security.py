"""The complete static/motion sandbox corpus belongs to the pure HTML validator."""

import pytest

from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from tests.fixtures.html_canvas_security import _REJECTED, _motion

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
