"""The supported conversation population shared by classification and analytics."""

TOPIC_POPULATION_SQL = """
    c.archived_at IS NULL AND c.owner_user_id IS NOT NULL AND c.scope_partition_key IS NULL
    AND c.origin_type IN ('user_chat', 'embedded_chat', 'slack_thread')
"""
