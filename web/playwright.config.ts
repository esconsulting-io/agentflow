import { defineConfig } from "@playwright/test";

process.env.PLAYWRIGHT_NO_COPY_PROMPT = "1";

export default defineConfig({
  testDir: "./tests/e2e",
  globalSetup: "./tests/e2e/setup.ts",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: Boolean(process.env.CI),
  timeout: 90_000,
  reporter: "./tests/e2e/safe-reporter.ts",
  preserveOutput: "never",
  use: {
    baseURL: process.env.AGENTFLOW_E2E_BASE_URL,
    browserName: "chromium",
    serviceWorkers: "block",
    storageState: { cookies: [], origins: [] },
    acceptDownloads: false,
    actionTimeout: 10_000,
    navigationTimeout: 15_000,
    trace: "off",
    screenshot: "off",
    video: "off",
  },
});
