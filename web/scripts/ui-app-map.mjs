import { realpathSync, writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { routedViews } from '../src/lib/routed-views.ts';
const routedViewFile = 'src/lib/routed-views.ts';

export const appMapFile = '.bugspray/app-map.json';

export function appMap() {
  const regions = [];
  const shared = [];
  const add = (view, entries = {}) => {
    for (const [id, region] of Object.entries(entries)) {
      regions.push({
        id,
        name: region.name,
        kind: region.kind,
        view: region.reviewPath ?? view,
        ...(region.parent ? { parent: region.parent } : {}),
        files: [...region.files],
        ...(region.facts ? { facts: { ...region.facts } } : {}),
        ...(region.modes ? { modes: Object.entries(region.modes).map(([modeId, mode]) => ({ id: modeId, name: mode.name, facts: { ...mode.facts } })) } : {}),
        declaredIn: routedViewFile,
      });
    }
  };
  for (const view of Object.values(routedViews)) {
    add(view.reviewPath ?? view.path, view.regions);
    for (const tab of Object.values(view.tabs ?? {})) add(tab.reviewPath ?? view.reviewPath ?? view.path, tab.regions);
    shared.push(...(view.shared ?? []));
  }
  return { version: 1, regions, ...(shared.length ? { shared } : {}) };
}

export const appMapText = () => `${JSON.stringify(appMap(), null, 2)}\n`;

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  writeFileSync(new URL(`../${appMapFile}`, import.meta.url), appMapText());
  process.stdout.write(`Wrote ${appMapFile} with ${appMap().regions.length} regions.\n`);
}
