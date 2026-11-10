from io import BytesIO

from PIL import Image
import pytest

from framework.services.slack_app_provisioning_service import prepare_slack_icon

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    "size,format", [((511, 511), "PNG"), ((512, 513), "PNG"), ((2001, 2001), "PNG"), ((512, 512), "GIF")]
)
def test_invalid_icon_never_becomes_a_slack_upload(size, format):
    image = BytesIO()
    Image.new("RGB", size).save(image, format)
    with pytest.raises(ValueError, match="square|static"):
        prepare_slack_icon(image.getvalue())


def test_corrupt_and_oversized_icons_are_rejected():
    with pytest.raises(ValueError, match="readable"):
        prepare_slack_icon(b"not an image")
    with pytest.raises(ValueError, match="5 MB"):
        prepare_slack_icon(b"x" * (5 * 1024 * 1024 + 1))


def test_phone_photo_orientation_matches_the_uploaded_icon_without_retaining_exif():
    image = Image.new("RGB", (512, 512), "red")
    image.paste("blue", (0, 256, 512, 512))
    metadata = Image.Exif()
    metadata[274] = 6
    original = BytesIO()
    image.save(original, "JPEG", exif=metadata)
    upload, _preview = prepare_slack_icon(original.getvalue())
    with Image.open(BytesIO(upload)) as result:
        assert result.getpixel((400, 256))[0] > 200
        assert result.getpixel((100, 256))[2] > 200
        assert not result.getexif()
