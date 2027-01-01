import { worksheetManager } from './chat-worksheet-manager.js';
import { notifyArtifactAction, registerButton, registerInlineAlert, registerWorkbookReader } from '@es-agentflow/acorn-ui-elements';
import type { ChatWorkspaceArtifact, WorkbookReaderElement, WorkbookSheet } from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, artifactRows, artifactText, positiveInteger } from './chat-artifact-data.js';
import { downloadControl, saveArtifactBlob } from './chat-saved-artifact-files.js';
import type { ChatArtifact, ChatArtifactSelection } from './live-chat.js';

type PreparedBody = Extract<Extract<ChatWorkspaceArtifact, { status: 'ready' }>['body'], { kind: 'prepared' }>;
const workbooks = new WeakMap<ChatArtifactSelection, ReturnType<typeof prepareWorkbook>>();

function workbookSheets(content: Record<string, unknown>): WorkbookSheet[] {
  const inputs = new Map(artifactRows(content.sheets).map(sheet => [sheet.name, sheet]));
  const names = new Set<string>();
  return artifactRows(artifactRecord(content.calculation).sheets).flatMap(sheet => {
    const name = artifactText(sheet.name);
    const rows = positiveInteger(sheet.row_count), columns = positiveInteger(sheet.column_count);
    if (!name?.trim() || names.has(name) || !rows || rows > 1_048_576 || !columns || columns > 16_384) return [];
    names.add(name);
    const input = inputs.get(name), inputCells = artifactRecord(input?.cells);
    const calculated = artifactRecord(sheet.cells);
    const cells = Object.keys({...inputCells, ...calculated}).flatMap(address => {
      const normalized = address.toUpperCase();
      const match = /^([A-Z]{1,3})([1-9]\d{0,6})$/.exec(normalized);
      if (!match || Number(match[2]) > rows) return [];
      const column = [...match[1]!].reduce((result, letter) => result * 26 + letter.charCodeAt(0) - 64, 0);
      if (column > columns) return [];
      const cell = artifactRecord(calculated[address]);
      const style = artifactRecord(inputCells[address]);
      const formula = artifactText(artifactRecord(inputCells[address]).formula)?.trim();
      return [{
        address: normalized,
        text: artifactText(cell.display) ?? (cell.value == null ? '' : String(cell.value)),
        raw: typeof cell.value === 'number' || typeof cell.value === 'string' || typeof cell.value === 'boolean' ? cell.value : undefined,
        derived: !Object.hasOwn(inputCells, address),
        bold: style.bold === true, italic: style.italic === true, underline: style.underline === true,
        wrap: style.wrap === true, font_name: artifactText(style.font_name), font_size: positiveInteger(style.font_size) || undefined,
        number_format: artifactText(style.number_format), font_color: artifactText(style.font_color),
        fill: artifactText(style.fill), borders: style.borders as string[] | undefined,
        numeric: typeof cell.value === 'number',
        ...(formula ? { formula, resultAvailable: cell.value != null } : {}),
      }];
    });
    return [{
      columnSizes: Object.entries(artifactRecord(input?.column_widths)).map(([key,width])=>({column:Number(key)-1,width:width as number})),
      rowSizes: Object.entries(artifactRecord(input?.row_heights)).map(([key,height])=>({row:Number(key)-1,height:height as number})),
      hiddenRows: input?.hidden_rows as number[] | undefined,
      hiddenColumns: input?.hidden_columns as number[] | undefined,
      id: name, name, rows, columns, cells: [...new Map(cells.map(cell => [cell.address, cell])).values()] }];
  });
}

