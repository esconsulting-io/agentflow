import {
  refreshKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdRefreshPost,
  reindexKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdReindexPost,
} from '@es-agentflow/sdk';

export const indexRequests = {
  refresh: refreshKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdRefreshPost,
  reindex: reindexKnowledgeBaseApiV1KnowledgeBasesKnowledgeBaseIdReindexPost,
};

export function kbIndexOperation(source: string | null, vectorDatabase: unknown): keyof typeof indexRequests | null {
  if (source === 'website') return 'refresh';
  if (source && ['file', 'pdf', 'docx', 'powerpoint', 'excel'].includes(source) && vectorDatabase === 'pgvector') return 'reindex';
  return null;
}
