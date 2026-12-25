from io import BytesIO

from PIL import Image
import pytest

from agentflow_core.icons.images import prepare_icon


def test_uploaded_vector_preserves_transparency_and_aspect_without_serving_markup():
    png = prepare_icon(
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10">'
        b'<rect width="10" height="10" fill="#12492E"/></svg>'
    )
    with Image.open(BytesIO(png)) as result:
        assert result.format == "PNG"
        assert result.width == 512
        assert result.height == 256
        assert result.getpixel((100, 100)) == (18, 73, 46, 255)
        assert result.getpixel((400, 100))[3] == 0


@pytest.mark.parametrize(
    "body",
    [
        "<script>alert(1)</script>",
        '<image href="https://example.com/x.png"/>',
        '<use href="file:///etc/passwd"/>',
        '<rect width="10" height="10" fill="url(https://example.com/x)"/>',
        '<style>@import "https://example.com/x";</style>',
        '<rect onclick="alert(1)"/>',
        "<foreignObject/>",
        "<animate/>",
    ],
)
def test_unsafe_svg_never_produces_a_renderable_icon(body):
    with pytest.raises(ValueError):
        prepare_icon(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20">{body}</svg>'.encode())


def test_png_input_is_decoded_and_resized_and_jpeg_is_not_accepted_as_png():
    original = BytesIO()
    Image.new("RGBA", (1024, 512), (18, 73, 46, 200)).save(original, "PNG")
    with Image.open(BytesIO(prepare_icon(original.getvalue()))) as result:
        assert result.size == (512, 256)
        assert result.getpixel((0, 0))[3] == 200
    photo = BytesIO()
    Image.new("RGB", (32, 32)).save(photo, "JPEG")
    with pytest.raises(ValueError, match="readable"):
        prepare_icon(photo.getvalue())


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le"])
def test_document_entities_are_rejected_before_svg_parsing(encoding):
    document = (
        '<!DOCTYPE svg [<!ENTITY x "expanded">]>'
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><desc>&x;</desc></svg>'
    )
    with pytest.raises(ValueError, match="UTF-8|declarations"):
        prepare_icon(document.encode(encoding))
