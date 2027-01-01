import Papa from 'papaparse';
import type { FilePreviewIdentity, TableReaderValue } from '@es-agentflow/acorn-ui-elements';

const hasContent = (cells: string[]) => cells.some(cell => cell.trim() !== '');

export function csvArtifactTable(file: FilePreviewIdentity, text: string): TableReaderValue {
  const source = text.replace(/^\uFEFF?(?:[ \t]*(?:\r\n|\n|\r))+/, '');
  const { data } = Papa.parse<string[]>(source, { delimitersToGuess: [',', ';', '\t', '|'] });
  const [header = [], ...records] = data.filter(cells => cells.length > 1 || hasContent(cells));
  const rows = records.filter(hasContent);
  const headers = rows.length || hasContent(header) ? header : [];
  const columns = headers.map((label, index) => ({ id: `column-${index}`, label: label.trim() || `Column ${index + 1}` }));

  return {
    id: file.key,
    label: `${file.name} preview`,
    columns,
    rows: rows.map((row, index) => ({ id: `row-${index}`, cells: columns.map((_, column) => row[column] ?? '') })),
    searchable: true,
    paginated: true,
    pageSize: 10,
    striped: true,
    density: 'compact',
    showHeadersWhenEmpty: true,
  };
}
