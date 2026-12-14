"""Storage cleanup errors shared by the S3 client and write tracking."""


class S3PurgeIncomplete(RuntimeError):
    """The SDK call finished but retained object revisions or multipart data remain."""
