import type { Directive } from 'vue';
import { registerButton } from '@es-agentflow/acorn-ui-elements';
import './responsive-columns.css';
import shadowStyles from './responsive-columns.css?inline';

type Column = string | number;
interface ColumnPolicy {
  drop: readonly Column[];
  inline?: readonly Column[];
  identity?: Column;
  dynamic?: 'fields' | 'runs' | 'workbook';
  reveal?: boolean;
  matches?: (table: HTMLTableElement) => boolean;
}

const columns = (drop: readonly Column[], options?: Omit<ColumnPolicy, 'drop'>): ColumnPolicy => ({ drop, ...options });
const inline = (drop: readonly Column[], identity: string | number = 0): ColumnPolicy => columns(drop, { inline: drop, identity });
const report = (drop: readonly string[]): ColumnPolicy => columns(drop, { reveal: true });

export const tableColumns = {
  scopedResources: columns(['Set by']),
  assignedResources: columns(['Description', 'Availability'], { matches: table => Boolean(table.closest('[data-acorn-assignment-selected]')) }),
  mcpServers: columns(['Description', 'Tools', 'Credentials', 'Connection test'], { reveal: true }),
  toolParameters: inline([1]),
  integrationReferences: inline(['Authentication']),
  mentions: report(['Description', 'Provider', 'Trigger']),
  modelProviders: columns(['Models']),
  providerKeys: inline(['Platform key', 'Tenant key']),
  models: columns(['Model ID', 'Availability'], { inline: ['Availability'], reveal: true }),
  workspaceFiles: columns(['Size', 'Type']),
  knowledgeFiles: columns(['Knowledge Base', 'Type', 'Updated']),
  knowledgeContent: columns(['Chunk'], { reveal: true }),
  wiki: columns(['Updated']),
  conversations: columns(['Topics', 'Owner', 'Agent', 'Feedback', 'Source scope'], { reveal: true }),
  settingsRuns: columns([], { dynamic: 'runs', reveal: true }),
  instructionsRuns: columns([], { dynamic: 'runs', identity: 0, reveal: true }),
  topicTotals: inline(['Conversations']),
  topicWeek: inline(['Conversations', 'Share']),
  topicFeedback: inline(['Thumbs down', 'Thumbs up']),
  questionEditor: columns(['Turn'], { identity: 'Question' }),
  evaluationSummary: columns(['False failures', 'False passes', '95% confidence interval'], { inline: ['False passes', 'False failures', '95% confidence interval'] }),
  leaderboard: report(['Tokens', 'Tokens per attempt', 'Latency', 'Latency p50 · p90', 'Cost', 'Cost per attempt', 'Scored / planned', 'Progress', 'Scoring coverage (%)', 'Δ accuracy', 'Accuracy (%)', 'Rank']),
  questionResults: columns(['Passed', 'Attempts', 'Attempt'], { identity: 'Verdict' }),
  candidateRanking: report(['Tokens / attempt', 'Latency', 'Cost / attempt', 'Scoring coverage', 'Accuracy vs. baseline', 'Task success']),
  previewQuestions: report(['Matching attempts']),
  userBudgets: columns(['Cap used', 'Cap'], { reveal: true }),
  accountCosts: report(['Requests']),
  userCosts: report(['Requests']),
  userModelCosts: report(['Provider']),
  scopeCosts: report(['Funding source', 'Monthly budget']),
  costValues: columns(['Cache writes', 'Uncached', 'Reasoning', 'Completion', 'Cost'], { inline: ['Cost'], reveal: true }),
  modelCostValues: columns([], { dynamic: 'fields', inline: [1], reveal: true }),
  cachingModels: report(['Reasoning', 'Output', 'Cache writes', 'Uncached', 'Input', 'Calls', 'Cache reads', 'Cost']),
  trend: columns(['Avg', 'Spend', 'Requests'], { inline: ['Spend', 'Requests'], reveal: true }),
  scopeUsage: report(['Tokens', 'Conversations']),
  usageUsers: report(['Principal', 'Avg latency', 'Failed', 'Tool calls', 'Chats']),
  usageAgents: report(['Avg latency', 'Failed', 'Tool calls', 'Chats', 'Conversations']),
  heatmap: report(['Active users', 'Tool calls', 'Sub-agent calls', 'Requests']),
  fields: columns([], { dynamic: 'fields', reveal: true }),
  workbook: columns([], { dynamic: 'workbook', reveal: true }),
  tasks: report(['Record', 'Assignee(s)', 'Due Date']),
  tasksPreview: report(['Record', 'Assignee', 'Due', 'Priority']),
  chart: columns(['Color value', 'Detail'], { dynamic: 'fields', inline: [1], reveal: true }),
} as const;

