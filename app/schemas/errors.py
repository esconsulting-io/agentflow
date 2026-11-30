"""HTTP error response with request correlation and optional retry timing."""

from app.api_errors import ApiErrorBody


class ApiErrorEnvelope(ApiErrorBody):
    """Retained import for the common HTTP error response."""
