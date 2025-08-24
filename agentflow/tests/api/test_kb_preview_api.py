import io
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient  # type: ignore

from agentflow.main import app  # FastAPI app


client = TestClient(app)


def _zip_bytes(name: str, content: str) -> bytes:
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, content)
    mem.seek(0)
    return mem.getvalue()


def test_preview_with_plain_files():
    files = [
        ('files', ('doc1.txt', b"Hello world\nThis is a test document.", 'text/plain')),
        ('files', ('doc2.md', b"# Title\n\nSome content here.", 'text/markdown')),
    ]
    data = {
        'chunk_size': '500',
        'chunk_overlap': '50',
        'chunking_strategy': 'recursive',
    }
    resp = client.post('/knowledge-bases/preview', files=files, data=data)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert 'preview' in body
    assert 'files' in body['preview']
    assert isinstance(body['preview']['files'], list)
    assert 'suggestions' in body


def test_preview_with_zip():
    zbytes = _zip_bytes('nested/doc3.txt', 'Some text in a nested folder')
    files = [
        ('files', ('archive.zip', zbytes, 'application/zip')),
    ]
    resp = client.post('/knowledge-bases/preview', files=files)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert 'preview' in body
    assert 'files' in body['preview'] and isinstance(body['preview']['files'], list)

