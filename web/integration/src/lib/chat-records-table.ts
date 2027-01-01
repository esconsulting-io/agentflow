import { registerRecordsTableReader } from '@es-agentflow/acorn-ui-elements';
import type { RecordsTableReaderElement, RecordsTableValue, TableReaderCell } from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, artifactRows, artifactText } from './chat-artifact-data.js';
import type { ChatArtifact } from './live-chat.js';

function cellValue(value: unknown): TableReaderCell {
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return value;
  const cell = artifactRecord(value);
  return artifactText(cell.display ?? cell.label ?? cell.text) ?? null;
}

export function prepareRecordsTable(source: ChatArtifact): RecordsTableValue | undefined {
  const content = artifactRecord(source.content);
  const snapshot = [content.preview_records, content.records, content.preview].find(Array.isArray);
  if (!snapshot || source.mdxSource || source.renderSpec) return;

  const rows = artifactRows(snapshot);
  const configuredColumns = Array.isArray(content.preview_columns) ? content.preview_columns : content.fields;
  const fields = Array.isArray(configuredColumns) ? configuredColumns : Object.keys(rows[0] ?? {});
  const columns = new Map<string, RecordsTableValue['columns'][number]>();
  for (const field of fields) {
    const definition = artifactRecord(field);
    const id = (artifactText(field) ?? artifactText(definition.key ?? definition.name))?.trim();
    if (!id || id === 'id' || id === 'object_type' || columns.has(id)) continue;
    const label = artifactText(definition.label)?.trim() || id.replaceAll('_', ' ').replace(/^./, letter => letter.toUpperCase());
    columns.set(id, { id, label, sortable: true });
  }
  if (!columns.size && rows.length) return;

  const tableColumns = [...columns.values()];
  return {
    id: source.id, label: source.title, state: source.generating ? 'loading' : 'ready',
    columns: tableColumns,
    rows: rows.map((row, index) => ({
      id: 'row-' + index, cells: tableColumns.map(({ id }) => cellValue(Object.hasOwn(row, id) ? row[id] : null)),
    })),
  };
}

export function mountRecordsTable(body: HTMLElement, value: RecordsTableValue) {
  registerRecordsTableReader();
  const reader = body.ownerDocument.createElement('acorn-records-table-reader') as RecordsTableReaderElement;
  reader.value = value;
  body.append(reader);
  return () => reader.remove();
}
