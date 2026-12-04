import fs from "node:fs";
import path from "node:path";

/** Repository root (tests/e2e/support -> repository). */
export const ROOT = path.resolve(__dirname, "..", "..", "..");
/** Working directory the seed script wipes and refills on every run. */
export const RUN_DIR = path.resolve(__dirname, "..", ".run");

export const GATEWAY_PORT = 5476;
export const BACKEND_PORT = 8000;
export const UI_PORT = 5173;

export const GATEWAY_URL = `http://127.0.0.1:${GATEWAY_PORT}`;
export const API_URL = `http://127.0.0.1:${BACKEND_PORT}`;
export const UI_URL = `http://127.0.0.1:${UI_PORT}`;

/** App credentials shared by the scripted gateway and the backend under test. */
export const KIRO_APP_NAME = "agentforge";
export const KIRO_APP_SECRET = "e2e-app-secret";

export const FIXTURE_ID = "demo-ecommerce-patchpilot";

export interface SeedIds {
  /** Governed demo mission: charter, hub, permissions, guardian drift, tasks, QA, passports. */
  demo: string;
  /** Mission created by replaying the recorded fixture (passports and challenger verdicts). */
  replay: string;
  /** Mission used to walk an issue through the Master stage gate. */
  gate: string;
  /** Mission with an unaudited drift artifact, used for live telemetry. */
  live: string;
  /** Mission with no activity at all. */
  empty: string;
}

export function seedIds(): SeedIds {
  const file = path.join(RUN_DIR, "ids.json");
  return JSON.parse(fs.readFileSync(file, "utf-8")) as SeedIds;
}

/** Credential the backend under test requires for settings, graph and governance routes. */
export const OWNER_TOKEN = "e2e-owner-token";
