def probe(column, ph):
    return f"SELECT id FROM kb_documents WHERE kb_id = $1 ORDER BY {column} <=> {ph} LIMIT 10"  # expect: DATA-3/kb-probe-embedding-space


PLAIN = "SELECT id FROM kb_documents ORDER BY embedding <=> $1 LIMIT 5"  # expect: DATA-3/kb-probe-embedding-space
