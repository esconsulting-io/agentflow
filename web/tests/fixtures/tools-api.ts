import { readFileSync } from 'node:fs';
import type { CatalogRow, ToolsSection } from '../../src/lib/tools-catalog';
import type { ToolsHost } from '../../src/lib/tools-workspace';

export type ToolsFixtureView = ToolsSection | 'host' | 'assigned-tools';
const catalogs = Object.fromEntries(['tools', 'mcp-servers', 'integrations'].map(section => [section,
  JSON.parse(readFileSync(new URL(`../../public/demo/tools/${section}.json`, import.meta.url), 'utf8'))])) as Record<ToolsSection, CatalogRow[]>;

export function toolsApi() {
  return {
    host: { state: 'ready', permissions: { manage: true, approval: true, execute: true }, mainAgentId: 'agent-main' } as ToolsHost,
    catalogs: structuredClone(catalogs),
    assignedTools: structuredClone(catalogs.tools.filter(row => ['t-01', 't-02'].includes(row.id))),
    calls: [] as { view: ToolsFixtureView; url: URL; method: string }[],
    failures: new Map<ToolsFixtureView, number>(),
    malformed: new Set<ToolsFixtureView>(),
    beforeRead: async (_view: ToolsFixtureView, _url: URL) => {},
    read(view: ToolsFixtureView) { return structuredClone(view === 'host' ? this.host : view === 'assigned-tools' ? this.assignedTools : this.catalogs[view]); },
  };
}

export function toolsDeferred() {
  let resolve!: () => void;
  const promise = new Promise<void>(done => { resolve = done; });
  return { promise, resolve };
}
