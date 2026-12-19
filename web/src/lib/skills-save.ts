import type { SkillsDetail } from './skills.ts';
import { skillsDraftTags, skillsNameValid } from './skills-draft.ts';
import type { SkillsEditorView } from './skills-draft.ts';
import { skillsFilePathError, skillsRemovedFiles } from './skills-files.ts';
export interface SkillsSavePayload {
  name?: string;
  description: string;
  body: string;
  tags: string[];
  files: Record<string,string>;
  required_tools: string[];
  delete_files?: string[];
  expected_revision?: number;
}
export class SkillsSaveError extends Error {
  readonly status: number | null;
  readonly outcome: 'rejected' | 'unknown';
  constructor(message: string, status: number | null = null, outcome: 'rejected' | 'unknown' = 'rejected') {
    super(message);this.status = status;this.outcome = outcome;
  }
}
export interface SkillsSaveIntent {
  operation: 'create' | 'update';
  contextKey: string;
  targetId: string | null;
  canonicalName: string;
  revision: number | null;
  payload: SkillsSavePayload;
}
export function skillsSaveIntent(editor: Readonly<Pick<SkillsEditorView, 'mode'|'ownerId'|'contextKey'|'revision'|'baseline'|'draft'>>): SkillsSaveIntent {
  const draft = editor.draft;
  for (const path of Object.keys(draft.files)) {
    const error = skillsFilePathError(path);if (error) throw new SkillsSaveError(error, 422);
  }
  if (editor.mode === 'create' && !skillsNameValid(draft.name)) throw new SkillsSaveError('Use lowercase letters, numbers, and single hyphens for the name.', 422);
  if (editor.mode === 'edit' && (!editor.ownerId || !Number.isSafeInteger(editor.revision))) throw new SkillsSaveError('Reload current values before saving.', 422);
  return { operation: editor.mode === 'create' ? 'create' : 'update', contextKey: editor.contextKey, targetId: editor.ownerId, canonicalName: editor.mode === 'create' ? draft.name.trim() : editor.baseline.name, revision: editor.revision,
    payload: structuredClone({ description: draft.description, body: draft.body, tags: skillsDraftTags(draft), files: draft.files, required_tools: editor.baseline.required_tools,
      ...(editor.mode === 'create' ? { name: draft.name.trim() } : { delete_files: skillsRemovedFiles(editor.baseline.files, draft.files), expected_revision: editor.revision! }) }) };
}
export function skillsSavedMatches(detail: SkillsDetail, files: Readonly<Record<string,string>>, intent: SkillsSaveIntent): boolean {
  const expected = intent.payload, same = (a: unknown,b: unknown) => JSON.stringify(a) === JSON.stringify(b);
  return (!intent.targetId || detail.id === intent.targetId) && detail.name === intent.canonicalName && detail.description === expected.description && detail.body === expected.body &&
    same(detail.tags ?? [], expected.tags) && same(detail.required_tools ?? [], expected.required_tools) &&
    (intent.revision === null || detail.revision >= intent.revision) &&
    same(Object.keys(files).sort(), Object.keys(expected.files).sort()) && Object.entries(expected.files).every(([path,content]) => files[path] === content) &&
    (expected.delete_files ?? []).every(path => !detail.files.some(file => file.path === path));
}
