def first(query):
    return query.offset(0)


KEY = "SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY"
SQL = "SELECT * FROM a WHERE (created_at, id) < (:at, :id) ORDER BY created_at DESC, id DESC LIMIT :n"
FENCE = "SELECT * FROM (SELECT id FROM a ORDER BY id OFFSET 0) fenced"
