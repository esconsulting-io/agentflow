import { defineConfig } from "@playwright/test";

const port = Number(process.env.AGENTFLOW_LOCAL_TEST_PORT ?? "5173");
if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error("Invalid local test port");
const origin = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: "./tests/single-tenant",
  timeout: 120_000,
  expect: { timeout: 20_000 },
  workers: 1,
  reporter: "list",
  use: { baseURL: origin, viewport: { width: 1440, height: 1000 }, trace: "off", video: "off" },
  webServer: {
    command: `pnpm dev:local --port ${port} --strictPort`,
    url: `${origin}/api/runtime-config`,
    reuseExistingServer: !process.env.CI,
  },
});
