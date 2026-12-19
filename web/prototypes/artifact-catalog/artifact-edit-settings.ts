import { parseArtifactRendererDraft } from '@esconsulting-io/acorn-ui-core';
import type { ArtifactTypeUpdateRequest as ArtifactTypeUpdateOptions } from '@es-agentflow/sdk';
import { deepEqual } from '../../src/lib/agents/draft';
import { canEditArtifactDetails } from '../../src/lib/artifact-details';
import { artifactLabel, type ArtifactTypeRecord } from '../../src/lib/artifacts';

export const rendererByteLimit = 65_536;
const encoder = new TextEncoder();

export function artifactEditMode(record: ArtifactTypeRecord) {
  if (!canEditArtifactDetails(record)) return 'availability';
  if (record.mdx_source != null) return 'mdx';
  return record.render_spec != null ? 'legacy' : 'tag';
}

export function artifactEditDraft(record: ArtifactTypeRecord) {
  return {
    available: record.available,
    label: artifactLabel(record),
    description: record.description ?? '',
    displayMode: record.display_mode === 'inline' ? 'inline' as const : 'panel' as const,
    body: record.body ?? '',
    supportsStreaming: record.supports_streaming,
    renderer: record.mdx_source ?? '',
    example: JSON.stringify(record.example_data ?? {}, null, 2),
  };
}

export type ArtifactEditDraft = ReturnType<typeof artifactEditDraft>;
type DraftField = keyof ArtifactEditDraft;

function rendererExample(example: string) {
  const data: unknown = JSON.parse(example, (_key: string, value: unknown) => {
    if (typeof value === 'number' && !Number.isFinite(value)) throw new Error('Use finite numbers in the example data.');
    return value;
  });
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error('Enter example data as a valid JSON object.');
  }
  if (encoder.encode(JSON.stringify(data)).byteLength > rendererByteLimit) {
    throw new Error('Use up to 64 KiB of example data.');
  }
  return data as NonNullable<ArtifactTypeUpdateOptions['example_data']>;
}

export function artifactEditChanges(record: ArtifactTypeRecord, draft: ArtifactEditDraft) {
  const saved = artifactEditDraft(record);
  const mode = artifactEditMode(record);
  const changes: ArtifactTypeUpdateOptions = {};
  const errors: Partial<Record<DraftField, string>> = {};
  if (draft.available !== saved.available) changes.available = draft.available;
  if (mode === 'availability') return { changes, errors };

  const label = draft.label.trim();
  if (label !== saved.label) {
    if (!label) errors.label = 'Enter an artifact name.';
    else changes.label = label;
  }
  if (draft.description !== saved.description) {
    if (!draft.description.trim()) errors.description = 'Enter a description.';
    else changes.description = draft.description;
  }
  if (mode === 'tag') {
    if (draft.displayMode !== saved.displayMode) changes.display_mode = draft.displayMode;
    if (draft.supportsStreaming !== saved.supportsStreaming) changes.supports_streaming = draft.supportsStreaming;
    if (draft.body !== saved.body) {
      if (!draft.body.trim()) errors.body = 'Enter agent instructions.';
      else changes.body = draft.body;
    }
  }
  if (mode === 'mdx' && (draft.renderer !== saved.renderer || draft.example !== saved.example)) {
    try {
      const example = rendererExample(draft.example);
      if (!deepEqual(example, record.example_data ?? {})) changes.example_data = example;
    } catch (error) {
      errors.example = error instanceof SyntaxError || !(error instanceof Error)
        ? 'Enter example data as a valid JSON object.'
        : error.message;
    }
    if (!errors.example) {
      try {
        if (encoder.encode(draft.renderer).byteLength > rendererByteLimit) throw new Error('Use up to 64 KiB of MDX source.');
        parseArtifactRendererDraft({ kind: 'a2mdx', definition: draft.renderer, example: draft.example });
        if (draft.renderer !== saved.renderer) changes.mdx_source = draft.renderer;
      } catch (error) {
        errors.renderer = error instanceof Error ? error.message : 'Enter a valid MDX renderer.';
      }
    }
  }
  return { changes, errors };
}
