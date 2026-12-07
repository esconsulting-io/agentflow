class SaveFailed(Exception):
    pass


def save(row) -> None:
    try:
        row.save()
    except OSError as exc:
        raise SaveFailed(f"could not save row {row.id}") from exc
