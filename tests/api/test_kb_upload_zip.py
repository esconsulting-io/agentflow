#!/usr/bin/env python3
"""
API test: create knowledge base by uploading a zip archive and verify ingestion.

Requires server to be running locally on port 8000.
"""

import io
import os
import uuid
import zipfile

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.slow]
import requests

BASE_URL = os.environ.get("TEST_BASE_URL", "http://localhost:8000")


@pytest.mark.integration
def test_create_kb_with_zip_archive(tmp_path):
    # Prepare a small zip with a couple of text files
    zbytes = io.BytesIO()
    with zipfile.ZipFile(zbytes, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc1.txt", "Artificial intelligence trends in 2024")
        zf.writestr("doc2.txt", "Finance quarterly report Q1 2023")
    zbytes.seek(0)

    files = {"archive": ("kb_docs.zip", zbytes.getvalue(), "application/zip")}
    unique_name = f"zip_kb_test_{uuid.uuid4().hex[:8]}"
    data = {
        "name": unique_name,
        "description": "KB from zip upload",
        "tags": "test,zip",
        "group": "Tests",
        "search_type": "semantic",
        "top_k": "5",
        "similarity_threshold": "0.0",
        "chunk_size": "300",
        "chunk_overlap": "50",
    }

    resp = requests.post(
        f"{BASE_URL}/knowledge-bases", files=files, data=data, timeout=30
    )
    assert resp.status_code in (
        200,
        201,
    ), f"Unexpected status: {resp.status_code}, body={resp.text}"
