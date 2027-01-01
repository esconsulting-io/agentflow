export const chatPdfAssetsUrl = '/acorn-pdf/';

const textExtension = /\.(?:txt|md|markdown|csv|tsv|log)$/i;
const codeExtension = /\.(?:json|jsonl|xml|html?|css|s[ac]ss|[cm]?js|jsx|[cm]?ts|tsx|vue|py|rb|php|go|rs|java|kt|swift|cs|cpp|c|h|sh|bash|zsh|sql|ya?ml|toml|ini|conf|diff)$/i;

const imageExtensions = new Map([
  ['jpg', 'image/jpeg'], ['jpeg', 'image/jpeg'], ['png', 'image/png'],
  ['webp', 'image/webp'], ['gif', 'image/gif'], ['svg', 'image/svg+xml'],
]);
const imageMimeTypes = new Set([...imageExtensions.values(), 'image/jpg']);

export function chatImagePreviewMime(name: string, mimeType = '') {
  const mime = mimeType.split(';', 1)[0]?.trim().toLowerCase() ?? '';
  if (imageMimeTypes.has(mime)) return mime;
  if (mime && mime !== 'application/octet-stream') return undefined;
  const extension = /\.([^.]+)$/.exec(name)?.[1]?.toLowerCase() ?? '';
  return imageExtensions.get(extension);
}

export function chatImagePreviewSource(blob: Blob, name: string) {
  const mime = chatImagePreviewMime(name, blob.type);
  if (!mime) return undefined;
  return mime === blob.type ? blob : blob.slice(0, blob.size, mime);
}

export function isChatCodeFile(name: string) {
  return codeExtension.test(name);
}

export function chatFilePreviewKind(name: string, mimeType: string) {
  const type = mimeType.split(';', 1)[0]?.trim().toLowerCase() ?? '';
  const officeExtension = /\.(docx|xlsx|xls)$/i.exec(name)?.[1]?.toLowerCase();
  if (officeExtension === 'docx' || officeExtension === 'xlsx' || officeExtension === 'xls') return officeExtension;
  if (chatImagePreviewMime(name, mimeType)) return 'image';
  if (type === 'application/pdf' || /\.pdf$/i.test(name)) return 'pdf';
  if (type === 'application/vnd.openxmlformats-officedocument.wordprocessingml.document') return 'docx';
  if (type === 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet') return 'xlsx';
  if (type === 'application/vnd.ms-excel') return 'xls';
  if (mimeType.startsWith('text/') || mimeType === 'application/json' || textExtension.test(name) || isChatCodeFile(name)) return 'text';
  return undefined;
}
