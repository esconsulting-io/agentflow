import type { InjectionKey, Ref } from "vue";
import type { AppIconName } from "./icons";
import { routedViews } from "./routed-views.ts";

export const chatConfigurationPath = routedViews.chatConfiguration.path;

export const sectionWidthKey: InjectionKey<Readonly<Ref<number | undefined>>> = Symbol("sectionWidth");

export interface WorkspacePage { id: string; label: string; icon: AppIconName; path: typeof routedViews[keyof typeof routedViews]["path"] }
export interface WorkspaceArea { id: string; label: string; icon: AppIconName; pages: readonly WorkspacePage[] }
export const agentLabBreadcrumbHeader = "breadcrumbs";
export interface AgentLabPage extends WorkspacePage {
  surfaceLabel?: string;
  layoutHost?: string;
  viewHeader?: { kind: typeof agentLabBreadcrumbHeader; parent: keyof typeof routedViews; reason: string };
}

export const agentLabPages = [
  { id: "experiments", label: "Experiments", surfaceLabel: "Experiment", icon: "page.experiments", path: routedViews.experiments.path },
  { id: "analytics", label: "Analytics", icon: "page.analytics", path: routedViews.analytics.path },
  { id: "evaluations", label: "Evaluations", icon: "page.evaluations", path: routedViews.evaluations.path, layoutHost: "src/components/agents/AgentsWorkspace.vue" },
  { id: "explorer", label: "Explorer", icon: "action.search", path: routedViews.explorer.path },
] as const satisfies readonly AgentLabPage[];
export type AgentLabPageId = typeof agentLabPages[number]["id"];
export const agentLabShell = {
  id: "agent-lab-shell",
  type: "shell-navigation",
  label: "Agent Lab",
  file: "src/components/lab/AgentLabLayout.vue",
  pages: agentLabPages,
} as const;

interface WorkspaceSectionPage extends WorkspacePage {
  shellFile?: string;
  viewHeader?: AgentLabPage["viewHeader"];
}

export interface WorkspaceSectionShell {
  id: string;
  type: "shell-navigation";
  label: string;
  file: string;
  pages: readonly WorkspaceSectionPage[];
}

export const agentConfigurationShell = {
  id: "agent-configuration-shell",
  type: "shell-navigation",
  label: "Agent Configuration",
  file: "src/components/agents/AgentsWorkspace.vue",
  pages: [
    { id: "agent", label: "Chat Configuration", icon: "page.agent", path: routedViews.chatConfiguration.path },
    { id: "agents", label: "Agents", icon: "page.agents", path: routedViews.agents.path },
    ...([['tools','Tools'],['skills','Skills'],['artifacts','Artifacts'],['guardrails','Guardrails'],['mentions','Mentions'],['topics','Topics'],['cost','Cost'],['usage','Usage']] as const).map(([id,label]) => ({ id, label, icon: `page.${id}` as AppIconName, path: routedViews[id].path })),
    { id: "extensions", label: "Extension settings", icon: "page.tools", path: routedViews.extensionSettings.path },
    { id: "model-access", label: "Model Access", icon: "page.model-access", path: routedViews.modelAccess.path },
  ],
} as const satisfies WorkspaceSectionShell;

export const filesNavigationPage = { id: "files", label: "Files", icon: "page.files", path: routedViews.files.path, shellFile: routedViews.files.file } as const;
export const wikiNavigationPage = { id: "wiki", label: "Wiki", icon: "page.wiki", path: routedViews.wiki.path, shellFile: routedViews.wiki.file } as const;

export const agentContextShell = {
  id: "agent-context-shell",
  type: "shell-navigation",
  label: "Agent Context",
  file: agentConfigurationShell.file,
  pages: [
    filesNavigationPage,
    { id: "knowledge-bases", label: "Knowledge Bases", icon: "page.knowledge-bases", path: routedViews.knowledgeBases.path },
    wikiNavigationPage,
    { id: "memory", label: "Memory", icon: "page.memory", path: routedViews.memory.path },
    { id: "about-you", label: "About You", icon: "page.about-you", path: routedViews.aboutYou.path },
    { id: "brand", label: "Brand", icon: "page.brand", path: routedViews.brand.path },
  ],
} as const satisfies WorkspaceSectionShell;

export const workspaceSectionShells: readonly WorkspaceSectionShell[] = [agentLabShell, agentConfigurationShell, agentContextShell];

export function workspaceSectionShell(path: string) {
  return workspaceSectionShells.find(shell => shell.pages.some(page => page.path === path));
}

export const workspaceAreas: WorkspaceArea[] = [
  { id: "lab", label: agentLabShell.label, icon: "area.lab", pages: agentLabShell.pages },
  { id: "configuration", label: agentConfigurationShell.label, icon: "area.configuration", pages: agentConfigurationShell.pages },
  { id: "context", label: agentContextShell.label, icon: "area.context", pages: agentContextShell.pages },
  { id: 'chat', label: 'Chat', icon: 'action.chat', pages: [{ id: 'conversations', label: 'Conversations', icon: 'action.chat', path: routedViews.conversations.path }] },
];
