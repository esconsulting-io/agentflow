def load(cursor, table: str, user_id: str):
    cursor.execute(f"SELECT * FROM {table} WHERE user_id = '{user_id}'")  # expect: QRY-5/S608
    cursor.execute("SELECT * FROM t WHERE id = %s" % user_id)  # noqa: S608  # expect: QRY-5/S608
