INSERT = "INSERT INTO kb_documents (id, embedding) VALUES ($1, $2::float4[]::vector)"

RECALL = """
SELECT id
FROM memories
ORDER BY content_embedding <=> CAST(CAST(:query_embedding AS real[]) AS vector)
"""

STORED = "SELECT embedding::float4[] FROM kb_documents WHERE embedding::vector IS NOT NULL"


def probe(binds, vector):
    return f"embedding <=> {binds.bind(vector)}::float4[]::vector"


def label(values):
    return "[" + ", ".join(str(value) for value in values) + "]"