function cellInput(input: string) {
  if (input.startsWith('=')) return { formula: input };
  if (input.startsWith("'")) return { value: input.slice(1) };
  if (!input) return { value: null };
  if (/^(true|false)$/i.test(input)) return { value: input.toLowerCase() === 'true' };
  // Preserve identifiers with leading zeros and integers beyond JS precision as text.
  if (/^[+-]?(?:(?:0|[1-9]\d*)(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(input)) {
    const value = Number(input);
    if (Number.isFinite(value) && (!Number.isInteger(value) || Number.isSafeInteger(value))) return { value };
  }
  return { value: input };
}

type Snapshot = {title:string; sheets:Record<string,unknown>[]};
function mountWorkbook(body: HTMLElement, actions: HTMLElement, initial: ChatArtifact, history:{undo:Snapshot[];redo:Snapshot[];revision?:string}) {
  registerWorkbookReader();
  registerButton();
  registerInlineAlert();
  const doc = body.ownerDocument;
  const reader = doc.createElement('acorn-workbook-reader') as WorkbookReaderElement;
  const lifetime = new AbortController();
  const { signal } = lifetime;
  const manager = worksheetManager(body, signal);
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
    source = next;
    const { title, sheets: inputs } = artifactRecord(next.content);
    const interactive = sheets.every(sheet => sheet.rows <= 1000 && sheet.columns <= 50);
    const editable = interactive && !next.generating && typeof title === 'string' && Array.isArray(inputs) && inputs.length === sheets.length
      && sheets.length > 0 && sheets.every((sheet, index) => sheet.name === inputs[index]?.name);
    const save = editable ? next.saveWorkbook : undefined;
    if (history.revision !== next.workbookRevision) {
      history.undo.length = history.redo.length = 0;
      history.revision = next.workbookRevision;
    }
    const commit = async (changes:Snapshot & {edit?:object}, direction?:'undo'|'redo') => {
      if (!save || !editable) throw Error('Workbook is read only.');
      await save(changes, signal, (revision,content) => {
        if (direction) history[direction].pop();
        else history.redo.length = 0;
        const stack = direction === 'undo' ? history.redo : history.undo;
        stack.push({title,sheets:inputs});
        if (stack.length > 20) stack.shift();
        history.revision = revision;
        // A second edit can arrive before the conversation refresh publishes the accepted revision.
        if(content!==undefined && source===next) update({...next,workbookRevision:revision,content});
      },next.workbookRevision);
    };
    reader.value = {
      id: next.id, label: next.title.trim() || 'Workbook', sheets,
      interactive,
      canUndo: !!history.undo.length, canRedo: !!history.redo.length,
      editSheet: save && editable ? async (sheet, op) => {
        if (op.kind === 'undo' || op.kind === 'redo') {
          const previous = history[op.kind].at(-1);
          if (previous) await commit(previous, op.kind);
        } else if (op.kind === 'format' || op.kind === 'resize') {
          await commit({title,sheets:inputs.map(item=>{
            if(item.name!==sheet)return item;
            if(op.kind==='resize'){
              const key=op.axis==='column'?'column_widths':'row_heights';
              return {...item,[key]:{...item[key],[op.index]:op.size}};
            }
            const cells={...item.cells};
            for(const [address,patch] of Object.entries(op.cells)){
              cells[address]={...(cells[address]??{value:null}),...patch};
            }
            return {...item,cells};
          })});
        } else if (op.kind === 'hide' || op.kind === 'unhide') {
          const key = op.axis === 'row' ? 'hidden_rows' : 'hidden_columns';
          await commit({title, sheets: inputs.map(item => item.name !== sheet ? item : {
            ...item, [key]: op.kind === 'hide' ? [...(item[key] ?? []), op.index] : [],
          })});
        } else await commit({title, sheets: inputs, edit: {sheet, ...op}});
      } : undefined,
      saveCell: save && editable ? async (sheetId, address, input) => {
        const updated = inputs.map(sheet => {
          if (sheet.name !== sheetId) return sheet;
          const cells = { ...sheet.cells };
          const style = { ...cells[address] }; delete style.value; delete style.formula;
          if (!input && !Object.keys(style).length) delete cells[address];
          else cells[address] = { ...style, ...cellInput(input) };
          return { ...sheet, cells };
        });
        await commit({ title, sheets: updated });
      } : undefined,
    };
    manager.update(save ? changes => commit(changes) : undefined, editable ? title : '', editable ? inputs : []);
    owner.hidden = !sheets.length || source.generating || !source.download;
    actions.hidden = owner.hidden && manager.owner.hidden;
    if (actions.hidden) alert.remove();
  }

  update(initial);
  body.classList.add('chat-spreadsheet-artifact');
  body.append(reader);
  actions.append(manager.owner, owner);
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
    manager.dispose();
    reader.remove();
    owner.remove();
    alert.remove();
  } };
}

function prepareWorkbook(initial: ChatArtifact) {
  let source = initial;
  const history = {undo:[] as Snapshot[],redo:[] as Snapshot[]};
  let view: ReturnType<typeof mountWorkbook> | undefined;
  const body: PreparedBody = { kind: 'prepared', actionPlacement: 'header', mount(element, actions) {
    const mounted = mountWorkbook(element, actions, source, history);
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

export function projectWorkbook(selection: ChatArtifactSelection, source: ChatArtifact, canWrite = false): PreparedBody {
  if (source.saveWorkbook && (!canWrite || selection.ref.state === 'partial')) source = { ...source, saveWorkbook: undefined };
  const workbook = workbooks.get(selection);
  if (workbook) {
    workbook.update(source);
    return workbook.body;
  }
  const prepared = prepareWorkbook(source);
  workbooks.set(selection, prepared);
  return prepared.body;
}
