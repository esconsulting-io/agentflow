INSERT = "INSERT INTO kb_documents (id, kb_id, content, embedding, embedding_model) VALUES ($1, $2, $3, $4, $5)"

SELECT = "SELECT id FROM kb_documents WHERE kb_id = $1"
