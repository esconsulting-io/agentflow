export interface SkillsImportPreview {
  name: string;
  description: string;
  body: string;
  tags: string[];
  files: Record<string, string>;
  required_tools: string[];
}
export type SkillsImportFile = Pick<File, 'name' | 'webkitRelativePath' | 'text'>;
export class SkillsImportError extends Error {}
export async function readSkillsImportFiles(files: readonly SkillsImportFile[]): Promise<Record<string, string>> {
  const paths = files.map(file => file.webkitRelativePath || file.name), seen = new Set<string>();
  for (const path of paths) {
    if (seen.has(path)) throw new SkillsImportError(`Duplicate file path: ${path}`);
    seen.add(path);
  }
  try { return Object.fromEntries(await Promise.all(files.map(async (file, index) => [paths[index]!, await file.text()]))); }
  catch { throw new SkillsImportError('Unable to read the selected files.'); }
}
export function parseSkillsImportPreview(value: unknown): SkillsImportPreview {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new SkillsImportError('Invalid skill preview.');
  const v = value as Record<string, unknown>;
  if (['name', 'description', 'body'].some(key => typeof v[key] !== 'string') || !Array.isArray(v.tags) || v.tags.some(tag => typeof tag !== 'string') ||
      !v.files || typeof v.files !== 'object' || Array.isArray(v.files) || Object.values(v.files).some(content => typeof content !== 'string') ||
      (v.required_tools !== undefined && (!Array.isArray(v.required_tools) || v.required_tools.some(tool => typeof tool !== 'string')))) throw new SkillsImportError('Invalid skill preview.');
  return structuredClone({ ...v, required_tools: v.required_tools ?? [] }) as unknown as SkillsImportPreview;
}
export function demoSkillsImportPreview(files: Record<string, string>): SkillsImportPreview {
  const paths = Object.keys(files);
  const path = paths.find(path => path === 'SKILL.md' || path.endsWith('/SKILL.md')) ?? (paths.length === 1 && /\.md$/i.test(paths[0]!) ? paths[0] : undefined);
  if (!path) throw new SkillsImportError('Select a package containing SKILL.md.');
  const source = files[path]!.replace(/^\uFEFF/, ''), header = source.match(/^---\r?\n([\s\S]*?)^---(?:\r?\n|$)/m);
  const match = header?.index === 0 && (!header[1]!.trim() || header[1]!.includes(':')) ? header : null;
  const metadata = Object.fromEntries((match?.[1] ?? '').split(/\r?\n/).flatMap(line => {
    const index = line.indexOf(':');return index < 0 ? [] : [[line.slice(0, index).trim(), line.slice(index + 1).trim()]];
  }));
  const parts = path.split('/');
  const inferredName = parts.length > 1 ? parts.at(-2)!.replace(/^\d+-/, '') : parts[0]!.replace(/\.md$/i, '');
  const name = inferredName.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 64).replace(/-$/, '') || 'skill';
  const body = match ? source.slice(match[0].length) : source;
  const description = (body.split(/\r?\n/).find(line => line.trim() && line.trim() !== '---')?.trim().replace(/^#+/, '').trim() || parts.at(-1)!.trim()).slice(0, 1024).trimEnd();
  const list = (key: string) => (metadata[key] ?? '').replace(/^\[|\]$/g, '').split(',').map(value => value.trim().replace(/^['"]|['"]$/g, '')).filter(Boolean);
  return parseSkillsImportPreview({ name: metadata.name ?? name, description: metadata.description ?? description, body, tags: list('tags'), required_tools: list('required_tools'), files: Object.fromEntries(Object.entries(files).filter(([key]) => key !== path)) });
}