const hiddenAttribute = 'data-responsive-column-hidden';
const detailsAttribute = 'data-responsive-column-details';
const spanAttribute = 'data-responsive-column-span';
const compactAttribute = 'data-responsive-table-compact';
const measuringAttribute = 'data-responsive-table-measuring';
const policyAttribute = 'data-responsive-table-policy';
const requiredColumn = '[data-responsive-column-required]';
const normalize = (text: string | null | undefined) => text?.replace(/\s+/g, ' ').trim().toLowerCase() ?? '';

function columnLabel(cell: HTMLTableCellElement) {
  if (cell.hasAttribute('data-acorn-table-actions')) return 'Actions';
  const label = cell.getAttribute('aria-label');
  if (label) return label;
  return (cell.querySelector<HTMLElement>('[data-acorn-table-header-action]') ?? cell).textContent?.trim() ?? '';
}

function rowCells(row: HTMLTableRowElement, count: number) {
  const cells = [...row.cells];
  return cells.length === count && cells.every(cell => cell.colSpan === 1 && cell.rowSpan === 1) ? cells : null;
}

function restoreSpans(table: HTMLTableElement) {
  for (const cell of table.querySelectorAll<HTMLTableCellElement>(`[${spanAttribute}]`)) {
    const [original, compact] = cell.getAttribute(spanAttribute)!.split(':').map(Number);
    if (cell.colSpan === compact) cell.colSpan = original;
    cell.removeAttribute(spanAttribute);
  }
}

function applyColumns(table: HTMLTableElement, port: HTMLElement, policy: ColumnPolicy, expanded: boolean) {
  const heading = table.tHead?.rows[0] ?? table.tBodies[0]?.rows[0];
  if (!heading || !port.clientWidth || !table.getClientRects().length) return false;
  restoreSpans(table);
  for (const detail of table.querySelectorAll(`[${detailsAttribute}]`)) detail.remove();
  for (const node of table.querySelectorAll(`[${hiddenAttribute}]`)) node.removeAttribute(hiddenAttribute);
  table.removeAttribute(compactAttribute);

  const headers = [...heading.cells], count = headers.length;
  if (count < 2) return false;

  const labels = table.tHead ? headers.map(columnLabel) : [];
  const index = (key: Column) => typeof key === 'number' ? key : labels.findIndex(label => normalize(label) === normalize(key));
  const identity = Math.max(0, index(policy.identity ?? 0));
  const active = table.getRootNode() instanceof ShadowRoot
    ? (table.getRootNode() as ShadowRoot).activeElement : table.ownerDocument.activeElement;
  const candidates = policy.drop.map(index).filter(i => i >= 0 && i < count);
  if (policy.dynamic) {
    const minimum = policy.dynamic === 'runs' ? (policy.identity === undefined ? 3 : 2) : 1;
    for (let i = count - 1; i >= minimum; i--) {
      if (identity !== i && !candidates.includes(i)) candidates.push(i);
    }
  }
  const rows = Array.from(table.rows).flatMap(row => {
    const cells = rowCells(row, count);
    return cells ? [cells] : [];
  });
  const cols = [...table.querySelectorAll<HTMLTableColElement>(':scope > colgroup > col')];
  const inlineColumns = new Set(policy.inline?.map(index));
  if (expanded || !candidates.length || policy.dynamic === 'workbook' && rows.length !== table.rows.length) return false;

  const available = port.clientWidth;
  const workbookWidth = () => cols.reduce((width, col) => col.hasAttribute(hiddenAttribute)
    ? width : width + (Number.parseFloat(col.style.width) || col.getBoundingClientRect().width), 0);
  const renderedWidth = () => policy.dynamic === 'workbook'
    ? workbookWidth() : Math.max(table.getBoundingClientRect().width, table.scrollWidth);
  const hasOverflow = renderedWidth() > available + 1;
  if (!hasOverflow) return false;
  table.setAttribute(measuringAttribute, '');
  let dropped = false;
  try {
    for (const i of candidates) {
      if (dropped && renderedWidth() <= available + 1) break;
      const sourceHeader = headers[i];
      const sort = sourceHeader.getAttribute('aria-sort');
      if (sort === 'ascending' || sort === 'descending' || sourceHeader.hasAttribute('data-acorn-table-actions') ||
        policy.dynamic === 'workbook' && sourceHeader.hasAttribute('data-selected') ||
        sourceHeader.hidden ||
        rows.some(cells => cells[i].querySelector(requiredColumn) || cells[i].contains(active))) continue;

      for (const cells of rows) {
        const source = cells[i];
        if (source.parentElement?.parentElement !== table.tHead && inlineColumns.has(i) && identity !== i) {
          const value = source.textContent?.trim();
          if (value && (policy.identity !== 'Verdict' || /^(?:—|-|not judged|unscored|unjudged|\s*)$/i.test(cells[identity].textContent?.trim() ?? ''))) {
            const detail = table.ownerDocument.createElement('span');
            detail.setAttribute(detailsAttribute, '');
            detail.textContent = `${labels[i] || 'Type'}: ${value}`;
            cells[identity].append(detail);
          }
        }
        source.setAttribute(hiddenAttribute, '');
      }
      if (cols.length === count) cols[i].setAttribute(hiddenAttribute, '');
      dropped = true;
    }
  } finally {
    table.removeAttribute(measuringAttribute);
  }
  table.toggleAttribute(compactAttribute, dropped);
  if (dropped) {
    const visible = headers.filter(header => !header.hidden && !header.hasAttribute(hiddenAttribute)).length;
    for (const row of table.rows) {
      const cell = row.cells[0];
      if (row.cells.length !== 1 || !cell || cell.colSpan !== count || visible === count) continue;
      cell.setAttribute(spanAttribute, `${count}:${visible}`);
      cell.colSpan = visible;
    }
  }
  return dropped;
}

