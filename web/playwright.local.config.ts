import { defineConfig } from "@playwright/test";
import base from "./playwright.config";
import { localOrigin } from "./tests/browser/local-origin";

delete process.env.PLAYWRIGHT_NO_COPY_PROMPT;

export default defineConfig({
  ...base,
  testDir: "./tests/browser",
  globalSetup: undefined,
  reporter: "dot",
  preserveOutput: "failures-only",
  expect: { ...base.expect, timeout: process.env.CI && process.arch === "arm64" ? 15_000 : base.expect?.timeout },
  // The local Vite server can still be compiling lazy routes when CI navigates.
  use: { ...base.use, baseURL: localOrigin, navigationTimeout: 30_000 },
  webServer: {
    command: "node scripts/serve-browser-tests.mjs",
    url: localOrigin,
    reuseExistingServer: !process.env.CI && !process.env.AGENTFLOW_TEST_ELEMENTS,
  },
});
