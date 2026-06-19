"""GraphQL query and mutation documents for the Slack tools.

Kept separate so ``slack_tools.py`` reads as tool definitions + orchestration,
not as a wall of GraphQL strings.
"""

SLACK_CHANNELS_QUERY = """
query SlackConversations($includeDirectMessages: Boolean, $integrationUuid: ID) {
  slackConversations(includeDirectMessages: $includeDirectMessages, integrationUuid: $integrationUuid) {
    id
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
    name
    is_private
    conversation_type
    dm_user_id
    is_member
  }
}
"""

SLACK_USERS_QUERY = """
query SlackUsers($query: String, $limit: Int, $integrationUuid: ID) {
  slackUsers(query: $query, limit: $limit, integrationUuid: $integrationUuid) {
    id
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
    name
    display_name
    real_name
    email
    is_bot
    is_deleted
  }
}
"""

SLACK_CHANNEL_HISTORY_QUERY = """
query SlackChannelHistory(
  $channel: String!
  $limit: Int
  $cursor: String
  $oldest: String
  $latest: String
  $integrationUuid: ID
) {
  slackChannelHistory(
    channel: $channel
    integrationUuid: $integrationUuid
    limit: $limit
    cursor: $cursor
    oldest: $oldest
    latest: $latest
  ) {
    conversation_id
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
    thread_ts
    has_more
    next_cursor
    messages {
      ts
      thread_ts
      text
      user
      subtype
      bot_id
      parent_user_id
      reply_count
      latest_reply
      files
      attachments
      reactions
    }
  }
}
"""

SLACK_THREAD_REPLIES_QUERY = """
query SlackThreadReplies(
  $channel: String!
  $thread_ts: String!
  $limit: Int
  $cursor: String
  $oldest: String
  $latest: String
  $integrationUuid: ID
) {
  slackThreadReplies(
    channel: $channel
    thread_ts: $thread_ts
    integrationUuid: $integrationUuid
    limit: $limit
    cursor: $cursor
    oldest: $oldest
    latest: $latest
  ) {
    conversation_id
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
    thread_ts
    has_more
    next_cursor
    messages {
      ts
      thread_ts
      text
      user
      subtype
      bot_id
      parent_user_id
      reply_count
      latest_reply
      files
      attachments
      reactions
    }
  }
}
"""

POST_NOTE_TO_SLACK_MUTATION = """
mutation PostNoteToSlack($input: PostNoteToSlackInput!) {
  postNoteToSlack(input: $input) {
    note {
      uuid
      name
    }
  }
}
"""

SEND_SLACK_MESSAGE_MUTATION = """
mutation SendSlackMessage($input: SendSlackMessageInput!) {
  sendSlackMessage(input: $input) {
    ok
    ts
    channel
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
    user
    thread_ts
    scheduled
    scheduled_message_id
    scheduledAt
    error
  }
}
"""

SLACK_ADD_REACTION_MUTATION = """
mutation SlackAddReaction($input: SlackAddReactionInput!) {
  slackAddReaction(input: $input) {
    ok
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
    error
  }
}
"""

SLACK_UPLOAD_FILE_MUTATION = """
mutation SlackUploadFile($input: SlackUploadFileInput!) {
  slackUploadFile(input: $input) {
    ok
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
    file {
      id
      name
      permalink
    }
    error
  }
}
"""

SLACK_SEARCH_MESSAGES_QUERY = """
query SlackSearchMessages(
  $query: String!
  $count: Int
  $cursor: String
  $sort: String
  $sortDir: String
  $integrationUuid: ID
) {
  slackSearchMessages(
    query: $query
    count: $count
    cursor: $cursor
    sort: $sort
    sortDir: $sortDir
    integrationUuid: $integrationUuid
  ) {
    total
    messages {
      ts
      text
      user
      integrationUuid
      teamId
      workspaceName
      workspaceDomain
      channelId
      channelName
      permalink
    }
    next_cursor
  }
}
"""
