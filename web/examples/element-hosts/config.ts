import type { WorkspaceOptions } from "@es-agentflow/workspace/runtime";
import { repository } from "./repository";

export const config = {
  name: "Review",
  repository,
  navigation: [
    { label: "Review", pages: [{ id: "records", label: "Records", icon: "page.files", path: "/records", descendants: true }] },
    { label: "Work", pages: [{ id: "reports", label: "Reports", icon: "page.analytics", path: "/reports" }] },
  ],
  areas: ["configuration", "chat"],
} satisfies WorkspaceOptions;
