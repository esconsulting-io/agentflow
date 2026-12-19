import type { DetailRecord } from './records';

export type DisplayMode = 'panel' | 'inline';
export type DetailEdits = {
  name: string;
  description: string;
  tags?: string;
  displayMode?: DisplayMode;
  email?: boolean;
  phone?: boolean;
};

export const displayOptions: { value: DisplayMode; label: string }[] = [
  { value: 'panel', label: 'Panel' },
  { value: 'inline', label: 'Inline' },
];

export function fieldsFor(record: DetailRecord): DetailEdits {
  return {
    name: record.name,
    description: record.description,
    ...(record.tags !== undefined ? { tags: record.tags } : {}),
    ...(record.preview ? { displayMode: record.preview.display_mode === 'inline' ? 'inline' : 'panel' } : {}),
    ...record.settings,
  };
}

export function updateDetails(record: DetailRecord, edits: DetailEdits): DetailRecord {
  return {
    ...record,
    name: edits.name.trim(),
    description: edits.description.trim(),
    ...(record.tags !== undefined ? {
      tags: [...new Set(edits.tags?.split(',').map(tag => tag.trim()).filter(Boolean))].join(', '),
    } : {}),
    ...(record.preview ? {
      preview: { ...record.preview, label: edits.name.trim(), description: edits.description.trim(), display_mode: edits.displayMode ?? record.preview.display_mode },
    } : {}),
    ...(record.settings ? { settings: { email: edits.email === true, phone: edits.phone === true } } : {}),
  };
}
