import { chatEvents } from "../sse";
import { delivery, type Delivery } from "../delivery";
// Generated from responses declaring both JSON and text/event-stream.
import { client as defaultClient } from "./client.gen";
import { formDataBodySerializer } from "./client";
import type { Options } from "./sdk.gen";
import type * as Types from "./types.gen";

export async function* streamChatWithAgentApiV1AgentsAgentIdChatPost(options: Options<Types.ChatWithAgentApiV1AgentsAgentIdChatPostData> & { body: Delivery<true> }): AsyncGenerator<Types.RunStreamEvent> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  headers.set("Content-Type", "application/json");
  try {
    const { stream } = await (options.client ?? defaultClient).sse.post<{200: Types.RunStreamEvent}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: "/api/v1/agents/{agent_id}/chat", security: [{"scheme":"bearer","type":"http"}],
      headers, signal, sseMaxRetryAttempts: 1,
    });
    yield* chatEvents(stream, signal);
  } finally {
    controller.abort();
  }
}

export async function* streamRunSubAgentApiV1AgentsAgentIdSubAgentsSubAgentIdRunPost(options: Options<Types.RunSubAgentApiV1AgentsAgentIdSubAgentsSubAgentIdRunPostData> & { body: Delivery<true> }): AsyncGenerator<Types.RunStreamEvent> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  headers.set("Content-Type", "application/json");
  try {
    const { stream } = await (options.client ?? defaultClient).sse.post<{200: Types.RunStreamEvent}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: "/api/v1/agents/{agent_id}/sub-agents/{sub_agent_id}/run", security: [{"scheme":"bearer","type":"http"}],
      headers, signal, sseMaxRetryAttempts: 1,
    });
    yield* stream;
  } finally {
    controller.abort();
  }
}

export async function* streamRunToolApiV1AgentsAgentIdToolsToolIdRunPost(options: Options<Types.RunToolApiV1AgentsAgentIdToolsToolIdRunPostData> & { body: Delivery<true> }): AsyncGenerator<Types.RunStreamEvent> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  headers.set("Content-Type", "application/json");
  try {
    const { stream } = await (options.client ?? defaultClient).sse.post<{200: Types.RunStreamEvent}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: "/api/v1/agents/{agent_id}/tools/{tool_id}/run", security: [{"scheme":"bearer","type":"http"}],
      headers, signal, sseMaxRetryAttempts: 1,
    });
    yield* stream;
  } finally {
    controller.abort();
  }
}

export async function* streamStartConversationTurnApiV1ConversationsConversationIdTurnsPost(options: Options<Types.StartConversationTurnApiV1ConversationsConversationIdTurnsPostData> & { body: Delivery<true> }): AsyncGenerator<Types.RunStreamEvent> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  headers.set("Content-Type", "application/json");
  try {
    const { stream } = await (options.client ?? defaultClient).sse.post<{200: Types.RunStreamEvent}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: "/api/v1/conversations/{conversation_id}/turns", security: [{"scheme":"bearer","type":"http"}],
      headers, signal, sseMaxRetryAttempts: 1,
    });
    yield* stream;
  } finally {
    controller.abort();
  }
}

export async function* streamRegenerateConversationTurnApiV1ConversationsConversationIdTurnsMessageIdRegeneratePost(options: Options<Types.RegenerateConversationTurnApiV1ConversationsConversationIdTurnsMessageIdRegeneratePostData> & { body: Delivery<true> }): AsyncGenerator<Types.RunStreamEvent> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  headers.set("Content-Type", "application/json");
  try {
    const { stream } = await (options.client ?? defaultClient).sse.post<{200: Types.RunStreamEvent}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: "/api/v1/conversations/{conversation_id}/turns/{message_id}/regenerate", security: [{"scheme":"bearer","type":"http"}],
      headers, signal, sseMaxRetryAttempts: 1,
    });
    yield* stream;
  } finally {
    controller.abort();
  }
}

export async function* streamRetryFailedConversationTurnApiV1ConversationsConversationIdTurnsMessageIdRetryPost(options: Options<Types.RetryFailedConversationTurnApiV1ConversationsConversationIdTurnsMessageIdRetryPostData> & { body: Delivery<true> }): AsyncGenerator<Types.RunStreamEvent> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  headers.set("Content-Type", "application/json");
  try {
    const { stream } = await (options.client ?? defaultClient).sse.post<{200: Types.RunStreamEvent}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: "/api/v1/conversations/{conversation_id}/turns/{message_id}/retry", security: [{"scheme":"bearer","type":"http"}],
      headers, signal, sseMaxRetryAttempts: 1,
    });
    yield* stream;
  } finally {
    controller.abort();
  }
}

export async function* streamPreviewKnowledgeBaseApiV1KnowledgeBasesPreviewPost(options: Options<Types.PreviewKnowledgeBaseApiV1KnowledgeBasesPreviewPostData> & { body: Delivery<true> }): AsyncGenerator<Types.KnowledgeBasePreviewEvent> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  headers.delete("Content-Type");
  try {
    const { stream } = await (options.client ?? defaultClient).sse.post<{200: Types.KnowledgeBasePreviewEvent}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: "/api/v1/knowledge-bases/preview", security: [{"scheme":"bearer","type":"http"}],
      ...formDataBodySerializer, headers: { ...Object.fromEntries(headers), "Content-Type": null }, signal, sseMaxRetryAttempts: 1,
    });
    yield* stream;
  } finally {
    controller.abort();
  }
}

export async function* streamLlmChatApiV1LlmChatPost(options: Options<Types.LlmChatApiV1LlmChatPostData> & { body: Delivery<true> }): AsyncGenerator<Types.RunStreamEvent> {
  const controller = new AbortController();
  const signal = options.signal ? AbortSignal.any([controller.signal, options.signal]) : controller.signal;
  const headers = new Headers(options.headers as HeadersInit);
  headers.set("Accept", "text/event-stream");
  headers.set("Content-Type", "application/json");
  try {
    const { stream } = await (options.client ?? defaultClient).sse.post<{200: Types.RunStreamEvent}, unknown, boolean>({
      ...options, body: delivery(options.body, true), url: "/api/v1/llm/chat", security: [{"scheme":"bearer","type":"http"}],
      headers, signal, sseMaxRetryAttempts: 1,
    });
    yield* stream;
  } finally {
    controller.abort();
  }
}
