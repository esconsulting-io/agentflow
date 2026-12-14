"""Immutable PowerPoint derivative identities shared by writers and exact-key deletion."""

ASSET_VERSION = "slides-v2"
ASSET_SUFFIX = f".{ASSET_VERSION}.zip"


def slide_asset_original_key(key: str) -> str | None:
    if not key.endswith(ASSET_SUFFIX):
        return None
    original, _, checksum = key[: -len(ASSET_SUFFIX)].rpartition(".")
    if original and len(checksum) == 64 and all(character in "0123456789abcdef" for character in checksum):
        return original
    return None
