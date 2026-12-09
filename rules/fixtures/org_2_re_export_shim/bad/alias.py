# path: framework/vision/shim.py
from framework.document_parsing.image_reader import ImageMetadata as ImageMetadata  # expect: ORG-2/re-export-shim
import framework.vision.types as types


def describe(image: ImageMetadata) -> str:
    return f"{image} up to {types.MAX_IMAGE_DIMENSION}"
