import type { WorkbookCell, WorkbookSheet } from '@es-agentflow/acorn-ui-elements';
import { unzipSync, zipSync } from 'fflate';
import mammoth from 'mammoth';
import { read, utils } from 'xlsx';
import type { OfficeAttachmentKind, OfficeAttachmentPreview } from './chat-office-attachment-preview.js';

const expandedPackageLimit = 24 * 1024 * 1024;
const previewTextLimit = 4 * 1024 * 1024;
const entriesLimit = 512;
const sheetsLimit = 32;
const cellsLimit = 50_000;
const mergesPerSheetLimit = 256;
const imageLimit = 1024 * 1024;
const imagePixelsLimit = 8_000_000;
const compoundFileSignature = [0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1];
const pngAnimationControlChunk = 0x6163544c;
const pngEndChunk = 0x49454e44;

function hasSignature(bytes: Uint8Array, signature: number[]) {
  return signature.every((byte, index) => bytes[index] === byte);
}

function officePackage(source: Uint8Array, mainPart: string) {
  if (!hasSignature(source, [0x50, 0x4b, 0x03, 0x04])) throw new Error('Invalid Office package');
  const declared = new Map<string, number>();
  let compressed = 0;
  let expanded = 0;
  const files = unzipSync(source, {
    filter({ name, size, originalSize, compression }) {
      if (declared.size >= entriesLimit || declared.has(name) || !name || name.startsWith('/') || /[:\\\0]/.test(name) ||
          name.split('/').some(part => ['.', '..', '__proto__', 'constructor', 'prototype'].includes(part)) ||
          !Number.isSafeInteger(size) || size < 0 || !Number.isSafeInteger(originalSize) || originalSize < 0 ||
          compression === 0 && size !== originalSize) {
        throw new Error('Unsupported Office package entry');
      }
      compressed += size;
      expanded += originalSize;
      if (compressed > source.length || expanded > expandedPackageLimit) throw new Error('Office package is too large');
      declared.set(name, originalSize);
      return true;
    },
  });
  for (const [name, size] of declared) {
    if (files[name]?.length !== size) throw new Error('Invalid Office package entry');
  }
  if (!Object.hasOwn(files, '[Content_Types].xml') || !Object.hasOwn(files, mainPart)) throw new Error('Unsupported Office package');
  return zipSync(files, { level: 0 });
}

function imageDimensions(bytes: Uint8Array, type: string): [number, number] | undefined {
  const data = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (type === 'image/png' && bytes.length >= 24 &&
      hasSignature(bytes, [137, 80, 78, 71, 13, 10, 26, 10]) && data.getUint32(12) === 0x49484452) {
    return [data.getUint32(16), data.getUint32(20)];
  }
  if (type === 'image/gif' && bytes.length >= 10 && hasSignature(bytes, [71, 73, 70, 56])) {
    return [data.getUint16(6, true), data.getUint16(8, true)];
  }
  if (type !== 'image/jpeg' || !hasSignature(bytes, [0xff, 0xd8, 0xff])) return undefined;
  for (let offset = 2; offset + 4 < bytes.length;) {
    if (bytes[offset++] !== 0xff) return undefined;
    while (bytes[offset] === 0xff) offset++;
    const marker = bytes[offset++];
    if (marker === undefined || marker === 0xda || marker === 0xd9 || offset + 2 > bytes.length) return undefined;
    const length = data.getUint16(offset);
    if (length < 2 || offset + length > bytes.length) return undefined;
    if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker) && length >= 7) {
      return [data.getUint16(offset + 5), data.getUint16(offset + 3)];
    }
    offset += length;
  }
  return undefined;
}

function pngHasAnimation(bytes: Uint8Array) {
  const data = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  for (let offset = 8; offset + 12 <= bytes.length; offset += 12 + data.getUint32(offset)) {
    const type = data.getUint32(offset + 4);
    if (type === pngAnimationControlChunk) return true;
    if (type === pngEndChunk) break;
  }
  return false;
}

async function stillImage(source: Uint8Array<ArrayBuffer>, type: string, pixels: number) {
  const bitmap = await createImageBitmap(new Blob([source], { type }));
  try {
    if (!bitmap.width || !bitmap.height || bitmap.width * bitmap.height > pixels) return undefined;
    const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
    const context = canvas.getContext('2d');
    if (!context) return undefined;
    context.drawImage(bitmap, 0, 0);
    const blob = await canvas.convertToBlob({ type: 'image/png' });
    return blob.size <= imageLimit ? new Uint8Array(await blob.arrayBuffer()) : undefined;
  } finally {
    bitmap.close();
  }
}

