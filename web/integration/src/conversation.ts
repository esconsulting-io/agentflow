import type { ChatArtifactRendererContext } from './lib/chat-artifact-bridge.js';

export * from './lib/live-chat.js';
export { mountDocumentReader } from './lib/chat-saved-artifact-files.js';
export * from './lib/live-chat-workspace-view.js';
export * from './lib/sdk-chat-repository.js';
export * from './lib/chat-artifact-data.js';
export * from './lib/chat-artifact-presentation.js';
export * from './lib/chat-approval-review.js';
export * from './lib/chat-configuration.js';
export * from './lib/chat-file-preview-kind.js';
export * from './lib/chat-message-queue.js';
export * from './lib/chat-office-attachment-preview.js';
export * from './lib/chat-question-set.js';
export * from './lib/chat-work-status.js';
export * from './lib/local-file-thumbnails.js';
export * from './lib/sdk-chat-artifact-reads.js';
export * from './lib/tool-draft-form.js';
export { EvaluationQuestionSetError } from './lib/evaluations/contracts.js';

export type { ChatArtifactRendererContext };

export type ChatArtifactRenderers<Result = unknown> = Readonly<Record<string,
  (context: ChatArtifactRendererContext) => Result>>;
