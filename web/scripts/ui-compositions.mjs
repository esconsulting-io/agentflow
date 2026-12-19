import { routedViews } from '../src/lib/routed-views.ts';
import { agentLabShell, workspaceSectionShell, workspaceSectionShells } from '../src/lib/workspace-navigation.ts';
import { parseAgentsRoute } from '../src/lib/agents.ts';
import { parseLabRoute } from '../src/lib/agent-lab.ts';
import { parseExplorerRoute } from '../src/lib/admin-explorer-route.ts';
import { isToolAuthoringRoute } from '../src/lib/tool-authoring.ts';

const manageResources = { id: 'bp_3267622a2da043f18898', name: 'Collection — Manage resources' };
const managedCollection = { blueprint: manageResources, surfaceHeader: 'required' };
const pageWithTabs = { id: 'bp_starter-page-with-tabs', name: 'Page with tabs' };
const collectionTab = {
  blueprint: { id: 'bp_d6ce3da0f07e413c93b9', name: 'Collection — Manage resources in a tab' },
};
const report = {
  blueprint: { id: 'bp_46b58cc923e84dd5b492', name: 'Report' },
};
const settingsSections = {
  blueprint: { id: 'bp_571eaf817a9541c1ac77', name: 'Settings sections' },
};
const sectionNavigationShell = {
  surfaceHeader: 'required',
  blueprint: { id: 'bp_1a29ded51050408ba7a8', name: 'Workspace with section navigation' },
};

const contracts = {
  'shell-navigation': { root: sectionNavigationShell },
  collection: {
    root: managedCollection,
    workspace: managedCollection,
    tab: collectionTab,
  },
  'record-directory': { workspace: { blueprint: { id: 'bp_starter-list-that-opens-a-full-page', name: 'List that opens a full page' } } },
  assignment: { workspace: { blueprint: { id: 'bp_0c806fbb68fc48e5a595', name: 'Collection — Assign resources' } } },
  'list-detail': { root: { blueprint: { id: 'bp_starter-list-with-side-panel', name: 'List with side panel' } } },
  tabbed: { root: { blueprint: pageWithTabs }, workspace: { blueprint: pageWithTabs } },
  comparison: { root: { blueprint: { id: 'bp_starter-side-by-side-comparison', name: 'Side-by-side comparison' } } },
  'stacked-settings': { workspace: settingsSections },
  report: { workspace: report, tab: report },
  settings: { section: settingsSections },
  'record-settings': { workspace: { gap: 'The agent form uses stacked fields inside record navigation.' } },
  'record-editor': { workspace: { gap: 'The editor has no dedicated live preview or publish step.' } },
  'configuration-form': { workspace: { ...settingsSections, reviewSurfaces: ['form', 'settings'] } },
  'provider-settings': { workspace: { gap: 'Provider and embedding controls share one model administration workspace.' } },
  'hierarchy-admin': { root: { gap: 'Scopes combine hierarchical account selection, creation and user permissions.' } },
  'authoring-workspace': { root: { gap: 'Chat and a draft registration panel support authoring without a live preview or publish step.' } },
  'conversation-workspace': { root: { blueprint: { id: 'bp_36b6cfdd538e4ccb8f4d', name: 'Inbox workspace' } } },
  other: { root: {}, workspace: {}, tab: {} },
};

export function compositionContract(type, placement) {
  return Object.hasOwn(contracts, type) && Object.hasOwn(contracts[type], placement) ? contracts[type][placement] : undefined;
}

export function routedCompositionContract(view) {
  return compositionContract(view.type, view.placement);
}

export function shellComposition(view) {
  const shell = workspaceSectionShell(view.path);
  if (!shell) return;
  const page = shell.pages.find(entry => entry.path === view.path);
  const { id, type, label } = shell;
  return { id, type, label, file: page.shellFile ?? shell.file, placement: 'root', reviewPath: `${view.path}#${id}`, viewHeader: page.viewHeader };
}

export const sectionNavigationLayoutFile = 'src/components/WorkspaceSectionLayout.vue';
export const sectionNavigationLinksFile = 'src/components/WorkspaceSectionLinks.vue';
export const sectionNavigationHostFiles = [...new Set(workspaceSectionShells.flatMap(shell =>
  shell.pages.map(page => page.shellFile ?? shell.file)))];

export const agentLabLayoutViews = agentLabShell.pages.map(page => ({
  id: page.id,
  file: routedViews[page.id].file,
  layoutHost: page.layoutHost,
}));

export function tabCompositions(view) {
  return Object.entries(view.tabs ?? {}).map(([id, { settings, ...tab }]) => ({ id, ...tab, placement: 'tab' }));
}

export function settingsCompositions(view, tabId) {
  const owner = tabId ? view.tabs[tabId] : view;
  const prefix = tabId ? `${tabId}-settings` : 'settings';
  return Object.entries(owner.settings ?? {}).map(([id, section]) => ({
    id,
    ...section,
    type: 'settings',
    placement: 'section',
    reviewPath: `${view.path}#${prefix}-${id}`,
  }));
}

export const routedViewFile = 'src/lib/routed-views.ts';
export const workspaceNavigationFile = 'src/lib/workspace-navigation.ts';

export const headerContractViews = Object.entries(routedViews).filter(([, view]) =>
  view.placement === 'root' && !shellComposition(view) && routedCompositionContract(view)?.surfaceHeader === 'required');

export function compositionSurface(view) {
  return `${view.placement}-${view.type}`;
}

const registered = Object.entries(routedViews);
const viewEntry = id => [id, routedViews[id]];

