"""Canonical GraphQL query and mutation documents for Slack.

Kept separate so ``slack_tools.py`` reads as tool definitions + orchestration,
not as a wall of GraphQL strings. The read queries are also the single source
for ``framework/services/slack_context_service.py`` — do not fork them.
"""

# Syncly API exposes only includeDirectMessages on slackConversations
# (/Syncly/api/src/gql/definitions/slack.ts). The resolver scopes results via
# the authenticated user's Slack integration; integrationUuid is not a client
# argument and must not be sent from AgentFlow.
SLACK_CHANNELS_QUERY = """
query SlackConversations($includeDirectMessages: Boolean) {
  slackConversations(includeDirectMessages: $includeDirectMessages) {
    id
    name
    is_private
    conversation_type
    dm_user_id
    is_member
  }
}
"""

SLACK_USERS_QUERY = """
query SlackUsers($query: String, $limit: Int, $userIds: [String!]) {
  slackUsers(query: $query, limit: $limit, userIds: $userIds) {
    id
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
  $inclusive: Boolean
) {
  slackChannelHistory(
    channel: $channel
    limit: $limit
    cursor: $cursor
    oldest: $oldest
    latest: $latest
    inclusive: $inclusive
  ) {
    conversation_id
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
) {
  slackThreadReplies(
    channel: $channel
    thread_ts: $thread_ts
    limit: $limit
    cursor: $cursor
    oldest: $oldest
    latest: $latest
  ) {
    conversation_id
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
    error
  }
}
"""

SLACK_UPLOAD_FILE_MUTATION = """
mutation SlackUploadFile($input: SlackUploadFileInput!) {
  slackUploadFile(input: $input) {
    ok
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
) {
  slackSearchMessages(
    query: $query
    count: $count
    cursor: $cursor
    sort: $sort
    sortDir: $sortDir
  ) {
    total
    messages {
      ts
      text
      user
      channelId
      channelName
      permalink
    }
    next_cursor
  }
}
"""
