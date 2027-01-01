import { registerFilePreview, type FilePreviewElement } from '@es-agentflow/acorn-ui-elements';
import { chatFilePreviewKind, chatImagePreviewSource, chatPdfAssetsUrl } from './chat-file-preview-kind.js';

const width = 264;
const height = 176;
let pdfQueue = Promise.resolve<unknown>(undefined);

async function bitmap(paint: (context: CanvasRenderingContext2D) => void) {
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext('2d');
  if (!context) return undefined;
  context.fillStyle = 'white';
  context.fillRect(0, 0, width, height);
  paint(context);
  return new Promise<Blob | undefined>(resolve => canvas.toBlob(blob => resolve(blob ?? undefined)));
}

function pdfThumbnail(file: File, id: string, signal: AbortSignal) {
  if (signal.aborted) return Promise.resolve(undefined);
  registerFilePreview();
  const renderer = document.createElement('acorn-file-preview') as FilePreviewElement;
  renderer.className = 'local-pdf-thumbnail-renderer';
  renderer.inert = true;
  renderer.pdfAssetsUrl = chatPdfAssetsUrl;
  renderer.preview = { status: 'ready', kind: 'pdf', file: { id, key: id, name: file.name }, source: file };
  return new Promise<Blob | undefined>((resolve, reject) => {
    const lifetime = new AbortController();
    const close = () => {
      lifetime.abort();
      renderer.remove();
    };
    signal.addEventListener('abort', () => {
      close();
      resolve(undefined);
    }, { signal: lifetime.signal });
    renderer.addEventListener('file-preview-status-change', event => {
      const { status } = (event as CustomEvent<{ status: string }>).detail;
      if (status !== 'ready' && status !== 'error') return;
      const page = renderer.querySelector<HTMLCanvasElement>('[data-acorn-pdf-viewport] canvas');
      if (status === 'ready' && page?.width) {
        const result = bitmap(context => context.drawImage(page, 0, 0, width, page.height * width / page.width));
        void result.then(resolve, reject);
      } else {
        resolve(undefined);
      }
      close();
    }, { signal: lifetime.signal });
    document.body.append(renderer);
  });
}

export async function localFileThumbnail(file: File, id: string, signal: AbortSignal) {
  if (signal.aborted) return undefined;
  const image = chatImagePreviewSource(file, file.name);
  if (image) return image;
  const kind = chatFilePreviewKind(file.name, file.type);
  if (kind === 'pdf') {
    const result = pdfQueue.then(() => pdfThumbnail(file, id, signal));
    pdfQueue = result.catch(() => undefined);
    return result;
  }
  if (kind !== 'text') return undefined;
  const excerpt = await file.slice(0, 4096).text();
  if (signal.aborted || !excerpt.trim() || excerpt.includes('\0')) return undefined;
  return bitmap(context => {
    context.fillStyle = 'black';
    context.font = '12px monospace';
    context.textBaseline = 'top';
    const lines = excerpt.split(/\r\n?|\n/, 10);
    lines.forEach((line, index) => {
      context.fillText(line.replaceAll('\t', '    ').slice(0, 64), 15, 14 + index * 15);
    });
  });
}
