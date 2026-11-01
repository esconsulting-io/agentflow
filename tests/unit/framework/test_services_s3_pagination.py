"""Regression tests for S3Service pagination + batch-delete behavior.

The previous implementation called ``list_objects_v2`` with a hard-coded
``MaxKeys=1000`` and looped a per-key ``delete_object`` for KB cleanup. That
silently truncated KB enumerations and produced N round-trips per delete.
These tests pin the new behavior: full pagination via the boto3 paginator
and batched ``delete_objects`` calls.
"""

from datetime import datetime, timezone
from pathlib import Path
import tempfile

import pytest

from framework.services import s3_service as module

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _fake_object(key: str) -> dict:
    return {
        "Key": key,
        "Size": 1,
        "LastModified": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "ETag": '"deadbeef"',
    }


class _FakePaginator:
    """Mimics the slice of boto3's paginator surface S3Service uses."""

    def __init__(self, pages: list[list[dict]]):
        self._pages = pages
        self.calls: list[dict] = []

    def paginate(self, **kwargs):
        self.calls.append(kwargs)
        max_items = (kwargs.get("PaginationConfig") or {}).get("MaxItems")
        emitted = 0
        for page in self._pages:
            if max_items is None:
                yield {"Contents": list(page)}
                continue
            remaining = max_items - emitted
            if remaining <= 0:
                return
            slice_ = list(page[:remaining])
            emitted += len(slice_)
            yield {"Contents": slice_}


class _FakeS3Client:
    def __init__(self, pages: list[list[dict]]):
        self._paginator = _FakePaginator(pages)
        self.delete_objects_calls: list[dict] = []
        self._delete_response: dict = {}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self._paginator

    def head_bucket(self, **_kwargs):
        return {}

    def delete_objects(self, **kwargs):
        self.delete_objects_calls.append(kwargs)
        return self._delete_response


def _build_service(monkeypatch, fake: _FakeS3Client) -> module.S3Service:
    def _client_factory(*_args, **_kwargs):
        return fake

    monkeypatch.setattr(module.boto3, "client", _client_factory)
    return module.S3Service("acme")


async def test_list_files_paginates_past_one_thousand_keys(monkeypatch):
    """`list_files()` must walk all pages, not silently truncate at 1000."""
    page_one = [_fake_object(f"k{i}") for i in range(1000)]
    page_two = [_fake_object(f"k{i}") for i in range(1000, 1500)]
    fake = _FakeS3Client([page_one, page_two])
    service = _build_service(monkeypatch, fake)

    files = await service.list_files(prefix="knowledge_bases/foo/")

    assert len(files) == 1500
    assert files[0]["key"] == "k0"
    assert files[-1]["key"] == "k1499"
    assert fake._paginator.calls == [{"Bucket": service.bucket_name, "Prefix": "knowledge_bases/foo/"}]


async def test_download_file_uses_one_owned_temp_file_and_cleans_failed_download(monkeypatch, tmp_path):
    original_mkstemp = tempfile.mkstemp
    created_paths: list[Path] = []

    def _mkstemp(*, prefix: str, suffix: str):
        fd, path = original_mkstemp(prefix=prefix, suffix=suffix, dir=tmp_path)
        created_paths.append(Path(path))
        return fd, path

    class _Client:
        def __init__(self, should_fail: bool):
            self.should_fail = should_fail

        def download_file(self, _bucket: str, _key: str, path: str):
            if self.should_fail:
                raise RuntimeError("download failed")
            Path(path).write_bytes(b"content")

    monkeypatch.setattr(tempfile, "mkstemp", _mkstemp)
    service = module.S3Service("acme")
    success_client = _Client(should_fail=False)
    monkeypatch.setattr(service, "_get_s3_client", lambda: success_client)

    path = Path(await service.download_file("attachments/report.txt"))
    assert path.parent == tmp_path
    assert path.read_bytes() == b"content"
    path.unlink()

    failure_client = _Client(should_fail=True)
    monkeypatch.setattr(service, "_get_s3_client", lambda: failure_client)
    with pytest.raises(RuntimeError, match="download failed"):
        await service.download_file("attachments/report.txt")
    assert created_paths[-1].exists() is False


async def test_list_files_respects_explicit_max_keys_across_pages(monkeypatch):
    """An explicit `max_keys` caps total items via PaginationConfig.MaxItems."""
    page_one = [_fake_object(f"k{i}") for i in range(1000)]
    page_two = [_fake_object(f"k{i}") for i in range(1000, 1200)]
    fake = _FakeS3Client([page_one, page_two])
    service = _build_service(monkeypatch, fake)

    files = await service.list_files(prefix="attachments/", max_keys=1100)

    assert len(files) == 1100
    assert fake._paginator.calls == [
        {
            "Bucket": service.bucket_name,
            "Prefix": "attachments/",
            "PaginationConfig": {"MaxItems": 1100},
        }
    ]