function tablePort(table: HTMLTableElement) {
  return table.closest<HTMLElement>('acorn-table') ?? table.parentElement;
}

function fullColumnsControl(port: HTMLElement, label: string, toggle: () => void) {
  registerButton();
  const owner = port.ownerDocument.createElement('acorn-button');
  owner.setAttribute('variant', 'ghost');
  owner.setAttribute('size', 'sm');
  const button = port.ownerDocument.createElement('button');
  button.type = 'button';
  button.textContent = 'Show all columns';
  button.setAttribute('aria-label', label ? `Show all columns for ${label}` : 'Show all columns');
  button.setAttribute('aria-pressed', 'false');
  button.addEventListener('click', toggle);
  owner.hidden = true;
  owner.append(button);
  owner.setAttribute('data-responsive-table-control', '');
  const collection = port.closest<HTMLElement>('acorn-collection');
  const anchor = collection ?? port;
  if (anchor.slot) owner.slot = anchor.slot;
  if (collection) collection.after(owner);
  else port.before(owner);
  return { owner, button };
}

function observeTable(table: HTMLTableElement, policy: ColumnPolicy) {
  const port = tablePort(table);
  const view = table.ownerDocument.defaultView;
  if (!port || !view) return () => {};
  let frame = 0, expanded = false;
  const control = policy.reveal ? fullColumnsControl(port, table.getAttribute('aria-label') ?? table.caption?.textContent ?? '', () => {
    expanded = !expanded;
    control?.button.setAttribute('aria-pressed', String(expanded));
    schedule();
  }) : null;
  const refresh = () => {
    frame = 0;
    const dropped = applyColumns(table, port, policy, expanded);
    if (control) {
      const hide = !expanded && !dropped;
      if (hide && control.button === table.ownerDocument.activeElement) {
        table.tabIndex = -1;
        table.focus({ preventScroll: true });
      }
      control.owner.toggleAttribute('hidden', hide);
    }
    mutations.takeRecords();
  };
  function schedule() {
    if (!frame) frame = view!.requestAnimationFrame(refresh);
  }

  const workbook = policy.dynamic === 'workbook' ? table.closest('acorn-workbook-reader') : undefined;
  function restoreForWorkbookNavigation(event: Event) {
    if (!(event instanceof KeyboardEvent) || !/^(?:Arrow\w+|PageUp|PageDown|Home|End|Enter)$/.test(event.key)) return;
    for (const hidden of table.querySelectorAll(`[${hiddenAttribute}]`)) hidden.removeAttribute(hiddenAttribute);
    schedule();
  }

  const mutations = new MutationObserver(schedule);
  mutations.observe(table, { subtree: true, childList: true, characterData: true, attributes: true,
    attributeFilter: ['aria-sort', 'hidden', ...(policy.dynamic === 'workbook' ? ['data-selected'] : [])] });
  const resize = new ResizeObserver(schedule);
  resize.observe(port);
  table.addEventListener('focusout', schedule);
  workbook?.addEventListener('keydown', restoreForWorkbookNavigation, true);
  schedule();
  return () => {
    view.cancelAnimationFrame(frame);
    mutations.disconnect();
    resize.disconnect();
    table.removeEventListener('focusout', schedule);
    workbook?.removeEventListener('keydown', restoreForWorkbookNavigation, true);
    control?.owner.remove();
    table.removeAttribute(compactAttribute);
    restoreSpans(table);
    for (const hidden of table.querySelectorAll(`[${hiddenAttribute}]`)) hidden.removeAttribute(hiddenAttribute);
    for (const detail of table.querySelectorAll(`[${detailsAttribute}]`)) detail.remove();
  };
}

