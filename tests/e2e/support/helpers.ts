import {
  expect,
  test,
  type APIRequestContext,
  type APIResponse,
  type Locator,
  type Page,
} from "@playwright/test";

import { API_URL, OWNER_TOKEN } from "./env";

export const VIEWS = [
  "Mission Control",
  "Agent Workforce",
  "Task Explorer",
  "Knowledge Hub",
  "Issues & Permissions",
  "Verification & Replay",
  "Guardian & Logs",
  "Agent Network",
] as const;
export type View = (typeof VIEWS)[number];

/** Identity headers the backend reads on governed endpoints. */
export function who(
  agent: string,
  role: string,
  run: string,
  extra: { branch?: string; task?: string } = {},
): Record<string, string> {
  const headers: Record<string, string> = {
    "X-Agent-Id": agent,
    "X-Agent-Run-Id": run,
    "X-Agent-Role": role,
  };
  if (extra.branch) {
    headers["X-Assigned-Branch"] = extra.branch;
  }
  if (extra.task) {
    headers["X-Task-Id"] = extra.task;
  }
  return headers;
}

export const MASTER = who("master", "MASTER", "RUN-M");
export const FIXER = who("architect-1", "SUBMASTER", "RUN-F", { branch: "research/auth" });
export const GUARDIAN = who("mission-guardian", "MISSION_GUARDIAN", "RUN-G");
export const WORKER = who("auth-worker", "RESEARCH_WORKER", "RUN-W", {
  branch: "research/auth/p1",
  task: "TASK-AUTH",
});

/** Record a human-readable description of the test; the docs index uses it. */
export function describeTest(description: string): void {
  test.info().annotations.push({ type: "description", description });
}

/** A short, deliberate pause so the recorded video is readable. */
export async function pause(page: Page, ms = 1000): Promise<void> {
  await page.waitForTimeout(ms);
}

export async function openApp(page: Page): Promise<void> {
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "AgentForge Mission Control", level: 1 }),
  ).toBeVisible();
}

export async function selectMission(page: Page, missionId: string): Promise<void> {
  await page.locator("#mission-switcher").selectOption(missionId);
  await expect(page.locator("#mission-switcher")).toHaveValue(missionId);
}

function navButton(page: Page, view: View): Locator {
  return page
    .getByRole("navigation", { name: "Mission Control sections" })
    .getByRole("button", { name: view, exact: true });
}

export async function gotoView(page: Page, view: View): Promise<void> {
  const button = navButton(page, view);
  await button.click();
  await expect(button).toHaveAttribute("aria-current", "page");
}

/** Leave a view and come back, which remounts it and refetches its data. */
export async function refreshView(page: Page, view: View): Promise<void> {
  await gotoView(page, view === "Task Explorer" ? "Agent Workforce" : "Task Explorer");
  await gotoView(page, view);
}

export async function expectOk(response: APIResponse, status = 200): Promise<unknown> {
  const body = await response.text();
  expect(response.status(), `${response.url()} -> ${body}`).toBe(status);
  return JSON.parse(body) as unknown;
}

export interface IssueRow {
  issue_id: string;
  status: string;
  severity: string;
  issue_type: string;
  title: string;
}

export async function listIssues(
  request: APIRequestContext,
  missionId: string,
): Promise<IssueRow[]> {
  const response = await request.get(`${API_URL}/api/v1/issues/${missionId}`, { headers: MASTER });
  return (await expectOk(response)) as IssueRow[];
}

/** The backend credential. The browser never holds it; the UI dev proxy adds it. */
export const OWNER_TOKEN_HEADER = { "X-Owner-Token": OWNER_TOKEN };

/** A human owner, the only principal besides Master that may change graph settings. */
export const HUMAN_OWNER = {
  ...OWNER_TOKEN_HEADER,
  "X-Principal": "human-owner",
  "X-Principal-Id": "e2e-owner",
};

export interface GraphNode {
  id: string;
  kind: string;
  role: string | null;
  status: string | null;
  cost_usd: string | null;
}

export interface GraphEdge {
  id: string;
  kind: string;
  request_id?: string;
  decision_id?: string;
  decision?: string;
  pending_review?: boolean;
  resolved_decision?: string | null;
}

export interface MissionGraphBody {
  version: number;
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export async function fetchGraph(
  request: APIRequestContext,
  missionId: string,
): Promise<MissionGraphBody> {
  const response = await request.get(`${API_URL}/api/v1/missions/${missionId}/graph`, {
    headers: OWNER_TOKEN_HEADER,
  });
  return (await expectOk(response)) as MissionGraphBody;
}
