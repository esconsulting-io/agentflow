"""Lightweight source identity and collision policy shared by content registries."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ContentLayer = Literal["base", "framework", "bundled", "extension"]


@dataclass(frozen=True)
class ContentSource:
    layer: ContentLayer
    root: Path | None


class ContentCollisionError(ValueError):
    """Distinct additive extension sources cannot silently replace each other."""


def validate_extension_collision(kind: str, name: str, existing: ContentSource | None, incoming: ContentSource) -> None:
    if existing is not None and existing.layer == incoming.layer == "extension" and existing.root != incoming.root:
        raise ContentCollisionError(
            f"Duplicate extension {kind} {name!r}: {existing.root} and {incoming.root}. "
            "Use distinct canonical names; base/framework precedence is unchanged."
        )
