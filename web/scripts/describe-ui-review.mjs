import { readFileSync } from 'node:fs';
import { parseArgs } from 'node:util';
import { describeUiChange, originRepository, readProjectLink } from '../.agents/skills/review-ui-before-push/scripts/describe-ui-change.mjs';
import { agentLabLayoutViews, compositionContract, routedCompositionContract, compositionSurface, routedCompositionTable, routedViewFile, resolveRoutedView, sectionNavigationLayoutFile, sectionNavigationLinksFile, settingsCompositions, shellComposition, tabCompositions, workspaceNavigationFile } from './ui-compositions.mjs';

const { values } = parseArgs({
  options: {
    base: { type: 'string' },
    detection: { type: 'string' },
    screen: { type: 'string' },
    'screen-only': { type: 'boolean' },
    'mapping-only': { type: 'boolean' },
    table: { type: 'boolean' },
  },
});

if (values.table) {
  process.stdout.write(routedCompositionTable());
} else {
  process.stdout.write(`${JSON.stringify(describeRoute(values), null, 2)}\n`);
}

function describeRoute(options) {
  const entry = resolveRoutedView(options.screen);
  if (!entry) throw new Error(`No registered routed view for ${options.screen ?? '--screen'}.`);
  const [id, view] = entry;
  const shell = shellComposition(view);
  const target = shell?.reviewPath === options.screen ? shell : view;
  const contract = routedCompositionContract(target);
  if (!contract) throw new Error(`${id} needs a registered composition and placement.`);
  const screen = target.reviewPath ?? view.path;
  const file = target.file;
  const { project } = readProjectLink();
  const repository = originRepository();
  const blueprintScreen = { route: screen, repository, file };
  const routeReview = blueprintReview(contract, blueprintScreen);
  const tabs = tabCompositions(target);
  const workspaceSettings = settingsCompositions(target);
  const tabSettings = new Map(tabs.map(tab => [tab.id, settingsCompositions(target, tab.id)]));
  const allSettings = [...workspaceSettings, ...Array.from(tabSettings.values()).flat()];
  const sectionReviews = sections => sections.map(section => ({
    ...section,
    ...blueprintReview(compositionContract(section.type, section.placement), {
      route: section.reviewPath, repository, file: section.file,
    }),
  }));
  const nested = [...sectionReviews(workspaceSettings), ...tabs.map(tab => {
    const sections = tabSettings.get(tab.id);
    return {
      ...tab,
      ...blueprintReview(
        compositionContract(tab.type, tab.placement),
        tab.reviewPath && { ...blueprintScreen, route: tab.reviewPath },
      ),
      nested: sections.length ? sectionReviews(sections) : undefined,
    };
  })];
  const shellReview = shell && target === view ? {
    ...shell,
    ...blueprintReview(routedCompositionContract(shell), { ...blueprintScreen, route: shell.reviewPath, file: shell.file }),
  } : undefined;
  const routeSurfaces = [compositionSurface(target), ...(contract.reviewSurfaces ?? [])];
  if (target.type === 'report' || target === shell) routeSurfaces.push(target.type);
  const composition = {
    type: target.type, placement: target.placement, shell: shellReview,
    viewHeader: target === shell ? shell.viewHeader : undefined,
    reviewSurfaces: routeSurfaces,
    nested: nested.length ? nested : undefined, reason: target.reason ?? contract.gap,
  };
  if (options['mapping-only']) return { project, repository, composition, ...routeReview };

  const detection = options.detection && JSON.parse(readFileSync(options.detection === '-' ? 0 : options.detection, 'utf8'));
  const layoutHost = agentLabLayoutViews.find(route => route.id === id)?.layoutHost;
  const regionFiles = [target, ...Object.values(target.tabs ?? {})]
    .flatMap(owner => Object.values(owner.regions ?? {}).flatMap(region => region.files));
  const sharedFiles = (view.shared ?? []).flatMap(definition => definition.files);
  const change = describeUiChange({
    base: options.base,
    detection,
    project,
    screen,
    screenFile: file,
    fileScope: options['screen-only'] ? [...new Set([
      file, shell?.file, shell && sectionNavigationLayoutFile, shell && sectionNavigationLinksFile,
      shell && workspaceNavigationFile, layoutHost, routedViewFile,
      ...regionFiles, ...sharedFiles, ...allSettings.map(section => section.file),
    ].filter(Boolean))] : undefined,
  });
  const nestedSurfaces = new Set(tabs.flatMap(tab => [tab.type, compositionSurface(tab)]));
  if (tabs.some(tab => tab.type === 'collection')) nestedSurfaces.add('tabbed-with-collections');
  const sectionSurfaces = new Set(allSettings.flatMap(section => [section.type, compositionSurface(section)]));
  change.surfaces = [...new Set([...(change.surfaces ?? []), 'routed-view', ...routeSurfaces, ...nestedSurfaces, ...sectionSurfaces])].sort();
  const declaration = readFileSync(routedViewFile, 'utf8').split('\n').findIndex(line => line.trimStart().startsWith(`${id}:`));
  if (declaration !== -1) {
    change.detections = [...(change.detections ?? []), ...routeSurfaces.map(name => ({
      kind: 'surface',
      name,
      file: routedViewFile,
      line: declaration + 1,
      match: `type: '${target.type}', placement: '${target.placement}'`,
    })), ...Array.from(nestedSurfaces, name => ({
      kind: 'surface',
      name,
      file: routedViewFile,
      line: declaration + 1,
      match: `tabs: ${JSON.stringify(Object.fromEntries(tabs.map(tab => [tab.id, tab.type])))}`,
    })), ...Array.from(sectionSurfaces, name => ({
      kind: 'surface',
      name,
      file: routedViewFile,
      line: declaration + 1,
      match: `settings: ${allSettings.map(section => section.label).join(', ')}`,
    }))];
  }
  return { project, repository, change, composition, ...routeReview };
}

function blueprintReview(contract, screen) {
  if (contract?.blueprint && screen) return { blueprint: { blueprintId: contract.blueprint.id, screen } };
  if (contract?.blueprintSuggestion) return { blueprintSuggestion: { ...contract.blueprintSuggestion, screen } };
  return {};
}
