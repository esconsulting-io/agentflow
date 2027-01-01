import { registerDocumentReader, registerWorkbookReader } from '@es-agentflow/acorn-ui-elements';
import type { DocumentReaderElement, FilePreviewIdentity, WorkbookReaderElement } from '@es-agentflow/acorn-ui-elements';
import type { OfficeAttachmentPreview } from '../../integration/dist/conversation.js';

export { officeAttachmentPreviewMaxBytes, readOfficeAttachment } from '../../integration/dist/conversation.js';
export type { OfficeAttachmentKind, OfficeAttachmentPreview } from '../../integration/dist/conversation.js';

export function createOfficeAttachmentReader(doc: Document, file: FilePreviewIdentity, preview: OfficeAttachmentPreview) {
  if (preview.kind === 'docx') {
    registerDocumentReader();
    const reader = doc.createElement('acorn-document-reader') as DocumentReaderElement;
    reader.value = { id: file.key, name: file.name, state: 'ready', content: { kind: 'html', html: preview.html } };
    return reader;
  }
  registerWorkbookReader();
  const reader = doc.createElement('acorn-workbook-reader') as WorkbookReaderElement;
  try {
    reader.value = { id: file.key, label: file.name, sheets: preview.sheets };
  } catch (error) {
    if (error instanceof TypeError) return null;
    throw error;
  }
  return reader;
}
