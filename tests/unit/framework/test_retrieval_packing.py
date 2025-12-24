from framework.prompts.retrieval_packing import pack_retrieval_context


def test_pack_kb_only_context_includes_expected_tags_and_content():
    kb_results = {
        "total_results": 2,
        "results": [
            {
                "kb_name": "AcmeKB",
                "chunk": {"content": "KB fact about widgets", "source_file": "widgets.txt", "chunk_index": 0},
                "score": 0.9,
            },
            {
                "kb_name": "AcmeKB",
                "chunk": {"content": "More KB facts", "source_file": "widgets.txt", "chunk_index": 1},
                "score": 0.8,
            },
        ],
    }
    packed = pack_retrieval_context(user_message="Tell me about widgets", kb_results=kb_results)
    assert "<knowledge_base_context>" in packed.message
    assert "KB fact about widgets" in packed.message
    assert "<cite file=" in packed.message


def test_pack_combined_context_includes_combined_tag_and_uploaded_documents():
    kb_results = {
        "total_results": 1,
        "results": [
            {
                "kb_name": "AcmeKB",
                "chunk": {"content": "KB content here", "source_file": "doc.txt", "chunk_index": 0},
                "score": 0.9,
            }
        ],
    }
    file_contents = [
        {
            "metadata": {"file_id": "fileA", "original_name": "data.csv", "file_type": ".csv"},
            "content": {"text": "col1,col2\n1,2"},
        }
    ]
    packed = pack_retrieval_context(
        user_message="Cross-reference file and KB",
        kb_results=kb_results,
        file_contents=file_contents,
    )
    assert "<combined_context>" in packed.message
    assert "Uploaded Documents" in packed.message
    assert "data.csv" in packed.message
    assert "KB content here" in packed.message


def test_pack_files_only_includes_uploaded_documents_block():
    file_contents = [
        {
            "metadata": {"file_id": "file1", "original_name": "notes.txt", "file_type": ".txt"},
            "content": {"text": "hello world"},
        }
    ]
    packed = pack_retrieval_context(user_message="Use my file", file_contents=file_contents)
    assert "<uploaded_documents" in packed.message
    assert "notes.txt" in packed.message