async function wordPreview(source: Uint8Array): Promise<OfficeAttachmentPreview | null> {
  const safePackage = officePackage(source, 'word/document.xml');
  let inputImageBytes = 0;
  let outputImageBytes = 0;
  let imagePixels = 0;
  const result = await mammoth.convertToHtml({ arrayBuffer: safePackage.buffer }, {
    externalFileAccess: false,
    includeEmbeddedStyleMap: false,
    convertImage: mammoth.images.imgElement(async image => {
      const type = image.contentType.toLowerCase();
      if (!['image/png', 'image/jpeg', 'image/gif'].includes(type)) return { src: '' };
      const source = new Uint8Array(await image.readAsArrayBuffer());
      if (source.length > imageLimit || inputImageBytes + source.length > 2 * imageLimit) return { src: '' };
      const dimensions = imageDimensions(source, type);
      if (!dimensions) return { src: '' };
      const [width, height] = dimensions;
      const pixels = width * height;
      if (!width || !height || imagePixels + pixels > imagePixelsLimit) return { src: '' };
      inputImageBytes += source.length;
      imagePixels += pixels;
      const freeze = type === 'image/gif' || type === 'image/png' && pngHasAnimation(source);
      const bytes = freeze ? await stillImage(source, type, pixels) : source;
      if (!bytes || outputImageBytes + bytes.length > 2 * imageLimit) return { src: '' };
      outputImageBytes += bytes.length;
      const chunks: string[] = [];
      for (let offset = 0; offset < bytes.length; offset += 8192) {
        chunks.push(String.fromCharCode(...bytes.subarray(offset, offset + 8192)));
      }
      return { src: `data:${freeze ? 'image/png' : type};base64,${btoa(chunks.join(''))}` };
    }),
  });
  return result.value && result.value.length <= previewTextLimit ? { kind: 'docx', html: result.value } : null;
}

function excelPreview(source: Uint8Array, kind: 'xlsx' | 'xls'): OfficeAttachmentPreview {
  const bytes = kind === 'xlsx' ? officePackage(source, 'xl/workbook.xml') : source;
  if (kind === 'xls' && !hasSignature(bytes, compoundFileSignature)) throw new Error('Invalid legacy Excel workbook');
  const workbook = read(bytes, { type: 'array', cellHTML: false, cellFormula: true, cellText: true, sheetStubs: true });
  if (!workbook.SheetNames.length || workbook.SheetNames.length > sheetsLimit) throw new Error('Unsupported number of worksheets');
  let cellCount = 0;
  let textLength = 0;
  const sheets: WorkbookSheet[] = workbook.SheetNames.map((name, index) => {
    const sheet = workbook.Sheets[name];
    if (!sheet) throw new Error('Missing worksheet');
    const ranges = sheet['!merges'] ?? [];
    if (ranges.length > mergesPerSheetLimit) throw new Error('Worksheet has too many merged ranges');
    const { e: end } = utils.decode_range(sheet['!ref'] ?? 'A1');
    const rows = Math.max(end.r, ...ranges.map(range => range.e.r)) + 1;
    const columns = Math.max(end.c, ...ranges.map(range => range.e.c)) + 1;
    if (!Number.isSafeInteger(rows) || rows < 1 || rows > 1_048_576 ||
        !Number.isSafeInteger(columns) || columns < 1 || columns > 16_384) throw new Error('Unsupported worksheet dimensions');
    const merges = ranges.map(({ s, e }) => ({ start: utils.encode_cell(s), end: utils.encode_cell(e) }));
    const cells: WorkbookCell[] = [];
    for (const address of Object.keys(sheet)) {
      if (!/^[A-Z]{1,3}[1-9]\d{0,6}$/.test(address)) continue;
      const { r, c } = utils.decode_cell(address);
      if (r >= rows || c >= columns) continue;
      const cell = sheet[address];
      if (!cell || cell.v == null && !cell.f) continue;
      const hasValue = cell.t !== 'z' && cell.v != null;
      const text = hasValue ? cell.w ?? utils.format_cell(cell) : '';
      textLength += text.length + (cell.f?.length ?? 0);
      if (++cellCount > cellsLimit || textLength > previewTextLimit) throw new Error('Workbook preview is too large');
      cells.push({
        address, text, numeric: cell.t === 'n',
        ...(cell.f ? { formula: cell.f, resultAvailable: hasValue } : {}),
      });
    }
    return { id: `sheet-${index}`, name, rows, columns, cells, merges };
  });
  return { kind: 'workbook', sheets };
}

self.addEventListener('message', async (event: MessageEvent<{ kind: OfficeAttachmentKind; blob: Blob }>) => {
  try {
    const { kind, blob } = event.data;
    const bytes = new Uint8Array(await blob.arrayBuffer());
    self.postMessage(kind === 'docx' ? await wordPreview(bytes) : excelPreview(bytes, kind));
  } catch {
    self.postMessage(null);
  }
});
