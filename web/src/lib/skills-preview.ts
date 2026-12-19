import type { SkillsDetail } from './skills.ts';

export function parseSkillsDetail(value: unknown): SkillsDetail {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid skill detail.');
  const v = value as Record<string, unknown>;
  if (typeof v.id !== 'string' || !v.id || typeof v.name !== 'string' || !v.name || typeof v.description !== 'string' ||
      !['System', 'User'].includes(String(v.source)) || typeof v.available !== 'boolean' || typeof v.body !== 'string' ||
      !Array.isArray(v.tags) || v.tags.some(t => typeof t !== 'string') || !Array.isArray(v.files) ||
      v.files.some(f => !f || typeof f !== 'object' || typeof f.path !== 'string' || !f.path || !Number.isSafeInteger(f.size) || f.size < 0) ||
      !Number.isSafeInteger(v.revision) || (v.revision as number) < 0 ||
      (v.editable !== undefined && v.editable !== null && typeof v.editable !== 'boolean') ||
      (v.required_tools !== undefined && (!Array.isArray(v.required_tools) || v.required_tools.some(tool => typeof tool !== 'string'))) ||
      new Set(v.files.map(f => f.path)).size !== v.files.length) throw new Error('Invalid skill detail.');
  return structuredClone(v) as unknown as SkillsDetail;
}

export interface SkillsFileNode { id: string; path: string; label: string; folder: boolean; depth: number; parent: string | null }
export function skillsFileNodes(paths: readonly string[], primaryPath?: string): SkillsFileNode[] {
  const nodes = new Map<string, SkillsFileNode>();
  for (const path of paths) {
    const parts = path.split('/');
    parts.forEach((label, index) => {
      const key = parts.slice(0, index + 1).join('/'), folder = index < parts.length - 1, id = `${folder ? 'folder' : 'file'}:${key}`;
      if (!nodes.has(id)) nodes.set(id, { id, path: key, label, folder, depth: index, parent: index ? 'folder:' + parts.slice(0, index).join('/') : null });
    });
  }
  const ordered: SkillsFileNode[] = [];
  const visit = (parent: string | null) => {
    const primaryId = primaryPath ? 'file:' + primaryPath : null;
    const children = [...nodes.values()].filter(node => node.parent === parent).sort((a, b) =>
      Number(b.id === primaryId) - Number(a.id === primaryId) || a.label.localeCompare(b.label) || Number(b.folder) - Number(a.folder));
    for (const node of children) { ordered.push(node);if (node.folder) visit(node.id); }
  };
  visit(null);return ordered;
}
export function visibleSkillsFiles(nodes: readonly SkillsFileNode[], expanded: ReadonlySet<string>): SkillsFileNode[] {
  const byPath = new Map(nodes.map(node => [node.id, node]));
  return nodes.filter(node => {
    let parent = node.parent;
    while (parent) { if (!expanded.has(parent)) return false; parent = byPath.get(parent)?.parent ?? null; }
    return true;
  });
}
const languages: Readonly<Record<string, string>> = { css: 'css', html: 'html', cjs: 'javascript', js: 'javascript', mjs: 'javascript', json: 'json', jsx: 'javascript', markdown: 'markdown', md: 'markdown', mdx: 'markdown', py: 'python', sh: 'bash', sql: 'sql', cts: 'typescript', mts: 'typescript', ts: 'typescript', tsx: 'typescript', txt: 'text', yaml: 'yaml', yml: 'yaml' };
export const skillsFileLanguage = (path: string) => languages[path.split('.').at(-1)?.toLowerCase() ?? ''] ?? 'text';

export function instructionsBody(markdown: string, name: string) {
  const match = /^\s*#\s+(.+?)\s*#*\s*(?:\r?\n|$)/.exec(markdown);
  return match && match[1].trim().toLocaleLowerCase() === name.trim().toLocaleLowerCase() ? markdown.slice(match[0].length).replace(/^\s*\n/, "") : markdown;
}
export function instructionsLift(markdown: string, name: string): 0 | 1 {
  const body = instructionsBody(markdown, name);
  if (body === markdown) return 0;
  let fenced = false;
  for (const line of body.split(/\r?\n/)) {
    if (/^\s{0,3}(```|~~~)/.test(line)) { fenced = !fenced;continue; }
    if (!fenced && /^\s{0,3}#\s+\S/.test(line)) return 0;
  }
  return 1;
}