async def test_delete_kb_files_uses_batch_delete_objects(monkeypatch):
    """`delete_kb_files()` must call delete_objects in 1000-key batches."""
    keys_total = 1500
    page_one = [_fake_object(f"knowledge_bases/kb1/{i}") for i in range(1000)]
    page_two = [_fake_object(f"knowledge_bases/kb1/{i}") for i in range(1000, keys_total)]
    fake = _FakeS3Client([page_one, page_two])
    service = _build_service(monkeypatch, fake)

    deleted = await service.delete_kb_files("kb1")

    assert deleted == keys_total
    assert len(fake.delete_objects_calls) == 2

    first_batch = fake.delete_objects_calls[0]
    assert first_batch["Bucket"] == service.bucket_name
    assert first_batch["Delete"]["Quiet"] is True
    assert len(first_batch["Delete"]["Objects"]) == 1000
    assert first_batch["Delete"]["Objects"][0] == {"Key": "knowledge_bases/kb1/0"}

    second_batch = fake.delete_objects_calls[1]
    assert len(second_batch["Delete"]["Objects"]) == 500
    assert second_batch["Delete"]["Objects"][-1] == {"Key": f"knowledge_bases/kb1/{keys_total - 1}"}


async def test_delete_kb_files_subtracts_reported_errors_from_count(monkeypatch):
    """Errors reported by delete_objects should not be counted as deleted."""
    fake = _FakeS3Client([[_fake_object(f"knowledge_bases/kb2/{i}") for i in range(3)]])
    fake._delete_response = {"Errors": [{"Key": "knowledge_bases/kb2/1", "Code": "AccessDenied", "Message": "nope"}]}
    service = _build_service(monkeypatch, fake)

    deleted = await service.delete_kb_files("kb2")

    assert deleted == 2
    assert len(fake.delete_objects_calls) == 1


async def test_delete_kb_files_no_op_when_empty(monkeypatch):
    """No keys returned must short-circuit before calling delete_objects."""
    fake = _FakeS3Client([[]])
    service = _build_service(monkeypatch, fake)

    deleted = await service.delete_kb_files("empty-kb")

    assert deleted == 0
    assert fake.delete_objects_calls == []


@pytest.mark.parametrize("source_count", [1, 1001])
async def test_partial_kb_delete_removes_only_selected_decks_and_their_checksum_archives(monkeypatch, source_count):
    """Retiring/replacing one deck must not leave its rendered PDF archive behind."""
    from framework.knowledge.sources.slide_deck import asset_key

    originals = [f"knowledge_bases/kb-slides/{index}.pptx" for index in range(source_count)]
    archives = [asset_key(key, checksum * 64) for key in originals for checksum in ("a", "b")]
    late_archive = asset_key(originals[0], "c" * 64)
    keep = "knowledge_bases/kb-slides/keep.pptx"
    untouched = [
        keep,
        asset_key(keep, "a" * 64),
        originals[0] + ".bad.slides-v2.zip",
        originals[0] + ".notes.txt",
    ]
    objects = [_fake_object(key) for key in [*originals, *archives, *untouched]]
    fake = _FakeS3Client([objects[start : start + 1000] for start in range(0, len(objects), 1000)])
    original_delete = fake.delete_objects

    def finish_renderer_during_source_deletion(**kwargs):
        # It finishes after cleanup starts but before the original DELETE
        # completes; listing archives first would miss this published version.
        if any(item["Key"] == originals[0] for item in kwargs["Delete"]["Objects"]):
            fake._paginator._pages.append([_fake_object(late_archive)])
        return original_delete(**kwargs)

    monkeypatch.setattr(fake, "delete_objects", finish_renderer_during_source_deletion)
    service = _build_service(monkeypatch, fake)

    deleted = await service.delete_kb_files("kb-slides", s3_keys=originals)

    dispatched = [item["Key"] for call in fake.delete_objects_calls for item in call["Delete"]["Objects"]]
    assert set(dispatched) == set(originals + archives + [late_archive])
    assert len(dispatched) == deleted == source_count * 3 + 1
    assert set(dispatched).isdisjoint(untouched)
    # Enumerate the KB once, not one LIST per requested deck; DELETE stays batched.
    assert fake._paginator.calls == [{"Bucket": service.bucket_name, "Prefix": "knowledge_bases/kb-slides"}]
    assert len(fake.delete_objects_calls) == (source_count + 999) // 1000 + (source_count * 2 + 1000) // 1000
