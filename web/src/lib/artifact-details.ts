import { artifactLabel } from './artifacts.ts';
import type { ArtifactTypeRecord } from './artifacts.ts';

export interface ArtifactDetailsFields {
  label: string;
  description: string;
  display_mode: 'inline' | 'panel';
}

export interface ArtifactDetailsUpdate {
  context: string;
  id: string;
  baseline: ArtifactDetailsFields;
  changes: Partial<ArtifactDetailsFields>;
}

export interface ArtifactDetailsEdit {
  draft: ArtifactDetailsFields;
  dirty: boolean;
  busy: boolean;
  unconfirmed: boolean;
  canSave: boolean;
  error: string;
  change<K extends keyof ArtifactDetailsFields>(key: K, value: ArtifactDetailsFields[K]): void;
  clear(): void;
  save(): void;
  check(): void;
}

export function artifactDetailsFields(type: ArtifactTypeRecord): ArtifactDetailsFields {
  return {
    label: artifactLabel(type),
    description: type.description ?? '',
    display_mode: type.display_mode === 'inline' ? 'inline' : 'panel',
  };
}

export function artifactDetailsChanges(baseline: ArtifactDetailsFields, draft: ArtifactDetailsFields): Partial<ArtifactDetailsFields> {
  const label = draft.label.trim();
  return {
    ...(label === baseline.label ? {} : { label }),
    ...(draft.description === baseline.description ? {} : { description: draft.description }),
    ...(draft.display_mode === baseline.display_mode ? {} : { display_mode: draft.display_mode }),
  };
}

export function artifactDetailsMatch(fields: ArtifactDetailsFields, expected: Partial<ArtifactDetailsFields>) {
  return Object.keys(expected).every(key => {
    const field = key as keyof ArtifactDetailsFields;
    return fields[field] === expected[field];
  });
}

export function canEditArtifactDetails(type: ArtifactTypeRecord) {
  return type.source === 'custom' && type.editable && !type.archived && type.owner_scope === null;
}

export function artifactDetailsBaseline(command: ArtifactDetailsUpdate): Partial<ArtifactDetailsFields> {
  return Object.fromEntries(Object.keys(command.changes).map(key => {
    const field = key as keyof ArtifactDetailsFields;
    return [field, command.baseline[field]];
  }));
}

export class ArtifactDetailsConflict extends Error {}
