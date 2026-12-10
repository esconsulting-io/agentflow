"""Response fields kept for one release so old clients that page by ``offset`` keep working (ES-1039)."""

from typing import Annotated

from pydantic import Field

DeprecatedOffset = Annotated[
    int, Field(description="Deprecated: the offset this page starts at (0 when paged by cursor). Use next_cursor.")
]
DeprecatedNextOffset = Annotated[
    int | None, Field(description="Deprecated: the next offset when paging by offset, else null. Use next_cursor.")
]
