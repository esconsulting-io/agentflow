import hashlib
from types import SimpleNamespace

import pytest

from framework.tools.sandbox import module_source

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_module_source_cache() -> None:
    module_source._MODULE_SOURCE_CACHE.clear()


@pytest.mark.asyncio
async def test_module_source_requires_canonical_metadata() -> None:
    with pytest.raises(RuntimeError, match="module_s3_key"):
        await module_source.load_module_source(
            {
                "toolkit_s3_key": "legacy/module.ts",
                "toolkit_sha256": "legacy-sha",
            }
        )

    with pytest.raises(RuntimeError, match="module_sha256"):
        await module_source.load_module_source({"module_s3_key": "modules/acme/module.ts"})


@pytest.mark.asyncio
async def test_module_source_uses_canonical_metadata_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    downloads: list[str] = []

    async def _download_file(s3_key: str, *, return_content: bool) -> bytes:
        assert return_content is True
        downloads.append(s3_key)
        return b"export function customer_echo() {}"

    monkeypatch.setattr(module_source, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(
        module_source,
        "get_s3_service",
        lambda tenant_id: SimpleNamespace(download_file=_download_file) if tenant_id == "tenant-a" else None,
    )
    metadata = {
        "module_s3_key": "modules/acme/module.ts",
        "module_sha256": hashlib.sha256(b"export function customer_echo() {}").hexdigest(),
    }

    first = await module_source.load_module_source(metadata)
    second = await module_source.load_module_source(metadata)

    assert first == second == "export function customer_echo() {}"
    assert downloads == ["modules/acme/module.ts"]
