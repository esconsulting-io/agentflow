import type { WorkbookSheet } from '@es-agentflow/acorn-ui-elements';

export type OfficeAttachmentKind = 'docx' | 'xlsx' | 'xls';
export type OfficeAttachmentPreview =
  | { kind: 'docx'; html: string }
  | { kind: 'workbook'; sheets: WorkbookSheet[] };

export const officeAttachmentPreviewMaxBytes = 8 * 1024 * 1024;

export function readOfficeAttachment(
  kind: OfficeAttachmentKind, blob: Blob, signal: AbortSignal,
): Promise<OfficeAttachmentPreview | null> {
  if (signal.aborted || blob.size > officeAttachmentPreviewMaxBytes) return Promise.resolve(null);
  return new Promise(resolve => {
    let worker: Worker;
    try {
      worker = new Worker(new URL('./chat-office-attachment.worker.ts', import.meta.url), { type: 'module' });
    } catch {
      resolve(null);
      return;
    }
    const finish = (preview: OfficeAttachmentPreview | null) => {
      clearTimeout(timeout);
      signal.removeEventListener('abort', abort);
      worker.terminate();
      resolve(preview);
    };
    const abort = () => finish(null);
    const timeout = setTimeout(abort, 10_000);
    signal.addEventListener('abort', abort, { once: true });
    worker.onmessage = (event: MessageEvent<OfficeAttachmentPreview | null>) => finish(event.data);
    worker.onerror = abort;
    worker.onmessageerror = abort;
    try {
      worker.postMessage({ kind, blob });
    } catch {
      abort();
    }
  });
}
