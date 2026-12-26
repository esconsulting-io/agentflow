import {
  createConversationApiV1ConversationsPost, getConversationApiV1ConversationsConversationIdGet,
  listAgentsApiV1AgentsGet, listConversationArtifactsApiV1ConversationsConversationIdArtifactsGet,
  streamChatWithAgentApiV1AgentsAgentIdChatPost,
} from '@es-agentflow/sdk';
import { parseAgent } from "./responses/agents.ts";
import { parseArtifact } from "./responses/artifacts.ts";
import { parseConversationCreateResponse, parseConversationMetadata } from "./responses/conversations.ts";
import { parseEvent } from "./responses/events.ts";
import type { coreSession } from './core-session.ts';

type RequestOptions = ReturnType<typeof coreSession>;
type Origin = { origin_type: 'user_chat'; origin_metadata: Record<string, unknown> };

export async function authoringAgents(request: RequestOptions) {
  const { data } = await listAgentsApiV1AgentsGet(request());
  return data.map(row => parseAgent(row));
}

export async function authoringConversation(request: RequestOptions, agentId: string, id: string | null, origin: Origin) {
  if (id !== null) {
    const { data } = await getConversationApiV1ConversationsConversationIdGet({...request(), path: {conversation_id:id}});
    return parseConversationMetadata(data);
  }
  const { data } = await createConversationApiV1ConversationsPost({...request(), body:{agent_id:agentId,...origin}});
  return parseConversationCreateResponse(data).conversation;
}

export async function* authoringEvents(request: RequestOptions, agentId: string, conversationId: string | null, text: string, messageId: string, origin: Origin, model?: import("@es-agentflow/sdk").BaseAgentRequest["model"]) {
  const options = request({stream:true});
  const connection = new AbortController();
  try {
    const events = streamChatWithAgentApiV1AgentsAgentIdChatPost({
      ...options, path: { agent_id: agentId }, signal: AbortSignal.any([options.signal, connection.signal]),
      sseMaxRetryAttempts: 1,
      body: { ...origin, model, message: text, message_id: messageId, conversation_id: conversationId, stream: true, verbose: false },
    });
    for await (const raw of events) yield parseEvent(raw);
  } finally {
    connection.abort();
  }
}

export async function authoringArtifacts(request: RequestOptions, conversationId: string) {
  const { data } = await listConversationArtifactsApiV1ConversationsConversationIdArtifactsGet({...request(),path:{conversation_id:conversationId}});
  return data.map(row => parseArtifact(row));
}
