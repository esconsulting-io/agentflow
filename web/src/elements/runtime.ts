import type { ChatArtifactRendererContext, ChatRepository } from "@es-agentflow/acorn-ui-agentflow/conversation";
import type { SignInClient } from "../lib/sign-in-client";
export type { SignInClient } from "../lib/sign-in-client";

export type Area = "configuration" | "context" | "lab" | "chat";
export type ArtifactRenderer = (target: HTMLElement, context: ChatArtifactRendererContext) => void | (() => void);
export type ArtifactRenderers = Readonly<Record<string, ArtifactRenderer>>;
export interface HostPage {
  icon?: "page.agent" | "page.analytics" | "page.files" | "page.wiki" | "page.tools" | "page.evaluations";
  id: string;
  label: string;
  path: string;
  descendants?: boolean;
  hidden?: boolean;
}
export interface HostGroup {
  label: string;
  pages: readonly HostPage[];
}
export interface HostContent {
  target: HTMLElement;
  page: HostPage;
  url: URL;
  repository?: ChatRepository;
  navigate: (path: string, replace?: boolean) => void;
  openMenu: (button: HTMLButtonElement) => void;
}
export interface WorkspaceOptions {
  signInClient?: SignInClient;
  name?: string;
  navigation?: readonly HostGroup[];
  areas?: readonly Area[];
  artifactRenderers?: ArtifactRenderers;
  repository?: ChatRepository;
  beforeLeave?: () => boolean;
  onContent?: (content: HostContent | null) => void;
}

const areas = ["configuration", "context", "lab", "chat"] as const;
const segment = (path: string) => path.split("/")[1];
const reserved = new Set<string>([...areas, "api", "mcp", "auth", "callback", ".well-known"]);
export function localUrl(path: string, origin: string) {
  if (!path.startsWith("/") || path.startsWith("//") || /[\\\u0000-\u0020\u007f]/.test(path)) {
    throw new Error("Workspace navigation requires a local path.");
  }
  const url = new URL(path, origin);
  if (url.origin !== origin) throw new Error("Workspace navigation cannot change origins.");
  return url;
}

export function createWorkspaceRuntime(options: WorkspaceOptions = {}) {
  const enabled = new Set(options.areas ?? areas);
  if ([...enabled].some(area => !areas.includes(area))) throw new Error("Unknown workspace area.");
  const labels = new Set<string>();
  for (const group of options.navigation ?? []) {
    if (!group.label.trim() || labels.has(group.label)) throw new Error("Invalid or duplicate navigation group.");
    labels.add(group.label);
  }
  const groups = (options.navigation ?? []).map(group => ({
    label: group.label, pages: group.pages.map(page => Object.freeze({ ...page })),
  }));
  const pages = groups.flatMap(group => group.pages);
  const ids = new Set<string>(reserved);
  const paths = new Set<string>();
  for (const page of pages) {
    const { pathname } = localUrl(page.path, "https://workspace.invalid");
    if (!page.id.trim() || ids.has(page.id) || !page.label.trim() || paths.has(pathname) ||
        pathname !== page.path || reserved.has(segment(pathname)) || /[%]|\/\//.test(pathname) ||
        (pathname === "/" ? page.descendants : pathname.endsWith("/"))) {
      throw new Error("Invalid, reserved or duplicate workspace page: " + page.id);
    }
    ids.add(page.id);
    paths.add(pathname);
  }
  pages.sort((a, b) => b.path.length - a.path.length);
  const match = (path: string) => pages.find(page =>
    page.path === path || (page.descendants && path.startsWith(page.path + "/")));
  return {
    signInClient: options.signInClient,
    name: options.name, groups, match,
    allowed: (path: string) => {
      const area = areas.find(id => id === segment(path));
      return !area || enabled.has(area);
    },
    artifactRenderers: options.artifactRenderers,
    repository: options.repository,
    beforeLeave: options.beforeLeave,
    onContent: options.onContent,
  };
}
export type WorkspaceRuntime = ReturnType<typeof createWorkspaceRuntime>;
