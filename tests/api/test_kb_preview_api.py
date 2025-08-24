import io
import zipfile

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
    # New enriched payload (backward compatible)
    assert 'supported_strategies' in body['preview']
    assert isinstance(body['preview']['supported_strategies'], list)
    assert 'metrics' in body['preview']
    assert 'total_files_sampled' in body['preview']['metrics']
    assert 'total_sampled_chunks' in body['preview']['metrics']
    # Per-file metrics present
    if body['preview']['files']:
        f0 = body['preview']['files'][0]
        assert 'metrics' in f0
        assert 'sampled_chunks' in f0['metrics']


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
    # Supported strategies present
    assert 'supported_strategies' in body['preview']


def test_create_kb_invalid_metadata_json_returns_400():
    files = [
        ('files', ('doc.txt', b"hello world", 'text/plain')),
    ]
    data = {
        'name': 'kb_invalid_meta',
        'description': 'test',
        'user_metadata': '{"a":',  # invalid JSON
    }
    resp = client.post('/knowledge-bases', files=files, data=data)
    assert resp.status_code == 400
    assert 'Invalid metadata' in resp.text or 'Invalid metadata JSON' in resp.text


def test_create_kb_invalid_user_metadata_type_returns_400():
    files = [
        ('files', ('doc.txt', b"hello world", 'text/plain')),
    ]
    data = {
        'name': 'kb_invalid_user_meta_type',
        'description': 'test',
        'user_metadata': '[]',  # wrong type
    }
    resp = client.post('/knowledge-bases', files=files, data=data)
    assert resp.status_code == 400
    assert 'user_metadata must be a JSON object' in resp.text


def test_create_kb_invalid_per_file_metadata_type_returns_400():
    files = [
        ('files', ('doc.txt', b"hello world", 'text/plain')),
    ]
    data = {
        'name': 'kb_invalid_per_file_meta_type',
        'description': 'test',
        'per_file_metadata': '[]',  # wrong type
    }
    resp = client.post('/knowledge-bases', files=files, data=data)
    assert resp.status_code == 400
    assert 'per_file_metadata must be a JSON object' in resp.text


def test_create_kb_invalid_multi_vector_fields_type_returns_400():
    files = [
        ('files', ('doc.txt', b"hello world", 'text/plain')),
    ]
    data = {
        'name': 'kb_invalid_mv_fields',
        'description': 'test',
        'enable_multi_vector': 'true',
        'multi_vector_fields': '{"title":1}',  # wrong type
    }
    resp = client.post('/knowledge-bases', files=files, data=data)
    assert resp.status_code == 400
    assert 'multi_vector_fields must be a JSON array of strings' in resp.text

