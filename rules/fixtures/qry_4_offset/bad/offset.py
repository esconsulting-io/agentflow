def page(query, offset: int, size: int):
    return query.limit(size).offset(offset)  # expect: QRY-4/offset


SQL = "SELECT * FROM a ORDER BY id LIMIT :limit OFFSET :offset"  # expect: QRY-4/offset


def built(n: int) -> str:
    return f"SELECT * FROM a LIMIT ${n} OFFSET ${n + 1}"  # expect: QRY-4/offset


LITERAL = "SELECT * FROM a ORDER BY id LIMIT 10 OFFSET 10"  # expect: QRY-4/offset
