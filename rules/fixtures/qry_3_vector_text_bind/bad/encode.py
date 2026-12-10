def to_literal(vector):
    return "[" + ",".join(str(float(x)) for x in vector) + "]"  # expect: QRY-3/vector-text-bind


INSERT = "INSERT INTO kb_documents (id, embedding) VALUES ($1, $2::vector)"  # expect: QRY-3/vector-text-bind

RECALL = """
SELECT id
FROM memories
ORDER BY content_embedding <=> CAST(:query_embedding AS vector)  # expect: QRY-3/vector-text-bind
"""


def probe(binds, vector):
    return f"embedding <=> {binds.bind(vector)}::vector"  # expect: QRY-3/vector-text-bind
