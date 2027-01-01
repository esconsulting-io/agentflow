import { notifyArtifactAction, registerButton, registerInlineAlert, registerWorkbookReader } from '@es-agentflow/acorn-ui-elements';
import type { ChatWorkspaceArtifact, WorkbookReaderElement, WorkbookSheet } from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, artifactRows, artifactText, positiveInteger } from './chat-artifact-data.js';
import { downloadControl, saveArtifactBlob } from './chat-saved-artifact-files.js';
import type { ChatArtifact, ChatArtifactSelection } from './live-chat.js';

type PreparedBody = Extract<Extract<ChatWorkspaceArtifact, { status: 'ready' }>['body'], { kind: 'prepared' }>;
const workbooks = new WeakMap<ChatArtifactSelection, ReturnType<typeof prepareWorkbook>>();

function workbookSheets(content: Record<string, unknown>): WorkbookSheet[] {
  const inputs = new Map(artifactRows(content.sheets).map(sheet => [sheet.name, artifactRecord(sheet.cells)]));
  const names = new Set<string>();
  return artifactRows(artifactRecord(content.calculation).sheets).flatMap(sheet => {
    const name = artifactText(sheet.name);
    const rows = positiveInteger(sheet.row_count), columns = positiveInteger(sheet.column_count);
    if (!name?.trim() || names.has(name) || !rows || rows > 1_048_576 || !columns || columns > 16_384) return [];
    names.add(name);
    const inputCells = inputs.get(name) ?? {};
    const cells = Object.entries(artifactRecord(sheet.cells)).flatMap(([address, value]) => {
      const normalized = address.toUpperCase();
      const match = /^([A-Z]{1,3})([1-9]\d{0,6})$/.exec(normalized);
      if (!match || Number(match[2]) > rows) return [];
      const column = [...match[1]!].reduce((result, letter) => result * 26 + letter.charCodeAt(0) - 64, 0);
      if (column > columns) return [];
      const cell = artifactRecord(value);
      const formula = artifactText(artifactRecord(inputCells[address]).formula)?.trim();
      return [{
        address: normalized,
        text: artifactText(cell.display) ?? (cell.value == null ? '' : String(cell.value)),
        numeric: typeof cell.value === 'number',
        ...(formula ? { formula, resultAvailable: cell.value != null } : {}),
      }];
    });
    return [{ id: name, name, rows, columns, cells: [...new Map(cells.map(cell => [cell.address, cell])).values()] }];
  });
}

function mountWorkbook(body: HTMLElement, actions: HTMLElement, initial: ChatArtifact) {
  registerWorkbookReader();
  registerButton();
  registerInlineAlert();
  const doc = body.ownerDocument;
  const reader = doc.createElement('acorn-workbook-reader') as WorkbookReaderElement;
  const lifetime = new AbortController();
  const { signal } = lifetime;
  let source = initial;
  const { owner, button } = downloadControl(doc, 'Download XLSX');

  const alert = doc.createElement('acorn-inline-alert');
  alert.setAttribute('tone', 'danger');
  const message = doc.createElement('div');
  message.dataset.acornInlineAlertMessage = '';
  message.textContent = 'Couldn’t download the workbook. Try again.';
  alert.append(message);

  function update(next: ChatArtifact) {
    const sheets = workbookSheets(artifactRecord(next.content));
    reader.value = { id: next.id, label: next.title.trim() || 'Workbook', sheets };
    source = next;
    actions.hidden = !sheets.length || source.generating || !source.download;
    if (actions.hidden) alert.remove();
  }

  update(initial);
  body.classList.add('chat-spreadsheet-artifact');
  body.append(reader);
  actions.append(owner);
  button.addEventListener('click', async () => {
    const download = source.download;
    if (!download || actions.hidden || owner.loading) return;
    const filename = (source.title.trim() || 'Workbook') + '.xlsx';
    owner.loading = true;
    alert.remove();
    try {
      const blob = await download('xlsx', signal);
      if (!signal.aborted) {
        saveArtifactBlob(blob, filename, doc);
        notifyArtifactAction(body, 'XLSX download started.');
      }
    } catch {
      if (!signal.aborted && !actions.hidden) body.append(alert);
    } finally {
      if (!signal.aborted) owner.loading = false;
    }
  }, { signal });
  return { update, dispose() {
    lifetime.abort();
    body.classList.remove('chat-spreadsheet-artifact');
    reader.remove();
    owner.remove();
    alert.remove();
  } };
}

function prepareWorkbook(initial: ChatArtifact) {
  let source = initial;
  let view: ReturnType<typeof mountWorkbook> | undefined;
  const body: PreparedBody = { kind: 'prepared', actionPlacement: 'header', mount(element, actions) {
    const mounted = mountWorkbook(element, actions, source);
    view = mounted;
    return () => {
      if (view === mounted) view = undefined;
      mounted.dispose();
    };
  } };
  return { body, update(next: ChatArtifact) {
    if (source === next) return;
    view?.update(next);
    source = next;
  } };
}

export function projectWorkbook(selection: ChatArtifactSelection, source: ChatArtifact): PreparedBody {
  const workbook = workbooks.get(selection);
  if (workbook) {
    workbook.update(source);
    return workbook.body;
  }
  const prepared = prepareWorkbook(source);
  workbooks.set(selection, prepared);
  return prepared.body;
}
