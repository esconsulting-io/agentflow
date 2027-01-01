import { type createClient, listUniversalAttachmentsApiV1AttachmentsGet } from '@es-agentflow/sdk';
import type { ChatSavedCsv } from './live-chat.js';

const savedSources = new Set(['records_table_csv', 'warehouse_query_result_csv', 'cache_csv']);
const pageSize = 100;

function record(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw Error('Invalid saved file listing.');
  return value as Record<string, unknown>;
}

function savedCsv(value: unknown): ChatSavedCsv | undefined {
  const row = record(value);
  const id = row.file_id ?? row.id;
  const name = row.original_name ?? row.filename;
  const size = row.file_size ?? row.size;
  const source = typeof row.source === 'string' ? row.source
    : typeof row.summary === 'string' && row.summary.startsWith('Materialized ') ? row.summary.slice('Materialized '.length) : '';
  if (!savedSources.has(source) || row.processing_status !== undefined && row.processing_status !== 'ready' ||
    !['.csv', 'csv', 'text/csv'].includes(String(row.file_type).toLowerCase()) ||
    typeof id !== 'string' || !id.trim() || id.trim() !== id ||
    typeof name !== 'string' || !name.trim() ||
    typeof size !== 'number' || !Number.isSafeInteger(size) || size < 0) return undefined;
  return { id, name, sizeBytes: size };
}

export async function listChatSavedCsv(client: ReturnType<typeof createClient>, conversationId: string, signal: AbortSignal, selected?: ChatSavedCsv) {
  const files = new Map<string, ChatSavedCsv>();
  for (let offset = 0; ;) {
    const result = record((await listUniversalAttachmentsApiV1AttachmentsGet({client,signal,throwOnError:true,
      query: {
        conversation_id: conversationId, file_type: '.csv', offset, limit: pageSize,
        ...(selected ? { query: selected.name } : {}),
      },
    })).data);
    signal.throwIfAborted();
    const scope = record(result.query_params);
    const { attachments, total_count: total } = result;
    if (scope.conversation_id !== conversationId || scope.offset !== offset ||
      !Array.isArray(attachments) || attachments.length > pageSize ||
      typeof total !== 'number' || !Number.isSafeInteger(total) || total < 0) throw Error('Saved file scope or paging changed.');
    for (const row of attachments) {
      const file = savedCsv(row);
      if (!file) continue;
      if (selected && file.id === selected.id && file.name === selected.name && file.sizeBytes === selected.sizeBytes) return [file];
      if (!selected) files.set(file.id, file);
    }
    offset += attachments.length;
    if (offset >= total) return [...files.values()];
    if (!attachments.length) throw Error('Saved file listing did not advance.');
  }
}
