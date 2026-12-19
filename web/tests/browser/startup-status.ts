import type { Page } from "@playwright/test";

export function startupStatus(page: Page) {
  return page.getByRole("status").filter({ hasText: "Loading AgentFlow…" });
}
