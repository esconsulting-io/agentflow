import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./tests/oidc",
  timeout: 90_000,
  expect: { timeout: 30_000 },
  workers: 1,
  reporter: "list",
  use: { baseURL: process.env.WEB_ORIGIN ?? "http://127.0.0.1:5173", trace: "off", video: "off" },
});
