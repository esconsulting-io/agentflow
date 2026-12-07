_COLUMNS = {"name": "name", "created": "created_at"}


def order(cursor, key: str):
    column = _COLUMNS[key]
    cursor.execute(f"SELECT id FROM agents ORDER BY {column}")  # noqa: S608  # QRY-5: column comes from the fixed _COLUMNS map  # expect: QRY-5/S608-waived
