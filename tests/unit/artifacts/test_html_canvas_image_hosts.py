"""HTML canvases load https images only from the configured image hosts."""

from pydantic import ValidationError
import pytest

from config.settings import Settings
from framework.artifacts import html_safety
from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from tests.fixtures.html_canvas_security import _HEAD, _motion, _probe

pytestmark = pytest.mark.unit

_HOST = "assets.next.synclyus.net"
_IMAGE = f"https://{_HOST}/brand/logo.png"
_SRC_VIOLATION = "External or active URL is not supported in src."
_HREF_VIOLATION = "External or active URL is not supported in href."
_CSS_VIOLATION = "Remote, relative, or active CSS url() values are not supported."


@pytest.fixture
def image_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(html_safety, "HTML_CANVAS_IMAGE_HOSTS", (_HOST,))


_ALLOWED = {
    "img_src": _probe(f'<img alt="logo" src="{_IMAGE}">'),
    "svg_image_href": _probe(f'<svg><image width="10" height="10" href="{_IMAGE}"/></svg>'),
    "css_background": _probe(f'<div style="background-image:url({_IMAGE})">x</div>'),
    "style_block_url": _HEAD.replace("</style>", f'.hero{{background:url("{_IMAGE}")}}</style>')
    + "<body><div class=hero>x</div></body></html>",
}

_REJECTED = {
    "other_host": (_probe('<img src="https://attacker.example/p.png">'), _SRC_VIOLATION),
    "suffix_host": (_probe(f'<img src="https://{_HOST}.attacker.example/p.png">'), _SRC_VIOLATION),
    "port": (_probe(f'<img src="https://{_HOST}:8443/p.png">'), _SRC_VIOLATION),
    "userinfo": (_probe(f'<img src="https://user@{_HOST}/p.png">'), _SRC_VIOLATION),
    "fragment_host_confusion": (_probe(f'<img src="https://attacker.example#@{_HOST}/">'), _SRC_VIOLATION),
    "backslash_host_confusion": (_probe(f'<img src="https://{_HOST}\\@attacker.example/">'), _SRC_VIOLATION),
    "embedded_tab": (_probe(f'<img src="https://{_HOST}/a&#9;b.png">'), _SRC_VIOLATION),
    "plain_http": (_probe(f'<img src="http://{_HOST}/p.png">'), _SRC_VIOLATION),
    "uppercase_scheme": (_probe(f'<img src="HTTPS://{_HOST}/p.png">'), _SRC_VIOLATION),
    "navigation_link": (_probe(f'<a href="{_IMAGE}">logo</a>'), _HREF_VIOLATION),
    "video_src": (_probe(f'<video src="https://{_HOST}/v.mp4"></video>'), _SRC_VIOLATION),
    "css_other_host": (_probe('<div style="background:url(https://attacker.example/p.png)">x</div>'), _CSS_VIOLATION),
}


@pytest.mark.usefixtures("image_host")
@pytest.mark.parametrize("motion", [False, True])
@pytest.mark.parametrize("sample", sorted(_ALLOWED))
def test_images_on_a_configured_host_are_accepted(sample: str, motion: bool) -> None:
    html = _motion(_ALLOWED[sample]) if motion else _ALLOWED[sample]

    canonical = validate_html_canvas_document(html, require_motion=motion).html

    assert _IMAGE in canonical


@pytest.mark.usefixtures("image_host")
@pytest.mark.parametrize("sample", sorted(_REJECTED))
def test_images_off_the_configured_hosts_are_rejected(sample: str) -> None:
    html, violation = _REJECTED[sample]

    with pytest.raises(HtmlValidationError) as rejected:
        validate_html_canvas_document(html)

    assert str(rejected.value) == violation


def test_without_configured_hosts_every_remote_image_is_rejected() -> None:
    assert html_safety.HTML_CANVAS_IMAGE_HOSTS == ()

    with pytest.raises(HtmlValidationError) as rejected:
        validate_html_canvas_document(_ALLOWED["img_src"])

    assert str(rejected.value) == _SRC_VIOLATION


def test_configured_hosts_parse_from_a_comma_separated_setting() -> None:
    configured = Settings(HTML_CANVAS_IMAGE_HOSTS=f"{_HOST},d2xr69rtbvndlb.cloudfront.net")  # type: ignore[call-arg]

    assert configured.HTML_CANVAS_IMAGE_HOSTS == (_HOST, "d2xr69rtbvndlb.cloudfront.net")


@pytest.mark.parametrize(
    "raw",
    [
        f"https://{_HOST}",
        f"{_HOST}/brand",
        f"{_HOST}:443",
        f"*.{_HOST}",
        "Assets.Example.com",
        f"{_HOST}, cdn.example.com",
        f"{_HOST},{_HOST}",
        "localhost",
    ],
)
def test_malformed_image_host_settings_fail_loudly(raw: str) -> None:
    with pytest.raises(ValidationError, match="HTML_CANVAS_IMAGE_HOSTS"):
        Settings(HTML_CANVAS_IMAGE_HOSTS=raw)  # type: ignore[call-arg]
