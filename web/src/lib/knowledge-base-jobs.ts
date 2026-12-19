import { parseKnowledgeBaseRefreshJob } from "./responses/knowledge-bases.ts";
import type { BatchJob, BatchOutput } from "./responses/evaluations.ts";


export async function readKnowledgeBaseIndexJob(batches: {retrieve(id:string):Promise<BatchJob>;output(id:string,query:{limit:number}):Promise<BatchOutput>}, kbId: string, jobId: string) {
  const batch = await batches.retrieve(jobId);
  const metadata = batch.metadata;
  const config = metadata?.config;
  if (batch.id !== jobId || !config || typeof config !== 'object' || !('kb_id' in config) || config.kb_id !== kbId ||
      !['kb_refresh', 'kb_reindex'].includes(String(metadata?.operation)) || !batch.progress) {
    throw new Error('The saved index job identity or progress could not be verified.');
  }
  const result = batch.status === 'completed' ? (await batches.output(jobId, {limit:1})).results[0]?.result : null;
  const operation = metadata?.operation === 'kb_reindex' ? 'reindex' : 'refresh';
  const job = parseKnowledgeBaseRefreshJob({
    job_id: jobId, kb_id: kbId, status: batch.status, progress: batch.progress,
    created_at: batch.created_at, started_at: batch.started_at, completed_at: batch.completed_at,
    result, error: ['failed', 'cancelled'].includes(batch.status)
      ? {code: `${operation}_${batch.status}`, message: batch.status === 'failed' ? 'Indexing failed.' : 'Indexing was cancelled.'} : null,
  });
  return {job, batch};
}

export interface KnowledgeBaseCreationOperation {
  id: string;
  knowledge_base_id: string;
  status: string;
  progress_percent: number | null;
  safe_error: {message:string;diagnostic_ref?:string|null} | null;
}
