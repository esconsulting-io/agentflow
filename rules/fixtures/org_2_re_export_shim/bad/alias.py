# path: agentflow_core/vision/shim.py
from agentflow_core.document_parsing.image_reader import ImageMetadata as ImageMetadata  # expect: ORG-2/re-export-shim
import agentflow_core.image_formats as types


def describe(image: ImageMetadata) -> str:
    return f"{image} up to {types.MAX_IMAGE_DIMENSION}"
