from agentflow_core.oauth.flow_states import consume_flow_state, new_flow_state

NOTE = "oauth_flow_states is described here, but no query runs"


async def finish(session, state, now):
    session.add(new_flow_state(kind="connection", state=state, expires_at=now, created_at=now))
    return await consume_flow_state(session, kind="connection", state=state, now=now)
