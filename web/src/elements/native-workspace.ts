import { sharedArtifactRenderers } from "../artifacts/shared-renderers";
import { createApp } from "vue";
import Workspace from "../App.vue";
import { observeGeneratedTableColumns } from "../components/tables/responsive-columns";
import { rendererKey, workspaceHost } from "./host";
import type { HostContent, WorkspaceRuntime } from "./runtime";
import { screenRenderers } from "./screen-renderers";

interface Host {
  runtime: WorkspaceRuntime;
  ready(): void;
  failed(): void;
  content(value: HostContent | null): void;
}

export function mountWorkspace(element: HTMLElement, host: Host) {
  const app = createApp(Workspace);
  const renderers = screenRenderers(host.runtime.artifactRenderers);
  if (renderers) app.provide(rendererKey, repository => ({ ...sharedArtifactRenderers(repository), ...renderers }));
  app.provide(workspaceHost, host);
  app.onUnmount(observeGeneratedTableColumns(element));
  app.mount(element);
  return () => app.unmount();
}
