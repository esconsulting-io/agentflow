import { skillsFilePathError } from './skills-files';

const maxFilePathLength = 500;
const maxFileContentLength = 200_000;

export function supportFilePathError(path: string, existingPaths: readonly string[], primaryPath: string): string {
  const pathError = skillsFilePathError(path);
  if (pathError) return pathError;
  if ([...path].length > maxFilePathLength) return 'Use a file path of 500 characters or fewer.';
  const parts = path.split('/');
  if (parts.some(part => !part || part === '.')) return 'Enter a file path with a name at each level.';
  if (parts.includes(primaryPath)) return `Edit ${primaryPath} in the file editor.`;
  if (existingPaths.includes(path)) return 'A file already exists at this path. Choose a different name.';
  if (existingPaths.some(other => other.startsWith(`${path}/`) || path.startsWith(`${other}/`))) {
    return 'A file or folder already uses part of this path.';
  }
  return '';
}

export async function readSupportFiles(files: readonly File[], existingPaths: readonly string[], primaryPath: string,
  signal: AbortSignal): Promise<Record<string, string>> {
  const paths = [...existingPaths];
  const contents: [string, string][] = [];
  const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
  for (const file of files) {
    signal.throwIfAborted();
    const path = file.name;
    const pathError = supportFilePathError(path, paths, primaryPath);
    if (pathError) throw new Error(`Couldn’t add ${path}. ${pathError}`);
    const sizeError = `${path} exceeds 200,000 characters. Choose a smaller file.`;
    if (file.size > maxFileContentLength * 4) throw new Error(sizeError);
    let content: string;
    try { content = decoder.decode(await file.arrayBuffer()); }
    catch { throw new Error(`Couldn’t read ${path} as UTF-8 text. Choose a text file.`); }
    if (content.includes('\0')) throw new Error(`${path} contains binary data. Choose a text file.`);
    if ([...content].length > maxFileContentLength) throw new Error(sizeError);
    paths.push(path);
    contents.push([path, content]);
  }
  signal.throwIfAborted();
  return Object.fromEntries(contents);
}
