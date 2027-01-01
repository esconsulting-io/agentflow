import { notifyArtifactAction, registerBox, registerDialog, registerHeading, registerInput, registerText } from '@es-agentflow/acorn-ui-elements';
import type { DialogElement } from '@es-agentflow/acorn-ui-elements';
import { artifactIconControl } from './chat-saved-artifact-files.js';
import type { ChatArtifact } from './live-chat.js';

/** Bind a decision to the revision the user opened. The server recalculates before accepting it. */
export function worksheetManager(body: HTMLElement, signal: AbortSignal) {
  registerBox();
  registerDialog();
  registerHeading();
  registerText();
  registerInput();
  const doc = body.ownerDocument;
  const manage = artifactIconControl(doc, 'Manage worksheets', 'table');
  const dialog = doc.createElement('acorn-dialog') as DialogElement;
  dialog.finalFocusElement = manage.button;
  const content = doc.createElement('section');
  content.dataset.acornDialogContent = '';
  const header = doc.createElement('header');
  const title = doc.createElement('h2');
  title.dataset.acornDialogTitle = '';
  title.textContent = "Manage worksheets";
  const heading = doc.createElement('acorn-heading');
  heading.setAttribute('size', 'sm');
  heading.append(title);
  header.append(heading);
  const main = doc.createElement('div');
  main.dataset.acornDialogBody = '';
  const box = doc.createElement('acorn-box');
  const form = doc.createElement('form');
  form.id = 'worksheets-' + crypto.randomUUID();
  form.className = 'chat-worksheet-manager';
  box.append(form);
  main.append(box);
  const footer = doc.createElement('footer');
  content.append(header, main, footer);
  dialog.append(content);
  body.append(dialog);
  const cancel = doc.createElement('acorn-button');
  cancel.setAttribute('variant', 'ghost');
  const close = doc.createElement('button');
  close.type = 'button';
  close.dataset.acornDialogClose = '';
  close.textContent = 'Cancel';
  cancel.append(close);
  const action = doc.createElement('acorn-button');
  const submit = doc.createElement('button');
  submit.type = 'submit';
  action.append(submit);
  submit.setAttribute('form', form.id);
  footer.append(cancel, action);
  const field = doc.createElement('acorn-input');
  const input = doc.createElement('input');
  input.placeholder = 'New worksheet name';
  input.setAttribute('aria-label', input.placeholder);
  input.maxLength = 31;
  field.append(input);
  const feedback = doc.createElement('div');
  feedback.setAttribute('role', 'alert');
  let pending = false;
  dialog.controlled = true;
  dialog.addEventListener('dialog-open-change', event => {
    if (!pending) dialog.open = (event as CustomEvent<{ open: boolean }>).detail.open;
  });
  function update(save: ChatArtifact['saveWorkbook'], workbookTitle: string, sheets: Record<string, unknown>[]) {
    dialog.open = false;
    manage.owner.hidden = !save;
    form.onsubmit = null;
    manage.button.onclick = save ? () => {
      let deleting: number | undefined;
      close.textContent = 'Cancel';
      feedback.textContent = '';
      title.textContent = 'Manage worksheets';
      form.replaceChildren();
      for (const [index, sheet] of sheets.entries()) {
        const row = doc.createElement('div');
        const label = doc.createElement('acorn-text');
        label.setAttribute('size', 'sm');
        const name = doc.createElement('span');
        name.textContent = String(sheet.name);
        label.append(name);
        row.append(label);
        if (sheets.length > 1) {
          const remove = artifactIconControl(doc, 'Delete ' + label.textContent, 'trash');
          remove.button.onclick = () => {
            deleting = index;
            title.textContent = 'Delete worksheet?';
            const message = doc.createElement('acorn-text');
            message.setAttribute('size', 'sm');
            const description = doc.createElement('span');
            description.textContent = '“' + label.textContent + '” and all its cells will be deleted. This cannot be undone.';
            message.append(description);
            feedback.textContent = '';
            form.replaceChildren(message, feedback);
            action.hidden = false;
            action.setAttribute('variant', 'destructive');
            submit.textContent = 'Delete worksheet';
            close.focus();
          };
          row.append(remove.owner);
        }
        form.append(row);
      }
      input.value = '';
      input.oninput = () => { feedback.textContent = ''; };
      action.setAttribute('variant', 'primary');
      action.hidden = sheets.length >= 16;
      if (!action.hidden) form.append(field);
      else feedback.textContent = 'This workbook has reached the 16-sheet limit.';
      form.append(feedback);
      submit.textContent = 'Add worksheet';
      dialog.initialFocusElement = action.hidden ? close : input;
      dialog.open = true;
      form.onsubmit = async event => {
        event.preventDefault();
        if (pending || !dialog.open || action.hidden || signal.aborted) return;
        const name = input.value.trim();
        if (deleting === undefined) {
          if (!name || /[[\]:*?/\\]|^'|'$/.test(name)) {
            feedback.textContent = 'Use a name without brackets, colons, slashes, * or ? and no outer apostrophes.';
            input.focus();
            return;
          }
          if (sheets.some(sheet => String(sheet.name).toLowerCase() === name.toLowerCase())) {
            feedback.textContent = 'A worksheet already has this name.';
            input.focus();
            return;
          }
        }
        const next = deleting === undefined ? [...sheets, { name, cells: {} }] : sheets.filter((_, index) => index !== deleting);
        pending = form.inert = close.disabled = true;
        action.setAttribute('loading', '');
        try {
          await save({ title: workbookTitle, sheets: next }, signal);
        } catch {
          if (signal.aborted || !dialog.open) return;
          title.textContent = 'Check the workbook';
          feedback.textContent = deleting === undefined
            ? 'Couldn’t confirm the new worksheet. Reopen the workbook to check.'
            : 'Couldn’t confirm deletion. Reopen the workbook and check for formulas that use this sheet.';
          form.replaceChildren(feedback);
          action.hidden = true;
          close.textContent = 'Close';
          return;
        } finally {
          pending = form.inert = close.disabled = false;
          action.removeAttribute('loading');
          if (dialog.open && action.hidden) close.focus();
        }
        if (!signal.aborted) {
          dialog.open = false;
          notifyArtifactAction(body, deleting === undefined ? 'Worksheet added.' : 'Worksheet deleted.');
        }
      };
    } : null;
  }
  return { owner: manage.owner, update, dispose() { dialog.remove(); manage.owner.remove(); } };
}
