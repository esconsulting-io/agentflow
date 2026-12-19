import type { AppIconName } from "../../../src/lib/icons";

export interface ShellPage {
  id: string;
  label: string;
  description: string;
  icon: AppIconName;
  adminOnly?: boolean;
}

export interface ShellArea {
  id: string;
  label: string;
  description: string;
  icon: AppIconName;
  pages: ShellPage[];
}

export const areas: ShellArea[] = [
  {
    id: "lab", label: "Agent Lab", description: "Test, compare, and understand your agents.", icon: "area.lab",
    pages: [
      { id: "experiments", label: "Experiments", description: "Compare agent configurations side by side.", icon: "page.experiments" },
      { id: "explorer", label: "Explorer", description: "Explore conversations and see how your agents respond.", icon: "action.search" },
    ],
  },
  {
    id: "configuration", label: "Agent Configuration", description: "Shape how your agents work.", icon: "area.configuration",
    pages: [
      { id: "agent", label: "Agent", description: "Set the default chat experience for your workspace.", icon: "page.agent" },
      { id: "agents", label: "Agents", description: "Configure your agents and the resources they use.", icon: "page.agents" },
      { id: "tools", label: "Tools", description: "Manage the actions your agents can take.", icon: "page.tools" },
      { id: "skills", label: "Skills", description: "Give your agents reusable capabilities.", icon: "page.skills" },
      { id: "artifacts", label: "Artifacts", description: "Manage the artifacts your agents can create.", icon: "page.artifacts" },
      { id: "guardrails", label: "Guardrails", description: "Set boundaries for your agents' behavior.", icon: "page.guardrails" },
      { id: "mentions", label: "Mentions", description: "Manage the references available in conversations.", icon: "page.mentions" },
      { id: "cost", label: "Cost", description: "Review spending and manage budgets.", icon: "page.cost", adminOnly: true },
      { id: "usage", label: "Usage", description: "Understand activity and performance.", icon: "page.usage", adminOnly: true },
      { id: "model-access", label: "Model Access", description: "Manage access to the models your agents use.", icon: "page.model-access" },
    ],
  },
  {
    id: "context", label: "Agent Context", description: "Give your agents the knowledge they need.", icon: "area.context",
    pages: [
      { id: "files", label: "Files", description: "Manage the files available to your agents.", icon: "page.files" },
      { id: "knowledge-bases", label: "Knowledge Bases", description: "Organize sources your agents can search.", icon: "page.knowledge-bases" },
      { id: "wiki", label: "Wiki", description: "Maintain shared knowledge for your agents.", icon: "page.wiki" },
      { id: "memory", label: "Memory", description: "Review the information your agents remember.", icon: "page.memory" },
      { id: "about-you", label: "About You", description: "Help your agents understand how you work.", icon: "page.about-you" },
      { id: "brand", label: "Brand", description: "Give your agents your organization's voice and identity.", icon: "page.brand" },
    ],
  },
];

export const homePath = "/lab/experiments";
export const pagePath = (area: ShellArea, page: ShellPage) => `/${area.id}/${page.id}`;

export function resolvePath(pathname: string, administrator: boolean) {
  for (const area of areas) {
    const page = area.pages.find((candidate) => pagePath(area, candidate) === pathname);
    if (page) return { area, page, denied: Boolean(page.adminOnly && !administrator) };
  }
  return null;
}
