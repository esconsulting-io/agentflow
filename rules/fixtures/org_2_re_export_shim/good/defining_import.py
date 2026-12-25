# path: agentflow_core/vision/analyzer.py
from agentflow_core.document_parsing.image_reader import ImageMetadata, get_image_mime_type


def mime_type(image: ImageMetadata, path: str) -> str:
    return get_image_mime_type(path) or image.format
