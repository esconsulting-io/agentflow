from uuid import UUID

from framework.teams.events import normalize_teams_channel_message


def test_channel_reply_uses_opening_thread_identity_without_requiring_another_mention():
    tenant_id = UUID("c4f614d5-ffde-4db9-b695-52fd37bc5305")
    bot_id = "28:dev-next-bot"
    channel_id = "19:dev-next-channel@thread.tacv2"
    activity = {
        "type": "message",
        "channelId": "msteams",
        "id": "100",
        "from": {"id": "29:justin", "aadObjectId": "f4b614d5-ffde-4db9-b695-52fd37bc5305"},
        "recipient": {"id": bot_id},
        "channelData": {"tenant": {"id": str(tenant_id)}, "team": {"id": "team"}, "channel": {"id": channel_id}},
        "conversation": {"id": f"{channel_id};messageid=100"},
        "text": "<at>AgentFlow</at> Remember teal and otter.",
        "entities": [{"type": "mention", "mentioned": {"id": bot_id}, "text": "<at>AgentFlow</at>"}],
    }
    start = normalize_teams_channel_message(activity, tenant_id=tenant_id, bot_account_id=bot_id)
    reply = normalize_teams_channel_message(
        {**activity, "id": "102", "replyToId": "101", "text": "What should you remember?", "entities": []},
        tenant_id=tenant_id,
        bot_account_id=bot_id,
    )
    assert start is not None and reply is not None
    assert start.text == "Remember teal and otter."
    assert start.should_route(has_thread_binding=False, thread_replies_enabled=False)
    assert reply.thread_key == start.thread_key
    assert reply.activity_id == "102"
    assert reply.should_route(has_thread_binding=True, thread_replies_enabled=True)
    assert not reply.should_route(has_thread_binding=False, thread_replies_enabled=True)
    assert not reply.should_route(has_thread_binding=True, thread_replies_enabled=False)
    assert normalize_teams_channel_message(activity, tenant_id=UUID(int=1), bot_account_id=bot_id) is None

    other_bot = "28:other-bot"
    assert normalize_teams_channel_message(activity, tenant_id=tenant_id, bot_account_id=other_bot) is None
    other_delivery = normalize_teams_channel_message(
        {**activity, "recipient": {"id": other_bot}}, tenant_id=tenant_id, bot_account_id=other_bot
    )
    assert other_delivery is not None
    assert other_delivery.thread_key != start.thread_key
    assert not other_delivery.should_route(has_thread_binding=True, thread_replies_enabled=True)
