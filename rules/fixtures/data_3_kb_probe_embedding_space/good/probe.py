def probe(column, ph, space):
    return f"SELECT id FROM kb_documents WHERE embedding_model = {space} ORDER BY {column} <=> {ph} LIMIT 10"


MEMORIES = "SELECT id FROM memories ORDER BY content_embedding <=> $1 LIMIT 5"
KEYWORD = "SELECT id FROM kb_documents WHERE content_tsvector @@ $1"