export function resolveRoutedView(screen) {
  if (!screen?.startsWith('/') || screen.startsWith('//') || /[\\\s]/u.test(screen)) return undefined;
  const { pathname, search } = new URL(screen, 'https://routed-view.invalid');
  if (isToolAuthoringRoute(pathname, search)) return viewEntry('toolAuthoring');
  if (pathname === routedViews.evaluations.path) {
    const params = new URLSearchParams(search);
    if (params.get('run')) return viewEntry('evaluationRun');
    if (params.get('set')) return viewEntry('evaluationQuestionSet');
  }
  const known = registered.find(([, view]) => !view.variant && [view.path, ...(view.aliases ?? [])].includes(pathname));
  if (known) return known;
  const agents = parseAgentsRoute(pathname, search);
  if (agents.kind === 'list') return viewEntry('agents');
  if (agents.kind === 'detail') {
    const id = agents.section === 'config' ? 'agentConfig' : agents.section === 'instructions' ? 'agentInstructions' : 'agentAssignments';
    return viewEntry(id);
  }
  const lab = parseLabRoute(pathname, search);
  if (lab?.page === 'experiments') return viewEntry(lab.recordId === null ? 'experiments' : 'experiment');
  if (parseExplorerRoute(pathname, search)) return viewEntry('explorer');
}

function blueprintGap(contract) {
  const suggestion = contract?.blueprintSuggestion;
  if (!suggestion) return contract?.gap;
  return `${suggestion.name} awaits publication (\`${suggestion.id}\`).`;
}

function settingsRows(view, tab) {
  return settingsCompositions(view, tab?.id).map(section => {
    const contract = compositionContract(section.type, section.placement);
    const owner = section.file.replace('src/components/', '');
    const notes = [section.reviewScope, `Review as \`${section.reviewPath}\`.`, blueprintGap(contract)].filter(Boolean).join(' ');
    return `| \`${view.path}\` | Section | ${tab?.label ?? '—'} | \`${section.type}\` | ${section.placement} | [${owner}](../${section.file}) | ${contract?.blueprint?.name ?? '—'} | — | ${section.label}. ${notes} |`;
  });
}

export function routedCompositionTable() {
  const rows = Object.values(routedViews).flatMap(view => {
    const contract = routedCompositionContract(view);
    const paths = [view.reviewPath ?? view.path, ...(view.aliases ?? [])].map(path => `\`${path}\``).join(', ');
    const owner = view.file.replace('src/components/', '');
    const blueprint = contract?.blueprint?.name ?? '—';
    const gap = view.reason ?? blueprintGap(contract) ?? '—';
    const route = `| ${paths} | Route | — | \`${view.type}\` | ${view.placement} | [${owner}](../${view.file}) | ${blueprint} | ${contract?.surfaceHeader ?? '—'} | ${gap} |`;
    const shell = shellComposition(view);
    const shellContract = shell && routedCompositionContract(shell);
    const headerTreatment = shell?.viewHeader && `${shell.viewHeader.kind} treatment. ${shell.viewHeader.reason.replace(/\r?\n/g, ' ').replaceAll('|', '\\|')}`;
    const shellRows = shell ? [
      `| \`${shell.reviewPath}\` | Shell | — | \`${shell.type}\` | ${shell.placement} | [${shell.file.replace('src/components/', '')}](../${shell.file}) | ${shellContract?.blueprint?.name ?? '—'} | ${shellContract?.surfaceHeader ?? '—'} | ${[shell.label + '.', headerTreatment, blueprintGap(shellContract)].filter(Boolean).join(' ')} |`,
    ] : [];
    const tabs = tabCompositions(view).flatMap(tab => {
      const nestedContract = compositionContract(tab.type, tab.placement);
      const reviewPath = tab.reviewPath && `Review as \`${tab.reviewPath}\`.`;
      const notes = [tab.reviewScope, reviewPath, blueprintGap(nestedContract)].filter(Boolean).join(' ');
      const row = `| \`${view.path}\` | Tab | ${tab.label} (\`${tab.id}\`) | \`${tab.type}\` | ${tab.placement} | — | ${nestedContract?.blueprint?.name ?? '—'} | ${nestedContract?.surfaceHeader ?? '—'} | ${notes || '—'} |`;
      return [row, ...settingsRows(view, tab)];
    });
    return [...shellRows, route, ...settingsRows(view), ...tabs];
  });
  return [
    '# Routed compositions',
    '',
    'Generated from [routed-views.ts](../src/lib/routed-views.ts) and [the composition contracts](../scripts/ui-compositions.mjs) with `node scripts/describe-ui-review.mjs --table`.',
    '',
    'Root views own their layout. A declared shell has a separate review target. Workspace views use a shared shell or record navigation. Declared tabs appear beneath their route and use its Vue view owner. Settings sections appear beneath their route or tab and name the editor that owns the save. Path aliases share the same composition. Filters, non-routing dialogs and state changes inherit the active view. The Auth0 callback can use a configured path. Agent assignments cover Skills, Artifacts, Tools, Knowledge Bases and Guardrails.',
    '',
    '| Route or route family | Level | Tab | Composition | Placement | View owner | Published Bugspray blueprint | View SurfaceHeader | Review scope or blueprint gap |',
    '| --- | --- | --- | --- | --- | --- | --- | --- | --- |',
    ...rows,
    '',
  ].join('\n');
}

export function rootCompositionMarkers(template) {
  const markers = [];
  function visit(node) {
    if (node.type !== 'VElement') return;
    if (node.rawName.replace(/-/g, '').toLowerCase() !== 'acornmainworkarea') {
      node.children.forEach(visit);
      return;
    }
    const attribute = node.startTag.attributes.find(attr => attr.directive
      ? attr.key.name.name === 'bind' && attr.key.argument?.name === 'data-composition-type'
      : attr.key.name === 'data-composition-type');
    if (attribute) markers.push({ node, attribute });
  }
  if (template) visit(template);
  return markers;
}
