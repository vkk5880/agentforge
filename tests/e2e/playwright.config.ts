import path from "node:path";

import { defineConfig } from "@playwright/test";

import {
  API_URL,
  BACKEND_PORT,
  GATEWAY_PORT,
  GATEWAY_URL,
  KIRO_APP_NAME,
  KIRO_APP_SECRET,
  OWNER_TOKEN,
  ROOT,
  RUN_DIR,
  UI_PORT,
  UI_URL,
} from "./support/env";

/**
 * Real backend, real Vite UI, real MCP server. The only fake is the scripted Kiro gateway
 * (support/gateway_server.py), which stands in for the external agent runtime.
 */
const python = process.env.E2E_PYTHON ?? "python";
const retries = Number(process.env.E2E_RETRIES ?? "0");
// Recording size. Defaults keep the docs videos at 1280x720; the release run sets 1920x1080.
const videoSize = {
  width: Number(process.env.E2E_VIDEO_WIDTH ?? "1280"),
  height: Number(process.env.E2E_VIDEO_HEIGHT ?? "720"),
};

export default defineConfig({
  testDir: "./specs",
  outputDir: "./test-results/artifacts",
  timeout: 90_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries,
  forbidOnly: Boolean(process.env.CI),
  reporter: [
    ["list"],
    ["html", { outputFolder: "playwright-report", open: "never" }],
    ["json", { outputFile: "test-results/results.json" }],
  ],
  use: {
    baseURL: UI_URL,
    viewport: videoSize,
    video: { mode: "on", size: videoSize },
    trace: "on-first-retry",
    screenshot: "off",
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
  },
  webServer: [
    {
      command: `${python} -m uvicorn tests.e2e.support.gateway_server:app --host 127.0.0.1 --port ${GATEWAY_PORT}`,
      cwd: ROOT,
      url: `${GATEWAY_URL}/health`,
      reuseExistingServer: false,
      timeout: 60_000,
      env: { PYTHONPATH: ROOT },
    },
    {
      // Seed first (wipes and rebuilds the database), then serve the real backend on it.
      command: `${python} -m tests.e2e.support.seed && ${python} -m uvicorn backend.main:app --host 127.0.0.1 --port ${BACKEND_PORT}`,
      cwd: ROOT,
      url: `${API_URL}/api/v1/health`,
      reuseExistingServer: false,
      timeout: 240_000,
      env: {
        PYTHONPATH: ROOT,
        E2E_RUN_DIR: RUN_DIR,
        AGENTFORGE_DATABASE_URL: `sqlite+aiosqlite:///${path.join(RUN_DIR, "agentforge.db")}`,
        AGENTFORGE_KIRO_GATEWAY_URL: GATEWAY_URL,
        KIROCREW_APP_NAME: KIRO_APP_NAME,
        KIROCREW_PROXY_SECRET: KIRO_APP_SECRET,
        AGENTFORGE_REPLAY_FIXTURE_PATH: path.join(ROOT, "tests", "fixtures", "demo_missions.json"),
        AGENTFORGE_REPO_ROOT: path.join(RUN_DIR, "repo"),
        AGENTFORGE_SSE_HEARTBEAT_SECONDS: "1",
        AGENTFORGE_OWNER_TOKEN: OWNER_TOKEN,
      },
    },
    {
      command: `npx vite --host 127.0.0.1 --port ${UI_PORT} --strictPort`,
      cwd: path.join(ROOT, "ui"),
      url: UI_URL,
      reuseExistingServer: false,
      timeout: 120_000,
      env: { AGENTFORGE_BACKEND_URL: API_URL, AGENTFORGE_OWNER_TOKEN: OWNER_TOKEN },
    },
  ],
});
