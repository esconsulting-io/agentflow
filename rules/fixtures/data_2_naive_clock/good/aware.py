from agentflow_core.utils.datetime_utils import as_utc_aware, utc_now_aware


def stamp(row, value):
    row.updated_at = utc_now_aware()
    row.seen_at = as_utc_aware(value)
