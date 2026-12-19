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
  const path = Object.keys(files).find(path => path === 'SKILL.md' || path.endsWith('/SKILL.md'));
  if (!path) throw new SkillsImportError('Select a package containing SKILL.md.');
  const source = files[path]!, match = source.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n/);
  if (!match) throw new SkillsImportError('SKILL.md needs name and description metadata.');
  const metadata = Object.fromEntries(match[1]!.split(/\r?\n/).flatMap(line => {
    const index = line.indexOf(':');return index < 0 ? [] : [[line.slice(0, index).trim(), line.slice(index + 1).trim()]];
  }));
  const list = (key: string) => (metadata[key] ?? '').replace(/^\[|\]$/g, '').split(',').map(value => value.trim().replace(/^['"]|['"]$/g, '')).filter(Boolean);
  return parseSkillsImportPreview({ name: metadata.name ?? '', description: metadata.description ?? '', body: source.slice(match[0].length), tags: list('tags'), required_tools: list('required_tools'), files: Object.fromEntries(Object.entries(files).filter(([key]) => key !== path)) });
}
