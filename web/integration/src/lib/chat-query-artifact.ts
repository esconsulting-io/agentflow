import type { QueryCell, QueryColumn, QueryReaderValue } from '@es-agentflow/acorn-ui-elements';
import { artifactRows, artifactText } from './chat-artifact-data.js';

function cell(value: unknown, kind: QueryColumn['kind']): QueryCell {
  if (value == null) return null;
  if (kind === 'binary' && typeof value === 'string') return { kind: 'binary', text: value };
  if (kind === 'json' || typeof value === 'object') return { kind: 'json', text: JSON.stringify(value) };
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return value;
  throw new TypeError('Invalid warehouse cell.');
}

export function warehouseQuery(id: string, title: string, data: Record<string, unknown>): QueryReaderValue {
  const records = artifactRows(data.records);
  const metadata = new Map(artifactRows(data.columns).map(column => [column.name, column]));
  const fields = Array.isArray(data.fields) && data.fields.length ? data.fields
    : metadata.size ? [...metadata.keys()] : Object.keys(records[0] ?? {});
  const columns: QueryColumn[] = fields.map(name => {
    const column = metadata.get(name);
    const family = column?.type_family;
    const scale = column?.scale;
    return {
      id: name, label: name, type: artifactText(column?.type),
      kind: family === 'variant' ? 'json' : family === 'numeric' || family === 'temporal' ||
        family === 'boolean' || family === 'binary' ? family : 'text',
      scale: typeof scale === 'number' && Number.isInteger(scale) && scale >= 0 && scale <= 20 ? scale : undefined,
    };
  });
  return {
    id, title, columns, sql: artifactText(data.sql_executed), truncated: data.truncated === true,
    limit: typeof data.effective_limit === 'number' ? data.effective_limit : undefined,
    validation: Array.isArray(data.validation_issues) ? data.validation_issues : undefined,
    rows: records.map((record, index) => ({
      id: String(index), cells: columns.map(column => cell(record[column.id], column.kind)),
    })),
  };
}