function observeResponsiveTables(host: HTMLElement | ShadowRoot, resolve: (table: HTMLTableElement) => ColumnPolicy | undefined) {
  const attached = new Map<HTMLTableElement, { policy: ColumnPolicy; dispose: () => void }>();
  const sync = () => {
    for (const [table, current] of attached) {
      if ((table === host || host.contains(table)) && resolve(table) === current.policy) continue;
      current.dispose();
      attached.delete(table);
    }
    const tables = host instanceof HTMLTableElement ? [host] : host.querySelectorAll('table');
    for (const table of tables) {
      if (attached.has(table)) continue;
      const policy = resolve(table);
      if (policy) attached.set(table, { policy, dispose: observeTable(table, policy) });
    }
  };
  const observer = new MutationObserver(records => {
    if (records.some(record => record.type === 'attributes' || [...record.addedNodes, ...record.removedNodes].some(node =>
      node instanceof Element && (node.matches('table') || node.querySelector('table'))))) sync();
  });
  observer.observe(host, { subtree: true, childList: true, attributes: true, attributeFilter: [policyAttribute] });
  sync();
  return () => {
    observer.disconnect();
    for (const current of attached.values()) current.dispose();
  };
}

const cleanup = new WeakMap<HTMLElement, () => void>();
export const vResponsiveColumns: Directive<HTMLElement, ColumnPolicy | undefined> = {
  mounted(element, binding) {
    const policy = binding.value;
    if (policy) cleanup.set(element, observeResponsiveTables(element, table => policy.matches?.(table) !== false ? policy : undefined));
  },
  updated(element, binding) {
    if (binding.value === binding.oldValue) return;
    cleanup.get(element)?.();
    cleanup.delete(element);
    const policy = binding.value;
    if (policy) cleanup.set(element, observeResponsiveTables(element, table => policy.matches?.(table) !== false ? policy : undefined));
  },
  beforeUnmount(element) {
    cleanup.get(element)?.();
    cleanup.delete(element);
  },
};

function generatedPolicy(table: HTMLTableElement) {
  const key = table.closest(`[${policyAttribute}]`)?.getAttribute(policyAttribute);
  if (key && Object.hasOwn(tableColumns, key)) {
    const policy: ColumnPolicy = tableColumns[key as keyof typeof tableColumns];
    if (policy.matches?.(table) !== false) return policy;
  }
  if (table.matches('[data-acorn-workbook-grid]')) return tableColumns.workbook;
  if (table.closest('[data-acorn-report-workflow], .chat-csv-artifact-preview, acorn-table-reader[data-acorn-renderer-node-id="records"]')) return;
  if (table.closest('acorn-records-table-reader, acorn-table-reader')) return tableColumns.fields;
  if (table.matches('[aria-label="Tasks preview"]')) return tableColumns.tasksPreview;
  if (table.closest('[data-acorn-tasks-table-workflow]')) return tableColumns.tasks;
}

export function observeGeneratedTableColumns(root: HTMLElement) {
  const stopTables = observeResponsiveTables(root, generatedPolicy);
  const charts = new Map<HTMLElement, () => void>();
  const sync = () => {
    for (const [chart, stop] of charts) {
      if (root.contains(chart)) continue;
      stop();
      charts.delete(chart);
    }
    for (const chart of root.querySelectorAll<HTMLElement>('acorn-chart')) {
      const shadow = chart.shadowRoot;
      if (!shadow || charts.has(chart)) continue;
      const style = chart.ownerDocument.createElement('style');
      style.textContent = shadowStyles;
      shadow.append(style);
      const stop = observeResponsiveTables(shadow, table => table.parentElement?.matches('acorn-table.table') ? tableColumns.chart : undefined);
      charts.set(chart, () => { stop(); style.remove(); });
    }
  };
  const observer = new MutationObserver(records => {
    if (records.some(record => [...record.addedNodes, ...record.removedNodes].some(node =>
      node instanceof Element && (node.matches('acorn-chart') || node.querySelector('acorn-chart'))))) sync();
  });
  observer.observe(root, { subtree: true, childList: true });
  sync();
  return () => {
    stopTables();
    observer.disconnect();
    for (const stop of charts.values()) stop();
  };
}
