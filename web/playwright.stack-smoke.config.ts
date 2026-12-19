import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./tests/stack-smoke",
  timeout: 120_000,
  expect: { timeout: 30_000 },
  workers: 1,
  retries: 0,
  forbidOnly: true,
  reporter: "list",
  use: { baseURL: process.env.WEB_ORIGIN, trace: "retain-on-failure", video: "off" },
});
