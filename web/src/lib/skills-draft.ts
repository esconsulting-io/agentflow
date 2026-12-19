import type { SkillsImportPreview } from './skills-import.ts';
import type { SkillsDetail } from './skills.ts';
export interface SkillsDraft {
  name: string;
  description: string;
  body: string;
  tagsText: string;
  tags?: string[];
  files: Record<string, string>;
  required_tools: string[];
}
export interface SkillsEditorView {
  token: number;
  mode: 'create' | 'edit';
  ownerId: string | null;
  contextKey: string;
  revision: number | null;
  baseline: SkillsDraft;
  draft: SkillsDraft;
  busy: boolean;
  error: string;
  status?: string;
  hasPendingInput?: boolean;
  setPendingInput?: (pending: boolean) => void;
  recovery?: { kind: 'conflict' | 'unconfirmed'; pending: boolean; check?: () => void; checkLabel?: string; reload?: () => void };
  change: (patch: Partial<SkillsDraft>) => void;
  clear: () => void;
  close: () => void;
  save?: () => void;
  remove?: (source:HTMLButtonElement) => void;
}
export const skillsNameValid = (name: string) => /^[a-z0-9]+(-[a-z0-9]+)*$/.test(name.trim());
export function skillsDraft(preview: SkillsImportPreview): SkillsDraft {
  return structuredClone({ name: preview.name, description: preview.description, body: preview.body, tagsText: preview.tags.join(', '), files: preview.files, required_tools: preview.required_tools });
}
export function skillsDraftDirty(draft: SkillsDraft, baseline: SkillsDraft): boolean {
  const fingerprint = (d: SkillsDraft) => JSON.stringify([d.name, d.description, d.body, d.tags ?? d.tagsText, Object.entries(d.files).sort(([a], [b]) => a.localeCompare(b)), d.required_tools]);
  return fingerprint(draft) !== fingerprint(baseline);
}
export const skillsDraftTags = (draft: SkillsDraft) => draft.tags ?? draft.tagsText.split(',').map(tag => tag.trim()).filter(Boolean);
export async function prepareSkillsDraft(detail: SkillsDetail, content: (path: string, signal: AbortSignal) => Promise<string>, signal: AbortSignal): Promise<SkillsDraft> {
  signal.throwIfAborted();
  const files = Object.fromEntries(await Promise.all(detail.files.map(async file => [file.path, await content(file.path, signal)])));
  signal.throwIfAborted();
  const tags = detail.tags ?? [];
  return { ...skillsDraft({ name: detail.name, description: detail.description, body: detail.body, tags, files, required_tools: detail.required_tools ?? [] }), tags: [...tags] };
}
