// @vitest-environment jsdom
import type { WorkbookReaderElement } from '@es-agentflow/acorn-ui-elements';
import { expect, test, vi } from 'vitest';
import { projectChatArtifact } from '../src/lib/live-chat-workspace-view.js';

test('losing write access retires a pending worksheet decision without losing the reader', () => {
  const ref = { id: 'book', type: 'spreadsheet', title: 'Budget', state: 'ready' as const };
  const content = { title: ref.title, sheets: [{ name: 'Plan', cells: {} }],
    calculation: { sheets: [{ name: 'Plan', row_count: 1, column_count: 1, cells: {} }] } };
  const saveWorkbook = vi.fn();
  const selection = { ref, status: 'ready' as const, value: { ...ref, content, generating: false, saveWorkbook } };
  const view = projectChatArtifact(selection, true);
  if (view?.status !== 'ready' || view.body.kind !== 'prepared') throw Error('Missing workbook');
  const element = document.createElement('div'), actions = document.createElement('div');
  const dispose = view.body.mount(element, actions);
  const reader = element.querySelector('acorn-workbook-reader');
  const manage = actions.querySelector<HTMLButtonElement>('button[aria-label="Manage worksheets"]')!;
  manage.click();
  const input = element.querySelector('input')!;
  input.value = 'Notes';
  projectChatArtifact(selection, false);
  element.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
  expect(saveWorkbook).not.toHaveBeenCalled();
  expect(manage.closest('acorn-button')?.hidden).toBe(true);
  expect(element.querySelector('acorn-workbook-reader')).toBe(reader);
  dispose();
});

test('history follows accepted workbook revisions and cannot undo a subsequent external edit', async () => {
  const ref = { id: 'book', type: 'spreadsheet', title: 'Budget', state: 'ready' as const };
  const sheets = [{ name: 'Plan', cells: { A1: { value: 1 } } }];
  const content = { title: ref.title, sheets,
    calculation: { sheets: [{ name: 'Plan', row_count: 1, column_count: 1, cells: { A1: { value: 1 } } }] } };
  const saveWorkbook = vi.fn(async (_changes, _signal, confirm) => confirm('second'));
  const selection = { ref, status: 'ready' as const,
    value: { ...ref, content, generating: false, saveWorkbook, workbookRevision: 'first' } };
  const view = projectChatArtifact(selection, true);
  if (view?.status !== 'ready' || view.body.kind !== 'prepared') throw Error('Missing workbook');
  const element = document.createElement('div');
  const dispose = view.body.mount(element, document.createElement('div'));
  const reader = element.querySelector('acorn-workbook-reader') as WorkbookReaderElement;
  await reader.value!.saveCell!('Plan', 'A1', '2');
  selection.value = { ...selection.value, workbookRevision: 'second' };
  projectChatArtifact(selection, true);
  expect(reader.value!.canUndo).toBe(true);
  selection.value = { ...selection.value, workbookRevision: 'third' };
  projectChatArtifact(selection, true);
  expect(reader.value!.canUndo).toBe(false);
  await reader.value!.editSheet!('Plan', { kind: 'undo' });
  expect(saveWorkbook).toHaveBeenCalledTimes(1);
  dispose();
});

test('one format edit preserves the authored formula, styles blank cells and keeps the prior revision intact', async () => {
  const ref = { id: 'style', type: 'spreadsheet', title: 'Plan', state: 'ready' as const };
  const formula = { formula: '=1+1', number_format: '0.00%', bold: true };
  const sheet = { name: 'Plan', cells: { A1: formula, B1: { value: null, fill: '#ffaa00' } }, column_widths: { '1': 180 } };
  const calculation = { sheets: [{ name: 'Plan', row_count: 1, column_count: 3, cells: { A1: { value: 2 } } }] };
  const content = { title: ref.title, sheets: [sheet], calculation };
  const saveWorkbook = vi.fn();
  const view = projectChatArtifact({ ref, status: 'ready', value: { ...ref, content, generating: false, saveWorkbook } }, true);
  if (view?.status !== 'ready' || view.body.kind !== 'prepared') throw Error('Missing workbook');
  const element = document.createElement('div');
  const dispose = view.body.mount(element, document.createElement('div'));
  const reader = element.querySelector('acorn-workbook-reader') as WorkbookReaderElement;
  const preview = reader.value!.sheets[0]!;
  expect(preview.columnSizes).toEqual([{column: 0, width: 180}]);
  expect(preview.cells.find(c=>c.address==='B1')).toMatchObject({text:'',fill:'#ffaa00'});
  await reader.value!.editSheet!('Plan',{kind:'format',cells:{A1:{italic:true},C1:{borders:['top']}}});
  expect(saveWorkbook).toHaveBeenCalledTimes(1);
  expect(saveWorkbook.mock.calls[0]![0]).toEqual({title:'Plan',sheets:[{...sheet,cells:{
    A1:{...formula,italic:true}, B1:sheet.cells.B1, C1:{value:null,borders:['top']},
  }}]});
  expect(formula).not.toHaveProperty('italic');
  const [changes,,accept]=saveWorkbook.mock.calls[0]!;
  accept('saved-format',{...changes,calculation});
  await reader.value!.editSheet!('Plan',{kind:'resize',axis:'column',index:1,size:200});
  const [resized,,acceptWidth,revision]=saveWorkbook.mock.calls[1]!;
  expect(revision).toBe('saved-format');
  expect(resized.sheets[0].cells.A1).toEqual({...formula,italic:true});
  acceptWidth('saved-width',{...resized,calculation});
  await reader.value!.editSheet!('Plan',{kind:'resize',axis:'row',index:1,size:44});
  expect(saveWorkbook.mock.calls[2]![3]).toBe('saved-width');
  expect(saveWorkbook.mock.calls[2]![0].sheets[0]).toMatchObject({column_widths:{'1':200},row_heights:{'1':44}});
  dispose();
});
